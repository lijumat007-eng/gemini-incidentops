# ADK 2.0 Migration — Design Decisions

Companion to the migration plan (`adk2_strict_migration_plan.md`). It records the decisions made before Phase 1, each checked against the installed `google-adk` **2.15.1** source code.

| # | Decision | Status |
|---|---|---|
| D1 | Orchestrate the incident lifecycle with ADK 2.x **`Workflow` graph**, not `SequentialAgent` + `ParallelAgent` | Agreed; **done in Phase 3** |
| D2 | The fix step runs **inside the Workflow** (`HITLRemediationExecutorAgent`), behind a `RequestInput` approval gate | Agreed; **done in Phase 3** |
| D3 | The **ADK session is the only writer** of incident state; `IncidentStore` becomes a read-only projection for the UI | Agreed; **done in Phase 2** |
| D4 | Control latency and cost with deterministic nodes and ADK's built-in caps, caching and compaction | Agreed |
| D5 | Delivery order: Phase 1 = Live voice on `Runner.run_live` with session resumption, before the Workflow migration | Agreed; **all four phases done** |
| D6 | Triage (classify) moves to **`gemini-decision-1`** via the Gemini Decisions API once it's available on **Vertex AI**; until then it stays on **`gemini-4-hydrogen`** | Agreed; **planned, waiting on Vertex** |

---

## D1. Workflow graph

ADK 2.x ships `google.adk.workflow` (`Workflow`, `FunctionNode`, `JoinNode`, `Edge`, `RetryConfig`, `START`, `DEFAULT_ROUTE`). The incident lifecycle branches and loops (escalate, skip discussion, reject → discuss again), which a sequential chain can't express cleanly.

### Graph

```text
START → intake ─→ classify ──route──┬─ "escalate" → human_triage  (RequestInput: wait for a person)
                                    └─ "analyze"  → (fetch_logs, fetch_deploys, fetch_runbooks)   ← parallel fan-out
                                                     → JoinNode → scope_context → rca ──route──┬─ "direct"  → verify_audit ─┐
                                                                                               └─ "discuss" → war_room ─────┤
                                                                                                                            ▼
                                         ┌──────────── "rejected" ◄── approval_gate ◄── propose_fix
                                         ▼                                │ "approved"
                                     war_room                             ▼
                                                    remediation_executor (HITLRemediationExecutorAgent)
                                                                          ▼
                                                                    learning_card → END
```

### Node types

| Node | Type | Calls a model? | Notes |
|---|---|---|---|
| `intake` | `FunctionNode` | No | Model Armor screening + ServiceNow create/link |
| `classify` | `LlmAgent` | Yes | `output_schema=TriageResult`, `include_contents="none"`; emits route `escalate` / `analyze` |
| `human_triage` | `FunctionNode` | No | Yields `RequestInput`; resumes when a person takes over |
| `fetch_logs`, `fetch_deploys`, `fetch_runbooks` | `FunctionNode` | No | Run in parallel |
| `JoinNode` | `JoinNode` | No | Waits for all three fetches |
| `scope_context` | `FunctionNode` | No | `ContextScoper` budgets |
| `rca` | `LlmAgent` | Yes | `query_project_db` tool (sqlglot guardrail via `before_tool_callback`), Model Armor via `before_model_callback`; emits route `direct` / `discuss` |
| `verify_audit` | `FunctionNode` | No | Project's configured read-only audit query |
| `war_room` | `FunctionNode` | No | Yields `RequestInput`; resumed by voice/text turns or "send the fix" |
| `propose_fix` | `FunctionNode` | No | YAML proposal template + dry-run + email/outbox |
| `approval_gate` | `FunctionNode` | No | Yields `RequestInput`; routes `approved` / `rejected` |
| `remediation_executor` | `FunctionNode` | **No (never)** | Git PR + ServiceNow change; see D2 |
| `learning_card` | `LlmAgent` | Yes | Drafts the learning card; cheaper service tier is fine |

Only **3 of ~13 nodes** call a model.

