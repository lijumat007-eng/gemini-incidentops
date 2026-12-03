# Gemini IncidentOps — Design, Incident Flows & Future Roadmap

## 1. UI Design: Simple and Action-First
The UI shows people **what happened, what the assistant thinks, and what they need to do next**. Internal machinery (agent names, model versions, context budgets, latency figures) stays out of the main view. Evidence is available one click away.

1. **Top bar**: project picker, one **New incident** menu (*Report an incident…*, plus two *Demo* entries), and a gear icon for **Projects** (admin, `#admin`).
2. **Incidents list (`#`)**
   - A "needs you" strip ("2 waiting for approval · 1 in discussion · 1 need a person"). Clicking an item filters the list.
   - **Open / Resolved / All** tabs. Open is the default.
   - A five-column table (Sev · Incident · Status · Project · Updated), sorted with what needs attention first. The whole row is clickable. It auto-refreshes every 4 s.
3. **Incident page (`#incident/<id>`)**
   - A thin progress bar: *Reported → Diagnosed → Discussion → Approval → Resolved*. Skipped discussion shows as dashed; escalated or failed steps show in red.
   - **Next-action card**: the single place to act, and it changes with the status:
     - *In discussion*: the assistant's last message and **Open War Room**.
     - *Waiting for approval*: the fix, its diff, the rollback plan, a "Tested ✓ / Not tested" label, and **Approve fix** / **Reject** (inline reason) / **View email**.
     - *Needs a person*: why it was escalated, and **Open War Room**.
     - *Failed*: the actual error (`last_error`).
     - *Resolved*: the PR, the change request, the approver, and **Save as learning**.
   - **Diagnosis**: the top cause, a confidence bar and a summary. "Show evidence" expands the evidence list and other possible causes.
   - **Activity**: a plain-language timeline built from the audit log ("Checked BATCH_RUN_AUDIT — 1 row found", "Approved by priya").
   - **Details** sidebar: ticket, job, service, business date, owner, source (`manual` / `demo` / `autosys` / `servicenow`), call bridge, people.
4. **War Room side panel**: the incident stays visible next to it.
   - A chat transcript, suggested replies (*Check <audit table>*, *What is the most likely cause?*, *Send the fix for approval*), a text box, and a mic button.
   - Data the assistant checked appears as a card in the conversation.
   - Language, mute, text-only and the call link are in the "⋯" menu.
5. **New incident form**: Project, *What happened?*, *Details or log lines*, and "Send the fix straight for approval".
   - Severity, business date, job ID and service sit under **More options**, pre-filled from the project.
   - A Model Armor block is explained in plain words.

---

## 2. End-to-End Runtime Flows

### Flow A: Uncertain P1 Incident with Live Voice Barge-In & Redirection
```mermaid
sequenceDiagram
    participant Alert as AutoSys / Custom Alert
    participant API as FastAPI + Model Armor
    participant Graph as ADK 2.0 Workflow
    participant Live as Gemini Live 3.8 (Aoede)
    participant SRE as On-Call SRE
    participant DB as Read-Only Audit DB

    Alert->>API: POST /webhooks/autosys or /api/incidents/custom
    API->>API: Model Armor screens payload (blocks injection / redacts PII)
    API->>Graph: Create ServiceNow ticket (In Progress) & resolve Project YAML
    Graph->>Graph: Classify agent (gemini-4-hydrogen; gemini-decision-1 planned) -> ContextScoper -> RCA agent
    Graph-->>SRE: Status = VOICE_BRIDGE_ACTIVE
    SRE->>Live: Opens War Room (briefing shown and spoken in the chosen language)
    SRE->>Live: Barge-In: "Nirthu/Ruko, BATCH_RUN_AUDIT check cheyyu!"
    Live->>SRE: tts_cancelled (halts audio immediately)
    Graph->>DB: SQLGuardrailValidator -> SELECT * FROM BATCH_RUN_AUDIT
    DB-->>Graph: Returns ERR_MAP_404 / MISSING_TABLE_MAPPING row
    Graph->>Graph: Updates RCA (96%), updates Agent Screen Share, runs Sandbox Dry-Run
    Graph-->>SRE: Sends Email HITL report + speaks confirmation
    SRE->>API: Clicks [ Approve & Create PR ] (HMAC token verified)
    API->>API: Creates Git PR + ServiceNow Change + Post-Check + Draft Learning Card
```

### Flow B: Clear P2 Incident (Bypassing War Room) & Email Rejection Loop
- **Direct Path**: When `skip_voice_if_clear=true` (or RCA is already verified against audit data), the workflow marks `04_VOICE_WAR_ROOM` as **Skipped** and moves directly from `Diagnosed` → `Fix Approval` (`AWAITING_EMAIL_APPROVAL`).
- **On-Demand Escalation**: At any point, the user can click **Request Voice / Text War Room** (`POST /api/incidents/{id}/open-war-room`) or **Request Clarification**.
- **Rejection Loop**: Clicking **Reject / Revise** (`POST /api/incidents/{id}/reject-email`) logs the reason and routes the incident back to the War Room for further investigation before any PR is created.

### Flow C: No code fix needed (environmental failure, transient failure, false alarm)
Not every incident needs a PR. Each project lists **remedies** in its YAML (`remediation.remedies`):

| Remedy | When | What approval does |
|---|---|---|
| `code_fix_pr` | A code/config defect | Git PR + ServiceNow change |
| `force_success` | The job's work completed, but an environmental issue (agent/host restart, network blip) marked it failed | AutoSys `sendevent -E CHANGE_STATUS -s SUCCESS -J <job>` (Airflow: mark success) |
| `rerun_job` | A transient environmental failure before the work finished, now recovered | AutoSys `FORCE_STARTJOB` (Airflow: clear the DAG run) |
| `close_no_action` | A false alarm, or a retry already succeeded | Resolves the ServiceNow ticket; no change at all |

