# Gemini IncidentOps — System Architecture

## 1. High-Level Component Topology

```mermaid
flowchart TB
    subgraph External["Events, People & External Systems"]
        AutoSys["AutoSys / Airflow / Custom Alerts"]
        SN["ServiceNow PDI / Mock ITSM"]
        SRE["On-Call SRE / Stakeholders (Web UI + Meet/Teams)"]
    end

    subgraph Runtime["Cloud Run / FastAPI + Google ADK 2.0 Runtime"]
        API["REST & Webhook API (/webhooks/*, /api/*)"]
        WS["WebSocket Bridge (/ws/voice/{incident_id})"]
        Armor["Model Armor Guard (Prompt Injection + PII Redaction)"]
        Triage["Classify Agent (gemini-4-hydrogen today • gemini-decision-1 planned on Vertex)"]
        Scoper["Context Scoper (Token, Row & RAG Budgeter)"]
        ADK["ADK 2.0 RCA Agent (LlmAgent + Callbacks + MCPToolset)"]
        Voice["Voice War Room (ADK Runner.run_live • gemini-3.8-live • Aoede • session resumption)"]
        Sandbox["SandboxDryRunTool (Isolated Patch Validator)"]
        EmailPR["Email HITL (HMAC-Signed) & Git PR Adapter"]
    end

    subgraph Config["Externalized Plug-and-Play Config (YAML)"]
        Global["config/global_policies.yaml"]
        Proj1["config/projects/settlement_batch.yaml"]
        Proj2["config/projects/analytics_snowflake.yaml"]
    end

    subgraph Data["Data, Grounding & Audit Layer"]
        DB["SQLite + ADK Sessions (Incidents, Learning Cards, Audit Events)"]
        RO["Read-Only DB Connectors (SQLite / Snowflake / Postgres / Oracle / BigQuery)"]
        SQLGuard["SQLGuardrailValidator (SELECT-Only, DDL/DML Blocked)"]
        Ground["Grounding Loader (Vertex AI Search RAG, GCS PDFs, Data Federation, MCP)"]
    end

    AutoSys --> API
    SN <--> API
    SRE <--> API
    SRE <--> WS
    WS <--> Voice

    API --> Armor --> Triage --> Scoper --> ADK
    ADK --> SQLGuard --> RO
    ADK --> Ground
    Scoper --> Config
    ADK --> Sandbox --> EmailPR
    API --> DB
```

---

## 2. Externalized Multi-Project Plug-and-Play Design
No project-specific logic is hardcoded into the core orchestrator. New projects can be onboarded either by dropping a YAML file into `config/projects/<project_id>.yaml` or via the **⚙️ Admin** page (`POST /api/projects`):

- **`config/global_policies.yaml`**:
  - Default models (`triage_profile`, `summary_model`, `rca_model`, `live_voice_model`). `triage_profile` isn't read yet: triage runs on `GEMINI_HYDROGEN_MODEL`. It will select `gemini-decision-1` once that's available on Vertex AI (see `docs/ADK2_MIGRATION_DESIGN.md`, D6).
  - `context_budgets` (`max_log_chars: 3500`, `max_db_rows: 20`, `max_rag_chunks: 4`, `max_total_prompt_chars: 12000`)
  - `model_armor` rules (prompt-injection patterns, PII/key redaction)
  - `sql_guardrail` blocked keywords (`DROP`, `ALTER`, `CREATE`, `TRUNCATE`, `INSERT`, `UPDATE`, `DELETE`, `MERGE`, `GRANT`, `REVOKE`, `EXEC`, `CALL`, `ATTACH`, `PRAGMA`, `COPY`)
- **`config/projects/*.yaml`** (e.g., `settlement_batch.yaml`, `analytics_snowflake.yaml`):
  - `service_catalog`, `job_patterns`, `issue_types`, `owner_team`
  - `meeting_provider` (`google_meet` | `teams`), `meeting_url`, `stakeholders`
  - `databases[]`: `driver` (`sqlite` | `postgres` | `snowflake` | `oracle` | `bigquery`), `dsn_env`, `secret_ref`, `allowed_tables[]`, `schema_glossary`
  - `grounding`: `data_federation` (SharePoint, ServiceNow, BigQuery), `rag` (`datastore_id`, `top_k`), and `mcp_servers` (ADK `MCPToolset`)
  - `remediation`: `audit_table`, parameterized `audit_query` + `audit_params`, `audit_agent` / `infra_agent` names, `scheduler` (`autosys` | `airflow`), `default_remedy`, and the **remedy catalog**:
    - the `proposal` template is the `code_fix_pr` remedy;
    - `remedies` adds the others (`force_success`, `rerun_job`, `close_no_action`, or project-defined ones).
    - Each remedy has a `description` (used by the remedy agent), an `executor` (`git_pr_and_change` | `scheduler_force_success` | `scheduler_rerun` | `close_no_action`), `direct_when_confident`, and `title`, `diff_template`, `pre_checks`, `rollback_plan`, `post_checks`.
    - `dry_run` is one of `yaml_registry` | `terraform_diff` | `scheduler_precheck` | `none`.
    - Templates may use `{job_id}`, `{service_name}`, `{business_date}` and `{project_id}`.

    See `docs/DESIGN_AND_FLOWS.md`, Flow C.
  - `eval.evalset_path`: Golden ADK evaluation cases

