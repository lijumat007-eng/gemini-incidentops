"""
Reassignment (person or agent-suggested, always approved by a person), two-way ServiceNow sync, milestone work notes,
incident families from config, the config-driven registry dry-run, and honest labels for simulated PRs.
"""
import asyncio

from app.agents.gemini_clients import GeminiAgentSuite, RoutingChoice
from app.config import settings
from app.config_loader import ProjectRegistry
from app.models import TriageResult
from app.tools.sandbox_dry_run import SandboxDryRunTool

SECRET = {"X-Webhook-Secret": settings.webhook_secret}


def _sn_ticket(client, sys_id="t-1", number="INC0099001", job="AUTOSYS_FX_RECON"):
    return client.post("/webhooks/servicenow", headers=SECRET, json={
        "sys_id": sys_id, "number": number, "priority": "2",
        "short_description": f"AutoSys Fail: {job} status FAILURE", "description": "Business date 2026-11-26."}).json()


# ------------------------------------------------------------------ reassignment

def test_person_reassigns_to_another_project(client):
    inc = client.post("/api/demo/trigger").json()  # settlement-batch, War Room
    resp = client.post(f"/api/incidents/{inc['id']}/reassign",
                       json={"project_id": "analytics-snowflake", "reason": "It's the warehouse team's", "approver": "Anna"})
    new = resp.json()
    assert resp.status_code == 200 and new["id"] != inc["id"]
    assert new["project_id"] == "analytics-snowflake" and new["reassigned_from"] == inc["id"]
    assert new["servicenow_number"] == inc["servicenow_number"]  # still the same ticket
    old = client.get(f"/api/incidents/{inc['id']}").json()
    assert old["status"] == "REASSIGNED" and old["reassigned_to"] == new["id"]
    assert old["reassignment"]["decided_by"] == "Anna"
    # A reassigned incident is closed for further actions.
    assert client.post(f"/api/incidents/{inc['id']}/reassign", json={"project_id": "settlement-batch"}).status_code == 409


def test_handing_the_ticket_to_another_servicenow_group(client):
    inc = client.post("/api/demo/trigger").json()
    out = client.post(f"/api/incidents/{inc['id']}/reassign",
                      json={"assignment_group": "Database Team", "reason": "DB issue", "approver": "Anna"}).json()
    assert out["id"] == inc["id"] and out["status"] == "REASSIGNED"
    with client.app.state.graph.store._connect() as conn:
        notes = conn.execute("SELECT work_notes FROM mock_servicenow_incidents WHERE sys_id = ?",
                             (inc["servicenow_sys_id"],)).fetchone()["work_notes"]
    assert "reassigned to Database Team" in notes


def test_routing_agent_suggests_a_project_for_an_unclaimed_incident(client, monkeypatch):
    graph = client.app.state.graph

    async def suggest(job_id, title, description, projects):
        return RoutingChoice(project_id="settlement-batch", rationale="Settlement payroll feed", confidence=0.8)

    monkeypatch.setattr(graph.gemini, "suggest_project", suggest)
    inc = client.post("/webhooks/autosys", headers=SECRET, json={
        "idempotency_key": "un-1", "job_id": "PAYROLL_NIGHTLY", "title": "Payroll failed", "description": "exit 1"}).json()
    assert inc["project_id"] == "unassigned" and inc["status"] == "ESCALATED"
    assert inc["reassignment"]["status"] == "PENDING" and inc["reassignment"]["project_id"] == "settlement-batch"
    new = client.post(f"/api/incidents/{inc['id']}/reassignment/decision", json={"approve": True, "approver": "Anna"}).json()
    assert new["project_id"] == "settlement-batch" and new["reassigned_from"] == inc["id"]


def test_war_room_assistant_can_only_suggest_and_a_person_can_reject(client):
    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger").json()
    updated, result = asyncio.run(graph.voice_tool(inc["id"], "propose_reassignment", {
        "project_id": "analytics-snowflake", "reason": "Warehouse queue, not settlement"}))
    assert result["status"] == "suggested" and updated.status.value == "VOICE_BRIDGE_ACTIVE"  # nothing moved
    out = client.post(f"/api/incidents/{inc['id']}/reassignment/decision", json={"approve": False, "approver": "Anna"}).json()
    assert out["reassignment"]["status"] == "REJECTED" and out["project_id"] == "settlement-batch"
    assert client.post(f"/api/incidents/{inc['id']}/reassignment/decision", json={"approve": True}).status_code == 409


# ------------------------------------------------------------------ ServiceNow -> IncidentOps