### Mechanics (2.15.1)

- **Routing:** a node returns or yields `Event(route="escalate", state={...})`. Edges carry `route=`. A `RoutingMap` such as `{"approved": executor, "rejected": war_room}` declares several routed edges at once. A tuple fans out.
- **Typed state:** `Workflow(state_schema=IncidentState)` validates every state change. Workflow construction fails if a `FunctionNode` parameter isn't a declared field.
- **Retries:** `RetryConfig(max_attempts, initial_delay, max_delay, backoff_factor, jitter, exceptions)` per node. Use it on ServiceNow and GitHub calls.
- **Concurrency:** `Workflow(max_concurrency=…)` caps parallel graph nodes.

---

## D2. Where the fix step runs: inside the Workflow, behind an approval gate

ADK 2.x Workflow supports **pause-and-resume**. A node yields a `RequestInput`. The run ends there and the pending request is saved in the session. A later `run_async` call that carries a matching function response resumes the run. This works across hours and server restarts.

### Flow

1. `propose_fix` builds the proposal (ID, diff, dry-run result) and sends the email (outbox in local mode).
2. `approval_gate` yields:
   ```python
   RequestInput(
       interrupt_id=f"approval-{proposal_id}",
       message="Approve or reject the remediation proposal",
       payload={"proposal_id": proposal_id, "diff": diff, "rollback": rollback},
   )
   ```
   The invocation stops. The incident shows **Waiting for approval**.
3. Someone approves through the dashboard (operator key) or the signed email link (HMAC token + expiry). **The existing API checks are unchanged.** After they pass, the API resumes the workflow:
   ```python
   await runner.run_async(
       user_id="incidentops",
       session_id=incident_id,
       new_message=types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
           id=interrupt_id,
           name="adk_request_input",
           response={"approved": True, "approver": approver, "proposal_id": proposal_id},
       ))]),
   )
   ```
   ADK finds the paused invocation from the function response `id`.
4. `approval_gate` resumes and routes `approved` → `remediation_executor`, or `rejected` (with the reason in state) → `war_room`. ADK explicitly supports reusing an interrupt across reject/retry loops, but unique IDs per proposal are clearer in event logs.

### Safety rules

- **Authorization stays in the API.** Tokens and operator keys never enter the session or the model's context. The workflow only receives "approved by X for proposal P".
- **The executor has no model in it.** `remediation_executor` is a plain `FunctionNode`. The only path to it is the `approved` route from `approval_gate`, so no model output (voice or text) can trigger a production change.
- **Proposal binding.** The executor checks that `response.proposal_id == state.action_proposal.proposal_id`. An approval of a superseded proposal is refused.
- **Optional second gate.** `FunctionNode(require_confirmation=True)` adds ADK's built-in tool confirmation as a further check.
- **Required setting.** The `App` must set `resumability_config`, or resume won't work.
- **Idempotency.** The executor records `execution.pr_number` in state before returning. A resumed or retried run that finds it already set does nothing, so there are never two PRs.

---

## D3. A single owner for incident state

**The ADK session is the source of truth. `IncidentStore` becomes a read-only projection for the UI.**

| | Today | After migration |
|---|---|---|
| Who writes incident state | `IncidentWorkflowGraph` + several API endpoints | **Only** workflow nodes and tools, via `ctx.state` / `Event(state=...)` / `tool_context.state` |
| Where it's stored | `incidents.payload_json` | ADK session (`SqliteSessionService` in `incidentops_sessions.db`, next to the app DB); `session_id = incident_id` |
| What the UI reads | `incidents` table | `incidents` table, kept current by a projector plugin |
| Audit trail | Hand-written `audit_events` | Derived from ADK's append-only event log |

### Components

