"""
Shared War Room: one Gemini Live session per incident, any number of participants.

Before this, every browser tab that opened the War Room got its own private Live session, so two SREs on
the same incident could not hear each other's conversation with the assistant. Now:

- **One room per incident.** The first participant to join opens the room and its Live session; the room
  (and its Live session) closes when the last one leaves.
- **Everyone hears and sees the same thing.** The assistant's audio, live transcripts, tool results,
  screen panels and incident updates are broadcast to all participants. Spoken input is attributed to
  the participant whose microphone sent it.
- **Duplex screen share.** One participant at a time can share their screen. Frames (JPEG, ~1 fps) go to
  Gemini Live as video input, so the assistant can see it, and to the other participants. In the other
  direction the assistant "shares its screen" with the ``show_on_screen`` tool and explains the panel.
- **The assistant speaks first.** It greets the room, welcomes people who join, and announces workflow
  events that happen outside the room (an approval from the dashboard or email link, a blocked
  pre-check, a remedy change) via a listener on the workflow's audit trail.
- **Room-wide language.** Changing the language changes it for the whole room.
- **Join before the diagnosis is done.** The analysis holds the incident's lock for its whole run, so while
  it runs the room never waits on it: what people say is saved in the background (in order) once it ends,
  and the assistant's tools answer "still running" at once. The finding is announced the moment it lands.
"""
import asyncio
import base64
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from app.agents.live_voice import LiveVoiceLink
from app.agents.voice_war_room import (
    NARRATED_ACTIONS,
    PRIORITY_ACTIONS,
    diagnosis_running,
    language_label,
    narrate_event,
)
from app.models import InvalidStateError

logger = logging.getLogger(__name__)

SendJson = Callable[[dict[str, Any]], Awaitable[None]]

MAX_FRAME_BYTES = 400_000  # one downscaled JPEG frame
MIN_FRAME_INTERVAL_SEC = 0.4  # at most ~2.5 frames/s per room reach Gemini
PRIORITY_WAIT_FOR_SPEAKER_SEC = 4.0  # a priority finding waits at most this long for a person to finish speaking
NARRATION_GAP_SEC = 3.0  # spoken announcements closer together than this are shown as text only
MAX_NAME_LEN = 32


def clean_name(name: str | None, fallback: str) -> str:
    """A safe display name: printable, trimmed, short."""
    text = "".join(ch for ch in (name or "") if ch.isprintable()).strip()
    return text[:MAX_NAME_LEN] or fallback


@dataclass
class Participant:
    id: str
    name: str
    send_json: SendJson
    text_only: bool = False
    joined_at: float = field(default_factory=time.time)

    def public(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "text_only": self.text_only}