def test_ticket_resolved_in_servicenow_stops_the_incident(client, monkeypatch):
    graph = client.app.state.graph
    inc = _sn_ticket(client, "t-res")

    async def tickets(sys_ids):
        return [{"sys_id": "t-res", "number": "INC0099001", "state": "6", "assignment_group.name": "IncidentOps Batch SRE",
                 "close_code": "Solution provided", "close_notes": "Fixed by hand", "sys_updated_by": "abel.tuter"}]

    monkeypatch.setattr(graph.servicenow, "get_tickets", tickets)
    changes = asyncio.run(graph.sync_from_servicenow("IncidentOps Batch SRE"))
    assert changes == [{"incident_id": inc["id"], "ticket": "INC0099001", "change": "Resolved"}]
    after = client.get(f"/api/incidents/{inc['id']}").json()
    assert after["status"] == "CLOSED_EXTERNALLY"
    actions = [e["action"] for e in client.get(f"/api/incidents/{inc['id']}/audit").json()]
    assert "ticket_closed_in_servicenow" in actions
    assert asyncio.run(graph.sync_from_servicenow("IncidentOps Batch SRE")) == []  # nothing more to do


def test_ticket_moved_to_another_group_in_servicenow_is_handed_off(client, monkeypatch):
    graph = client.app.state.graph
    inc = _sn_ticket(client, "t-grp", "INC0099002")

    async def tickets(sys_ids):
        return [{"sys_id": "t-grp", "number": "INC0099002", "state": "2", "assignment_group.name": "Database Team",
                 "sys_updated_by": "beth.anglin"}]

    monkeypatch.setattr(graph.servicenow, "get_tickets", tickets)
    asyncio.run(graph.sync_from_servicenow("IncidentOps Batch SRE"))
    after = client.get(f"/api/incidents/{inc['id']}").json()
    assert after["status"] == "REASSIGNED" and after["reassignment"]["assignment_group"] == "Database Team"


def test_milestone_work_notes_reach_the_ticket(client):
    inc = client.post("/api/demo/trigger").json()
    import time

    time.sleep(0.3)  # the note is posted in the background
    with client.app.state.graph.store._connect() as conn:
        notes = conn.execute("SELECT work_notes FROM mock_servicenow_incidents WHERE sys_id = ?",
                             (inc["servicenow_sys_id"],)).fetchone()["work_notes"]
    assert "IncidentOps diagnosis (" in notes


# ------------------------------------------------------------------ families, dry-run, PR label

def test_incident_families_come_from_config(config_dir, monkeypatch):
    reg = ProjectRegistry(config_dir)
    names = [f.name for f in reg.incident_families(reg.get_project("settlement-batch"))]
    assert "duplicate_data_load" in names and "environmental_transient" in names
    assert "schema_drift" not in names  # the other project's family

    monkeypatch.setattr(settings, "gemini_mode", "adc")
    suite = GeminiAgentSuite(settings)
    seen = {}

    async def fake(agent, prompt, schema, label):
        seen["prompt"] = prompt
        return TriageResult(incident_family="made_up_family", affected_service="s", owner_team="t", severity="P2",
                            confidence=0.9, routed_subagent="x", rationale="r")

    monkeypatch.setattr(suite, "_run_agent", fake)
    fams = reg.incident_families(reg.get_project("settlement-batch"))
    t = asyncio.run(suite.classify_incident("J", "t", "d", "P2", project_id="settlement-batch", families=fams))
    assert "- duplicate_data_load:" in seen["prompt"]
    assert t.incident_family == "other_unknown"  # anything outside the configured list


def test_registry_dry_run_uses_only_configured_values():
    tool = SandboxDryRunTool()
    ok, msg = tool.validate_registry_patch("JOB_X", {"registry_file": "cfg/reg.yaml", "target_table": "T2", "schema": "S"})
    assert ok and "reg.yaml" in msg and "target_table=T2" in msg
    ok, msg = tool.validate_registry_patch("JOB_X", {})
    assert not ok and "no registry values" in msg


def test_simulated_pull_request_is_labelled(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "Anna"}).json()
    ex = done["execution"]
    assert "(simulated: GIT_PR_MODE=mock" in ex["action_summary"] and ex["pr_url"].startswith("mock://")


# ------------------------------------------------------------------ demo business date

def test_demo_and_manual_incidents_use_a_date_with_data(client, monkeypatch):
    from datetime import date

    from app.store.database import SAMPLE_BUSINESS_DATE
    from app.tools import data_access

    # Offline (no live project database): the date of the seeded sample audit rows.
    assert client.post("/api/demo/trigger").json()["business_date"] == SAMPLE_BUSINESS_DATE
    # A live project database: today, the day the Postgres scenarios break.
    monkeypatch.setattr(data_access, "_is_live", lambda db: True)
    assert client.post("/api/demo/trigger").json()["business_date"] == date.today().isoformat()
    # A manual incident with no date: today.
    inc = client.post("/api/incidents/custom", json={"title": "Job failed", "description": "exit 1"}).json()
    assert inc["business_date"] == date.today().isoformat()


def test_war_room_starts_in_english(client):
    inc = client.post("/api/demo/trigger").json()
    from conftest import recv

    with client.websocket_connect(f"/ws/voice/{inc['id']}") as ws:
        assert recv(ws)["language_hint"] == "en-IN"