- **`IncidentProjectorPlugin`** (`BasePlugin.on_event_callback`): on every event with a state delta, it rebuilds that incident's `incidents` row from session state. Each row stores the session's event sequence number as a version, so a late or out-of-order write can't overwrite newer state. `public_incident()` and the frontend stay unchanged.
- **API endpoints stop writing directly.** Approve, reject, open War Room, and typed or spoken turns become `runner.run_async` resumes or new messages.
- **Live voice uses the same path.** Tool calls during `run_live` change `tool_context.state`, which ADK records as events, so the same plugin projects them.
- **Rebuild.** If the projection is corrupted or the schema changes, replay the session events to rebuild the `incidents` rows.

### Guard rails

- Keep the per-incident `asyncio.Lock`. ADK doesn't serialize two writers on one session.
- Add a test that fails if any module other than the projector writes to the `incidents` table.
- Approval tokens never enter session state (stored only in the outbox / email). This matches the security rule in the migration plan.

### Dependency note

`DatabaseSessionService` requires `google-adk[db]` (SQLAlchemy), which isn't installed. `SqliteSessionService` (import from `google.adk.sessions.sqlite_session_service`) works with the current dependencies.

---

## D4. Latency and cost controls (all available in 2.15.1)

| Setting | Where | Effect |
|---|---|---|
| `FunctionNode` for anything without judgment | Workflow | Biggest saving: only 3 nodes call a model |
| Parallel fan-out + `JoinNode`, `max_concurrency` | Workflow | Evidence loads concurrently |
| `output_schema=…` | `classify`, `rca` | One structured response per call; no bad-JSON retries |
| `include_contents="none"` | `classify`, `rca` | Only the scoped context is sent, not the full conversation |
| `static_instruction` + `App(context_cache_config=ContextCacheConfig(ttl_seconds, min_tokens, cache_intervals))` | Agents / App | Fixed system rules and schema glossary are cached and billed at the cached rate |
| `generate_content_config` / `planner` (thinking budget) | Per agent | Little or no thinking for `classify`; more only for `rca` |
| `RunConfig(max_llm_calls=…)` | Per run | Hard cap; a runaway loop can't burn credits |
| `RunConfig(service_tier=…)` | Per run | Cheaper tier for non-urgent work (learning cards) |
| `FallbackModel` | Model | Falls back to a cheaper or available model on errors or timeouts |
| `App(events_compaction_config=…)` | App | Long incidents keep a compacted history |
| `RunConfig(context_window_compression=…, session_resumption=…)` | Live voice | Long War Room calls stay within context and survive network drops |
| Existing `ContextScoper` limits | Unchanged | Bounded log length, rows and RAG chunks |
| Per-model region: `Gemini(model=…, client_kwargs={"location": …})` | Models | `global` for text models, `us-central1` for Live, with no global env switch |

---

## D5. Delivery order

1. **Phase 1 (done): Live voice on `Runner.run_live`** with `session_resumption`, `context_window_compression`, per-model region and the existing tools (`query_audit_table`, `show_on_screen`, `send_rca_email`). It's independent of the Workflow and fixes the observed "keepalive ping timeout" drops.
2. **Phase 2 (done): Sessions and projection.** `SqliteSessionService`, the state store / projector, and a fake `BaseLlm` so `GEMINI_MODE=mock` stays offline.
3. **Phase 3 (done): Workflow graph** (D1) with the approval gate and executor (D2). `IncidentWorkflowGraph` stays as the front door (see outcome).
4. **Phase 4 (done): `adk eval`.** Eval sets in ADK's format; trajectory and triage checks run in the pytest suite and through the `adk eval` CLI.

Every phase must keep all existing tests passing, including `test_security_regressions.py` and `test_live_voice_resilience.py`.

### Phase 1 outcome

Implemented in `backend/app/agents/live_voice.py` (`LiveVoiceLink`), with the same interface as before, so the War Room handler barely changed:

