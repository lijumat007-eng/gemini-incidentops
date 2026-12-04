"""
Local Postgres for the demo "company system" that IncidentOps investigates and fixes.

Everything lives in the ``bankops`` schema of the database in POSTGRES_ADMIN_URL (backend/.env). Other
schemas are never touched. The superuser URL is only used by this script; the app uses two limited logins
that this script creates:

- ``incidentops_ro``  - read-only (database-enforced) for diagnosis queries -> BANKOPS_RO_DSN
- ``incidentops_fix`` - may only change AutoSys job status, add/repair registry rows, log what it did, and
                        call ``bankops.simulate_job_run`` (the fake AutoSys running a job). It cannot delete
                        anything, change the audit table directly, or alter tables -> BANKOPS_FIX_DSN

Tables (a fake AutoSys + the settlement platform's own data):
  autosys_job_status, autosys_job_runs, autosys_events      the scheduler
  batch_table_registry, registry_change_log                 job -> target table config (+ who changed it)
  batch_run_audit                                           what each job run actually did
  accounts, upstream_files, transactions, settlement_ledger_v2   business data (customer names are masked)

Usage (from backend/, PowerShell):
  uv run python scripts/pg_setup.py setup                      # schema, logins, .env entries, healthy data
  uv run python scripts/pg_setup.py seed                       # reset to healthy data
  uv run python scripts/pg_setup.py scenario missing_mapping   # break something (see SCENARIOS)
  uv run python scripts/pg_setup.py scenario agent_restart --open   # ...and open the incident in the app
  uv run python scripts/pg_setup.py scenario duplicate_file --open  # a data issue the agents must analyse
  uv run python scripts/pg_setup.py status                     # what the jobs look like now
"""
import argparse
import datetime as dt
import json
import os
import secrets
import sys
import urllib.request
from pathlib import Path

import psycopg
from dotenv import dotenv_values
from psycopg import sql

BACKEND = Path(__file__).resolve().parents[1]
ENV_FILE = BACKEND / ".env"
SCHEMA = "bankops"
RO_ROLE, FIX_ROLE = "incidentops_ro", "incidentops_fix"

JOBS = {
    # job: (target_table, schema, machine)
    "AUTOSYS_EOD_SETTLEMENT": ("SETTLEMENT_LEDGER_V2", "PROD_FINANCE", "eodbatch-01"),
    "AUTOSYS_FX_RECON": ("FX_RECON_DAILY", "PROD_FINANCE", "fxbatch-02"),
    "AUTOSYS_EOD_GL_POSTING": ("GL_POSTINGS", "PROD_FINANCE", "eodbatch-01"),
}

