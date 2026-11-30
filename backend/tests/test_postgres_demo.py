"""
The Postgres demo system, offline: the db_config_fix remedy, the live post-check (with a fake scheduler that
reports what the database says), and the remedy rule for a failure that did not finish.
The real Postgres path is exercised by scripts/pg_setup.py scenarios against a running app.
"""
from app.agents.gemini_clients import GeminiAgentSuite
from app.connectors.db_connector import resolve_dsn
from app.config import settings
from app.tools.action_runner import ActionRunner
from test_remedies import ENV_COMPLETED


class FakeLiveScheduler(ActionRunner):
    """A live action runner (SCHEDULER_MODE=postgres) whose steps "run" without a database, and whose
    job_succeeded post-check reports the given job status."""

    live = True

    def __init__(self, status: str, store):
        super().__init__(settings, store)
        self.status = status
        self.ran: list[str] = []

    async def _execute(self, project, steps, values):
        self.ran.extend(step.name for step in steps)
        return [{"name": step.name, "kind": step.kind, "rendered": step.sql[:40], "result": "1 row(s)"} for step in steps]

    def verify(self, data, project, checks, values):
        return [(c.name, self.status == c.expect, f"{self.status} (expected {c.expect})") for c in checks]


def test_db_config_fix_remedy_offline(client):
    inc = client.post("/api/demo/trigger?skip_voice=true").json()  # EOD settlement: audit shows MISSING_TABLE_MAPPING
    fixed = client.post(f"/api/incidents/{inc['id']}/remedy",
                        json={"remedy": "db_config_fix", "reason": "the mapping lives in the registry table"}).json()
    prop = fixed["action_proposal"]
    assert prop["executor"] == "actions" and prop["approve_label"] == "Approve config fix" and "SETTLEMENT_LEDGER_V2" in prop["diff_summary"]

    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED"
    ex = done["execution"]
    assert ex["remedy"] == "db_config_fix" and ex["pr_number"] is None
    assert "Simulated" in ex["post_check_summary"]  # mock mode never claims a live verification
    actions = client.app.state.graph.scheduler.list_actions(inc["id"])
    assert [a["action"] for a in actions] == ["db_config_fix"]


def test_live_post_check_passes_when_the_scheduler_shows_success(client):
    graph = client.app.state.graph
    graph.scheduler = FakeLiveScheduler("SUCCESS", graph.store)
    inc = client.post("/api/incidents/custom", json=ENV_COMPLETED).json()
    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED"
    assert done["execution"]["post_check_passed"] is True
    assert done["execution"]["post_check_summary"].startswith("Post-check PASSED (live)")


def test_live_post_check_failure_does_not_resolve_the_incident(client):
    graph = client.app.state.graph
    graph.scheduler = FakeLiveScheduler("FAILURE", graph.store)  # the action "ran" but the job is still failed
    inc = client.post("/api/incidents/custom", json=ENV_COMPLETED).json()
    resp = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"})
    assert resp.status_code >= 400
    after = client.get(f"/api/incidents/{inc['id']}").json()
    assert after["status"] == "FAILED"
    assert "Post-check FAILED (live)" in (after["last_error"] or "")
    assert after["execution"]["post_check_passed"] is False


def test_environmental_failure_that_did_not_finish_is_re_run():
    remedies = {"code_fix_pr": "", "force_success": "", "rerun_job": "", "close_no_action": ""}
    choice = GeminiAgentSuite._rule_remedy(
        "GL posting failed: connection reset by peer during a network blip; the partial batch was rolled back.",
        "", [{"mapping_status": "FAILED", "error_code": "NET_TIMEOUT"}], remedies, "code_fix_pr",
    )
    assert choice.remedy == "rerun_job"


def test_sql_connector_binds_values_guards_and_masks(tmp_path):
    """The read connector (any engine via SQLAlchemy): '?' values are bound, the guardrail blocks writes before
    they reach the database, and masked columns come back hidden."""
    import sqlite3

    from app.config_loader import DatabaseConfig
    from app.connectors.db_connector import SqlReadOnlyConnector
    from app.tools.sql_guardrail import SQLGuardrailValidator

    db = tmp_path / "t.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE BATCH_RUN_AUDIT (job_id TEXT, business_date TEXT, note TEXT, owner_email TEXT)")
        c.execute("INSERT INTO BATCH_RUN_AUDIT VALUES ('J', '2026-11-29', 'ran at 10:30', 'x@y.com')")
    conn = SqlReadOnlyConnector(
        DatabaseConfig(id="t", driver="sqlite", masked_columns=["owner_email"]),
        SQLGuardrailValidator(allowed_tables=["BATCH_RUN_AUDIT"]), dsn=f"sqlite:///{db.as_posix()}",
    )
    rows = conn.execute_read_only("SELECT * FROM BATCH_RUN_AUDIT WHERE job_id = ? AND business_date = ?", ("J", "2026-11-29"))
    assert rows == [{"job_id": "J", "business_date": "2026-11-29", "note": "ran at 10:30", "owner_email": "***"}]
    assert conn.execute_read_only("SELECT note FROM BATCH_RUN_AUDIT WHERE note = 'ran at 10:30'", ()) == [{"note": "ran at 10:30"}]
    try:
        conn.execute_read_only("DELETE FROM BATCH_RUN_AUDIT", ())
    except PermissionError:
        pass
    else:
        raise AssertionError("guardrail must block writes before they reach the database")
    assert resolve_dsn("BANKOPS_RO_DSN") == ""  # tests never see the real DSN