- `LlmAgent("war_room_voice")` with `Gemini(model=GEMINI_LIVE_MODEL, client_kwargs={enterprise, project, location=GCP_LIVE_LOCATION})`, or `{api_key}` in `live` mode. Its instruction is a callable, so every (re)connect carries the latest diagnosis and recap, and ADK's `{state}` templating can't misread braces in log snippets.
- `RunConfig`: AUDIO + Aoede voice, input/output transcription, `SessionResumptionConfig(transparent=True)`, `ContextWindowCompressionConfig(sliding_window)`.
- Tools `query_audit_table`, `show_on_screen` and `send_rca_email` are ADK function tools. A refused action (e.g. sending a fix for an escalated incident) is returned to the model as `{"error": ...}` instead of ending the run.
- Model Armor runs as the agent's `before_model_callback`. ADK applies it to typed live text and to the user's finished spoken transcription, and a blocked turn is reported to the browser.
- **Drops:** if Gemini has issued a resumption handle, ADK reconnects with it inside `run_live` (up to 5 attempts) and the browser sees nothing. If not, our wrapper reports `live_unavailable` and starts a fresh `run_live` on the same ADK session on the next turn (5 s cooldown, max 5).
- `activity_end` from the browser is mapped to `audio_stream_end`. With server-side voice activity detection, that is the correct "mic stopped" signal.
- Spoken turns are now written to the audit log, and only the human side of a voice conversation is screened. Voice tools refuse closed incidents, and fix proposals can't be sent from voice for escalated or failed incidents.
- Tests (`tests/test_live_voice_resilience.py`) use a scripted fake ADK model (`BaseLlm` + `BaseLlmConnection`) to drive ADK's real live flow offline. They cover transparent resumption, an unrecoverable drop followed by reconnect, connect failure, tool calls with transcripts and recap, a refused tool call, and blocking of spoken prompt injection.
- Session storage is still `InMemorySessionService` (one per War Room connection). Phase 2 moves it to `SqliteSessionService`.

**Not yet verified against real Gemini Live:** whether Vertex honours `transparent=True` resumption for `gemini-3.8-live`, and how resumption interacts with `context_window_compression`. Try a War Room call longer than a few minutes, and a deliberate network drop, before relying on it.

### Phase 2 outcome

- **`app/adk/state_store.py` (`IncidentStateStore`)** is the single writer:
  - `commit_state()` appends an ADK event whose `state_delta` holds the full incident plus an increasing `incident_version`.
  - `record()` appends an ADK event carrying the audit entry in `custom_metadata`.
  - After each append, the projector writes the `incidents` row (`save_incident(incident, version)` only applies a newer version) and the `audit_events` row, keyed by the ADK event id.
  - `load()` reads an incident from its session. `rebuild_projection()` restores the read model from the sessions alone.
- **`IncidentWorkflowGraph`** no longer writes tables: all 13 saves are `await self._save(...)` and all 17 audit calls are `await self._audit(...)`, both through the state store. `_mark_failed` is async.
- **The projection is a plugin-free projector for now.** ADK plugins only run inside `Runner` invocations, while today's workflow isn't one yet. Phase 3 (Workflow graph) can move the same projector into a `BasePlugin.on_event_callback`.
- **Sessions use their own file (`incidentops_sessions.db`), unlike the "same file" plan.** Sharing a file deadlocked: the app's blocking `sqlite3` calls run on the event loop, while ADK's `aiosqlite` holds the write lock on a worker thread and needs that loop to commit ("database is locked").
- **Classify and RCA run as ADK `LlmAgent`s through `Runner`** (`app/agents/gemini_clients.py`):
  - Each agent uses `output_schema` (`TriageResult`, `RCAResult`), an `output_key`, `include_contents="none"` and a per-agent temperature.
  - Live/ADC mode uses `Gemini(model, client_kwargs={enterprise, project, location=GCP_LOCATION})`.
  - Mock mode uses `app/adk/mock_llm.py` (`ScriptedLlm`), which returns the rule-based answer, so the ADK path runs offline with identical results.
  - Any failure still falls back to the rule-based answer (logged). Each run is its own ADK session (app `incidentops-agents`), which leaves a trace.
