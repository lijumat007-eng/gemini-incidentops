# ADK dev UI playground (observability)

Google ADK's built-in web UI (`adk web`) lets you run our agents and **see how they interact**:
- the Workflow graph, with the path taken highlighted;
- every event (state changes, routes, tool calls and results, pauses);
- the traces for each run.

It's for local development only: its endpoints are unauthenticated.

Everything here runs on a **throwaway IncidentOps app** (`backend/data/devui/`), never your real database or outbox.

## Start it

From `backend/` in PowerShell:

```powershell
$env:PYTHONPATH="."; $env:GEMINI_MODE="mock"
```

```powershell
uv run adk web devui --port 8001
```

Then open **http://127.0.0.1:8001/dev-ui/** and pick an app from the selector at the top.

- **Offline:** `GEMINI_MODE=mock` uses the offline stand-in models, so it's free.
- **Real Gemini:** use `GEMINI_MODE=adc` to watch real Gemini, on your GCP credits.
- **Stop it** with Ctrl+C. To go back to your `.env` setting afterwards, run `Remove-Item Env:GEMINI_MODE`.
- **Port:** 8001 avoids clashing with the app itself on 8000.

## The three apps

| App | What it is | Try typing |
|---|---|---|
| `incident_lifecycle` | The real 14-node incident **Workflow** (intake → classify → parallel evidence → RCA → War Room / approval → executor → learning card) | `{"job_id": "AUTOSYS_FX_RECON", "service_name": "fx-recon-service", "severity": "P2", "description": "AutoSys agent restarted during a network blip right after the job finished"}`, or just a plain-text incident description |
| `triage` | The classify agent alone | Any incident report |
| `war_room` | The War Room assistant (the same agent as live voice, in text mode) with its real tools, on a demo P1 incident | `check BATCH_RUN_AUDIT`, `show me the rollback plan on screen`, `it was environmental, just force success` |

## What to look at

- **Graph icon (left rail):** the Workflow graph. Green nodes ran; the route labels show why it branched (`escalate` / `analyze`, `discuss` / `direct`, `approved` / `repropose`).
- **Events:** each step in order:
  - state updates (`incident_id`, `selected_remedy`);
  - outputs (`proposal_id`, `evidence_count`);
  - routes;
  - `adk_request_input` pauses.

  Click any event to see its details on the left.
- **Traces:** spans per run.
- **State:** the Workflow session's state.

## Answering a pause

When the Workflow pauses, an `adk_request_input` card appears with a response box. Reply with JSON:

| Pause | Example response |
|---|---|
| `war_room` | `{"action": "propose"}`, or with a remedy: `{"action": "propose", "remedy": "force_success"}` |
| `approval_gate` | `{"decision": "approved", "approver": "me", "proposal_id": "<the proposal_id shown in the events>"}` (other decisions: `"rejected"` with a `"reason"`; `"discuss"`; `"repropose"` with a `"remedy"`) |
| `human_triage` | `{"action": "discuss"}` |

The executor checks that `proposal_id` matches the current proposal, exactly as in the real app.

## Notes

- **Inner agent calls:** the classify, RCA and remedy agents run *inside* their workflow nodes with their own ADK runs. In `incident_lifecycle` you see each node's result; to inspect one agent's own LLM request and response, use the `triage` app (or the eval sets).
- **API checks are skipped:** the dev UI talks to the Workflow directly. The API's checks (operator key, signed email tokens) aren't part of this path. That's fine for a local playground, but it's another reason to never expose `adk web`.
- **Real app data:** to see the actual incidents, use the app (`http://localhost:8000`) and its Activity timeline. Production traces can go to Google Cloud Trace with `adk web --otel_to_cloud` (uses your GCP project).
