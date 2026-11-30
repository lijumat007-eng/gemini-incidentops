"""
Remedy types: not every incident needs a code fix. An environmental AutoSys failure whose work completed should
be forced to SUCCESS, a transient one re-run, a false alarm closed, all still behind human approval.
"""
import asyncio

import pytest

from app.config_loader import ProjectRegistry
from conftest import token_from_outbox

ENV_COMPLETED = {
    "project_id": "settlement-batch",
    "job_id": "AUTOSYS_FX_RECON",          # seeded BATCH_RUN_AUDIT row for 2026-11-26 is OK (work completed)
    "service_name": "fx-recon-service",
    "severity": "P2",
    "title": "AutoSys FX_RECON failed",
    "description": "AutoSys agent restarted during a network blip right after the job finished; job marked FAILURE.",
}


def _actions(client, inc_id):
    return [e["action"] for e in client.get(f"/api/incidents/{inc_id}/audit").json()]


def test_project_remedy_catalogs(config_dir):
    reg = ProjectRegistry(config_dir)
    for pid in ("settlement-batch", "analytics-snowflake"):
        cat = reg.get_project(pid).remediation.remedy_catalog()
        assert {"code_fix_pr", "force_success", "rerun_job", "close_no_action"} <= set(cat)
        assert cat["code_fix_pr"].executor == "git_pr_and_change"
        assert cat["force_success"].dry_run == "scheduler_precheck"
    assert reg.get_project("settlement-batch").remediation.remedy("nonsense")[0] == "code_fix_pr"
    fix = reg.get_project("settlement-batch").remediation.remedy("db_config_fix")[1]
    assert fix.executor == "actions" and fix.params["target_table"] == "SETTLEMENT_LEDGER_V2"


def test_environmental_failure_goes_straight_to_force_success_and_needs_no_pr(client):
    inc = client.post("/api/incidents/custom", json=ENV_COMPLETED).json()
    assert inc["triage"]["incident_family"] == "environmental_transient"
    assert inc["recommended_remedy"] == "force_success"
    assert inc["voice_required"] is False, "a confident, data-confirmed no-code remedy skips the War Room"
    assert inc["status"] == "AWAITING_EMAIL_APPROVAL"
    prop = inc["action_proposal"]
    assert prop["remedy"] == "force_success" and prop["executor"] == "actions" and prop["approve_label"] == "Approve force success" and prop["blocking_precheck"] is True
    assert prop["sandbox_dry_run_passed"] is True and "Pre-check PASSED" in prop["sandbox_dry_run_summary"]
    assert "CHANGE_STATUS -s SUCCESS -J AUTOSYS_FX_RECON" in prop["diff_summary"]

    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED"
    ex = done["execution"]
    assert ex["remedy"] == "force_success" and ex["pr_number"] is None and ex["servicenow_change_number"] is None
    assert ex["action_summary"].startswith("Force SUCCESS for AUTOSYS_FX_RECON") and "mark_job_success" in ex["action_summary"]
    assert done["learning_card_id"], "no-code resolutions are learned too"
    actions = client.app.state.graph.scheduler.list_actions(inc["id"])
    assert [a["action"] for a in actions] == ["force_success"]
    assert "mark_job_success" in actions[0]["command"] and "'job_id': 'AUTOSYS_FX_RECON'" in actions[0]["command"]
    assert {"remedy_recommended", "direct_to_approval", "pr_approved"} <= set(_actions(client, inc["id"]))


def test_audit_data_overrules_an_environmental_story(client):
    """Says 'network blip', but the audit row shows a real mapping error: recommend the code fix, not force success."""
    inc = client.post("/api/incidents/custom", json={**ENV_COMPLETED, "job_id": "AUTOSYS_EOD_SETTLEMENT",
                                                      "service_name": "settlement-batch-service"}).json()
    assert inc["recommended_remedy"] == "code_fix_pr"
    assert inc["status"] == "VOICE_BRIDGE_ACTIVE"  # not confident enough for a no-code remedy: discuss it


def _outbox_files(inc_id):
    from pathlib import Path

    from app.config import settings

    return sorted(p.name for p in Path(settings.email_outbox_dir).glob(f"{inc_id}_*.html"))


def _force_blocked(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()  # EOD settlement: audit shows ERR_MAP_404
    emails_before = _outbox_files(inc["id"])
    forced = client.post(f"/api/incidents/{inc['id']}/remedy", json={"remedy": "force_success", "reason": "try it"}).json()
    return inc, forced, emails_before


def test_force_success_with_failed_precheck_is_blocked_not_emailed(client):
    inc, forced, emails_before = _force_blocked(client)
    prop = forced["action_proposal"]
    assert prop["remedy"] == "force_success" and prop["sandbox_dry_run_passed"] is False
    assert "Pre-check FAILED" in prop["sandbox_dry_run_summary"]
    assert forced["email_approval"]["status"] == "BLOCKED"
    assert forced["email_approval"]["approve_url"] == ""
    assert _outbox_files(inc["id"]) == emails_before, "a blocked proposal must not be emailed"
    assert forced["pending_interrupt"] == f"approval-{prop['proposal_id']}", "workflow still waits at the gate"

    resp = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "x"})
    assert resp.status_code == 409 and "Blocked" in resp.json()["detail"]
    assert client.app.state.graph.scheduler.list_actions(inc["id"]) == []
    assert "proposal_blocked" in _actions(client, inc["id"])