- **War Room voice** sessions now use the same SQLite session service instead of in-memory sessions.
- **Existing databases:** a `version` column is added to `incidents` automatically. Incidents created before Phase 2 keep working; their ADK session is created on their first change.
- **Tests:** `tests/test_adk_state_store.py` covers:
  - the single-writer rule (fails if any module other than the projector writes the read model);
  - the session matching the projection;
  - the audit trail being derived from ADK events;
  - stale versions being refused;
  - rebuilding after corruption;
  - classify and RCA running through ADK offline;
  - sessions living in their own file.

  54 tests pass.

**Still open for Phase 3:** API endpoints still call `IncidentWorkflowGraph` methods rather than resuming an ADK run. That changes when the Workflow graph's approval gate exists (D2).

### Phase 3 outcome

- **`app/workflow/incident_workflow.py`** defines the ADK `Workflow` (`incident_lifecycle`) with 14 nodes, wired exactly as in D1:
  - `classify` routes `escalate` / `analyze`.
  - `fetch_logs`, `fetch_deploys` and `fetch_runbooks` run in parallel and meet at the `gather_evidence` `JoinNode`.
  - `rca` routes `discuss` / `direct`.
  - `approval_gate` routes `approved` → `remediation_executor` → `learning_card`, or `discuss` → `war_room` (for both a rejection and a reopened War Room).
- **Pauses:** `human_triage`, `war_room` and `approval_gate` (all `rerun_on_resume=True`) yield an ADK `RequestInput` with interrupt ids `triage-<incident>`, `war-room-<incident>` and `approval-<proposal>`.
  - The run ends at the pause.
  - The incident records where it waits in the new `pending_interrupt` field.
  - A later `run_async` with a `FunctionResponse(name="adk_request_input", id=<interrupt>)` resumes it, and the node reads the answer from `ctx.resume_inputs`.
- **Separate sessions:** Workflow runs use `App(name="incidentops-workflow", resumability_config=ResumabilityConfig(is_resumable=True))` with session id = incident id, in the same `SqliteSessionService`. They're kept apart from the incident-state sessions (app `incidentops`), so the two never trip ADK's stale-session check. Tests confirm a paused run survives a restart (a new app instance resumes it).
- **`IncidentWorkflowGraph` is now the front door, not the orchestrator:**
  - `start_incident` screens the input and starts a run.
  - `open_war_room`, approve and reject check permissions, tokens and state as before, then resume the paused node.
  - War Room turns and the `send_rca_email` voice tool resume the `war_room` pause, going through `human_triage` first for escalated incidents.
  - Node bodies are its `_wf_*` methods. They never take the per-incident lock, because the caller already holds it.
- **Executor (D2):** a model-free node, reachable only through `approved`. It refuses an approval whose `proposal_id` isn't the current proposal. It's idempotent (if a PR already exists it returns `{"repeat": true}`), because ADK only guarantees at-least-once on resume.
- **Lesson learned:** every node must return an output or a route. ADK rebuilds which nodes have finished from the events they emit. A node returning `None` emits none, so it **re-ran on resume**: the first version created a second proposal after every rejection, and `intake` would have opened a second ServiceNow ticket. A test now checks that each node runs exactly once per pass.
- **Older incidents** (created before Phase 3, no `pending_interrupt`) keep working through the direct path (`_execute_fix`, `_apply_reject`, `_apply_open_war_room`, `_dispatch_email_report`). Checked against a copy of the real database.
- **Tests:** `tests/test_adk_workflow.py` (11 tests) covers:
  - the graph shape and where it pauses;
  - an escalated incident resuming into the War Room;
  - reject → War Room without re-running earlier nodes;
  - approval through the dashboard and the email link;
  - the executor's proposal binding and idempotency;
  - surviving a restart;
  - older incidents;
  - the node trace of a run.

  65 tests pass.
- **Cost:** in mock mode a request takes about 0.5–0.75 s, because every node and state change is persisted as an ADK event (`SqliteSessionService` opens a connection per operation). That's acceptable for incident volumes. If it matters, look at batching state-store events or a pooled session service.
- **Not done:** `FunctionNode(require_confirmation=True)` as a second gate. The `RequestInput` gate plus the API checks already cover D2, so it would only duplicate them.

