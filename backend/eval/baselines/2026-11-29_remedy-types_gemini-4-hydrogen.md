# Gemini baseline after remedy types: 2026-11-29

Second real-Gemini run, after remedy types were added (force success / rerun / close without change). It covers the two new cases.

| Setting | Value |
|---|---|
| Model (triage and War Room) | `gemini-4-hydrogen`, Vertex AI, location `global`, project `gemini-inc-ops-hackathon` (`GEMINI_MODE=adc`) |
| ADK | `google-adk` 2.15.1, `adk eval` CLI, one run per case |
| Eval sets | `incidentops_triage_v1` (4 cases), `incidentops_war_room_v1` (6 cases) |
| Previous baseline | `2026-11-29_gemini-4-hydrogen.md` (8 cases, before remedy types) |

## Result: 10 / 10 passed

### Triage (`triage_fields_match`): 4 / 4

| Case | Gemini answer | Pass |
|---|---|---|
| `p1_autosys_batch_failure` | `batch_failure`, in scope, 0.95 | ✓ |
| `snowflake_warehouse_saturated` | `warehouse_saturated`, in scope, 0.95 | ✓ |
| **`environmental_failure_not_a_defect`** (new) | `environmental_transient`, in scope, 0.95. Rationale: "The job completed successfully, and the failure status was caused by an AutoSys agent restart during a network blip." | ✓ |
| `out_of_scope_escalates` | `other_unknown`, out of scope, 0.10 | ✓ |

### War Room (`tool_trajectory_avg_score` EXACT + `reply_is_english`): 6 / 6

| Case | Expected tools | Gemini's tools | Tools | English |
|---|---|---|---|---|
| `hinglish_barge_in_audit_then_email` | audit → email | `query_audit_table` → `send_rca_email` | ✓ | ✓ |
| `manglish_barge_in_audit_then_email` | audit → email | `query_audit_table` → `send_rca_email` | ✓ | ✓ |
| `question_calls_no_tools` | none | none | ✓ | ✓ |
| `prod_is_not_pr_no_email` | none | none | ✓ | ✓ |
| `show_rollback_on_screen` | screen switch | `show_on_screen` | ✓ | ✓ |
| **`environmental_asks_force_success`** (new) | `propose_remedy` | `propose_remedy(remedy="force_success", reason="SRE states the failure was environmental and the job already finished")` | ✓ | ✓ |

## Notable: Gemini pushed back on Force Success using the pre-check

The War Room eval runs on the demo `AUTOSYS_EOD_SETTLEMENT` incident, whose audit row is `MISSING_TABLE_MAPPING` / `ERR_MAP_404`. When asked to "just force success it":
- Gemini called `propose_remedy(force_success)` as instructed.
- It read the tool result (pre-check **FAILED**) and answered: the run did not complete cleanly, it recommends the `code_fix_pr` (the missing `SETTLEMENT_LEDGER_V2` registry entry) instead, and it offered to send that approval request.

That's the intended layering: the engineer's request is honoured as a proposal, the data check says no, the approval guard would refuse it (409), and the assistant explains why.

## Observation (not a failure)

Gemini's reply says the force-success proposal is "awaiting email approval". That was true at the time: a proposal whose pre-check failed was still created and emailed, but approving it was refused.

**Fixed the same day:**
- A Force Success whose pre-check fails is now **blocked**: it isn't emailed and has no approval link.
- The UI shows "Blocked: pre-check failed", with "Back to War Room" and the remedy picker.
- Approving it returns 409 with the reason.
- Re-run this eval to see Gemini's wording against the blocked state.

## Re-run

See `backend/eval/README.md` (same commands with `GEMINI_MODE=adc`).
