"""
Gemini Live voice link for one War Room WebSocket, running on Google ADK's ``Runner.run_live``.

Phase 1 of the ADK 2.0 migration (docs/ADK2_MIGRATION_DESIGN.md, D5). What ADK now does for us:

- **Session resumption.** ``RunConfig.session_resumption`` (transparent) makes ADK keep the latest
  resumption handle from Gemini and, when the connection drops (e.g. 1011 "keepalive ping timeout"),
  reconnect with it inside ``run_live``. The conversation continues on the *same* Gemini session;
  the War Room doesn't even see the drop.
- **Context window compression.** Long calls stay within the model's context window.
- **Tool calling.** ``query_audit_table``, ``show_on_screen`` and ``send_rca_email`` are ADK
  ``FunctionTool``s. ADK runs them and returns the results to the model.
- **Model Armor on live traffic.** The agent's ``before_model_callback`` screens typed text and the
  user's *spoken* words (finished input transcriptions) before the model acts on them.
- **Per-model region.** ``Gemini(client_kwargs={"location": GCP_LIVE_LOCATION, ...})`` pins the Live
  model to its own region without a global ``GOOGLE_CLOUD_LOCATION`` switch.

- **Live options (with a safe fallback).** Affective dialog, proactive audio (the model may stay quiet on
  chatter between humans in a shared room) and tuned voice activity detection. If the model rejects
  them at connect, the link reconnects once with the basic config and reports ``features``.
- **Screen frames.** ``send_video`` forwards JPEG frames of a shared screen as realtime video input.

- **Response watchdog.** When the model owes an answer (after ``speak`` or a tool result) and sends
  nothing for ``STALL_SEC``, the link tells the room, starts a fresh run on the same ADK session and
  asks again (at most ``MAX_STALL_RECOVERIES`` times). Seen in practice: the Live service dropped the
  socket without a close frame right after a tool result, and ADK's transparent reconnect then hung.
  Turn-taking from the microphone is not watched: with proactive audio the model may rightly stay quiet.

What this wrapper still does: if ADK gives up (no resumption handle yet, or max attempts reached), the
browser is told voice is down and a fresh ``run_live`` starts on the next spoken/typed turn (5 s
cooldown, max 5). The fresh run reuses the same ADK session, so the transcript history is replayed.
"""
import asyncio
import base64
import logging
import time
import uuid
from typing import Any, Awaitable, Callable

from app.config import Settings

logger = logging.getLogger(__name__)

SendJson = Callable[[dict[str, Any]], Awaitable[None]]
ToolHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
TranscriptHandler = Callable[[str, str], Awaitable[None]]
ModelFactory = Callable[[], Any]

RECONNECT_COOLDOWN_SEC = 5.0
# The model owes an answer (after speak() or a tool result) but has sent nothing for this long: recover.
STALL_SEC = 20.0
STALL_CHECK_SEC = 2.0
MAX_STALL_RECOVERIES = 3
MAX_RECONNECTS = 5
# How long connect() waits to see whether the live run fails straight away (bad credentials, unknown
# model, no network). A run that is still alive after this is treated as connected.
CONNECT_PROBE_SEC = 1.5

APP_NAME = "incidentops-war-room"
USER_ID = "war-room"
BLOCKED_MESSAGE = "That message was blocked by Model Armor and was not sent to the assistant."


def _model_armor_callback(armor: Any) -> Callable[..., Any]:
    """before_model_callback for live traffic: blocks prompt injection, redacts secrets in place."""
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    def before_model(callback_context: Any, llm_request: Any) -> Any:
        for content in llm_request.contents or []:
            if getattr(content, "role", None) not in (None, "user"):
                continue
            for part in content.parts or []:
                if getattr(part, "function_response", None) is not None or not getattr(part, "text", None):
                    continue
                verdict = armor.inspect_and_sanitize(part.text)
                if not verdict.allowed:
                    logger.warning("Model Armor blocked live input: %s", verdict.flags)
                    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=BLOCKED_MESSAGE)]))
                part.text = verdict.sanitized_text
        return None

    return before_model