### Phase 4 outcome

- **Two eval sets in ADK's native format** (`EvalSet` JSON as `*.test.json`, each with a `test_config.json`), generated by `backend/eval/build_evalsets.py` from ADK's own Pydantic models so they always match the schema:
  - **`eval/triage/`** (3 cases): the `classify_agent` routes correctly. Family, in/out of scope, and confidence on the right side of the workflow's 0.70 escalation threshold. Scored by a custom metric, `triage_fields_match` (`app/adk/eval_metrics.py`). Exact-text metrics (ROUGE) don't fit JSON with free-text rationales.
  - **`eval/war_room/`** (5 cases): the War Room assistant calls the right tools in the right order. Hinglish and Manglish barge-ins → audit check then fix email. A question, or "prod" (which used to be misread as "PR"), → no tools. "Show the rollback plan" → screen switch. Scored by `tool_trajectory_avg_score` with `EXACT` match (extra tools fail) and `ignore_args` (arguments are free text).
- **The agents under test are the production builders.** `GeminiAgentSuite.build_classify_agent()` and the new `build_war_room_agent()` (extracted from `LiveVoiceLink`, so voice and eval share instruction, tools and Model Armor). The War Room eval agent's tools call the real workflow through `IncidentWorkflowGraph.voice_tool()` (also extracted from the WebSocket handler) on a throwaway app and incident (`app/adk/eval_harness.py`).
- **Offline by default.** In mock mode, triage uses `ScriptedLlm`, which now derives its answer from the prompt, and the War Room uses the new `WarRoomPolicyLlm` (tool choice from the same intent rules as the text War Room). With `GEMINI_MODE=adc` the same eval sets score real Gemini. The War Room then uses the Hydrogen text model, because `adk eval` drives agents through `run_async` and can't drive the Live audio model.
- **Runs both ways:** `tests/test_adk_eval.py` calls `AgentEvaluator.evaluate()`, and the `adk eval` CLI runs the agent folders `eval/agents/triage` and `eval/agents/war_room` (commands in `backend/eval/README.md`). Both were verified, CLI included (triage 3/3, War Room 5/5).
- **The evals are proven to catch failures:** two negative tests run the evals against a wrongly-routing triage model and an over-eager War Room model, and expect them to fail.
- **Dependency:** `google-adk[eval]` (pandas and friends) was added to the **dev** dependency group only.
- **Legacy file:** `eval/settlement_batch.evalset.json` (pre-ADK custom format) is kept for reference. Its guardrail cases (SQL DDL, prompt injection) stay as pytest tests, because they check guardrails, not agent behaviour. The project YAMLs now point to `evalset_dirs`.
- **Tests:** 73 pass.

**Next, outside this migration:** run the eval sets against real Gemini (`GEMINI_MODE=adc`) to get a baseline score, and add cases from real incidents as they happen.

---

## D6. Triage model: `gemini-decision-1` once it's on Vertex AI (Hydrogen until then)

### Today

`classify_agent` is an ADK `LlmAgent` on **`gemini-4-hydrogen`** (`GEMINI_HYDROGEN_MODEL`, Vertex AI, `GCP_LOCATION=global`), with structured output (`TriageResult`). It writes its own `confidence`, and the Workflow sends incidents below **0.70** to a person (`human_triage`). Baseline on real Gemini (2026-11-29): triage eval 3/3.

There is **no separate decision model in use today**:
- `DECISIONS_API_PROFILE` (`decision-1`) is only a `Profile:` line inside the prompt.
- `triage_profile` in `global_policies.yaml` isn't read by the code.
- The audit actor name `decisions-api` is a leftover label.

### Plan

Move triage to **Gemini Decision 1 (`gemini-decision-1`)**, Google's decision model for the Gemini Decisions API (launched 11 Nov 2026). It answers typed closed questions in one pass and returns **calibrated probabilities with no output tokens**.

