"""ADK migration Phase 2: the ADK session is the single owner of incident state (design decision D3)."""
import asyncio
import re
from pathlib import Path

from app.adk.state_store import APP_NAME, USER_ID, IncidentStateStore
from app.agents.gemini_clients import AGENT_APP_NAME, AGENT_USER_ID
from app.models import IncidentStatus

APP_DIR = Path(__file__).resolve().parent.parent / "app"
PROJECTOR_FILES = {"adk/state_store.py", "store/database.py"}


def test_only_the_projector_writes_the_read_model():
    """Nothing outside IncidentStateStore may write the incidents / audit_events projection."""
    offenders = []
    for path in APP_DIR.rglob("*.py"):
        rel = path.relative_to(APP_DIR).as_posix()
        if rel in PROJECTOR_FILES:
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in (r"\.save_incident\(", r"\.append_audit\(", r"\.delete_incident\("):
            if re.search(pattern, text):
                offenders.append(f"{rel}: {pattern}")
    assert not offenders, f"Direct writes to the incident read model: {offenders}"


def _run(coro):
    return asyncio.run(coro)


def test_session_is_source_of_truth_and_projection_matches(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    state: IncidentStateStore = client.app.state.state_store

    from_session = _run(state.load(inc["id"]))
    assert from_session is not None
    assert from_session.status == IncidentStatus.AWAITING_EMAIL_APPROVAL
    assert from_session.model_dump(mode="json") == client.app.state.store.get_incident(inc["id"]).model_dump(mode="json")
    assert client.app.state.store.get_incident_version(inc["id"]) >= 2  # intake save + email-dispatch save


def test_audit_trail_is_derived_from_adk_events(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    state: IncidentStateStore = client.app.state.state_store

    async def audit_event_ids():
        session = await state.sessions.get_session(app_name=APP_NAME, user_id=USER_ID, session_id=inc["id"])
        return [e.id for e in session.events if (e.custom_metadata or {}).get("kind") == "audit"]

    adk_ids = _run(audit_event_ids())
    api_ids = [e["event_id"] for e in client.get(f"/api/incidents/{inc['id']}/audit").json()]
    assert adk_ids and sorted(adk_ids) == sorted(api_ids)


def test_stale_version_cannot_overwrite_newer_projection(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    store = client.app.state.store
    current = store.get_incident(inc["id"])
    version = store.get_incident_version(inc["id"])

    stale = current.model_copy(update={"status": IncidentStatus.TRIAGING})
    assert store.save_incident(stale, version - 1) is False
    assert store.save_incident(stale, version) is False
    assert store.get_incident(inc["id"]).status == IncidentStatus.AWAITING_EMAIL_APPROVAL


def test_rebuild_projection_restores_read_model_from_sessions(client):
    a = client.post("/api/demo/trigger?skip_voice=true").json()
    b = client.post("/api/demo/trigger").json()
    store = client.app.state.store
    state: IncidentStateStore = client.app.state.state_store
    expected = {i["id"]: store.get_incident(i["id"]).model_dump(mode="json") for i in (a, b)}
    audit_counts = {i["id"]: len(store.list_audit_events(i["id"])) for i in (a, b)}

    # Corrupt the read model: drop one row, tamper with the other, wipe the audit view.
    store.delete_incident(a["id"])
    tampered = store.get_incident(b["id"]).model_copy(update={"title": "tampered"})
    store.save_incident(tampered, store.get_incident_version(b["id"]) + 100)
    with store._connect() as conn:
        conn.execute("DELETE FROM audit_events")

    rebuilt = _run(state.rebuild_projection())
    assert rebuilt == 2
    for inc_id, data in expected.items():
        assert store.get_incident(inc_id).model_dump(mode="json") == data
        assert len(store.list_audit_events(inc_id)) == audit_counts[inc_id]


def test_classify_and_rca_run_as_adk_agents_offline(client):
    """In mock mode the triage and RCA agents still run through ADK Runner and leave session traces."""
    client.post("/api/demo/trigger")
    sessions = client.app.state.state_store.sessions

    async def agent_sessions():
        listed = await sessions.list_sessions(app_name=AGENT_APP_NAME, user_id=AGENT_USER_ID)
        out = {}
        for meta in listed.sessions:
            s = await sessions.get_session(app_name=AGENT_APP_NAME, user_id=AGENT_USER_ID, session_id=meta.id)
            out[meta.id.split("-")[0]] = s.state
        return out

    found = _run(agent_sessions())
    assert found["classify_agent"]["classify"]["incident_family"] == "batch_failure"
    assert found["rca_agent"]["rca"]["hypotheses"][0]["id"] == "HYP-MAPPING-01"  # audit row read at intake


def test_sessions_live_in_their_own_file(client, tmp_path):
    store = client.app.state.store
    assert IncidentStateStore.sessions_db_path(store.db_path).endswith("incidentops_sessions.db")
    client.post("/api/demo/trigger")
    assert Path(IncidentStateStore.sessions_db_path(store.db_path)).exists()


def test_showcase_seed_populates_empty_db_idempotently(tmp_path, monkeypatch, config_dir):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import create_app

    db = str(tmp_path / "showcase.db")
    monkeypatch.setattr(settings, "seed_showcase_on_empty", True)

    with TestClient(create_app(custom_db_path=db, config_dir=config_dir)) as c1:
        incs = c1.get("/api/incidents").json()
        assert {i["id"] for i in incs} == {"INCOPS-DEMO-001", "INCOPS-DEMO-002"}
        by_id = {i["id"]: i for i in incs}
        assert by_id["INCOPS-DEMO-001"]["status"] == "VERIFIED_RESOLVED"
        assert by_id["INCOPS-DEMO-001"]["learning_card_id"] == "LC-DEMO-001"
        assert by_id["INCOPS-DEMO-002"]["status"] == "VOICE_BRIDGE_ACTIVE"
        assert by_id["INCOPS-DEMO-002"]["servicenow_sys_id"] is None

        cards = c1.get("/api/learning-cards").json()
        assert any(c["card_id"] == "LC-DEMO-001" and c["status"] == "PUBLISHED" for c in cards)
        assert _run(c1.app.state.state_store.rebuild_projection()) == 2

    # Second boot on the same DB must not duplicate or overwrite existing records.
    with TestClient(create_app(custom_db_path=db, config_dir=config_dir)) as c2:
        incs2 = c2.get("/api/incidents").json()
        assert len(incs2) == 2


def test_showcase_active_incident_supports_voice_turn_and_approval(tmp_path, monkeypatch, config_dir):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import create_app

    db = str(tmp_path / "showcase_flow.db")
    monkeypatch.setattr(settings, "seed_showcase_on_empty", True)

    with TestClient(create_app(custom_db_path=db, config_dir=config_dir)) as c:
        turn = c.post(
            "/api/incidents/INCOPS-DEMO-002/voice-turn",
            json={"text": "Verified BATCH_TABLE_REGISTRY missing mapping, email me the PR"},
        )
        assert turn.status_code == 200
        proposed = turn.json()["incident"]
        assert proposed["status"] == "AWAITING_EMAIL_APPROVAL"
        assert proposed["action_proposal"] is not None

        approved = c.post("/api/incidents/INCOPS-DEMO-002/approve", json={"approver": "judge-sre"})
        assert approved.status_code == 200
        resolved = approved.json()
        assert resolved["status"] == "VERIFIED_RESOLVED"
        assert resolved["execution"]["post_check_passed"] is True
        assert resolved["learning_card_id"]
