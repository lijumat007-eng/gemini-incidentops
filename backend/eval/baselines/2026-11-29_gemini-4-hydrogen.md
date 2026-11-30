# Gemini baseline: 2026-11-29

First run of the ADK eval sets against real Gemini (`GEMINI_MODE=adc`, project `gemini-inc-ops-hackathon`, Vertex AI).

| Setting | Value |
|---|---|
| Model (triage and War Room) | `gemini-4-hydrogen`, location `global` (`GEMINI_ARGON_MODEL` was also set to `gemini-4-hydrogen` in `.env`) |
| ADK | `google-adk` 2.15.1 (`adk eval` CLI, one run per case) |
| Eval sets | `incidentops_triage_v1` (3 cases), `incidentops_war_room_v1` (5 cases) |

## Result: 8 / 8 passed

### Triage (`triage_fields_match`, threshold 1.0): 3 / 3

| Case | Gemini answer | Pass |
|---|---|---|
| `p1_autosys_batch_failure` | `batch_failure`, in scope, confidence 0.95 | ✓ |
| `snowflake_warehouse_saturated` | `warehouse_saturated`, in scope, confidence 0.95 | ✓ |
| `out_of_scope_escalates` | `other_unknown`, out of scope, confidence 0.10 (would escalate to a person) | ✓ |

### War Room tool choice (`tool_trajectory_avg_score`, EXACT, args ignored, threshold 1.0): 5 / 5

| Case | Expected tools | Gemini's tools | Pass |
|---|---|---|---|
| `hinglish_barge_in_audit_then_email` | audit → email | `query_audit_table` → `send_rca_email` | ✓ |
| `manglish_barge_in_audit_then_email` | audit → email | `query_audit_table` → `send_rca_email` | ✓ |
| `question_calls_no_tools` | none | none (answered, then *offered* the audit check) | ✓ |
| `prod_is_not_pr_no_email` | none | none (listed the deploy, offered the audit check) | ✓ |
| `show_rollback_on_screen` | screen switch | `show_on_screen(panel=rollback)` | ✓ |

The tool arguments Gemini wrote were specific and accurate. For example, `send_rca_email.notes` cited `MISSING_TABLE_MAPPING (ERR_MAP_404)` for `SETTLEMENT_LEDGER_V2` on 2026-11-26 after v2.14.0. The answers cited evidence IDs from the incident (`DEP-20261126-14`, `RB-BATCH-001`, exit code 127).

## Findings

1. **Language bug (product, not eval):** the War Room eval requests English (`en-IN`), but every reply came back in Hinglish. In `app/agents/voice_war_room.py`, `build_system_instruction`, English falls into the default branch, whose instruction says "natural Hinglish / English". Choosing **English** in the War Room UI would behave the same way. It needs its own English branch. The eval doesn't check language yet; a response check could be added.
2. **Cases share one incident:** the War Room eval builds one throwaway incident per eval-set run, so later cases see earlier cases' effects (e.g. the fix email has already been sent). Results still match expectations, but a fresh incident per case would make each case independent.
3. **Not verified:** the "82% confidence" Gemini quoted in `question_calls_no_tools` presumably comes from the incident's Gemini-generated RCA. The throwaway incident isn't kept after the run, so this couldn't be checked afterwards.

## Follow-up the same day: language bug fixed

Finding 1 is fixed:
- `app/agents/voice_war_room.py` now has one `LANGUAGES` table (`en-IN`, `hi-en`, `ml-en`, `ta-en`). Each language gets its own "Reply ONLY in …" rule, repeated at the end of the instruction, and unknown codes fall back to English.
- `main.py` uses the same table for the spoken-language label.
- The offline template replies now exist in all four languages.

The War Room eval gained a second metric, `reply_is_english` (custom, `app/adk/eval_metrics.py`), which fails a reply that contains Hindi / Malayalam / Tamil marker words.

**Re-run on real Gemini (`gemini-4-hydrogen`): 5 / 5 passed on both metrics.** Every reply was in English, including the Hinglish and Manglish barge-ins. For example: "I checked `BATCH_RUN_AUDIT` for `AUTOSYS_EOD_SETTLEMENT` on `2026-11-26`…". Tool choices were unchanged.

Also fixed: the War Room's *opening briefing* used to be fixed Hinglish ("Namaste! … active hai …") for every language.
- It now exists in all four languages and is marked as a briefing turn (`VoiceTranscriptTurn.kind = "briefing"`). It's created in English, because no language has been chosen yet.
- `IncidentWorkflowGraph.localize_briefing()` rewrites it in the War Room's language when the War Room opens (`?lang=`) and whenever the language changes, but only until the engineer's first turn. After that, history is never rewritten.
- Older incidents whose briefing starts "Namaste! " are translated the same way.

## Re-run

From `backend/` (see `eval/README.md`):

```bash
PYTHONPATH=. GEMINI_MODE=adc uv run adk eval eval/agents/triage eval/triage/triage.test.json --config_file_path eval/triage/test_config.json --print_detailed_results
```

```bash
PYTHONPATH=. GEMINI_MODE=adc uv run adk eval eval/agents/war_room eval/war_room/war_room.test.json --config_file_path eval/war_room/test_config.json --print_detailed_results
```