### Why

- Triage is a closed-set decision, not text generation. The family (5 labels), in/out of scope and severity map directly onto Decision 1's Choice and Binary questions.
- The 0.70 escalation threshold becomes a **real probability** instead of a number the model writes into its JSON.
- It's cheaper and faster: reportedly about $0.10 per million input tokens, with no output charge.
- ADK already has the pieces: `google.adk.labs.classifiers` (`BaseClassifier`, `Choice` / `Binary` / `Score` questions) and a `ClassifierNode` that drops into the Workflow graph in place of the `classify` LLM call. ADK ships an OpenAI Decisions classifier there, but no Gemini one yet.
- `affected_service` and `owner_team` aren't decisions; they keep coming from the project config. RCA stays on a text model, because it has to write explanations.

### Why not now (checked 2026-11-29)

1. **AI Studio only.** The Decisions API is served through Google AI Studio (Gemini Developer API, `v1beta`) with an API key; Vertex AI support is announced as "coming soon". AI Studio is **billed separately** from Vertex: paid use is a prepaid, Gemini-only balance, and GCP welcome credits explicitly don't cover "Gemini API in AI Studio". So it wouldn't run on this project's GCP credits. The free tier is rate-limited, and its inputs may be used to improve Google products, which isn't acceptable for real incident data.
2. **SDK conflict.** The SDK's `client.decisions` needs `google-genai >= 3.2`, but `google-adk` 2.15.1 (the latest at the time) requires `google-genai < 3`.

### Switch-over (when Vertex support and an ADK release allowing `google-genai` 3.x are both available)

1. Upgrade `google-adk` / `google-genai`, and re-run the full test suite.
2. Add a `GeminiDecisionsClassifier` (`BaseClassifier`) and use it from the `classify` node, or swap the node for a `ClassifierNode`. Questions:
   - Choice: incident family;
   - Binary: in scope;
   - Choice: severity.

   Map the answers onto `TriageResult`, with `confidence` = probability of the chosen family × probability of in scope.
3. Put it behind a setting (e.g. `TRIAGE_BACKEND=decisions | llm`), with Hydrogen as the fallback when the call fails, the same pattern as today's rule-based fallback.
4. Use `triage_profile` in `global_policies.yaml` to select the triage model, rename the audit actor to `classify-agent`, and remove the `Profile:` line from the prompt.
5. Compare against Hydrogen on the triage eval set (`backend/eval/triage`, `adk eval`), then record a new baseline in `backend/eval/baselines/`. Switch the default only if it scores at least as well.

**Second candidate (added with remedy types):** the `remedy_agent` (`GeminiAgentSuite.build_remedy_agent()`) picks one remedy from the project's catalog (`code_fix_pr`, `force_success`, `rerun_job`, `close_no_action`). That's a single Choice question, so it can move to `gemini-decision-1` the same way, and the 0.8 threshold for skipping the War Room becomes a calibrated probability.

**Later candidate:** the War Room's keyword intent rules (audit check / send email / barge-in / show on screen) could become Binary questions on the same model. That would be sturdier across Hinglish, Manglish and Tanglish than whole-word regexes.

## Open items to verify during implementation

- ~~The exact resume payload shape `approval_gate` receives in `ctx.resume_inputs`, and the `App.resumability_config` fields.~~ Resolved in Phase 3: a dict keyed by interrupt id; `ResumabilityConfig(is_resumable=True)`.
- ~~How `FunctionNode` emits a route from a plain return value versus `Event(route=...)`.~~ Resolved: return or yield `Event(route=...)`; a plain return value becomes the node's output.
- ~~Whether `require_confirmation` adds value on top of the `RequestInput` gate or duplicates it.~~ Decided: it would duplicate the gate; not used.
- Session-resumption token handling and its interaction with the existing reconnect cooldown, for `run_live` with Vertex (ADC).
- The ADK version pin (`google-adk==2.15.*`): `workflow` is new in 2.x and its API may change.