DDL = f"""
CREATE SCHEMA IF NOT EXISTS {SCHEMA};
SET search_path = {SCHEMA};

CREATE TABLE IF NOT EXISTS autosys_job_status (
    job_name TEXT PRIMARY KEY,
    business_date TEXT,
    status TEXT NOT NULL,
    exit_code INTEGER,
    machine TEXT,
    last_start TIMESTAMPTZ,
    last_end TIMESTAMPTZ,
    updated_by TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS autosys_job_runs (
    run_id BIGSERIAL PRIMARY KEY,
    job_name TEXT NOT NULL,
    business_date TEXT NOT NULL,
    status TEXT NOT NULL,
    exit_code INTEGER,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at TIMESTAMPTZ,
    triggered_by TEXT NOT NULL DEFAULT 'schedule',
    note TEXT
);
CREATE TABLE IF NOT EXISTS autosys_events (
    event_id BIGSERIAL PRIMARY KEY,
    job_name TEXT NOT NULL,
    event TEXT NOT NULL,
    status TEXT,
    business_date TEXT,
    command TEXT NOT NULL,
    sent_by TEXT NOT NULL,
    incident_id TEXT,
    sent_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS batch_table_registry (
    job_id TEXT PRIMARY KEY,
    target_table TEXT NOT NULL,
    schema_name TEXT NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    updated_by TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS registry_change_log (
    change_id BIGSERIAL PRIMARY KEY,
    job_id TEXT NOT NULL,
    old_value JSONB,
    new_value JSONB,
    changed_by TEXT NOT NULL,
    incident_id TEXT,
    changed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS batch_run_audit (
    audit_id BIGSERIAL PRIMARY KEY,
    job_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    target_table TEXT NOT NULL,
    mapping_status TEXT NOT NULL,
    last_successful_run TEXT,
    error_code TEXT,
    rows_loaded INTEGER,
    detail TEXT NOT NULL,
    UNIQUE (job_id, business_date)
);
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    branch TEXT NOT NULL,
    currency TEXT NOT NULL,
    balance NUMERIC(16, 2) NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS upstream_files (
    load_id BIGSERIAL PRIMARY KEY,
    file_name TEXT NOT NULL,
    feed TEXT NOT NULL,
    branch TEXT NOT NULL,
    business_date TEXT NOT NULL,
    checksum TEXT NOT NULL,
    record_count INTEGER NOT NULL,
    total_amount NUMERIC(16, 2) NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    reversed_by TEXT,
    reversed_at TIMESTAMPTZ,
    incident_id TEXT
);
CREATE TABLE IF NOT EXISTS transactions (
    txn_id BIGSERIAL PRIMARY KEY,
    load_id BIGINT NOT NULL,
    account_id TEXT NOT NULL,
    business_date TEXT NOT NULL,
    txn_ref TEXT NOT NULL,
    amount NUMERIC(14, 2) NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'POSTED'
);
CREATE INDEX IF NOT EXISTS transactions_date_idx ON transactions (business_date, status);
CREATE TABLE IF NOT EXISTS settlement_ledger_v2 (
    entry_id BIGSERIAL PRIMARY KEY,
    business_date TEXT NOT NULL,
    account TEXT NOT NULL,
    amount NUMERIC(14, 2) NOT NULL,
    currency TEXT NOT NULL
);

-- The fake AutoSys running a job. It fails exactly like the real one would when the job's target-table
-- mapping is missing, so a re-run only succeeds once the real cause is fixed.
CREATE OR REPLACE FUNCTION simulate_job_run(p_job TEXT, p_date TEXT, p_by TEXT)
RETURNS TEXT
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = {SCHEMA}, pg_temp
AS $$
DECLARE
    reg batch_table_registry%ROWTYPE;
    dup TEXT;
BEGIN
    -- The settlement job checks control totals: a file loaded twice doubles them.
    IF p_job = 'AUTOSYS_EOD_SETTLEMENT' THEN
        SELECT string_agg(DISTINCT file_name, ', ') INTO dup FROM (
            SELECT file_name FROM upstream_files WHERE business_date = p_date AND status = 'ACTIVE'
            GROUP BY file_name, checksum HAVING count(*) > 1) d;
        IF dup IS NOT NULL THEN
            INSERT INTO autosys_job_runs (job_name, business_date, status, exit_code, ended_at, triggered_by, note)
            VALUES (p_job, p_date, 'FAILURE', 2, now(), p_by, 'Control total mismatch (duplicate load of ' || dup || ')');
            UPDATE autosys_job_status SET status = 'FAILURE', exit_code = 2, business_date = p_date,
                   last_start = now(), last_end = now(), updated_by = p_by, updated_at = now()
             WHERE job_name = p_job;
            INSERT INTO batch_run_audit (job_id, business_date, target_table, mapping_status, error_code, rows_loaded, detail)
            VALUES (p_job, p_date, 'SETTLEMENT_LEDGER_V2', 'CONTROL_TOTAL_MISMATCH', 'CTRL_TOTAL_MISMATCH', 0,
                    'Settlement aborted: control totals do not match the upstream manifest.')
            ON CONFLICT (job_id, business_date) DO UPDATE
               SET mapping_status = EXCLUDED.mapping_status, error_code = EXCLUDED.error_code,
                   rows_loaded = 0, detail = EXCLUDED.detail;
            RETURN 'FAILURE';
        END IF;
    END IF;

    SELECT * INTO reg FROM batch_table_registry WHERE job_id = p_job AND enabled;
    IF NOT FOUND THEN
        INSERT INTO autosys_job_runs (job_name, business_date, status, exit_code, ended_at, triggered_by, note)
        VALUES (p_job, p_date, 'FAILURE', 127, now(), p_by,
                'target_table handle unresolved: no enabled batch_table_registry row');
        UPDATE autosys_job_status SET status = 'FAILURE', exit_code = 127, business_date = p_date,
               last_start = now(), last_end = now(), updated_by = p_by, updated_at = now()
         WHERE job_name = p_job;
        INSERT INTO batch_run_audit (job_id, business_date, target_table, mapping_status, error_code, rows_loaded, detail)
        VALUES (p_job, p_date, 'UNKNOWN', 'MISSING_TABLE_MAPPING', 'ERR_MAP_404', 0,
                'Re-run failed: no enabled batch_table_registry row for ' || p_job)
        ON CONFLICT (job_id, business_date) DO UPDATE
           SET mapping_status = EXCLUDED.mapping_status, error_code = EXCLUDED.error_code,
               rows_loaded = 0, detail = EXCLUDED.detail;
        RETURN 'FAILURE';
    END IF;

    IF p_job = 'AUTOSYS_EOD_SETTLEMENT' THEN
        UPDATE transactions SET status = 'SETTLED' WHERE business_date = p_date AND status = 'POSTED';
    END IF;
    INSERT INTO autosys_job_runs (job_name, business_date, status, exit_code, ended_at, triggered_by, note)
    VALUES (p_job, p_date, 'SUCCESS', 0, now(), p_by, 'Re-run completed into ' || reg.schema_name || '.' || reg.target_table);
    UPDATE autosys_job_status SET status = 'SUCCESS', exit_code = 0, business_date = p_date,
           last_start = now(), last_end = now(), updated_by = p_by, updated_at = now()
     WHERE job_name = p_job;
    INSERT INTO batch_run_audit (job_id, business_date, target_table, mapping_status, last_successful_run,
                                 error_code, rows_loaded, detail)
    VALUES (p_job, p_date, reg.target_table, 'OK', p_date, NULL, 12000, 'Re-run completed cleanly.')
    ON CONFLICT (job_id, business_date) DO UPDATE
       SET target_table = EXCLUDED.target_table, mapping_status = 'OK', last_successful_run = p_date,
           error_code = NULL, rows_loaded = EXCLUDED.rows_loaded, detail = EXCLUDED.detail;
    RETURN 'SUCCESS';
END;
$$;
REVOKE ALL ON FUNCTION simulate_job_run(TEXT, TEXT, TEXT) FROM PUBLIC;

-- Approved data fix: for each file loaded more than once for the date, keep the first load and reverse the
-- others. Nothing is deleted: the loads and their transactions are marked REVERSED (and can be re-activated).
CREATE OR REPLACE FUNCTION reverse_duplicate_loads(p_date TEXT, p_by TEXT, p_incident TEXT)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = {SCHEMA}, pg_temp
AS $$
DECLARE
    n INTEGER;
BEGIN
    WITH ranked AS (
        SELECT load_id, row_number() OVER (PARTITION BY file_name, checksum ORDER BY received_at, load_id) AS rn
          FROM upstream_files WHERE business_date = p_date AND status = 'ACTIVE'
    ), dupes AS (
        UPDATE upstream_files u SET status = 'REVERSED', reversed_by = p_by, reversed_at = now(), incident_id = p_incident
          FROM ranked r WHERE u.load_id = r.load_id AND r.rn > 1
        RETURNING u.load_id
    ), txns AS (
        UPDATE transactions t SET status = 'REVERSED' FROM dupes d WHERE t.load_id = d.load_id RETURNING 1
    )
    SELECT (SELECT count(*) FROM dupes) INTO n FROM (SELECT count(*) FROM txns) x;
    RETURN n;
END;
$$;
REVOKE ALL ON FUNCTION reverse_duplicate_loads(TEXT, TEXT, TEXT) FROM PUBLIC;
"""

