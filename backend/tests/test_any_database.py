"""
Plug-and-play on a different database engine: a made-up "orders-platform" project whose application database is
SQLite reached by URL (not Postgres, not the IncidentOps mirror). Only YAML is written: no code. The whole flow
must work: agents' data sources, automatic data checks, the War Room's query_data, a declarative fix, and live
post-checks. Plus the read path must stay read-only even if the guardrail were bypassed.
"""
import asyncio
import sqlite3

import pytest

from app.config import settings
from app.config_loader import DatabaseConfig
from app.connectors.db_connector import SqlReadOnlyConnector
from app.tools.sql_guardrail import SQLGuardrailValidator

ORDERS_YAML = """
project_id: orders-platform
display_name: "Orders Platform"
owner_team: orders-sre
job_patterns: ["ORDERS_*"]
service_catalog: [orders-svc]
databases:
  - id: orders_db
    driver: sqlite
    description: "The orders application's own database."
    dsn_env: ORDERS_RO_DSN
    write_dsn_env: ORDERS_FIX_DSN
    allowed_tables: [ORDERS, ORDERS_AUDIT, ORDER_JOB_STATUS]
    masked_columns: [customer_email]
    schema_glossary:
      ORDERS: "order_id, business_date, amount, customer_email (masked)"
      ORDERS_AUDIT: "job_id, business_date, load_status, error_code, detail"
      ORDER_JOB_STATUS: "job_name, status"
data_checks:
  - name: negative_amounts
    description: "Orders with a negative amount for the business date."
    database: orders_db
    params: [business_date]
    sql: "SELECT order_id, amount FROM ORDERS WHERE business_date = ? AND amount < 0"
remediation:
  audit_table: ORDERS_AUDIT
  audit_query: "SELECT * FROM ORDERS_AUDIT WHERE job_id = ? AND business_date = ?"
  audit_params: [job_id, business_date]
  default_remedy: fix_negative_amounts
  verify:
    - name: job_succeeded
      database: orders_db
      sql: "SELECT status FROM ORDER_JOB_STATUS WHERE job_name = :job_id"
      expect: SUCCESS
  remedies:
    fix_negative_amounts:
      description: "Upstream sent refunds as negative orders; flip them and re-run the nightly load."
      executor: actions
      approve_label: "Approve amount fix"
      title: "Fix negative amounts for {business_date} and re-run {job_id}"
      actions:
        - name: flip_negative_amounts
          kind: sql
          database: orders_db
          sql: "UPDATE ORDERS SET amount = -amount WHERE business_date = :business_date AND amount < 0"
          expect_rows: 1
        - name: mark_load_ok
          kind: sql
          database: orders_db
          sql: "UPDATE ORDERS_AUDIT SET load_status = 'OK', error_code = NULL WHERE job_id = :job_id AND business_date = :business_date"
        - name: mark_job_success
          kind: sql
          database: orders_db
          sql: "UPDATE ORDER_JOB_STATUS SET status = 'SUCCESS' WHERE job_name = :job_id"
          expect_rows: 1
"""


@pytest.fixture
def orders(tmp_path, config_dir, monkeypatch):
    db = tmp_path / "orders.db"
    with sqlite3.connect(db) as c:
        c.executescript("""
            CREATE TABLE ORDERS (order_id INTEGER PRIMARY KEY, business_date TEXT, amount REAL, customer_email TEXT);
            CREATE TABLE ORDERS_AUDIT (job_id TEXT, business_date TEXT, load_status TEXT, error_code TEXT, detail TEXT);
            CREATE TABLE ORDER_JOB_STATUS (job_name TEXT PRIMARY KEY, status TEXT);
            INSERT INTO ORDERS VALUES (1, '2026-11-29', 120.0, 'a@x.com'), (2, '2026-11-29', -45.5, 'b@x.com'),
                                      (3, '2026-11-29', 80.0, 'c@x.com');
            INSERT INTO ORDERS_AUDIT VALUES ('ORDERS_NIGHTLY', '2026-11-29', 'FAILED', 'NEG_AMOUNT', 'Validation failed');
            INSERT INTO ORDER_JOB_STATUS VALUES ('ORDERS_NIGHTLY', 'FAILURE');
        """)
    (config_dir / "projects" / "orders_platform.yaml").write_text(ORDERS_YAML, encoding="utf-8")
    url = f"sqlite:///{db.as_posix()}"
    monkeypatch.setenv("ORDERS_RO_DSN", url)
    monkeypatch.setenv("ORDERS_FIX_DSN", url)
    return db


