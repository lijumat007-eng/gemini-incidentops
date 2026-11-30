"""
The target application's databases come from the project YAML: what agents are told, which connection they use,
the automatic data-quality checks, the War Room's guarded query_data tool, and the duplicate-load data fix.
Offline: no Postgres; the checks are faked where a live database would be needed.
"""
import asyncio

import pytest

from app.config_loader import ProjectRegistry
from app.models import EvidenceReference
from app.tools.data_access import ProjectDataAccess


@pytest.fixture
def project(config_dir):
    return ProjectRegistry(config_dir).get_project("settlement-batch")


def _dup_evidence(date="2026-11-26"):
    return [EvidenceReference(
        source_id=f"DQ-duplicate_file_loads-{date}", source_type="data_check",
        title="Data check FAILED: duplicate_file_loads",
        snippet="The same upstream file is loaded more than once. 1 finding(s): file_name=TXN_20261126_B02.csv, loads=2",
        citation_url="postgres://bankops_pg/checks/duplicate_file_loads", version="live",
    )]


# ------------------------------------------------------------------ configuration and connections

def test_project_yaml_declares_the_application_database(project):
    pg = next(db for db in project.databases if db.id == "bankops_pg")
    assert pg.dsn_env == "BANKOPS_RO_DSN" and pg.write_dsn_env == "BANKOPS_FIX_DSN" and pg.db_schema == "bankops"
    assert "TRANSACTIONS" in pg.allowed_tables and pg.masked_columns == ["customer_name"]
    assert {c.name for c in project.data_checks} == {"duplicate_file_loads", "transaction_volume_vs_history"}


def test_without_a_connection_agents_get_the_offline_mirror(project, tmp_path):
    da = ProjectDataAccess(str(tmp_path / "x.db"))
    text = da.describe(project)
    assert "batch_audit_db" in text and "bankops_pg" not in text
    assert da.write_dsn(project) == ""
    status = {s["id"]: s for s in da.status(project)}
    assert status["bankops_pg"]["configured"] is False and "BANKOPS_RO_DSN" in status["bankops_pg"]["detail"]
    assert da.check_results(project, "AUTOSYS_EOD_SETTLEMENT", "2026-11-26") == []  # checks need the live DB


def test_connected_database_is_described_and_used(project, tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "bankops_ro_dsn", "postgresql://ro@localhost/x")
    monkeypatch.setattr(settings, "bankops_fix_dsn", "postgresql://fix@localhost/x")
    da = ProjectDataAccess(str(tmp_path / "x.db"))
    text = da.describe(project)
    assert "bankops_pg (postgres, SQL dialect postgres, schema bankops, read-only)" in text and "TRANSACTIONS(" in text
    assert "masked, never query: customer_name" in text and "batch_audit_db" not in text
    assert da.write_dsn(project) == "postgresql://fix@localhost/x"
    with pytest.raises(PermissionError, match="masked"):
        da.run_query(project, "SELECT customer_name FROM ACCOUNTS")
    with pytest.raises(PermissionError, match="Schema 'develop'"):
        da.run_query(project, "SELECT * FROM develop.accounts")
    with pytest.raises(PermissionError, match="outside this project's databases"):
        da.run_query(project, "SELECT * FROM pg_user")


def test_datasources_api_never_returns_connection_strings(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "bankops_ro_dsn", "postgresql://ro:SECRET@127.0.0.1:1/none")
    body = client.get("/api/projects/settlement-batch/datasources").json()
    assert "SECRET" not in str(body)
    pg = next(d for d in body["databases"] if d["id"] == "bankops_pg")
    assert pg["configured"] is True and pg["reachable"] is False  # nothing listens on port 1
    assert {c["name"] for c in body["data_checks"]} == {"duplicate_file_loads", "transaction_volume_vs_history"}


def test_saving_a_project_keeps_all_its_databases(client):
    projects = client.get("/api/projects").json()["projects"]
    proj = next(p for p in projects if p["project_id"] == "settlement-batch")
    assert len(proj["databases"]) == 2
    assert client.post("/api/projects", json=proj).status_code in (200, 201)
    again = next(p for p in client.get("/api/projects").json()["projects"] if p["project_id"] == "settlement-batch")
    assert [d["id"] for d in again["databases"]] == ["bankops_pg", "batch_audit_db"]


