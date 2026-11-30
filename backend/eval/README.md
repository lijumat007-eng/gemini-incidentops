# Agent evaluations (Google ADK)

Two eval sets in ADK's native format (`EvalSet` JSON, `*.test.json` + `test_config.json`):

| Folder | Agent | What it checks | Metric |
|---|---|---|---|
| `triage/` | `classify_agent` (`eval/agents/triage`) | Incident family, in/out of scope, and confidence on the right side of the 0.70 escalation line | Custom `triage_fields_match` (`app/adk/eval_metrics.py`), threshold 1.0 |
| `war_room/` | War Room assistant (`eval/agents/war_room`), the same agent the live voice link runs | Which tools it calls, in order, for what the engineer says (e.g. a question must not send the fix email) | `tool_trajectory_avg_score`, `EXACT` match, arguments ignored, threshold 1.0 |

Current cases:
- **Triage (4):** AutoSys batch failure; Snowflake saturation; **environmental failure** (`environmental_transient`, added with remedy types); out-of-scope printer jam.
- **War Room (6):**
  - Hinglish barge-in and Manglish barge-in → audit check then fix email;
  - a question, and "prod deploys" → no tools;
  - "show the rollback plan" → screen switch;
  - **"it was environmental, just force success"** → `propose_remedy` only.

Latest real-Gemini baseline: `baselines/2026-11-29_remedy-types_gemini-4-hydrogen.md`, **10/10**, including both new cases.

The War Room agent's tools are wired to a real, throwaway IncidentOps app (scratch DB and outbox, a demo P1 incident in the War Room), so tool calls go through the real workflow.

## Run offline (mock models: checks plumbing and eval sets, runs in CI)

From `backend/`. The evals also run in the pytest suite (`tests/test_adk_eval.py`).

```bash
PYTHONPATH=. GEMINI_MODE=mock uv run adk eval eval/agents/triage eval/triage/triage.test.json --config_file_path eval/triage/test_config.json
```

```bash
PYTHONPATH=. GEMINI_MODE=mock uv run adk eval eval/agents/war_room eval/war_room/war_room.test.json --config_file_path eval/war_room/test_config.json
```

On Windows PowerShell, set the variables first with `$env:PYTHONPATH="."; $env:GEMINI_MODE="mock"`, then run `uv run adk eval ...`.

## Score real Gemini

Use the same commands with `GEMINI_MODE=adc` (or `live` with an API key). This calls Gemini and costs credits.
- Triage uses `GEMINI_HYDROGEN_MODEL` in `GCP_LOCATION`. When `gemini-decision-1` becomes available on Vertex AI, the triage eval set is how it gets compared with Hydrogen before switching (see `docs/ADK2_MIGRATION_DESIGN.md`, D6).
- The War Room uses the same Hydrogen *text* model: `adk eval` drives agents with text through `run_async` and can't drive the Live audio model. It therefore scores tool-choice decisions, not audio behaviour.

Add `--print_detailed_results` to see per-case scores.

## Add or change cases

Edit `TRIAGE_CASES` / `WAR_ROOM_CASES` in `build_evalsets.py`, then regenerate:

```bash
uv run python eval/build_evalsets.py
```

## Legacy file

`settlement_batch.evalset.json` is the pre-ADK custom format and is kept for reference only. Its cases were migrated:
- triage → `triage/`
- Hinglish barge-in → `war_room/`
- SQL guardrail and Model Armor → pytest (`tests/test_adk_guardrails_and_config.py`, `tests/test_security_regressions.py`), because they test guardrails, not agent behaviour.

## Baselines

Results of runs against real Gemini are recorded in `baselines/` (first run: `baselines/2026-11-29_gemini-4-hydrogen.md`, 8/8 passed).