def test_blocked_proposal_can_be_replaced_by_another_remedy(client):
    inc, forced, _ = _force_blocked(client)
    fixed = client.post(f"/api/incidents/{inc['id']}/remedy", json={"remedy": "code_fix_pr", "reason": "audit shows a real defect"}).json()
    assert fixed["action_proposal"]["remedy"] == "code_fix_pr"
    assert fixed["email_approval"]["status"] == "PENDING"
    assert fixed["pending_interrupt"] == f"approval-{fixed['action_proposal']['proposal_id']}"
    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED" and done["execution"]["pr_number"]


def test_blocked_proposal_can_go_back_to_the_war_room(client):
    inc, forced, _ = _force_blocked(client)
    back = client.post(f"/api/incidents/{inc['id']}/reject-email", json={"reason": "Pre-check failed; needs discussion"}).json()
    assert back["status"] == "VOICE_BRIDGE_ACTIVE" and back["pending_interrupt"].startswith("war-room-")

    # From the War Room, asking for the fix again goes through the workflow and produces a normal proposal.
    again = client.post(f"/api/incidents/{inc['id']}/voice-turn", json={"text": "send the PR email", "language_hint": "en-IN"}).json()["incident"]
    assert again["email_approval"]["status"] == "PENDING"
    assert again["pending_interrupt"] == f"approval-{again['action_proposal']['proposal_id']}"


def test_asking_for_the_fix_while_blocked_goes_through_the_gate(client):
    inc, forced, _ = _force_blocked(client)
    out = client.post(f"/api/incidents/{inc['id']}/voice-turn", json={"text": "ok, send the PR email instead", "language_hint": "en-IN"}).json()["incident"]
    assert out["action_proposal"]["proposal_id"] != forced["action_proposal"]["proposal_id"]
    assert out["email_approval"]["status"] == "PENDING"
    assert out["pending_interrupt"] == f"approval-{out['action_proposal']['proposal_id']}", "no stale gate"


def test_change_remedy_while_waiting_for_approval(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    old_token = token_from_outbox(client, inc["id"])
    old_prop = inc["action_proposal"]["proposal_id"]

    closed = client.post(f"/api/incidents/{inc['id']}/remedy",
                         json={"remedy": "close_no_action", "reason": "retry already succeeded"}).json()
    assert closed["action_proposal"]["remedy"] == "close_no_action"
    assert closed["action_proposal"]["proposal_id"] != old_prop
    assert closed["pending_interrupt"] == f"approval-{closed['action_proposal']['proposal_id']}"
    assert client.post(f"/api/incidents/{inc['id']}/approve-email?token={old_token}").status_code == 403

    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED"
    assert done["execution"]["pr_number"] is None and "without change" in done["execution"]["action_summary"]
    assert "remedy_changed" in _actions(client, inc["id"])


def test_unknown_remedy_is_rejected(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    resp = client.post(f"/api/incidents/{inc['id']}/remedy", json={"remedy": "delete_prod"})
    assert resp.status_code == 409 and "Unknown remedy" in resp.json()["detail"]


def test_war_room_text_can_ask_for_a_remedy(client):
    inc = client.post("/api/demo/trigger").json()
    out = client.post(f"/api/incidents/{inc['id']}/voice-turn", json={
        "text": "This was an environment issue, just rerun the job.", "language_hint": "en-IN",
    }).json()
    assert out["incident"]["status"] == "AWAITING_EMAIL_APPROVAL"
    assert out["incident"]["action_proposal"]["remedy"] == "rerun_job"
    assert "rerun job proposal" in out["bot_reply"]["text"]


def test_voice_tool_propose_remedy(client):
    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger").json()
    updated, result = asyncio.run(graph.voice_tool(inc["id"], "propose_remedy", {"remedy": "rerun_job", "reason": "env"}))
    assert result["remedy"] == "rerun_job" and updated.status.value == "AWAITING_EMAIL_APPROVAL"


@pytest.mark.parametrize("text,expected", [
    ("Just force success the job", "force_success"),
    ("mark it as success", "force_success"),
    ("please rerun it", "rerun_job"),
    ("it's a false alarm, close it", "close_no_action"),
    ("check BATCH_RUN_AUDIT and email the PR", None),
])
def test_remedy_intent_rules(text, expected):
    from app.agents.voice_war_room import VoiceWarRoomBridge

    assert VoiceWarRoomBridge.__new__(VoiceWarRoomBridge).detect_remedy_intent(text) == expected