TABLES = [
    "autosys_job_status", "autosys_job_runs", "autosys_events", "batch_table_registry",
    "registry_change_log", "batch_run_audit", "settlement_ledger_v2", "accounts", "upstream_files", "transactions",
]
BRANCHES = ["B01", "B02", "B03", "B04"]
_FIRST = ["Asha", "Ravi", "Meera", "Arjun", "Divya", "Kiran", "Neha", "Vikram", "Anjali", "Rahul"]
_LAST = ["Nair", "Menon", "Iyer", "Sharma", "Pillai", "Rao", "Thomas", "Varghese"]


def admin_url() -> str:
    # PG_SETUP_ADMIN_URL (environment) wins, e.g. the same URL pointed at a local Cloud SQL Auth Proxy.
    url = os.environ.get("PG_SETUP_ADMIN_URL") or dotenv_values(ENV_FILE).get("POSTGRES_ADMIN_URL")
    if not url:
        sys.exit("POSTGRES_ADMIN_URL is not set in backend/.env")
    return url


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect(url or admin_url(), connect_timeout=5, autocommit=True)


def set_env(values: dict[str, str]) -> None:
    """Add or replace KEY=value lines in backend/.env, keeping everything else as it is."""
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    seen = set()
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip()
        if key in values:
            out.append(f"{key}={values[key]}")
            seen.add(key)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in values.items() if k not in seen]
    ENV_FILE.write_text("\n".join(out) + "\n", encoding="utf-8")