class WarRoom:
    """One incident's room: its participants and its single Live session."""

    def __init__(self, hub: "WarRoomHub", incident_id: str, language: str):
        self.hub = hub
        self.incident_id = incident_id
        self.language = language
        self.participants: dict[str, Participant] = {}
        self.live: LiveVoiceLink | None = None
        self.live_ok = False
        self.screen_sharer: str | None = None
        self.share_kind = "screen"  # "screen" or "camera" (a phone's back camera pointed at a monitor or console)
        self.last_audio_from: str | None = None
        self.lock = asyncio.Lock()
        self._quiet = 0  # > 0 while the room itself is causing workflow events (no self-narration)
        self._last_frame_at = 0.0
        self._share_ack_pending = False
        self._last_spoken_narration = 0.0
        self._tasks: set[asyncio.Task] = set()
        self._writes: set[asyncio.Task] = set()  # transcript saves waiting for the diagnosis; never cancelled

    # ------------------------------------------------------------------ helpers

    def names(self) -> list[str]:
        return [p.name for p in self.participants.values()]

    def _speaker_name(self) -> str:
        p = self.participants.get(self.last_audio_from or "")
        return p.name if p else ""

    async def broadcast(self, payload: dict[str, Any], exclude: str | None = None) -> None:
        is_audio = payload.get("type") == "audio_chunk"
        for p in list(self.participants.values()):
            if p.id == exclude or (is_audio and p.text_only):
                continue
            try:
                await p.send_json(payload)
            except Exception:
                pass  # that participant's socket is gone; its handler will leave the room

    async def _from_live(self, payload: dict[str, Any]) -> None:
        """Everything the Live session emits goes to the whole room, with spoken input attributed."""
        if payload.get("type") == "live_transcript_delta" and payload.get("speaker") != "bot":
            payload = {**payload, "name": self._speaker_name()}
        await self.broadcast(payload)

    def sharer_public(self) -> dict[str, Any] | None:
        sharer = self.participants.get(self.screen_sharer or "")
        return {**sharer.public(), "kind": self.share_kind} if sharer else None

    async def presence(self, joined: str | None = None, left: str | None = None) -> None:
        await self.broadcast({
            "type": "presence",
            "participants": [p.public() for p in self.participants.values()],
            "screen_sharer": self.sharer_public(),
            "joined": joined,
            "left": left,
        })

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _diagnosing(self) -> bool:
        current = self.hub.store.get_incident(self.incident_id)
        return current is not None and diagnosis_running(current)

    def _save_later(self, coro: Any) -> None:
        """Save once the running diagnosis releases the incident (asyncio.Lock is FIFO, so order is kept)."""
        task = asyncio.create_task(coro)
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    @property
    def anyone_listening(self) -> bool:
        return any(not p.text_only for p in self.participants.values())

    async def speak(self, text: str, record_transcript: bool = False) -> None:
        if self.live is not None and self.live_ok and self.anyone_listening:
            await self.live.speak(text, record_transcript=record_transcript)

    # ------------------------------------------------------------------ Live callbacks

    def instruction(self) -> str:
        current = self.hub.store.get_incident(self.incident_id)
        return self.hub.voice_bridge.build_system_instruction(
            current,
            language_hint=self.language,
            remedies=self.hub.graph.remedy_catalog_for(current.project_id),
            participants=self.names(),
            data_sources=self.hub.graph.data.describe(self.hub.graph.registry.get_project(current.project_id)),
        )

    async def on_live_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._diagnosing():
            return {"error": "The automated diagnosis is still running, so the tools are not available yet. Tell "
                             "the room you will check as soon as the finding is announced (in a minute or so)."}
        self._quiet += 1
        try:
            updated, result = await self.hub.graph.voice_tool(self.incident_id, name, args)
        finally:
            self._quiet -= 1
        if updated is not None:
            await self.broadcast({"type": "incident_updated", "incident": self.hub.public_incident(updated)})
        return result

    async def on_transcript(self, speaker: str, text: str) -> None:
        name = "" if speaker == "bot" else self._speaker_name()
        if self._diagnosing():
            # Awaiting here would stall the Live session until the analysis ends.
            self._save_later(self._record(speaker, text, name))
            return
        await self._record(speaker, text, name)

    async def _record(self, speaker: str, text: str, name: str) -> None:
        try:
            updated = await self.hub.graph.record_spoken_transcript(
                self.incident_id, speaker, text, language_hint=self.language, speaker_name=name
            )
        except InvalidStateError:
            return  # the incident closed (e.g. approved) while someone was still talking
        except Exception as exc:
            await self.broadcast({"type": "error", "message": str(exc)})
            return
        await self.broadcast({"type": "incident_updated", "incident": self.hub.public_incident(updated)})

    # ------------------------------------------------------------------ participant actions

    async def set_mode(self, p: Participant, text_only: bool, language: str | None) -> None:
        p.text_only = text_only
        if language and language != self.language:
            self.language = language
            relocalized = await self.hub.graph.localize_briefing(self.incident_id, language)
            if relocalized is not None:
                await self.broadcast({"type": "incident_updated", "incident": self.hub.public_incident(relocalized)})
            await self.speak(
                f"[ROOM UPDATE] {p.name} switched the War Room language to {language_label(language)}. "
                f"From now on, speak only {language_label(language)}. Acknowledge in one short sentence."
            )
        # One message for the room: the language is room-wide, text_only belongs to participant_id.
        await self.broadcast({
            "type": "mode_updated",
            "language_hint": self.language,
            "by": p.name,
            "participant_id": p.id,
            "text_only": p.text_only,
        })

    async def audio_in(self, p: Participant, pcm: bytes) -> None:
        if self.live is None or not self.live.enabled or p.text_only or not pcm:
            return
        self.last_audio_from = p.id
        await self.live.send_audio(pcm)

    async def activity_end(self, p: Participant) -> None:
        if self.live is not None:
            await self.live.send_activity_end()

    async def voice_text(self, p: Participant, text: str, language: str | None, latency_ms: int) -> None:
        if language:
            self.language = language
        if self.live is not None and self.live_ok and await self._ask_live(p, text):
            return
        if self._diagnosing():
            await p.send_json({"type": "error", "message": "The diagnosis is still running; the assistant will "
                                                           "announce it here in a moment. Ask again then."})
            return
        # Offline / Live unavailable: the rule-based reply (data checks, audit check, remedy intents).
        self._quiet += 1
        try:
            updated, reply = await self.hub.graph.process_voice_turn(
                incident_id=self.incident_id,
                speaker="sre",
                text=text,
                language_hint=self.language,
                latency_ms=latency_ms,
                speaker_name=p.name,
            )
        finally:
            self._quiet -= 1
        await self.broadcast({
            "type": "bot_response",
            "bot_reply": reply.model_dump(),
            "incident": self.hub.public_incident(updated),
            "from": p.id,
        })
        await self.speak(f"Speak this update naturally in {language_label(self.language)}: {reply.text}")

    async def _ask_live(self, p: Participant, text: str) -> bool:
        """A typed War Room turn answered by Gemini Live, exactly like a spoken one: it can query the data, show
        panels and propose fixes with its tools. The turn is screened and recorded first. Returns False when
        Live can't take it (then the caller falls back to the rule-based reply)."""
        if self._diagnosing():
            clean = self.hub.graph.screen_input(text, "typed War Room turn")  # screened now, saved later
            self._save_later(self._record_typed(p, clean))
            sent = await self.live.speak(
                f"{p.name} typed in the War Room: {clean}\nAnswer in {language_label(self.language)}."
            )
            if sent:
                await p.send_json({"type": "live_thinking", "message": "Gemini Live is answering…"})
            return sent
        updated = await self.hub.graph.record_spoken_transcript(
            self.incident_id, "sre", text, language_hint=self.language, speaker_name=p.name, channel="typed"
        )
        await self.broadcast({"type": "incident_updated", "incident": self.hub.public_incident(updated)})
        sent = await self.live.speak(
            f"{p.name} typed in the War Room: {text}\nAnswer in {language_label(self.language)}. "
            "Use your tools (e.g. query_data) when the answer needs data."
        )
        if sent:
            await p.send_json({"type": "live_thinking", "message": "Gemini Live is answering…"})
        return sent

    async def _record_typed(self, p: Participant, text: str) -> None:
        try:
            updated = await self.hub.graph.record_spoken_transcript(
                self.incident_id, "sre", text, language_hint=self.language, speaker_name=p.name, channel="typed"
            )
        except Exception as exc:
            logger.warning("Could not save a typed War Room turn for %s: %s", self.incident_id, exc)
            return
        await self.broadcast({"type": "incident_updated", "incident": self.hub.public_incident(updated)})

    async def start_screen_share(self, p: Participant, kind: str = "screen") -> None:
        current = self.participants.get(self.screen_sharer or "")
        if current is not None and current.id != p.id:
            what = "camera" if self.share_kind == "camera" else "screen"
            await p.send_json({"type": "error", "message": f"{current.name} is already sharing their {what}."})
            return
        self.screen_sharer = p.id
        self.share_kind = "camera" if kind == "camera" else "screen"
        self._share_ack_pending = True
        await self.broadcast({"type": "screen_share_started", "participant": p.public(), "kind": self.share_kind})
        await self.presence()

    async def stop_screen_share(self, p: Participant, notify_model: bool = True) -> None:
        if self.screen_sharer != p.id:
            return
        what = "camera" if self.share_kind == "camera" else "screen"
        self.screen_sharer = None
        self._share_ack_pending = False
        await self.broadcast({"type": "screen_share_stopped", "participant": p.public()})
        await self.presence()
        if notify_model:
            await self.speak(f"[ROOM UPDATE] {p.name} stopped sharing their {what}. Do not describe it any more; "
                             "reply with at most a few words.")

    async def video_frame(self, p: Participant, b64: str) -> None:
        if self.screen_sharer != p.id or not b64:
            return
        now = time.monotonic()
        if now - self._last_frame_at < MIN_FRAME_INTERVAL_SEC:
            return
        try:
            frame = base64.b64decode(b64, validate=True)
        except Exception:
            return
        if len(frame) > MAX_FRAME_BYTES:
            await p.send_json({"type": "error", "message": "Screen frame too large; it was skipped."})
            return
        self._last_frame_at = now
        # The other participants see the shared screen too.
        await self.broadcast({"type": "screen_frame", "from": p.id, "name": p.name, "data": b64,
                              "kind": self.share_kind}, exclude=p.id)
        sent = self.live is not None and await self.live.send_video(frame)
        if sent and self._share_ack_pending:
            self._share_ack_pending = False
            if self.share_kind == "camera":
                await self.speak(
                    f"[ROOM UPDATE] {p.name} is pointing their phone camera at something for you (you receive it as "
                    "video, about one frame per second; it may be a monitor, console or printout, at an angle or "
                    "blurry). In one or two sentences, read out the error text, job names or timestamps you can make "
                    "out that matter for this incident; if it is too blurry to read, ask them to hold it steady closer."
                )
            else:
                await self.speak(
                    f"[ROOM UPDATE] {p.name} is now sharing their screen with you (you receive it as video, about one "
                    "frame per second). In one or two sentences, say what you see that matters for this incident."
                )

    # ------------------------------------------------------------------ narration

    def on_audit(self, stage: str, actor: str, action: str, details: dict[str, Any]) -> None:
        """Called by the workflow for every audit event of this incident (sync; must not block)."""
        if self._quiet > 0:
            return  # the room caused it (a tool call or a typed turn): the reply already covers it
        self._spawn(self._after_audit(actor, action, details))

    async def _after_audit(self, actor: str, action: str, details: dict[str, Any]) -> None:
        # Let the change that triggered the event commit before reading the incident.
        await asyncio.sleep(0)
        current = self.hub.store.get_incident(self.incident_id)
        if current is not None:
            await self.broadcast({"type": "incident_updated", "incident": self.hub.public_incident(current)})
        if action not in NARRATED_ACTIONS:
            return
        priority = action in PRIORITY_ACTIONS
        if priority and current is not None:
            details = {**details, **_finding_details(current)}
        text = narrate_event(action, actor, details)
        if not text:
            return
        await self.broadcast({"type": "announcement", "action": action, "text": text, "priority": priority})
        if priority:
            await self._interrupt_with(text)
            return
        now = time.monotonic()
        if now - self._last_spoken_narration < NARRATION_GAP_SEC:
            return
        self._last_spoken_narration = now
        await self.speak(
            f"[ROOM UPDATE] {text} Announce this to the War Room in one or two short sentences in "
            f"{language_label(self.language)}.",
            record_transcript=True,
        )

    async def _interrupt_with(self, text: str) -> None:
        """Break into the conversation with a finding: the assistant stops whatever it is saying and announces
        it now. A person who is mid-sentence gets a moment to finish first; talking over people is rude."""
        deadline = time.monotonic() + PRIORITY_WAIT_FOR_SPEAKER_SEC
        while self.live is not None and self.live.human_speaking and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        self._last_spoken_narration = time.monotonic()
        await self.speak(
            f"[PRIORITY ROOM UPDATE] {text} Interrupt what you are saying and announce this to the War Room now: "
            f"start with a short phrase that you found it, then one or two short sentences, in "
            f"{language_label(self.language)}. The diagnosis is now complete: from here on you may discuss this "
            f"root cause and propose the fix when the room asks.",
            record_transcript=True,
        )

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self.live is not None:
            await self.live.close()