---

## 3. Security, Guardrails & Context Overflow Control

| Layer | Implementation | Purpose |
| :--- | :--- | :--- |
| **Model Armor** | `ModelArmorGuard` (`backend/app/adk/callbacks.py`) & ADK `before_model_callback` | Blocks prompt injection (`ignore previous instructions`, `drop table`, etc.) at intake (`403`) and redacts API keys/IDs before LLM calls. |
| **SQL Guardrail** | `SQLGuardrailValidator` (`backend/app/tools/sql_guardrail.py`) & ADK `before_tool_callback` | Parses SQL with `sqlglot`: allows one read-only statement only, rejects any write/DDL node and dangerous functions (`load_extension`, ...), checks **every** referenced table (comma joins, subqueries, quoted names, table-valued functions) against the project's `allowed_tables`, and ignores keywords inside string literals. The War Room audit check runs the project's `remediation.audit_query` through this guardrail on a read-only SQLite connection. |
| **Context Scoper** | `ContextScoper` (`backend/app/adk/context_scoper.py`) | Runs between **Classify** and **RCA**: loads only the resolved project's schema glossary, caps log length, caps RAG chunks, and enforces `max_total_prompt_chars` so sub-agents never suffer context overflow or cross-project leakage. |
| **Remedy pre-checks** | `IncidentWorkflowGraph._scheduler_precheck` + approval guard | Before a job is forced to SUCCESS, the project's audit table must show the business date's run completed cleanly. If the pre-check fails, the proposal is **blocked**: it's not emailed, approving it is refused (409), and it can be replaced or sent back to the War Room. Which remedies block on a failed pre-check is config (`block_if_precheck_fails`; on by default for `dry_run: scheduler_precheck`). |
| **Sandbox Dry-Run** | `SandboxDryRunTool` (`backend/app/tools/sandbox_dry_run.py`) | Validates YAML remediation patches inside an isolated temporary sandbox before generating the Email HITL report. |
| **Two-Gate HITL** | Voice War Room + `EmailAndPRAdapter` (`backend/app/tools/email_and_pr.py`) | Voice approves **diagnosis only**. A PR or ServiceNow Change needs either (a) the HMAC-signed email link, which is bound to the current proposal, expires, is never returned by the API, and only acts on a POST from its confirmation page, or (b) a dashboard approval through `POST /api/incidents/{id}/approve`, which requires `X-Operator-Key` when `OPERATOR_API_KEY` is set. Approvals are serialized per incident, so double clicks cannot create two PRs, and rejected or superseded proposals cannot be approved. |
| **Webhook / Admin Auth** | `backend/app/main.py` | `X-Webhook-Secret` is mandatory on webhooks. Project admin saves validate `project_id` (no path traversal), overwrite the project's own YAML file, and cannot enable `stdio` MCP servers over HTTP. CORS is limited to `CORS_ORIGINS`. Outside `APP_ENV=local/dev/test` the app refuses to start while secrets are still on their defaults. |

---

## 4. Core Modules (`backend/app/` & `frontend/`)
- `backend/app/main.py`: FastAPI REST API, webhooks, static UI mount, and the `/ws/voice/{incident_id}` WebSocket bridge.
- `backend/app/agents/live_voice.py`: War Room voice on ADK `Runner.run_live` + `LiveRequestQueue`: native 24 kHz audio from `gemini-3.8-live` (voice `Aoede`), transcription, voice tools, Model Armor callback, transparent session resumption and context window compression.
  - **Response watchdog:** when the model owes an answer (after a spoken prompt or a tool result) and sends nothing for 20 s, the link tells the room, starts a fresh run on the same ADK session and asks again. It tries at most 3 times, then tells the room once; the counter resets on the next real answer.
  - **Why:** in a real run the Live service dropped the socket without a close frame right after a `query_data` result, and ADK's transparent reconnect then hung.