def ensure_role(conn: psycopg.Connection, role: str) -> str:
    password = secrets.token_urlsafe(24)
    exists = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
    verb = "ALTER" if exists else "CREATE"
    conn.execute(sql.SQL(verb + " ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
        sql.Identifier(role), sql.Literal(password)))
    return password


def setup() -> None:
    with connect() as conn:
        info = conn.info
        conn.execute(DDL)
        ro_pw, fix_pw = ensure_role(conn, RO_ROLE), ensure_role(conn, FIX_ROLE)
        db = sql.Identifier(info.dbname)
        s = sql.Identifier(SCHEMA)
        for role in (RO_ROLE, FIX_ROLE):
            r = sql.Identifier(role)
            conn.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(db, r))
            conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(s, r))
            conn.execute(sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(s, r))
            conn.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET search_path = {}").format(r, db, s))
        ro = sql.Identifier(RO_ROLE)
        conn.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(ro))
        fix = sql.Identifier(FIX_ROLE)
        conn.execute(sql.SQL(
            "GRANT UPDATE (status, exit_code, business_date, updated_by, updated_at) ON {}.autosys_job_status TO {}"
        ).format(s, fix))
        conn.execute(sql.SQL("GRANT INSERT ON {}.autosys_events, {}.registry_change_log TO {}").format(s, s, fix))
        conn.execute(sql.SQL("GRANT INSERT, UPDATE ON {}.batch_table_registry TO {}").format(s, fix))
        conn.execute(sql.SQL("GRANT USAGE ON ALL SEQUENCES IN SCHEMA {} TO {}").format(s, fix))
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {}.simulate_job_run(TEXT, TEXT, TEXT) TO {}").format(s, fix))
        conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {}.reverse_duplicate_loads(TEXT, TEXT, TEXT) TO {}").format(s, fix))

        host, port = info.host or "localhost", info.port or 5432
        set_env({
            "BANKOPS_RO_DSN": f"postgresql://{RO_ROLE}:{ro_pw}@{host}:{port}/{info.dbname}",
            "BANKOPS_FIX_DSN": f"postgresql://{FIX_ROLE}:{fix_pw}@{host}:{port}/{info.dbname}",
            "SCHEDULER_MODE": "postgres",
        })
    print(f"Schema '{SCHEMA}' and logins {RO_ROLE} / {FIX_ROLE} ready; BANKOPS_RO_DSN, BANKOPS_FIX_DSN and "
          "SCHEDULER_MODE=postgres written to backend/.env.")
    seed()


