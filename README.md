# Gemini IncidentOps — Voice-First Enterprise Incident War Room

**Team One Man Army (PS02 — Build with Google Gemini)**

Gemini IncidentOps turns automated scheduler/monitoring alerts (AutoSys, Airflow, ServiceNow) into evidence-backed Root Cause Analysis (RCA), optional real-time multilingual voice consultations (`gemini-3.8-live` with **Hinglish, Malayalam/Manglish, Tanglish, English**), sandboxed patch dry-runs, one-click Email HITL approvals, and versioned incident memory.

---

## Documentation Index
- **[Architecture & Guardrails](docs/ARCHITECTURE.md)** — Component topology, externalized multi-project YAML design, Model Armor, SQL DDL/DML blocking, Context Scoper, and GCP deployment mapping.
- **[ADK 2.0 Migration — Design Decisions](docs/ADK2_MIGRATION_DESIGN.md)** — Workflow graph, the human-approval gate for the fix step, a single owner for incident state, latency/cost controls, and phase order.
- **[Design, Flows & Future Upgrades](docs/DESIGN_AND_FLOWS.md)** — Incident State Graph, sequence flows (Voice Barge-In, Direct Auto-Fix, Email HITL), UI design, and the post-hackathon roadmap.
- **[ServiceNow PDI Setup](docs/SERVICENOW_PDI_SETUP.md)** — Configuring the ServiceNow integration user, assignment group, and test scenarios.
- **[Demo Script](docs/DEMO_SCRIPT.md)** — End-to-end automated demo runbook (ServiceNow-first trigger, Vertex AI Search RAG, Live Voice War Room, Cloud SQL fix, and Learning Card).

---

## Quick Start

### 1. Run Locally (Offline Mock Mode)
```powershell
cd backend
uv run uvicorn app.main:app --reload --port 8000
```
Open **`http://localhost:8000`** in Chrome or Edge.

### 2. Run with Live Gemini via GCP ADC (`gemini-inc-ops-hackathon`)
Create `backend/.env` from `backend/.env.example`:
```dotenv
GEMINI_MODE=adc
GCP_PROJECT_ID=gemini-inc-ops-hackathon
GCP_LOCATION=global
GCP_LIVE_LOCATION=us-central1
GEMINI_HYDROGEN_MODEL=gemini-4-hydrogen
GEMINI_ARGON_MODEL=gemini-4-argon
GEMINI_LIVE_MODEL=gemini-3.8-live
GEMINI_LIVE_VOICE=Aoede
SERVICENOW_MODE=mock
```

**Models:**
- `gemini-4-hydrogen`: triage (classify agent).
- `gemini-4-argon`: root-cause analysis.
- `gemini-3.8-live`: War Room voice.

All of them run on Vertex AI under the project's GCP credits. Triage is planned to move to **`gemini-decision-1`** (Gemini Decisions API, calibrated probabilities) once it's available on Vertex AI. Today it's AI Studio-only and billed separately from Vertex. See [ADK 2.0 Migration — Design Decisions](docs/ADK2_MIGRATION_DESIGN.md), D6.

### Local approvals without an email server
With `EMAIL_MODE=mock` (the default) nothing is sent. The RCA email, including its signed **Approve & Create PR** link, is saved to `backend/data/outbox/<incident>_<proposal>.html`. You can approve in either of two ways:
- **Dashboard:** open the incident → **Fix Approval** → **[ Approve & Create PR ]**. You are asked for your name, which is recorded as the approver.
- **Email link:** in the Email Preview, click **Open email (signed link)**. The link opens a confirmation page, and the PR is only created when you press the button there. Links expire after `APPROVAL_TOKEN_TTL_MINUTES` and stop working once the proposal is rejected or replaced.

#### Alerts from any source (configuration)
`POST /webhooks/<source>`, with header `X-Webhook-Secret: <WEBHOOK_SECRET>`, accepts any source defined in [config/alert_sources.yaml](config/alert_sources.yaml).
- **What the config says:** how to read the job, business date, service, severity, title and project from that source's payload. Each field can try several paths, extract with a regex, or map values.
- **Included:** `servicenow`, `autosys`, and `alertmanager` as an example. Adding PagerDuty, Datadog or another source is config only.
- **Duplicates:** incidents are deduped on the source's ID.