# ------------------------------------------------------------------ agents and the War Room

def test_rca_prompt_lists_the_projects_data_sources(client):
    from app.agents.gemini_clients import rca_prompt

    graph = client.app.state.graph
    text = graph.gemini.data_sources_for("settlement-batch")
    assert "BATCH_RUN_AUDIT" in text
    prompt = rca_prompt("settlement-batch", "J", "d", [], data_sources=text)
    assert "Data sources:" in prompt and "BATCH_RUN_AUDIT" in prompt


def test_failed_data_check_drives_the_diagnosis_and_remedy(client, monkeypatch):
    graph = client.app.state.graph
    monkeypatch.setattr(graph.data, "run_data_checks", lambda project, job, date: _dup_evidence(date))
    inc = client.post("/api/incidents/custom", json={
        "project_id": "settlement-batch", "job_id": "AUTOSYS_EOD_SETTLEMENT", "service_name": "settlement-batch-service",
        "severity": "P1", "title": "Settlement failed", "description": "Exit code 2: control total mismatch.",
    }).json()
    assert inc["evidence"][0]["source_type"] == "data_check"
    assert inc["hypotheses"][0]["id"] == "HYP-DUPLICATE-LOAD-01"
    assert inc["recommended_remedy"] == "reverse_duplicate_load"
    assert inc["status"] == "VOICE_BRIDGE_ACTIVE"  # a data fix is discussed in the War Room first


def test_query_data_tool_shows_the_result_on_screen(client):
    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger").json()
    updated, result = asyncio.run(graph.voice_tool(
        inc["id"], "query_data",
        {"sql": "SELECT job_id, mapping_status FROM BATCH_RUN_AUDIT LIMIT 5", "reason": "audit rows"},
    ))
    assert result["row_count"] >= 1 and "job_id" in result["rows"][0]
    canvas = updated.shared_canvas
    assert canvas.active_panel == "query_result" and canvas.title == "Data: audit rows"
    assert canvas.payload["columns"] == ["job_id", "mapping_status"]
    actions = [e["action"] for e in client.get(f"/api/incidents/{inc['id']}/audit").json()]
    assert "data_queried" in actions


def test_query_data_tool_refuses_writes_and_unknown_tables(client):
    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger").json()
    for sql in ("DELETE FROM BATCH_RUN_AUDIT", "SELECT * FROM incidents"):
        updated, result = asyncio.run(graph.voice_tool(inc["id"], "query_data", {"sql": sql}))
        assert updated is None and "error" in result
    actions = [e["action"] for e in client.get(f"/api/incidents/{inc['id']}/audit").json()]
    assert actions.count("data_query_refused") == 2


def test_typed_data_question_runs_the_checks(client, monkeypatch):
    graph = client.app.state.graph
    check = next(c for c in graph.registry.get_project("settlement-batch").data_checks if c.name == "duplicate_file_loads")
    db = next(d for d in graph.registry.get_project("settlement-batch").databases if d.id == "bankops_pg")
    rows = [{"file_name": "TXN_20261126_B02.csv", "loads": 2, "first_load_id": 14, "last_load_id": 17}]
    monkeypatch.setattr(graph.data, "check_results", lambda *a: [{"check": check, "rows": rows, "db": db, "error": None}])
    inc = client.post("/api/demo/trigger").json()
    with client.websocket_connect(f"/ws/voice/{inc['id']}") as ws:
        from conftest import recv

        recv(ws)
        ws.send_json({"type": "voice_text", "text": "Are there any duplicate loads today?"})
        while (msg := recv(ws))["type"] != "bot_response":
            pass
    assert "loaded more than once" in msg["bot_reply"]["text"] and "TXN_20261126_B02.csv" in msg["bot_reply"]["text"]
    assert msg["incident"]["shared_canvas"]["active_panel"] == "query_result"


def test_reverse_duplicate_load_remedy_offline(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()
    fixed = client.post(f"/api/incidents/{inc['id']}/remedy",
                        json={"remedy": "reverse_duplicate_load", "reason": "B02 file loaded twice"}).json()
    assert fixed["action_proposal"]["executor"] == "actions"
    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED" and done["execution"]["remedy"] == "reverse_duplicate_load"
    assert [a["action"] for a in client.app.state.graph.scheduler.list_actions(inc["id"])] == ["reverse_duplicate_load"]