def seed(date: str | None = None) -> None:
    today = dt.date.fromisoformat(date) if date else dt.date.today()
    with connect() as conn:
        conn.execute(sql.SQL("TRUNCATE {} RESTART IDENTITY").format(
            sql.SQL(", ").join(sql.Identifier(SCHEMA, t) for t in TABLES)))
        conn.execute(f"SET search_path = {SCHEMA}")
        for job, (table, schema, machine) in JOBS.items():
            conn.execute(
                "INSERT INTO batch_table_registry (job_id, target_table, schema_name, updated_by) VALUES (%s, %s, %s, 'seed')",
                (job, table, schema))
            for back in (3, 2, 1):
                d = (today - dt.timedelta(days=back)).isoformat()
                conn.execute(
                    "INSERT INTO autosys_job_runs (job_name, business_date, status, exit_code, ended_at) "
                    "VALUES (%s, %s, 'SUCCESS', 0, now() - %s * interval '1 day')", (job, d, back))
                conn.execute(
                    "INSERT INTO batch_run_audit (job_id, business_date, target_table, mapping_status, "
                    "last_successful_run, rows_loaded, detail) VALUES (%s, %s, %s, 'OK', %s, 12000, 'Completed cleanly.')",
                    (job, d, table, d))
            yesterday = (today - dt.timedelta(days=1)).isoformat()
            conn.execute(
                "INSERT INTO autosys_job_status (job_name, business_date, status, exit_code, machine, last_start, last_end, updated_by) "
                "VALUES (%s, %s, 'SUCCESS', 0, %s, now() - interval '1 day', now() - interval '1 day', 'schedule')",
                (job, yesterday, machine))
        for i in range(40):
            conn.execute(
                "INSERT INTO accounts (account_id, customer_name, branch, currency, balance) VALUES (%s, %s, %s, 'USD', %s)",
                (f"ACC-{1000 + i}", f"{_FIRST[i % len(_FIRST)]} {_LAST[(i * 3) % len(_LAST)]}", BRANCHES[i % 4],
                 25000 + i * 731))
        for back in (3, 2, 1):
            d = (today - dt.timedelta(days=back)).isoformat()
            _load_day(conn, d, settled=True)
            conn.execute(
                "INSERT INTO settlement_ledger_v2 (business_date, account, amount, currency) "
                "SELECT business_date, account_id, sum(amount), currency FROM transactions WHERE business_date = %s "
                "GROUP BY business_date, account_id, currency", (d,))
    print(f"Healthy data seeded (history up to {(today - dt.timedelta(days=1)).isoformat()}).")


def _load_file(conn, date: str, branch: str, received: str, settled: bool = False) -> int:
    """Load one branch's transaction file for the date (deterministic content, so a re-sent copy matches)."""
    import hashlib
    import random

    rng = random.Random(f"{date}-{branch}")
    count = 300 + rng.randint(0, 24)
    amounts = [round(rng.uniform(20, 5000), 2) for _ in range(count)]
    name = f"TXN_{date.replace('-', '')}_{branch}.csv"
    checksum = hashlib.sha256(f"{name}{sum(amounts)}".encode()).hexdigest()[:16]
    load_id = conn.execute(
        "INSERT INTO upstream_files (file_name, feed, branch, business_date, checksum, record_count, total_amount, received_at) "
        "VALUES (%s, 'core-banking-txn', %s, %s, %s, %s, %s, %s::timestamptz) RETURNING load_id",
        (name, branch, date, checksum, count, round(sum(amounts), 2), f"{date} {received}+05:30")).fetchone()[0]
    accounts = [a for a in range(40) if a % 4 == BRANCHES.index(branch)]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO transactions (load_id, account_id, business_date, txn_ref, amount, currency, status) "
            "VALUES (%s, %s, %s, %s, %s, 'USD', %s)",
            [(load_id, f"ACC-{1000 + accounts[i % len(accounts)]}", date, f"{branch}-{date}-{i:05d}", amt,
              "SETTLED" if settled else "POSTED") for i, amt in enumerate(amounts)])
    return load_id


def _load_day(conn, date: str, settled: bool = False) -> None:
    for n, branch in enumerate(BRANCHES):
        _load_file(conn, date, branch, f"18:{10 + n * 5:02d}:00", settled=settled)


# ----------------------------------------------------------------------------- fault scenarios

def _fail_job(conn, job: str, date: str, exit_code: int, note: str) -> None:
    conn.execute(
        "INSERT INTO autosys_job_runs (job_name, business_date, status, exit_code, ended_at, note) "
        "VALUES (%s, %s, 'FAILURE', %s, now(), %s)", (job, date, exit_code, note))
    conn.execute(
        "UPDATE autosys_job_status SET status = 'FAILURE', exit_code = %s, business_date = %s, "
        "last_start = now() - interval '6 minutes', last_end = now(), updated_by = 'schedule', updated_at = now() "
        "WHERE job_name = %s", (exit_code, date, job))