def _finding_details(incident: Any) -> dict[str, Any]:
    """The diagnosis result to announce: the top hypothesis, its confidence and the recommended remedy."""
    top = incident.hypotheses[0] if getattr(incident, "hypotheses", None) else None
    out: dict[str, Any] = {}
    if top is not None:
        out["finding"] = top.title
        out["confidence"] = int(round(top.confidence * 100))
    if getattr(incident, "recommended_remedy", None):
        out["remedy"] = incident.recommended_remedy
    return out


class WarRoomHub:
    """All open War Rooms, keyed by incident id."""

    def __init__(
        self,
        *,
        settings: Any,
        graph: Any,
        store: Any,
        voice_bridge: Any,
        public_incident: Callable[[Any], dict[str, Any]],
        session_service: Any = None,
    ):
        self.settings = settings
        self.graph = graph
        self.store = store
        self.voice_bridge = voice_bridge
        self.public_incident = public_incident
        self.session_service = session_service
        self.rooms: dict[str, WarRoom] = {}
        self._lock = asyncio.Lock()
        graph.add_audit_listener(self._on_audit)

    def _on_audit(self, incident_id: str, stage: str, actor: str, action: str, details: dict[str, Any]) -> None:
        room = self.rooms.get(incident_id)
        if room is not None and room.participants:
            room.on_audit(stage, actor, action, details)

    def _new_link(self, room: WarRoom) -> LiveVoiceLink:
        return LiveVoiceLink(
            self.settings,
            room.instruction,
            room._from_live,
            label=room.incident_id,
            on_tool_call=room.on_live_tool,
            on_transcript=room.on_transcript,
            armor=self.graph.armor,
            session_service=self.session_service,
        )

    async def join(self, incident_id: str, name: str | None, language: str, send_json: SendJson) -> tuple[WarRoom, Participant]:
        async with self._lock:
            room = self.rooms.get(incident_id)
            if room is None:
                room = WarRoom(self, incident_id, language)
                self.rooms[incident_id] = room
        participant = Participant(
            id=uuid.uuid4().hex[:8],
            name=clean_name(name, f"SRE {len(room.participants) + 1}"),
            send_json=send_json,
        )
        async with room.lock:
            first = room.live is None
            room.participants[participant.id] = participant
            if first:
                # Show (and let Live speak) the opening briefing in the language the room was opened with.
                await self.graph.localize_briefing(incident_id, room.language)
                room.live = self._new_link(room)
                room.live_ok = await room.live.connect()

        inc = self.store.get_incident(incident_id)
        await send_json({
            "type": "session_ready",
            "model": self.settings.gemini_live_model,
            "live_enabled": room.live.enabled,
            "native_audio": room.live_ok,
            "live_features": room.live.features,
            "noise_filter": True,
            "language_hint": room.language,
            "incident": self.public_incident(inc),
            "you": participant.public(),
            "participants": [p.public() for p in room.participants.values()],
            "screen_sharer": room.sharer_public(),
        })
        if room.live.enabled and not room.live_ok:
            await send_json({"type": "live_unavailable", "message": "Live voice unavailable; text replies only."})
        await room.presence(joined=participant.name)

        # The assistant speaks first: a briefing for the first person, a welcome and catch-up for the rest.
        if room.live_ok:
            lang = language_label(room.language)
            if first and inc and diagnosis_running(inc):
                await room.live.speak(
                    f"Greet {participant.name} by name in {lang}, in one or two short sentences: the automated "
                    "diagnosis is still running and you will announce the finding here the moment it is ready.",
                    record_transcript=False,
                )
            elif first and inc and inc.voice_turns:
                await room.live.speak(
                    f"Greet {participant.name} by name, concisely, and speak this opening briefing naturally "
                    f"in {lang}: {inc.voice_turns[-1].text}",
                    record_transcript=False,
                )
            elif not first:
                await room.live.speak(
                    f"[ROOM UPDATE] {participant.name} just joined the War Room. Welcome them by name and give a "
                    f"two-sentence catch-up on where the investigation stands, in {lang}.",
                    record_transcript=False,
                )
        return room, participant

    async def leave(self, room: WarRoom, participant: Participant) -> None:
        if room.participants.pop(participant.id, None) is None:
            return
        if room.screen_sharer == participant.id:
            await room.stop_screen_share(participant, notify_model=bool(room.participants))
        if room.last_audio_from == participant.id:
            room.last_audio_from = None
        async with self._lock:
            empty = not room.participants
            if empty and self.rooms.get(room.incident_id) is room:
                del self.rooms[room.incident_id]
        if empty:
            await room.close()
        else:
            await room.presence(left=participant.name)

    async def close_all(self) -> None:
        async with self._lock:
            rooms, self.rooms = list(self.rooms.values()), {}
        for room in rooms:
            await room.close()
