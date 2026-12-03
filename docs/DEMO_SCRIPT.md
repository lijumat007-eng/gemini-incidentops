# Gemini IncidentOps — Automated Demo Script (ServiceNow-First)

**Live Cloud Run URL:** `https://gemini-incidentops-605009415971.us-central1.run.app`
**ServiceNow PDI:** `https://dev403416.service-now.com` (Assignment Group: `IncidentOps Batch SRE`)

---

## Pre-Recording Setup (1 minute)

1. **Reset Cloud SQL `bankops` for today's business date** so live diagnostics and fixes match the new ticket:
   ```powershell
   cd backend
   uv run --no-sync python scripts/pg_setup.py seed
   uv run --no-sync python scripts/pg_setup.py scenario duplicate_file
   ```
2. **Open 3 clean Chrome tabs:**
   - **Tab 1 — IncidentOps:** `https://gemini-incidentops-605009415971.us-central1.run.app`
     *(Pre-cache `OPERATOR_API_KEY` once during rehearsal so Chrome stores it in `localStorage` and does not prompt mid-recording.)*
   - **Tab 2 — ServiceNow PDI:** `https://dev403416.service-now.com` (Incident list filtered to `Assignment group = IncidentOps Batch SRE`).
   - **Tab 3 — GCP Console (optional 10s proof):** Cloud Run (`gemini-incidentops`) or Vertex AI → AI Applications (`ds-settlement-runbooks-v1`).

---

## Scene 1 — Automated Incident Creation in ServiceNow (0:00 – 0:45)

Run this command right as the demo starts to create a fresh `New` P1 ticket in ServiceNow PDI and trigger immediate Cloud Run pickup:

```powershell
python -c "import datetime as dt, subprocess, httpx; pw=subprocess.check_output(['gcloud.cmd','secrets','versions','access','latest','--secret=servicenow-pdi-password'],text=True).strip(); op=subprocess.check_output(['gcloud.cmd','secrets','versions','access','latest','--secret=incidentops-operator-api-key'],text=True).strip(); d=dt.date.today().isoformat(); r=httpx.post('https://dev403416.service-now.com/api/now/table/incident', auth=('incidentops.integration', pw), json={'short_description':'AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2','description':f'Job AUTOSYS_EOD_SETTLEMENT failed with exit code 2: control total mismatch against upstream manifest. Business date {d}.','urgency':'1','impact':'1','assignment_group':'aeea81ee93fc13103bbe74418bba106f'}, timeout=20).json()['result']; print('Created SN ticket:', r['number'], r['sys_id']); p=httpx.post('https://gemini-incidentops-605009415971.us-central1.run.app/api/servicenow/poll', headers={'X-Operator-Key': op}, timeout=60); print('Poll:', p.status_code, p.json())"
```

- **Screen:** Brief check on **Tab 2 (ServiceNow)** showing `INC0010xxx` moving from **New** → **In Progress** with IncidentOps work notes, then switch to **Tab 1 (IncidentOps)** as the P1 incident appears at the top of **Open** (`In discussion`).
- **Dialog:**
  > *"When a P1 batch job fails at 2 AM, on-call engineers normally spend 45 minutes jumping across ServiceNow, AutoSys logs, runbook PDFs, and production databases. Here, our automated ServiceNow ticket (`AUTOSYS_EOD_SETTLEMENT`, exit code 2) lands in `IncidentOps Batch SRE`. Within seconds, Gemini IncidentOps picks it up, links it, moves ServiceNow to In Progress, and starts automated triage on Cloud Run."*

---

## Scene 2 — Gemini Enterprise Models, Cloud SQL & Vertex AI Search RAG (0:45 – 1:45)

- **Screen:** Open the new `INC0010xxx` incident in **Tab 1**. Show the progress bar, **Diagnosis**, and **Evidence** list (`DS-01-duplicate_data_load_rules`, `gs://...`, and the Cloud SQL duplicate-file finding).
- **Dialog:**
  > *"IncidentOps runs on **Google ADK 2.0** and **Vertex AI**, orchestrating three **Gemini Enterprise models**:*
  > - *`gemini-4-hydrogen` (`global`) handles fast triage, project classification, and War Room tool decisions (ready for `gemini-decision-1` once available on Vertex AI).*
  > - *`gemini-4-argon` (`global`) runs deep Root Cause Analysis across logs, deployments, Cloud SQL diagnostics, and business rules.*
  > - *`gemini-3.8-live` (`us-central1`, voice Aoede) powers the real-time multilingual War Room.*
  >
  > *Instead of guessing, our **Context Scoper** queries **Vertex AI Search** (`ds-settlement-runbooks-v1`) over business-logic PDFs in **Cloud Storage** using the classifier's incident family and live read-only Cloud SQL findings (`incidentops_ro`). Strict token and chunk budgets prevent context overflow, and `gemini-4-argon` cites the exact rule PDF to recommend `reverse_duplicate_load`."*

---

## Scene 3 — Live Multilingual Voice War Room (1:45 – 3:05)

- **Screen:** Click **Open War Room**. Show the opening briefing, send a voice/text turn (e.g., *"Check `BATCH_RUN_AUDIT`, show the rollback plan on screen, and email me the fix"*), switch language if desired, and watch the **Shared Canvas** update and status move to **Waiting for approval**.
- **Dialog:**
  > *"Engineers step into the shared **Live Voice War Room** over WebSockets powered by ADK `Runner.run_live` and `gemini-3.8-live`. It supports **English, Hinglish, Malayalam/Manglish, and Tanglish**, with real-time **barge-in**, affective dialog, and **screen sharing**.*
  >
  > *When asked about the database, `query_data` executes `sqlglot`-guarded read-only SQL against Cloud SQL; `show_on_screen` updates everyone's **Shared Canvas** with audit results or rollback plans. Most importantly, **voice cannot mutate production** — confirming the fix generates a dry-run validated proposal and pauses the ADK Workflow at our **Approval Gate**."*

---

## Scene 4 — HITL Approval, Live Cloud SQL Fix & Learning Card (3:05 – 4:00)

- **Screen:** Click **Approve** on the dashboard (or approve via the signed email preview), show status flip to **Resolved** with live post-check results, click **Save as learning**, then switch briefly to **Tab 2 (ServiceNow)** and refresh to show `INC0010xxx` is **Resolved** with close code and resolution notes.
- **Dialog:**
  > *"Once an authorized operator approves, the paused ADK Workflow resumes, executes the scoped remediation via our write-limited `incidentops_fix` Cloud SQL role, verifies the fix with automated post-checks, resolves the ServiceNow ticket with required close codes and audit notes, and saves a versioned **Learning Card** so future alerts are recognized immediately."*

---

## Scene 5 — Enterprise Value & Wrap-Up (4:00 – 4:45)

- **Screen:** Brief 5–10s look at **Tab 3 (GCP Console)**, then **Projects (`#admin`)** in IncidentOps.
- **Dialog:**
  > *"Every input is screened by **Model Armor**, every query is enforced read-only by `sqlglot`, and every state change is an auditable **ADK session event**. Any enterprise can plug in its own ServiceNow, AutoSys, Airflow, Snowflake, BigQuery, or Postgres systems purely via YAML or the Admin UI — turning hours of 2 AM triage into minutes of governed, voice-first resolution."*