def war_room_tools(on_tool_call: ToolHandler | None, label: str = "war-room") -> list[Any]:
    """The War Room's ADK function tools. Each one forwards to ``on_tool_call(name, args)``."""
    if not on_tool_call:
        return []

    async def handler(name: str, args: dict[str, Any]) -> dict:
        # A tool failure (e.g. an action refused in the incident's current state) must go back to the
        # model as a result it can explain, not end the whole live run.
        try:
            return await on_tool_call(name, args)
        except Exception as exc:
            logger.warning("Live tool %s failed for %s: %s", name, label, exc)
            return {"error": str(exc)}

    async def query_audit_table(reason: str = "") -> dict:
        """Run the project's pre-configured read-only SELECT audit query (e.g. BATCH_RUN_AUDIT or
        ETL_PIPELINE_AUDIT), update the RCA hypotheses, and show the returned row on the shared screen.

        Args:
            reason: Why the SRE asked for this check.
        """
        return await handler("query_audit_table", {"reason": reason})

    async def show_on_screen(panel: str) -> dict:
        """Switch the shared screen visible to everyone in the War Room.

        Args:
            panel: One of overview, logs, db_audit, diff_preview, rollback.
        """
        return await handler("show_on_screen", {"panel": panel})

    async def send_rca_email(notes: str = "") -> dict:
        """Build the remediation proposal, run its dry-run check, and email the approval report.
        Only call this after the SRE confirms the diagnosis. It does NOT apply any fix: a human must
        still approve the proposal.

        Args:
            notes: Short summary of what the SRE confirmed.
        """
        return await handler("send_rca_email", {"notes": notes})

    async def propose_remedy(remedy: str, reason: str = "") -> dict:
        """Propose a specific way to resolve the incident instead of a code fix, for example after an
        environmental failure. Use the remedy name the SRE asked for, from the project's remedies listed in your
        instructions (typically force_success, rerun_job, close_no_action or code_fix_pr). Nothing changes until
        a human approves the proposal; force_success runs a pre-check against the audit table first.

        Args:
            remedy: The remedy name, e.g. force_success.
            reason: Why the SRE chose it, in a few words.
        """
        return await handler("propose_remedy", {"remedy": remedy, "reason": reason})

    async def query_data(sql: str, reason: str = "") -> dict:
        """Run ONE read-only SELECT against the project's application database (the tables listed under
        "Data sources" in your instructions) to answer a question about the data, e.g. duplicates, counts,
        totals by branch, what changed versus previous days. The result is shown on everyone's screen.
        Use only the listed tables, never masked columns; prefer aggregates and add LIMIT 20. Writes are refused.

        Args:
            sql: One SELECT statement.
            reason: The question it answers, in a few words (shown as the screen title).
        """
        return await handler("query_data", {"sql": sql, "reason": reason})

    async def propose_reassignment(reason: str, project_id: str = "", assignment_group: str = "") -> dict:
        """Suggest moving this incident to another project (a project id from your instructions) and/or another
        ServiceNow assignment group, when it isn't this team's to fix. Nothing moves until a person approves.

        Args:
            reason: Why it belongs elsewhere, in one sentence.
            project_id: The project that should own it, if it's one of the configured projects.
            assignment_group: The ServiceNow assignment group to hand the ticket to, if another team.
        """
        return await handler("propose_reassignment",
                             {"reason": reason, "project_id": project_id, "assignment_group": assignment_group})

    return [query_audit_table, show_on_screen, send_rca_email, propose_remedy, query_data, propose_reassignment]


def build_war_room_agent(
    model: Any,
    instruction: Callable[[], str],
    on_tool_call: ToolHandler | None = None,
    armor: Any = None,
    label: str = "war-room",
) -> Any:
    """The War Room assistant as an ADK LlmAgent. Used by the live voice link (run_live) and by the
    ADK eval harness (run_async), so both exercise the same instruction, tools and guardrail."""
    from google.adk.agents import LlmAgent

    return LlmAgent(
        name="war_room_voice",
        model=model,
        # A callable instruction is re-read on every (re)connect, so it carries the latest diagnosis.
        # It also bypasses ADK's {state} templating, which would choke on braces in log snippets.
        instruction=lambda _ctx: instruction(),
        tools=war_room_tools(on_tool_call, label),
        before_model_callback=_model_armor_callback(armor) if armor is not None else None,
    )