def _audit(conn, job: str, date: str, table: str, status: str, error: str | None, rows: int, detail: str) -> None:
    conn.execute(
        "INSERT INTO batch_run_audit (job_id, business_date, target_table, mapping_status, last_successful_run, "
        "error_code, rows_loaded, detail) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (job_id, business_date) DO UPDATE SET target_table = EXCLUDED.target_table, "
        "mapping_status = EXCLUDED.mapping_status, last_successful_run = EXCLUDED.last_successful_run, "
        "error_code = EXCLUDED.error_code, rows_loaded = EXCLUDED.rows_loaded, detail = EXCLUDED.detail",
        (job, date, table, status, date if status == "OK" else None, error, rows, detail))


def scenario_duplicate_file(conn, date: str) -> dict:
    job = "AUTOSYS_EOD_SETTLEMENT"
    # Upstream re-sent branch B02's file after a timeout; the loader accepted it again.
    _load_file(conn, date, "B02", "18:55:00")
    _fail_job(conn, job, date, 2, "Control total mismatch: settlement total does not match the upstream manifest")
    _audit(conn, job, date, "SETTLEMENT_LEDGER_V2", "CONTROL_TOTAL_MISMATCH", "CTRL_TOTAL_MISMATCH", 0,
           "Settlement aborted: control totals do not match the upstream manifest.")
    return {
        "job_id": job, "severity": "P1",
        "title": f"AutoSys P1 Batch Fail: {job} exited with code 2",
        "description": (f"Job {job} failed with exit code 2: control total mismatch, the settlement total does not "
                        "match the upstream manifest. Customer balances for today are not updated."),
        "expect": "reverse_duplicate_load (the data checks show TXN_..._B02.csv loaded twice)",
    }


def scenario_missing_mapping(conn, date: str) -> dict:
    job = "AUTOSYS_EOD_SETTLEMENT"
    conn.execute("DELETE FROM batch_table_registry WHERE job_id = %s", (job,))
    _fail_job(conn, job, date, 127, "Stage 2 could not resolve target_table handle")
    _audit(conn, job, date, "UNKNOWN", "MISSING_TABLE_MAPPING", "ERR_MAP_404", 0,
           f"No enabled BATCH_TABLE_REGISTRY row for {job}; release v2.14.0 renamed the ledger to SETTLEMENT_LEDGER_V2.")
    return {
        "job_id": job, "severity": "P1",
        "title": f"AutoSys P1 Batch Fail: {job} exited with code 127",
        "description": (f"Job {job} failed with exit code 127 after release v2.14.0: stage 2 could not resolve the "
                        "target_table handle. Downstream settlement reports are blocked."),
        "expect": "db_config_fix (repair the registry row, then re-run) or code_fix_pr",
    }


def scenario_agent_restart(conn, date: str) -> dict:
    job = "AUTOSYS_FX_RECON"
    _audit(conn, job, date, "FX_RECON_DAILY", "OK", None, 18234,
           "All 18,234 FX positions reconciled and written at 19:02 UTC.")
    _fail_job(conn, job, date, -656, "Lost contact with agent on fxbatch-02 (agent restarted) after the job wrote its output")
    return {
        "job_id": job, "severity": "P2",
        "title": f"AutoSys Fail: {job} status FAILURE (exit -656)",
        "description": (f"AutoSys marked {job} FAILURE (exit -656): the agent on fxbatch-02 restarted during a network "
                        "blip right after the job finished writing its output."),
        "expect": "force_success (pre-check passes: audit row is clean)",
    }


def scenario_network_blip(conn, date: str) -> dict:
    job = "AUTOSYS_EOD_GL_POSTING"
    _audit(conn, job, date, "GL_POSTINGS", "FAILED", "NET_TIMEOUT", 4100,
           "Connection reset by peer at 41% of postings; the partial batch was rolled back.")
    _fail_job(conn, job, date, 1, "Connection reset by peer while posting to GL_POSTINGS")
    return {
        "job_id": job, "severity": "P2",
        "title": f"AutoSys Fail: {job} exited with code 1",
        "description": (f"{job} failed: connection reset by peer during a network blip at 41% of postings; the partial "
                        "batch was rolled back. The network has since recovered."),
        "expect": "rerun_job (force_success would be BLOCKED: the audit row shows the run did not finish)",
    }


