"""ADK migration Phase 3: the incident lifecycle runs as an ADK Workflow graph with an approval gate (D1/D2)."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.workflow.incident_workflow import WORKFLOW_APP_NAME, WORKFLOW_USER_ID
from conftest import token_from_outbox


def _audit_actions(client, inc_id):
    return [e["action"] for e in client.get(f"/api/incidents/{inc_id}/audit").json()]


def _get(client, inc_id):
    return client.get(f"/api/incidents/{inc_id}").json()


def test_graph_shape():
    from app.workflow.incident_workflow import build_incident_workflow

    wf = build_incident_workflow(SimpleNamespace())
    names = {n.name for n in wf.graph.nodes}
    assert {
        "intake", "classify", "human_triage", "fetch_logs", "fetch_deploys", "fetch_runbooks", "gather_evidence",
        "scope_context", "rca", "war_room", "propose_fix", "approval_gate", "remediation_executor", "learning_card",
    } <= names


@pytest.mark.parametrize(
    "url,status,pending_prefix",
    [
        ("/api/demo/trigger", "VOICE_BRIDGE_ACTIVE", "war-room-"),
        ("/api/demo/trigger?skip_voice=true", "AWAITING_EMAIL_APPROVAL", "approval-"),
    ],
)
def test_workflow_pauses_where_expected(client, url, status, pending_prefix):
    inc = client.post(url).json()
    assert inc["status"] == status
    assert inc["pending_interrupt"].startswith(pending_prefix)


def test_escalated_incident_pauses_for_a_person_then_resumes_into_war_room(client):
    inc = client.post("/api/incidents/custom", json={
        "project_id": "settlement-batch", "job_id": "MISC", "service_name": "x", "title": "Printer jam", "description": "paper",
    }).json()
    assert inc["status"] == "ESCALATED" and inc["pending_interrupt"].startswith("triage-")

    wr = client.post(f"/api/incidents/{inc['id']}/open-war-room").json()
    assert wr["status"] == "VOICE_BRIDGE_ACTIVE" and wr["pending_interrupt"].startswith("war-room-")


def test_reject_loops_back_without_rerunning_earlier_nodes(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    first_prop = inc["action_proposal"]["proposal_id"]

    rej = client.post(f"/api/incidents/{inc['id']}/reject-email", json={"reason": "wrong table"}).json()
    assert rej["status"] == "VOICE_BRIDGE_ACTIVE"
    assert rej["pending_interrupt"].startswith("war-room-")
    assert rej["action_proposal"]["proposal_id"] == first_prop, "rejection must not create a new proposal"

    again = client.post(f"/api/incidents/{inc['id']}/voice-turn", json={"text": "check BATCH_RUN_AUDIT"}).json()["incident"]
    assert again["status"] == "AWAITING_EMAIL_APPROVAL"
    assert again["action_proposal"]["proposal_id"] != first_prop
    assert again["pending_interrupt"] == f"approval-{again['action_proposal']['proposal_id']}"

    actions = _audit_actions(client, inc["id"])
    assert actions.count("incident_intake") == 1, "intake must run exactly once across resumes"
    assert actions.count("classified") == 1
    assert actions.count("rca_email_sent") == 2


def test_approval_resumes_gate_runs_executor_and_learning_card(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED"
    assert done["pending_interrupt"] is None
    assert done["execution"]["pr_number"].startswith("#")
    assert done["learning_card_id"]
    actions = _audit_actions(client, inc["id"])
    assert actions.count("pr_approved") == 1 and actions.count("resolved_and_card_drafted") == 1


def test_email_link_approval_goes_through_the_gate(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    token = token_from_outbox(client, inc["id"])
    done = client.post(f"/api/incidents/{inc['id']}/approve-email?token={token}").json()
    assert done["status"] == "VERIFIED_RESOLVED"
    audit = client.get(f"/api/incidents/{inc['id']}/audit").json()
    assert any(e["action"] == "pr_approved" and e["details"]["channel"] == "email_link" for e in audit)


def test_executor_is_idempotent_and_bound_to_the_proposal(client):
    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    ctx = SimpleNamespace(state={"incident_id": inc["id"]}, resume_inputs={})

    with pytest.raises(PermissionError):
        asyncio.run(graph._wf_execute(ctx, {"proposal_id": "PROP-OTHER", "approver": "x"}))

    client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"})
    pr = _get(client, inc["id"])["execution"]["pr_number"]
    again = asyncio.run(graph._wf_execute(ctx, {"proposal_id": inc["action_proposal"]["proposal_id"], "approver": "x"}))
    assert again == {"pr_number": pr, "repeat": True}
    assert _audit_actions(client, inc["id"]).count("pr_approved") == 1


def test_paused_workflow_survives_a_restart(tmp_path, config_dir):
    db = str(tmp_path / "restart.db")
    first = TestClient(create_app(custom_db_path=db, config_dir=config_dir))
    inc = first.post("/api/demo/trigger?skip_voice=true").json()
    assert inc["pending_interrupt"].startswith("approval-")

    second = TestClient(create_app(custom_db_path=db, config_dir=config_dir))  # new runner + session service
    done = second.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "after-restart"}).json()
    assert done["status"] == "VERIFIED_RESOLVED"
    assert done["email_approval"]["approved_by"].startswith("after-restart")


def test_incident_without_workflow_still_works(client):
    """Incidents created before Phase 3 have no paused Workflow; approve/reject use the direct path."""
    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    legacy = graph.store.get_incident(inc["id"])
    legacy.pending_interrupt = None
    asyncio.run(graph.state.commit_state(legacy))

    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "legacy"}).json()
    assert done["status"] == "VERIFIED_RESOLVED" and done["learning_card_id"]


def test_workflow_runs_are_adk_sessions(client):
    inc = client.post("/api/demo/trigger").json()
    sessions = client.app.state.state_store.sessions

    async def wf_session():
        return await sessions.get_session(app_name=WORKFLOW_APP_NAME, user_id=WORKFLOW_USER_ID, session_id=inc["id"])

    session = asyncio.run(wf_session())
    assert session is not None and session.state.get("incident_id") == inc["id"]
    paths = {e.node_info.path for e in session.events if getattr(e, "node_info", None) and e.node_info.path}
    ran = {p.split("/")[-1].split("@")[0] for p in paths}
    assert ran == {
        "intake", "classify", "fetch_logs", "fetch_deploys", "fetch_runbooks", "gather_evidence",
        "scope_context", "rca", "war_room",
    }, ran
    assert all(p.endswith("@1") for p in paths), f"a node ran more than once: {sorted(paths)}"