- `backend/app/agents/war_room_hub.py`: the **shared War Room**. One Gemini Live session per incident, shared by every participant (`/ws/voice/{id}?name=&lang=`):
  - **Shared session:** the assistant's audio, transcripts, tool results and incident updates are broadcast to everyone, and spoken input is attributed to whoever's mic sent it.
  - **Room-wide settings:** the language applies to the whole room, and one person at a time can share their screen. Frames (~1 fps JPEG) go to Gemini Live as video input and to the other participants.
  - **The assistant speaks first:** it greets the room, welcomes people who join, and announces workflow events from outside the room via an audit listener on the workflow. Examples: an approval from the dashboard or email link, a blocked pre-check, a remedy change.
  - **Live options** (`GEMINI_LIVE_AFFECTIVE_DIALOG`, `GEMINI_LIVE_PROACTIVE_AUDIO`, `GEMINI_LIVE_VAD_*`):
    - affective dialog;
    - proactive audio, so the assistant stays quiet on chatter between humans;
    - tuned voice activity detection.

    If the model rejects them, the link falls back to the basic config.
- `backend/scripts/pg_setup.py` + `backend/app/connectors/db_connector.py` (`PostgresReadOnlyConnector`) + the settlement project's YAML actions (`SCHEDULER_MODE=postgres`): the **local Postgres demo system**.
  - **Diagnosis:** runs on a read-only login. The guardrail checks every query, every transaction is opened READ ONLY, and the login itself defaults to read-only transactions.
  - **Approved fixes** (force success, re-run, `db_config_fix`) run on a limited login. That login can't delete rows, alter tables or write the audit table. Job runs go through `bankops.simulate_job_run`, a fake AutoSys that only succeeds when the cause is really fixed.
  - **Post-checks** re-read the job status and the audit row. If they fail, the incident is FAILED (HTTP 502), never "resolved".
- `backend/app/agents/offline_rules.py`: the **offline demo rules**. These are the stand-in "model" used only with `GEMINI_MODE=mock`, and they know the two bundled demo projects.
  - **Real path:** with `live`/`adc` the triage, RCA and remedy agents always ask Gemini, and the audit rows go into the RCA prompt as data.
  - **If Gemini is unavailable:** generic fallbacks built only from the data are used. Triage drops to low confidence, so the incident goes to a person. The RCA fallback lists what the audit rows and data checks show.
  - **Not project-specific:** War Room replies name the project's own audit table. A team adopting IncidentOps never edits this file.
- `backend/app/connectors/sql_engine.py` + `SqlReadOnlyConnector` (`db_connector.py`): **one database layer for every project database**, built on SQLAlchemy engines from the connection URL. It serves Postgres and SQLite out of the box; MySQL, SQL Server, Oracle, Snowflake and BigQuery need only their driver package.
  - **Guardrail:** checks each query in the engine's own dialect (sqlglot).
  - **Read path:** an always-rolled-back transaction. It is also set read-only (Postgres/MySQL) or `query_only` (SQLite), with per-dialect timeouts and the Postgres `search_path`.
  - **Pools:** reads and fixes use separate ones, because some session settings outlive a transaction.
  - **Used by:** agents' queries, data checks, the audit lookup, post-checks and SQL fix actions.
- `backend/app/tools/alert_mapping.py` + `config/alert_sources.yaml`: **alert intake as configuration**.
  - **Mapping:** each source maps its payload to an incident (job, business date, service, severity, title, project), using paths with fallbacks, regex extraction and value maps.
  - **Endpoint:** one webhook, `/webhooks/{source}`. Incidents are deduped on `<source>-<external id>`, and ServiceNow tickets are linked, not duplicated.
  - **Polling:** `servicenow_poller.py` polls an instance that can't call back (PDI) with the configured encoded query.
  - **Resolving:** sends `close_code` / `close_notes`.
- **Reassignment and two-way ServiceNow sync** (`incident_graph.py`: `reassign`, `propose_reassignment`, `decide_reassignment`, `sync_from_servicenow`):
  - **Who decides:** a person reassigns directly, or approves a suggestion from the routing agent (for unclaimed incidents) or from the War Room tool `propose_reassignment`.
  - **To another project:** this incident closes as `REASSIGNED` and a new linked one starts under that project.
  - **To another ServiceNow group:** the ticket's group is changed, with a work note.
  - **Sync each poll:** linked tickets are read back. Resolved, closed or cancelled there → `CLOSED_EXTERNALLY`; moved to another group → `REASSIGNED`. Milestone work notes go back to the ticket.
  - **Incident families** come from `global_policies.yaml` plus each project's `incident_families`.