SCENARIOS = {
    "duplicate_file": scenario_duplicate_file,
    "missing_mapping": scenario_missing_mapping,
    "agent_restart": scenario_agent_restart,
    "network_blip": scenario_network_blip,
}


def open_incident(app_url: str, date: str, info: dict) -> None:
    """Create the incident in the running app through its AutoSys webhook."""
    secret = dotenv_values(ENV_FILE).get("WEBHOOK_SECRET") or "dev-webhook-secret"
    body = {
        "idempotency_key": f"pgdemo-{info['job_id']}-{date}-{secrets.token_hex(3)}",
        "job_id": info["job_id"], "business_date": date, "service_name": "settlement-batch-service",
        "severity": info["severity"], "title": info["title"], "description": info["description"],
    }
    req = urllib.request.Request(
        f"{app_url.rstrip('/')}/webhooks/autosys", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "X-Webhook-Secret": secret})
    with urllib.request.urlopen(req, timeout=120) as resp:
        inc = json.loads(resp.read())
    print(f"Incident {inc.get('id')} opened in the app: status {inc.get('status')}, "
          f"recommended remedy {inc.get('recommended_remedy')}")


def scenario(name: str, date: str | None, open_in: str | None) -> None:
    date = date or dt.date.today().isoformat()
    with connect() as conn:
        conn.execute(f"SET search_path = {SCHEMA}")
        loaded = conn.execute("SELECT count(*) FROM upstream_files WHERE business_date = %s", (date,)).fetchone()[0]
        if not loaded:
            _load_day(conn, date)  # today's normal files arrive first
        info = SCENARIOS[name](conn, date)
    print(f"Scenario '{name}' injected for {info['job_id']} on {date}.\n  Expected remedy: {info['expect']}\n"
          f"  Incident text: {info['description']}")
    if open_in:
        open_incident(open_in, date, info)


def status() -> None:
    with connect() as conn:
        conn.execute(f"SET search_path = {SCHEMA}")
        print("Jobs:")
        for r in conn.execute("SELECT job_name, business_date, status, exit_code, updated_by FROM autosys_job_status ORDER BY 1"):
            print("  ", r)
        print("Latest audit rows:")
        for r in conn.execute(
                "SELECT DISTINCT ON (job_id) job_id, business_date, mapping_status, error_code, rows_loaded "
                "FROM batch_run_audit ORDER BY job_id, business_date DESC"):
            print("  ", r)
        print("Registry:")
        for r in conn.execute("SELECT job_id, target_table, schema_name, enabled, updated_by FROM batch_table_registry ORDER BY 1"):
            print("  ", r)
        print("Upstream files today:")
        for r in conn.execute(
                "SELECT load_id, file_name, record_count, status, received_at::time::text FROM upstream_files "
                "WHERE business_date = (SELECT max(business_date) FROM upstream_files) ORDER BY load_id"):
            print("  ", r)
        print("Last AutoSys events:")
        for r in conn.execute("SELECT sent_at::text, job_name, event, status, sent_by, incident_id FROM autosys_events ORDER BY event_id DESC LIMIT 5"):
            print("  ", r)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    p_seed = sub.add_parser("seed")
    p_seed.add_argument("--date", help="business date of 'today' (YYYY-MM-DD)")
    p_sc = sub.add_parser("scenario")
    p_sc.add_argument("name", choices=sorted(SCENARIOS))
    p_sc.add_argument("--date", help="business date (default today)")
    p_sc.add_argument("--open", nargs="?", const="http://localhost:8000", metavar="APP_URL",
                      help="also open the incident in the running app (default http://localhost:8000)")
    sub.add_parser("status")
    args = parser.parse_args()
    if args.cmd == "setup":
        setup()
    elif args.cmd == "seed":
        seed(args.date)
    elif args.cmd == "scenario":
        scenario(args.name, args.date, args.open)
    else:
        status()


if __name__ == "__main__":
    main()