1. **Classify** recognises `environmental_transient` incidents.
2. **Remedy recommendation:** after the RCA, the `remedy_agent` picks one remedy from the catalog. Offline, rules pick it instead.
3. **Straight to approval when the data agrees:** if that remedy is a confident no-code one (`direct_when_confident`), the workflow checks it against the project's audit table, and if the data agrees, **skips the War Room** and goes straight to approval. The data can also refine the choice: a "rerun" becomes "force success" once the audit row shows the work completed. It can overrule it too: a mapping error in the audit row means the code fix.
4. **Force Success pre-check:** the audit row for that business date must show a clean, completed run. Otherwise downstream jobs would run on missing data.
   - If the pre-check fails, the proposal is **blocked**: it's never emailed, and approving it is refused (HTTP 409).
   - The incident shows **"Blocked: pre-check failed"** and counts as "needs a person".
   - The workflow stays paused at the approval gate, so the person can choose another remedy or send it back to the War Room.
5. **Changing the remedy:** a person can switch at any point before execution. Options:
   - the UI's "Not the right remedy? / Already know the remedy?" picker (`POST /api/incidents/{id}/remedy`);
   - saying it in the War Room ("it was environmental, just force success");
   - Live voice, through the `propose_remedy` tool.

   A new proposal replaces the pending one, and the old approval link stops working.
6. **Approval** works the same for every remedy (dashboard or signed email link). The button says what will happen ("Approve force success", "Confirm close").
7. **Execution and learning:** the executor acts according to the chosen remedy. No-code resolutions still draft a learning card, so the pattern is recognised next time.

Scheduler and database remediation steps run declaratively through `ActionRunner` (`backend/app/tools/action_runner.py`, `executor: actions`), supporting live Cloud SQL PostgreSQL (`SCHEDULER_MODE=postgres`), HTTP webhooks, and non-shell commands, or offline simulation (`SCHEDULER_MODE=mock`).

---

## 3. Future Upgrades (Post-Hackathon Roadmap)

1. **Multi-Human WebRTC Audio SFU with Speaker Diarization**:
   - Upgrade the 1-to-1 WebSocket audio bridge to a shared **WebRTC SFU** (e.g., LiveKit) room where the **SRE, DBA, and Engineering Manager** join simultaneously with speaker-labeled transcripts and natural multi-party turn-taking.
2. **Autonomous Multi-Agent A2A Collaboration**:
   - Let specialist **DB Agent**, **Infra Agent**, and **Application Agent** converse directly via Google ADK / A2A protocol behind a single Voice Moderator, while preserving strict read-only investigation and mandatory human HITL for writes.
3. **gVisor / GKE Ephemeral Code-Execution Sandboxes**:
   - Upgrade `SandboxDryRunTool` from isolated temp-directory YAML validation to ephemeral **gVisor / Cloud Run Job** containers (`--network=none`, `--read-only`) capable of running full unit tests, SQL EXPLAIN plans, and headless browser verification for Agent Screen Share.
4. **Automated Google Calendar / Meet & MS Teams Provisioning**:
   - Replace the configurable static `meeting_url` with live **Google Calendar API** (`conferenceDataVersion=1`) / **Microsoft Graph API** calls that dynamically mint per-incident Meet/Teams bridges and send calendar invites to YAML `stakeholders`.
5. **Managed GCP Production Persistence & ACL-Scoped Enterprise Grounding**:
   - Upgrade container-local SQLite to **Cloud Firestore** (or Cloud SQL-backed ADK sessions) and expand **Vertex AI Search** from GCS PDFs to ACL-scoped SharePoint/ServiceNow connectors.
   - Enable native drivers (`snowflake-connector-python`, `oracledb`, `google-cloud-bigquery`) in `DBConnectorFactory` alongside the live Cloud SQL PostgreSQL connector with credentials pulled from **GCP Secret Manager**.
6. **Live ServiceNow PDI Outbound Webhooks & GitHub PR Automation**:
   - Configure ServiceNow Flow Designer / Async Business Rules to push real-time tickets to Cloud Run `/webhooks/servicenow`, and enable `GIT_PR_MODE=github` + `EMAIL_MODE=smtp` for full production loop closure.
7. **Interactive Warehouse Table Explorer & Live Sandboxed Browser Screen Share**:
   - Render multi-row live Snowflake/Postgres query results inside the War Room (`show_on_screen`) with highlighted failing rows/columns as `gemini-3.8-live` walks through them verbally.
   - Optionally stream an isolated **gVisor + Playwright** WebRTC browser session (authenticated with scoped read-only OAuth/service tokens) when stakeholders need to watch the agent navigate live Snowsight, Grafana, or Datadog dashboards.
8. **Triage on Gemini Decision 1 (`gemini-decision-1`), once it's available on Vertex AI**:
   - Today the classify agent runs on `gemini-4-hydrogen` (Vertex AI, covered by the project's GCP credits) and writes its own confidence.
   - Gemini Decision 1 answers closed questions (incident family, in scope, severity) with **calibrated probabilities and no output tokens**, so the 0.70 escalation threshold becomes a real probability.
   - It's AI Studio-only for now, billed separately from Vertex and not covered by GCP credits, and its SDK support needs `google-genai` 3.x, which ADK 2.15.1 doesn't allow yet. The switch waits for Vertex support and a compatible ADK release.
   - It will be gated by a setting with Hydrogen as the fallback, and adopted only if it matches or beats Hydrogen on the triage eval set. Plan: `docs/ADK2_MIGRATION_DESIGN.md`, D6.