**ServiceNow PDI & Startup Sync**
- **Startup & Pick-up:** with `SERVICENOW_MODE=pdi`, IncidentOps syncs all tickets assigned to the configured group on startup (`New`, `In Progress`, and historical `Resolved`/`Closed`/`Canceled` tickets), polls every 30 s for `New` tickets (or on demand via `POST /api/servicenow/poll`), and surfaces a dashboard warning banner if the PDI is hibernating. On Cloud Run (`APP_ENV=cloudrun`), showcase demo incidents seed automatically only if the store remains empty.
- **Vertex AI Search RAG:** project runbook PDFs stored in Cloud Storage are indexed in Discovery Engine (`grounding.rag.datastore_id`), queried by the Context Scoper using the classifier's incident family + live diagnostic checks, and cited in RCA.
- **While working:** the ticket moves to In Progress and gets work notes.
- **When resolved:** it gets ServiceNow's required resolution code and notes. The code is configurable per remedy (`close_code`).
- **Routing:** an incident goes to the project whose `job_patterns` match its job, else whose `service_catalog` has its service, else whose `routing_keywords` appear in its text. If no project claims it, it goes to a person as **unassigned**. It's never handed to another project's databases and fixes.
- **Two-way sync:** each poll also reads back the tickets IncidentOps is working on. A ticket resolved, closed or cancelled in ServiceNow, or moved to another assignment group, stops the matching incident (**Closed in ServiceNow** / **Reassigned**).
- **Work notes:** IncidentOps writes them to the ticket at each milestone (diagnosis, proposal sent, blocked, rejected, escalated).
- **Reassigning (always a person's decision):**
  - **The Reassign… button** moves an incident to another project or another ServiceNow group. Moving it to another project closes this incident and starts a new one under that project, still linked to the same ticket.
  - **Unassigned incidents:** the routing agent suggests an owning project.
  - **In the War Room,** the assistant can suggest a reassignment with `propose_reassignment`.
  - **Approval:** agent suggestions only take effect once someone clicks **Approve reassignment**.
- **Setting up your PDI:** [docs/SERVICENOW_PDI_SETUP.md](docs/SERVICENOW_PDI_SETUP.md) walks through it. No tables or custom fields are needed.

### Watch the agents interact (ADK dev UI)
`uv run adk web devui --port 8001` (from `backend/`, with `PYTHONPATH=.`) opens Google ADK's web playground on a throwaway copy of the app. It shows the incident Workflow graph, every event, route, tool call and pause, and the traces. See [backend/devui/README.md](backend/devui/README.md).

### Local Postgres demo system (the "company system" the agent fixes)
The settlement project's audit queries, scheduler actions and post-checks can run against a real Postgres. Everything lives in the `bankops` schema of the database in `POSTGRES_ADMIN_URL` (`backend/.env`):
- a fake AutoSys: `autosys_job_status`, `autosys_job_runs`, `autosys_events`;
- the job registry `batch_table_registry`, with its change log;
- `batch_run_audit`;
- `settlement_ledger_v2`.

**Logins.** The app never uses the superuser. `setup` creates two limited logins and writes their DSNs to `.env`:
- `incidentops_ro`: read-only, for diagnosis.
- `incidentops_fix`: can only change job status, add or repair registry rows and run a job. It can't delete, alter tables or write the audit table.

From `backend/`:
```powershell
uv run python scripts/pg_setup.py setup
```
```powershell
uv run python scripts/pg_setup.py scenario agent_restart --open
```
```powershell
uv run python scripts/pg_setup.py status
```
```powershell
uv run python scripts/pg_setup.py seed
```
- **`setup`:** creates the schema and the two logins, writes `BANKOPS_*_DSN` and `SCHEDULER_MODE=postgres` to `.env`, and adds healthy data.
- **`scenario <name> --open`:** breaks the data and opens the incident in the running app (default `http://localhost:8000`).
- **`status`:** shows the jobs, the audit rows, the registry and recent AutoSys events.
- **`seed`:** resets the data to healthy.

| Scenario | What breaks | Right remedy | What the live checks show |
|---|---|---|---|
| `agent_restart` | `AUTOSYS_FX_RECON` marked FAILURE after its output was written | Force success | Pre-check reads a clean audit row. The post-check confirms the job is SUCCESS. |
| `network_blip` | `AUTOSYS_EOD_GL_POSTING` cut off at 41% (`NET_TIMEOUT`) | Re-run | Force success is **blocked** by the pre-check. A re-run passes. |
| `missing_mapping` | `AUTOSYS_EOD_SETTLEMENT` registry row deleted (`ERR_MAP_404`) | Config fix (DB) | A plain re-run **fails** its post-check and the incident goes to FAILED. The config fix repairs the row, re-runs the job and passes. |

| `duplicate_file` | Branch B02's transaction file loaded twice, so the settlement control totals don't match (`CTRL_TOTAL_MISMATCH`) | Reverse duplicate load | The automatic data check finds the duplicate, and the diagnosis and remedy follow from it. A plain re-run **fails** its post-check. Reversing the later copy (marked REVERSED, never deleted) and re-running passes, with clean data checks. |

With `SCHEDULER_MODE=mock`, or with no `BANKOPS_*` DSNs set, everything falls back to the offline SQLite mirror. The post-check then says it was simulated.

#### Any database, by connection URL
A project's databases can be any engine SQLAlchemy supports. Put the connection URL in `.env` under the name the YAML gives (`dsn_env` for the read-only login, `write_dsn_env` for the fix login), and set `driver`.

| `driver` | URL example | Extra package |
|---|---|---|
| `postgres` | `postgresql://user:pw@host:5432/db` | none |
| `sqlite` | `sqlite:///C:/data/app.db` | none |
| `mysql` / `mariadb` | `mysql://user:pw@host:3306/db` | `pymysql` |
| `mssql` | `mssql+pyodbc://user:pw@dsn` | `pyodbc` + ODBC driver |
| `oracle` | `oracle+oracledb://user:pw@host:1521/?service_name=X` | `oracledb` |
| `snowflake` | `snowflake://user:pw@account/db/schema?warehouse=WH` | `snowflake-sqlalchemy` |
| `bigquery` | `bigquery://project/dataset` | `sqlalchemy-bigquery` |

Install an extra package with `uv add <package>`, from `backend/`.

The same safety applies to every engine:
- the SQL guardrail checks each query in the engine's own SQL dialect;
- read queries run in a transaction that is always rolled back. On PostgreSQL and MySQL it is also set read-only, and on SQLite `query_only` is set;
- reads and fixes use separate connection pools.

Verified so far: PostgreSQL (the demo system) and SQLite (`tests/test_any_database.py`, a made-up orders project configured with YAML only). The others are supported through SQLAlchemy but not yet tested here.

#### Fix actions are configuration, not code
What approving a remedy does is listed in the project YAML. A team plugs in its own scheduler, database or API by editing config:
```yaml
force_success:
  executor: actions
  approve_label: "Approve force success"
  actions:
    - name: mark_job_success          # local demo: SQL on the database's fix login
      kind: sql
      database: bankops_pg
      sql: "UPDATE autosys_job_status SET status = 'SUCCESS' WHERE job_name = :job_id"
      expect_rows: 1
    # real AutoSys:  kind: command   command: [sendevent, -E, CHANGE_STATUS, -s, SUCCESS, -J, "{job_id}"]
    # Airflow API:   kind: http      url: "{env:AIRFLOW_URL}/api/v1/dags/{job_id}/clearTaskInstances"
  verify:                             # optional extra post-checks (read-only SELECTs)
    - name: job_succeeded
      sql: "SELECT status FROM AUTOSYS_JOB_STATUS WHERE job_name = :job_id"
      expect: SUCCESS
```
- **Values:** `{job_id}`, `{business_date}`, `{incident_id}`, `{approver}`, the remedy's `params`, and anything an earlier step `capture`s.
- **Commit or roll back together:** SQL steps commit together. If any step fails, the SQL rolls back and the incident is marked FAILED.
- **Mock mode:** with `SCHEDULER_MODE=mock` the steps are only rendered and recorded.
- **Security settings:** HTTP calls need `ACTIONS_ALLOWED_HOSTS`, and command steps need `ACTIONS_ALLOW_COMMANDS=true`.

#### The project's databases are the agents' databases
Each project's YAML `databases` list is the single source for how IncidentOps reaches the target application's data and what its agents know about it. Each entry has:
- `description`, `db_schema` and `allowed_tables` + `schema_glossary`: what the database holds;
- `dsn_env`: the read-only login;
- `write_dsn_env`: the limited fix login;
- `masked_columns`: columns the agents can never query.

How the agents use it:
- **RCA agent:** gets the project's data sources in its prompt. It also gets the results of the project's automatic `data_checks`, which run on the read-only login while evidence is gathered and again in every live post-check.
- **War Room assistant:** knows the same tables and has a `query_data` tool. It writes one SELECT, which then:
  - goes through the SQL guardrail (one read-only statement, allowed tables, project schema, masked columns refused);
  - runs on the read-only login, in a READ ONLY transaction with a 5 s timeout and at most 20 rows;
  - is shown as a table on everyone's screen.
- **Typed questions about the data** ("any duplicate loads today?") run the data checks.
- **The Projects page** shows each database's connection status, never its DSN.

### Shared War Room (voice, screen share, several people)
Open the same incident's War Room in two browser tabs or on two machines: everyone joins **one** Gemini Live session.
- **Names and language:** you're asked for your name once. Turns are labelled with who spoke, and a language change applies to the whole room.
- **🖥 Share your screen:** the assistant sees it, about one frame per second, and so do the others. Ask it *"what do you see on my screen?"*.
- **The assistant's screen:** ask *"show the rollback plan on screen"*. The assistant switches everyone's panel and explains it.
- **Announcements:** the assistant announces what happens outside the room, such as an approval from the dashboard or email link, a blocked pre-check, or a remedy change.

**Check real Gemini Live** (from `backend/`; costs a few short Live turns):
```powershell
uv run python scripts/live_smoke_test.py --report eval/baselines/live-smoke.md
```

**Manual mic check in the browser:**
1. Open the War Room and allow the mic.
2. Say *"check the audit table"*. You should hear the reply and see your words transcribed under your name.
3. Talk over the assistant: it should stop.
4. Share a screen with an error on it and ask what it shows.

### 3. Run Automated Tests
```powershell
cd backend
uv run pytest -v
```