INCIDENT = {"project_id": "orders-platform", "job_id": "ORDERS_NIGHTLY", "service_name": "orders-svc", "severity": "P2",
            "business_date": "2026-11-29", "title": "Nightly orders batch failed", "description": "Load validation failed."}


def test_another_engine_works_from_yaml_alone(orders, client, monkeypatch):
    monkeypatch.setattr(settings, "scheduler_mode", "live")
    graph = client.app.state.graph

    # Connection status and what the agents are told.
    status = client.get("/api/projects/orders-platform/datasources").json()["databases"][0]
    assert status["configured"] is True and status["reachable"] is True and "orders.db" not in str(status)  # no URL leak
    described = graph.data.describe(graph.registry.get_project("orders-platform"))
    assert "orders_db (sqlite, SQL dialect sqlite" in described and "masked, never query: customer_email" in described

    # The automatic data check runs on the application database and becomes evidence.
    inc = client.post("/api/incidents/custom", json=INCIDENT).json()
    dq = [e for e in inc["evidence"] if e["source_type"] == "data_check"]
    assert dq and dq[0]["title"] == "Data check FAILED: negative_amounts" and "amount=-45.5" in dq[0]["snippet"]
    assert inc["recommended_remedy"] == "fix_negative_amounts"

    # The War Room's query_data works on this engine, with masking.
    _, res = asyncio.run(graph.voice_tool(inc["id"], "query_data",
                                          {"sql": "SELECT COUNT(*) AS n, SUM(amount) AS total FROM ORDERS"}))
    assert res["rows"] == [{"n": 3, "total": 154.5}]
    _, res = asyncio.run(graph.voice_tool(inc["id"], "query_data", {"sql": "SELECT customer_email FROM ORDERS"}))
    assert "masked" in res["error"]
    _, res = asyncio.run(graph.voice_tool(inc["id"], "query_data", {"sql": "SELECT * FROM ORDERS"}))
    assert {r["customer_email"] for r in res["rows"]} == {"***"}

    # Declarative fix on this engine, then live post-checks (verify + audit row + data checks).
    prop = client.post(f"/api/incidents/{inc['id']}/remedy", json={"remedy": "fix_negative_amounts", "reason": "refunds"}).json()
    assert prop["action_proposal"]["approve_label"] == "Approve amount fix"
    done = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"}).json()
    assert done["status"] == "VERIFIED_RESOLVED", done
    summary = done["execution"]["post_check_summary"]
    assert summary.startswith("Post-check PASSED (live)") and "job_succeeded ok" in summary and "data checks clean" in summary
    with sqlite3.connect(orders) as c:
        assert c.execute("SELECT amount FROM ORDERS WHERE order_id = 2").fetchone()[0] == 45.5


def test_failed_fix_on_another_engine_rolls_back(orders, config_dir, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app

    monkeypatch.setattr(settings, "scheduler_mode", "live")
    broken = ORDERS_YAML.replace("UPDATE ORDER_JOB_STATUS SET status = 'SUCCESS' WHERE job_name = :job_id",
                                 "UPDATE NO_SUCH_TABLE SET status = 'SUCCESS' WHERE job_name = :job_id")
    (config_dir / "projects" / "orders_platform.yaml").write_text(broken, encoding="utf-8")
    client = TestClient(create_app(custom_db_path=str(tmp_path / "app2.db"), config_dir=config_dir))
    inc = client.post("/api/incidents/custom", json=INCIDENT).json()
    client.post(f"/api/incidents/{inc['id']}/remedy", json={"remedy": "fix_negative_amounts", "reason": "refunds"})
    resp = client.post(f"/api/incidents/{inc['id']}/approve", json={"approver": "priya"})
    assert resp.status_code == 502 and "rolled back" in resp.json()["detail"]
    with sqlite3.connect(orders) as c:  # the first step's UPDATE did not survive
        assert c.execute("SELECT amount FROM ORDERS WHERE order_id = 2").fetchone()[0] == -45.5


def test_read_path_cannot_write_even_without_the_guardrail(orders):
    class NoGuard(SQLGuardrailValidator):
        def validate(self, sql):
            from app.tools.sql_guardrail import SQLValidationResult

            return SQLValidationResult(True, "OK", sql)

    conn = SqlReadOnlyConnector(DatabaseConfig(id="o", driver="sqlite"), NoGuard(), dsn=f"sqlite:///{orders.as_posix()}")
    with pytest.raises(Exception, match="readonly|read-only|query_only"):
        conn.execute_read_only("UPDATE ORDERS SET amount = 0", ())
    with sqlite3.connect(orders) as c:
        assert c.execute("SELECT amount FROM ORDERS WHERE order_id = 1").fetchone()[0] == 120.0