class LiveVoiceLink:
    def __init__(
        self,
        settings: Settings,
        system_instruction: Callable[[], str],
        send_json: SendJson,
        label: str,
        on_tool_call: ToolHandler | None = None,
        on_transcript: TranscriptHandler | None = None,
        armor: Any = None,
        model_factory: ModelFactory | None = None,
        session_service: Any = None,
    ):
        self.settings = settings
        self._system_instruction = system_instruction
        self._send_json = send_json
        self._label = label
        self._on_tool_call = on_tool_call
        self._on_transcript = on_transcript
        self._armor = armor
        self._model_factory = model_factory
        self._session_service = session_service
        self._session_id = f"{label}-{uuid.uuid4().hex[:8]}"
        self._runner = None
        self._queue = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._last_attempt = 0.0
        self._reconnects = 0
        self._closed = False
        self._probing = False
        self._in_buf = ""
        self._out_buf = ""
        # Whether the model turn now being spoken is kept out of the transcript (e.g. the opening greeting).
        # A turn sent while the model is still talking interrupts it; its flag waits in _pending_skip until
        # the interrupted turn has ended, so the rest of a skipped greeting never leaks into the transcript.
        self._skip_next_out_transcript = False
        self._turn_active = False
        self._pending_skip: bool | None = None
        # Optional Live features; switched off for good if the model rejects them at connect.
        self._advanced = self._advanced_requested()
        self.fallback_used = False
        # Response watchdog state: since when an answer is owed, and what to re-ask if it never comes.
        self._awaiting_since: float | None = None
        self._pending_prompt: str | None = None
        self._watchdog: asyncio.Task | None = None
        self.stall_recoveries = 0
        self._gave_up = False

    @property
    def enabled(self) -> bool:
        return self.settings.gemini_mode.lower() in {"live", "adc"} or self._model_factory is not None

    def _advanced_requested(self) -> bool:
        st = self.settings
        return bool(
            st.gemini_live_affective_dialog or st.gemini_live_proactive_audio
            or st.gemini_live_vad_start_sensitivity or st.gemini_live_vad_end_sensitivity
            or st.gemini_live_vad_silence_ms
        )

    @property
    def features(self) -> dict[str, Any]:
        """Which optional Live features this link actually runs with (for the UI and the smoke test)."""
        st, on = self.settings, self._advanced
        return {
            "affective_dialog": bool(on and st.gemini_live_affective_dialog),
            "proactive_audio": bool(on and st.gemini_live_proactive_audio),
            "tuned_vad": bool(on and (st.gemini_live_vad_start_sensitivity or st.gemini_live_vad_end_sensitivity
                                      or st.gemini_live_vad_silence_ms)),
            "screen_input": True,
            "fallback_used": self.fallback_used,
        }

    @property
    def connected(self) -> bool:
        return self._task is not None and not self._task.done()

    # ------------------------------------------------------------------ ADK wiring

    def _build_model(self) -> Any:
        if self._model_factory is not None:
            return self._model_factory()
        from google.adk.models import Gemini

        if self.settings.gemini_mode.lower() == "adc" or not self.settings.gemini_api_key:
            client_kwargs = {
                "enterprise": True,
                "project": self.settings.gcp_project_id,
                "location": self.settings.gcp_live_location,
            }
        else:
            client_kwargs = {"api_key": self.settings.gemini_api_key}
        return Gemini(model=self.settings.gemini_live_model, client_kwargs=client_kwargs)

    def _build_runner(self) -> Any:
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService

        agent = build_war_room_agent(
            model=self._build_model(),
            instruction=self._system_instruction,
            on_tool_call=self._tool_and_watch if self._on_tool_call else None,
            armor=self._armor,
            label=self._label,
        )
        if self._session_service is None:
            self._session_service = InMemorySessionService()
        return Runner(app_name=APP_NAME, agent=agent, session_service=self._session_service)

    def _advanced_options(self) -> dict[str, Any]:
        from google.genai import types

        st = self.settings
        opts: dict[str, Any] = {}
        if st.gemini_live_affective_dialog:
            opts["enable_affective_dialog"] = True
        if st.gemini_live_proactive_audio:
            opts["proactivity"] = types.ProactivityConfig(proactive_audio=True)
        vad: dict[str, Any] = {}
        start = (st.gemini_live_vad_start_sensitivity or "").strip().upper()
        end = (st.gemini_live_vad_end_sensitivity or "").strip().upper()
        if start in {"LOW", "HIGH"}:
            vad["start_of_speech_sensitivity"] = getattr(types.StartSensitivity, f"START_SENSITIVITY_{start}")
        if end in {"LOW", "HIGH"}:
            vad["end_of_speech_sensitivity"] = getattr(types.EndSensitivity, f"END_SENSITIVITY_{end}")
        if st.gemini_live_vad_silence_ms > 0:
            vad["silence_duration_ms"] = int(st.gemini_live_vad_silence_ms)
        if vad:
            opts["realtime_input_config"] = types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(**vad)
            )
        return opts

    def _run_config(self) -> Any:
        from google.adk.agents import RunConfig
        from google.genai import types

        return RunConfig(
            **(self._advanced_options() if self._advanced else {}),
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.settings.gemini_live_voice)
                )
            ),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            session_resumption=types.SessionResumptionConfig(transparent=True),
            context_window_compression=types.ContextWindowCompressionConfig(
                sliding_window=types.SlidingWindow(),
            ),
        )

    # ------------------------------------------------------------------ lifecycle

    async def connect(self) -> bool:
        """Start a live run. Returns True if it is still alive after a short probe; never raises.

        If the optional Live features are on and the run fails straight away, it retries once with the
        basic config (some Live models reject affective dialog / proactive audio)."""
        if not self.enabled or self._closed:
            return False
        ok = await self._connect_once()
        if not ok and self._advanced and not self._closed:
            logger.warning(
                "Gemini Live rejected the optional features for %s; retrying with the basic config", self._label
            )
            self._advanced = False
            self.fallback_used = True
            ok = await self._connect_once()
        return ok

    async def _connect_once(self) -> bool:
        async with self._lock:
            if self.connected:
                return True
            self._last_attempt = time.monotonic()
            try:
                from google.adk.agents import LiveRequestQueue

                if self._runner is None:
                    self._runner = self._build_runner()
                    await self._session_service.create_session(
                        app_name=APP_NAME, user_id=USER_ID, session_id=self._session_id
                    )
                self._queue = LiveRequestQueue()
                self._in_buf = self._out_buf = ""
                self._turn_active = False
                self._pending_skip = None
                self._probing = True
                self._task = asyncio.create_task(self._consume(self._queue))
                done, _ = await asyncio.wait({self._task}, timeout=CONNECT_PROBE_SEC)
            except Exception:
                logger.exception("Could not start ADK live run for %s", self._label)
                self._probing = False
                await self._teardown()
                return False
            self._probing = False
            if done:
                await self._teardown()
                return False
            return True

    async def close(self) -> None:
        self._closed = True
        if self._watchdog is not None:
            self._watchdog.cancel()
        await self._teardown()

    # ------------------------------------------------------------------ response watchdog

    async def _tool_and_watch(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run the War Room tool; after it returns, the model owes the room an answer about the result."""
        try:
            return await self._on_tool_call(name, args)
        finally:
            self._expect_answer(f"Please continue: explain the result of your last `{name}` call to the room.")

    def _expect_answer(self, retry_prompt: str) -> None:
        self._awaiting_since = time.monotonic()
        self._pending_prompt = retry_prompt
        if self._watchdog is None or self._watchdog.done():
            self._watchdog = asyncio.create_task(self._watch())

    def _answered(self) -> None:
        self._awaiting_since = None
        self._pending_prompt = None

    async def _watch(self) -> None:
        while not self._closed:
            await asyncio.sleep(STALL_CHECK_SEC)
            since = self._awaiting_since
            if since is None or time.monotonic() - since < STALL_SEC:
                continue
            prompt = self._pending_prompt
            self._answered()
            if self.stall_recoveries >= MAX_STALL_RECOVERIES or not prompt:
                if not self._gave_up:  # tell the room once, not on every late answer
                    self._gave_up = True
                    await self._safe_send({"type": "live_unavailable",
                                           "message": "The assistant stopped responding. Typing still works."})
                continue
            self.stall_recoveries += 1
            logger.warning("Gemini Live for %s sent nothing for %.0fs; reconnecting and asking again",
                           self._label, STALL_SEC)
            await self._safe_send({"type": "live_stalled",
                                   "message": "The assistant went quiet; reconnecting and asking again…"})
            await self._teardown()
            self._last_attempt = 0.0  # a stall recovery skips the reconnect cooldown
            if await self.connect():
                await self._safe_send({"type": "live_reconnected", "message": "Live voice reconnected."})
                await self.speak(prompt)

    async def _teardown(self) -> None:
        queue, self._queue = self._queue, None
        task, self._task = self._task, None
        if queue is not None:
            try:
                queue.close()
            except Exception:
                pass
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def _on_disconnect(self, reason: str) -> None:
        logger.warning("Gemini Live link for %s dropped: %s", self._label, reason)
        self._queue = None
        self._task = None
        await self._safe_send({
            "type": "live_unavailable",
            "message": "Live voice connection dropped. Reconnecting when you speak again; typing still works.",
        })

    async def _ensure_connected(self) -> bool:
        if self.connected:
            return True
        if self._closed or self._reconnects >= MAX_RECONNECTS:
            return False
        if time.monotonic() - self._last_attempt < RECONNECT_COOLDOWN_SEC:
            return False
        self._reconnects += 1
        ok = await self.connect()
        if ok:
            await self._safe_send({"type": "live_reconnected", "message": "Live voice reconnected."})
        return ok

    # ------------------------------------------------------------------ traffic

    async def send_audio(self, pcm_bytes: bytes) -> None:
        if not await self._ensure_connected():
            return
        from google.genai import types
        self._queue.send_realtime(types.Blob(data=pcm_bytes, mime_type="audio/pcm;rate=16000"))

    async def send_video(self, frame: bytes, mime_type: str = "image/jpeg") -> bool:
        """Forward one frame of a shared screen as realtime video input. Frames never trigger a
        reconnect (they arrive every second); returns False when the link is down."""
        if not self.connected or not frame:
            return False
        from google.genai import types
        self._queue.send_realtime(types.Blob(data=frame, mime_type=mime_type))
        return True

    async def send_activity_end(self) -> None:
        """The mic stopped. With server-side voice activity detection the right signal is
        audio_stream_end (flush buffered audio), not activity_end (client-side VAD only)."""
        if self.connected:
            self._queue.send_audio_stream_end()

    async def speak(self, text: str, record_transcript: bool = True) -> bool:
        """Send a text turn to the model. Returns False if the Live session is down and could not reconnect."""
        if not await self._ensure_connected():
            return False
        from google.genai import types
        if self._turn_active:
            self._pending_skip = not record_transcript  # applies once the interrupted turn has ended
        else:
            self._skip_next_out_transcript = not record_transcript
        self._queue.send_content(types.Content(role="user", parts=[types.Part(text=text)]))
        self._expect_answer(text)
        return True

    # ------------------------------------------------------------------ events

    @property
    def human_speaking(self) -> bool:
        """A participant is mid-utterance (their speech is being transcribed and the turn hasn't ended)."""
        return bool(self._in_buf)

    def _end_turn(self) -> None:
        """The model turn ended (finished or interrupted): the next turn uses the flag its own request set."""
        self._turn_active = False
        self._skip_next_out_transcript = bool(self._pending_skip)
        self._pending_skip = None

    @staticmethod
    def _merge(buffer: str, final_text: str) -> str:
        """Combine streamed transcript chunks with the finished transcript, without duplicating."""
        final_text = final_text or ""
        if not buffer:
            return final_text
        if final_text and final_text.strip().startswith(buffer.strip()):
            return final_text
        return buffer + final_text

    async def _emit_transcript(self, speaker: str, text: str) -> None:
        text = text.strip()
        if not text or not self._on_transcript:
            return
        if speaker == "bot" and self._skip_next_out_transcript:
            return
        await self._on_transcript(speaker, text)

    async def _handle_event(self, event: Any) -> None:
        # Any real output means the model is answering. (turn_complete alone does not count: Live sends one
        # right after a function call, before the tool result is even back.)
        content = getattr(event, "content", None)
        has_output = (
            getattr(getattr(event, "output_transcription", None), "text", None)
            or any(getattr(p, "inline_data", None) is not None or getattr(p, "function_call", None) is not None
                   or getattr(p, "text", None) for p in (content.parts if content and content.parts else []))
        )
        if has_output:
            self._answered()
            # A real answer means the link is healthy again: allow future recoveries, and say so once
            # if the room had been told the assistant stopped responding.
            self.stall_recoveries = 0
            if self._gave_up:
                self._gave_up = False
                await self._safe_send({"type": "live_reconnected", "message": "The assistant is responding again."})
        if has_output and not getattr(event, "interrupted", False):
            self._turn_active = True
        if getattr(event, "interrupted", False):
            await self._safe_send({"type": "tts_cancelled", "reason": "gemini_vad_barge_in"})
            # What was said of the cut-off turn is still a turn (unless it was a skipped one, e.g. the greeting).
            pending_out, self._out_buf = self._out_buf, ""
            await self._emit_transcript("bot", pending_out)
            self._end_turn()

        in_tr = getattr(event, "input_transcription", None)
        if in_tr is not None:
            if in_tr.finished:
                full = self._merge(self._in_buf, in_tr.text or "")
                self._in_buf = ""
                await self._safe_send({"type": "live_transcript_delta", "speaker": "sre", "text": full})
                await self._emit_transcript("sre", full)
            elif in_tr.text:
                self._in_buf += in_tr.text
                await self._safe_send({"type": "live_transcript_delta", "speaker": "sre", "text": self._in_buf})

        out_tr = getattr(event, "output_transcription", None)
        if out_tr is not None and not self._skip_next_out_transcript:
            if out_tr.finished:
                full = self._merge(self._out_buf, out_tr.text or "")
                self._out_buf = ""
                await self._safe_send({"type": "live_transcript_delta", "speaker": "bot", "text": full})
                await self._emit_transcript("bot", full)
            elif out_tr.text:
                self._out_buf += out_tr.text
                await self._safe_send({"type": "live_transcript_delta", "speaker": "bot", "text": self._out_buf})

        content = getattr(event, "content", None)
        for part in (content.parts if content and content.parts else []):
            inline = getattr(part, "inline_data", None)
            if inline is not None and getattr(inline, "data", None):
                await self._safe_send({
                    "type": "audio_chunk",
                    "data": base64.b64encode(inline.data).decode("ascii"),
                    "sample_rate": 24000,
                })
            elif getattr(part, "text", None) == BLOCKED_MESSAGE:
                await self._safe_send({"type": "error", "message": BLOCKED_MESSAGE})

        if getattr(event, "turn_complete", False):
            # Fallback flush in case a turn ended without a "finished" transcription.
            pending_in, pending_out = self._in_buf, self._out_buf
            self._in_buf = self._out_buf = ""
            await self._emit_transcript("sre", pending_in)
            await self._emit_transcript("bot", pending_out)
            self._end_turn()
            await self._safe_send({"type": "turn_complete"})

    async def _consume(self, queue: Any) -> None:
        try:
            async for event in self._runner.run_live(
                user_id=USER_ID,
                session_id=self._session_id,
                live_request_queue=queue,
                run_config=self._run_config(),
            ):
                await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._probing:
                logger.exception("Gemini Live connect failed for %s", self._label)
                return
            if queue is self._queue:
                await self._on_disconnect(f"{type(exc).__name__}: {exc}")
            return
        # run_live ended on its own: either we closed the queue, or Gemini ended the session cleanly.
        if queue is self._queue and not self._closed and not self._probing:
            await self._on_disconnect("live session ended")

    async def _safe_send(self, payload: dict[str, Any]) -> None:
        try:
            await self._send_json(payload)
        except Exception:
            pass  # browser side already gone; the WebSocket handler will clean up
