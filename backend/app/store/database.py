import json
import sqlite3
from pathlib import Path
from typing import Any

from app.models import AuditEvent, IncidentRecord, LearningCard, utc_now



# Business date of the sample audit rows seeded below (offline mode, no live project database).
SAMPLE_BUSINESS_DATE = "2026-11-26"

class IncidentStore:
    """
    SQLite-backed read model, audit view, and seeded diagnostic data.

    Since Phase 2 of the ADK migration, the ``incidents`` and ``audit_events`` tables are a *projection*:
    the source of truth is each incident's ADK session (see app/adk/state_store.py). Only the projector
    in IncidentStateStore may call ``save_incident`` / ``append_audit``.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._seed_demo_data()

    def _connect(self) -> sqlite3.Connection:
        # ADK's async session service writes to the same file; wait for its locks instead of failing.
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(incidents)").fetchall()}
        if "version" not in cols:
            conn.execute("ALTER TABLE incidents ADD COLUMN version INTEGER NOT NULL DEFAULT 0")

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    servicenow_number TEXT,
                    status TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    service_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS learning_cards (
                    card_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    service_name TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL,
                    details_json TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mock_servicenow_incidents (
                    sys_id TEXT PRIMARY KEY,
                    number TEXT UNIQUE NOT NULL,
                    short_description TEXT NOT NULL,
                    description TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    state TEXT NOT NULL,
                    work_notes TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mock_servicenow_changes (
                    sys_id TEXT PRIMARY KEY,
                    number TEXT UNIQUE NOT NULL,
                    incident_number TEXT NOT NULL,
                    short_description TEXT NOT NULL,
                    description TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS BATCH_RUN_AUDIT (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    business_date TEXT NOT NULL,
                    target_table TEXT NOT NULL,
                    mapping_status TEXT NOT NULL,
                    last_successful_run TEXT,
                    error_code TEXT,
                    detail TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runbooks (
                    runbook_id TEXT PRIMARY KEY,
                    version TEXT NOT NULL,
                    service_name TEXT NOT NULL,
                    job_family TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    last_reviewed TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recent_deploys (
                    deploy_id TEXT PRIMARY KEY,
                    service_name TEXT NOT NULL,
                    version TEXT NOT NULL,
                    changed_files TEXT NOT NULL,
                    deployed_by TEXT NOT NULL,
                    deployed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ETL_PIPELINE_AUDIT (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dag_id TEXT NOT NULL,
                    run_date TEXT NOT NULL,
                    warehouse_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    queued_overload_sec INTEGER NOT NULL,
                    error_code TEXT,
                    detail TEXT NOT NULL
                );
                """
            )
            self._migrate(conn)

    def _seed_demo_data(self) -> None:
        with self._connect() as conn:
            existing_audit = conn.execute("SELECT COUNT(*) FROM BATCH_RUN_AUDIT").fetchone()[0]
            if existing_audit == 0:
                conn.executemany(
                    """
                    INSERT INTO BATCH_RUN_AUDIT
                    (job_id, business_date, target_table, mapping_status, last_successful_run, error_code, detail)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            "AUTOSYS_EOD_SETTLEMENT",
                            SAMPLE_BUSINESS_DATE,
                            "SETTLEMENT_LEDGER_V2",
                            "MISSING_TABLE_MAPPING",
                            "2026-11-25T23:45:00Z",
                            "ERR_MAP_404",
                            "Table mapping entry for SETTLEMENT_LEDGER_V2 missing in batch_table_registry after release v2.14.0.",
                        ),
                        (
                            "AUTOSYS_EOD_SETTLEMENT",
                            "2026-11-25",
                            "SETTLEMENT_LEDGER_V1",
                            "OK",
                            "2026-11-25T23:45:00Z",
                            None,
                            "Completed 142,810 rows in 4m12s.",
                        ),
                        (
                            "AUTOSYS_FX_RECON",
                            SAMPLE_BUSINESS_DATE,
                            "FX_RATES_DAILY",
                            "OK",
                            "2026-11-26T01:10:00Z",
                            None,
                            "Completed 18,400 rows in 1m05s.",
                        ),
                    ],
                )

            existing_rb = conn.execute("SELECT COUNT(*) FROM runbooks").fetchone()[0]
            if existing_rb < 3:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO runbooks
                    (runbook_id, version, service_name, job_family, title, content, owner, last_reviewed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            "RB-BATCH-001",
                            "v3.2",
                            "settlement-batch-service",
                            "autosys-eod",
                            "AutoSys EOD Settlement Failure Triage & Table Mapping Recovery",
                            (
                                "1. Verify if exit code 127/255 occurred after a recent deployment.\n"
                                "2. Do NOT assume DB timeout without checking BATCH_RUN_AUDIT by job_id and business_date.\n"
                                "3. If mapping_status = MISSING_TABLE_MAPPING, raise a Git PR to add the target_table entry in batch_table_registry.yaml.\n"
                                "4. Pre-check: confirm prior business_date row is OK. Rollback: revert registry entry and rerun previous job version."
                            ),
                            "batch-platform-sre",
                            "2026-11-10",
                        ),
                        (
                            "RB-BATCH-002",
                            "v1.4",
                            "settlement-batch-service",
                            "autosys-eod",
                            "AutoSys DB Connection Timeout Mitigation",
                            "Check connection pool saturation and upstream Oracle/Postgres listener health before restarting.",
                            "db-reliability-team",
                            "2026-10-22",
                        ),
                        (
                            "RB-SNOW-001",
                            "v2.1",
                            "snowflake-etl-service",
                            "snowflake-wh",
                            "Snowflake Warehouse Saturation & Queueing Runbook",
                            (
                                "1. Inspect WAREHOUSE_LOAD_HISTORY and ETL_PIPELINE_AUDIT for queued_overload_time.\n"
                                "2. Identify competing BI / ETL queries saturating PROD_ANALYTICS_WH.\n"
                                "3. Propose multi-cluster scale-out (max_cluster_count) or dedicated BI warehouse via PR."
                            ),
                            "data-platform-sre",
                            "2026-11-15",
                        ),
                    ],
                )

            existing_deploys = conn.execute("SELECT COUNT(*) FROM recent_deploys").fetchone()[0]
            if existing_deploys == 0:
                conn.execute(
                    """
                    INSERT INTO recent_deploys
                    (deploy_id, service_name, version, changed_files, deployed_by, deployed_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "DEP-20261126-14",
                        "settlement-batch-service",
                        "v2.14.0",
                        "config/batch_table_registry.yaml, jobs/eod_settlement.sql",
                        "release-bot",
                        "2026-11-26T18:30:00Z",
                    ),
                )

            existing_etl = conn.execute("SELECT COUNT(*) FROM ETL_PIPELINE_AUDIT").fetchone()[0]
            if existing_etl == 0:
                conn.execute(
                    """
                    INSERT INTO ETL_PIPELINE_AUDIT
                    (dag_id, run_date, warehouse_name, status, queued_overload_sec, error_code, detail)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "AIRFLOW_DW_DAILY",
                        SAMPLE_BUSINESS_DATE,
                        "PROD_ANALYTICS_WH",
                        "WAREHOUSE_SATURATED",
                        412,
                        "ERR_WH_QUEUE",
                        "PROD_ANALYTICS_WH max_cluster_count=1 saturated by concurrent BI dashboards & daily ETL.",
                    ),
                )

    def save_incident(self, incident: IncidentRecord, version: int) -> bool:
        """Projector-only upsert. Ignored unless ``version`` is newer than the stored row, so a late or
        replayed write can never overwrite newer state. Returns True when the row was written."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO incidents (id, idempotency_key, servicenow_number, status, severity, service_name, payload_json, created_at, updated_at, version)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    servicenow_number = excluded.servicenow_number,
                    status = excluded.status,
                    severity = excluded.severity,
                    service_name = excluded.service_name,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at,
                    version = excluded.version
                WHERE excluded.version > incidents.version
                """,
                (
                    incident.id,
                    incident.idempotency_key,
                    incident.servicenow_number,
                    incident.status.value,
                    incident.severity,
                    incident.service_name,
                    incident.model_dump_json(),
                    incident.created_at,
                    incident.updated_at,
                    version,
                ),
            )
            return cur.rowcount > 0

    def delete_incident(self, incident_id: str) -> None:
        """Projector-only: drop a read-model row so rebuild_projection can rewrite it."""
        with self._connect() as conn:
            conn.execute("DELETE FROM incidents WHERE id = ?", (incident_id,))

    def get_incident_version(self, incident_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT version FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return int(row["version"]) if row else 0

    def get_incident(self, incident_id: str) -> IncidentRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload_json FROM incidents WHERE id = ?", (incident_id,)).fetchone()
            return IncidentRecord.model_validate_json(row["payload_json"]) if row else None

    def get_incident_by_idempotency(self, idempotency_key: str) -> IncidentRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM incidents WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return IncidentRecord.model_validate_json(row["payload_json"]) if row else None

    def list_incidents(self) -> list[IncidentRecord]:
        with self._connect() as conn:
            rows = conn.execute("SELECT payload_json FROM incidents ORDER BY created_at DESC").fetchall()
            return [IncidentRecord.model_validate_json(r["payload_json"]) for r in rows]

    def append_audit(self, event: AuditEvent) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO audit_events (event_id, incident_id, stage, actor, action, details_json, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.incident_id,
                    event.stage,
                    event.actor,
                    event.action,
                    json.dumps(event.details),
                    event.timestamp,
                ),
            )

    def list_audit_events(self, incident_id: str) -> list[AuditEvent]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_events WHERE incident_id = ? ORDER BY timestamp ASC",
                (incident_id,),
            ).fetchall()
            return [
                AuditEvent(
                    event_id=r["event_id"],
                    incident_id=r["incident_id"],
                    stage=r["stage"],
                    actor=r["actor"],
                    action=r["action"],
                    details=json.loads(r["details_json"]),
                    timestamp=r["timestamp"],
                )
                for r in rows
            ]

    def save_learning_card(self, card: LearningCard) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO learning_cards (card_id, version, service_name, job_id, status, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(card_id) DO UPDATE SET
                    version = excluded.version,
                    status = excluded.status,
                    payload_json = excluded.payload_json
                """,
                (
                    card.card_id,
                    card.version,
                    card.service_name,
                    card.job_id,
                    card.status,
                    card.model_dump_json(),
                    card.created_at,
                ),
            )

    def get_learning_card(self, card_id: str) -> LearningCard | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload_json FROM learning_cards WHERE card_id = ?", (card_id,)).fetchone()
            return LearningCard.model_validate_json(row["payload_json"]) if row else None

    def list_learning_cards(self, status: str | None = None) -> list[LearningCard]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT payload_json FROM learning_cards WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT payload_json FROM learning_cards ORDER BY created_at DESC").fetchall()
            return [LearningCard.model_validate_json(r["payload_json"]) for r in rows]

    def query_batch_run_audit(self, job_id: str, business_date: str | None = None) -> list[dict[str, Any]]:
        """Read-only parameterized lookup against BATCH_RUN_AUDIT."""
        with self._connect() as conn:
            if business_date:
                rows = conn.execute(
                    "SELECT * FROM BATCH_RUN_AUDIT WHERE job_id = ? AND business_date = ?",
                    (job_id, business_date),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM BATCH_RUN_AUDIT WHERE job_id = ? ORDER BY business_date DESC",
                    (job_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_runbooks(self, service_name: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runbooks WHERE service_name = ?",
                (service_name,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_deploys(self, service_name: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM recent_deploys WHERE service_name = ? ORDER BY deployed_at DESC",
                (service_name,),
            ).fetchall()
            return [dict(r) for r in rows]

    def query_etl_pipeline_audit(self, dag_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if dag_id:
                rows = conn.execute(
                    "SELECT * FROM ETL_PIPELINE_AUDIT WHERE dag_id = ? ORDER BY run_date DESC",
                    (dag_id,),
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            rows = conn.execute("SELECT * FROM ETL_PIPELINE_AUDIT ORDER BY run_date DESC").fetchall()
            return [dict(r) for r in rows]