- `backend/app/tools/action_runner.py` (`ActionRunner`): **declarative fix actions**. What approving a remedy does is written in the project YAML (`executor: actions`), not in code:
  - **`sql`:** runs on the database's fix login, with bound `:name` values. All SQL steps of one fix commit together, or roll back together.
  - **`http`:** URL-encoded values; secrets from `{env:NAME}`; only hosts in `ACTIONS_ALLOWED_HOSTS`.
  - **`command`:** an argument list with no shell. Values must be plain identifiers, and commands are off unless `ACTIONS_ALLOW_COMMANDS=true`.

  After the steps:
  - **Post-checks** come from config: `remediation.verify` plus each remedy's `verify` (read-only SELECTs with an expected value), the audit-row check and the data checks.
  - **Mock mode** (`SCHEDULER_MODE=mock`) renders and records the steps without running them.
  - **Approve labels and the blocking rule** are config too. Old executor names still work.
- `backend/app/tools/data_access.py` (`ProjectDataAccess`): the target application's databases, taken from the project YAML. It is the single place for:
  - what agents are told (`describe`: tables, columns, masked columns);
  - connection status (`status`, which never returns a DSN);
  - agents' guarded read-only queries (`run_query`, behind the War Room `query_data` tool);
  - the automatic data-quality checks (`data_checks`), which become RCA evidence and part of the live post-check;
  - the project's fix login (`write_dsn`), used only by approved fixes.
- `backend/scripts/live_smoke_test.py`: checks the voice path against the **real** Live model:
  - connect, and which features were accepted;
  - spoken reply and time to first audio;
  - tool call;
  - reading a shared-screen frame;
  - mic input, by replaying recorded audio;
  - session resumption.

  Results: `backend/eval/baselines/2026-11-29_live-smoke_gemini-3.8-live.md`.
- `backend/app/workflow/incident_workflow.py`: the incident lifecycle as a Google ADK `Workflow` graph (14 nodes, parallel evidence fan-out, `RequestInput` pauses at triage / War Room / approval, model-free remediation executor behind the approval gate).
- `backend/app/workflow/incident_graph.py`: front door to that Workflow (start, resume from the API / War Room, permission and token checks) plus the node bodies and shared helpers. Stages `01_INTAKE` → `06_HITL_FIX_AND_LEARN`.
- `backend/app/agents/gemini_clients.py`: triage (classify) and RCA as ADK `LlmAgent`s run through `Runner` with structured `output_schema`; Gemini in `live`/`adc` mode, the offline `ScriptedLlm` (`backend/app/adk/mock_llm.py`) in `mock` mode, with a rule-based fallback. Triage model today: `gemini-4-hydrogen` on Vertex AI. Planned: `gemini-decision-1` (Gemini Decisions API, calibrated probabilities) once it's available on Vertex AI; it's AI Studio-only for now and not covered by GCP credits.
- `backend/app/adk/state_store.py`: `IncidentStateStore`, the single writer of incident state. Every change and audit entry is an ADK session event (`incidentops_sessions.db`), projected into the `incidents` / `audit_events` read model.
- `backend/app/agents/voice_war_room.py`: Hinglish, Malayalam/Manglish (`ml-en`), Tanglish (`ta-en`), and English conversation & barge-in intent engine.
- `backend/app/connectors/db_connector.py`: `DBConnectorFactory` with SQLite read-only execution and Snowflake/Oracle/Postgres/BigQuery adapters.
- `backend/app/store/database.py`: SQLite read model (`incidents` with a version column, `audit_events`, written only by the state store) plus `learning_cards`, `runbooks`, `recent_deploys`, `BATCH_RUN_AUDIT`, and `ETL_PIPELINE_AUDIT`.
- `frontend/app.js`: React 18 single-page app (no build step): incidents list with a "needs you" strip, incident page with progress bar / next-action card / diagnosis / activity timeline, War Room side panel (voice + text), new-incident form, and Projects admin page. Styles live in `frontend/styles.css`.
- `backend/eval/`: ADK eval sets (`triage/`, `war_room/`), agent entry folders for `adk eval` (`agents/`), and `build_evalsets.py`. Run offline in the pytest suite or against real Gemini with the `adk eval` CLI (see `backend/eval/README.md`).
