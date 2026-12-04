"""
A finding worth interrupting for (the diagnosis finishing while people are in the War Room) is announced right
away: it skips the usual spacing between announcements, but lets a person who is mid-sentence finish first.
"""
import asyncio
import time
from types import SimpleNamespace as NS

from app.agents import war_room_hub
from app.agents.voice_war_room import narrate_event
from app.agents.war_room_hub import Participant, WarRoom


class FakeLive:
    def __init__(self, speaking_for: float = 0.0):
        self.spoken: list[tuple[float, str]] = []
        self._until = time.monotonic() + speaking_for

    @property
    def human_speaking(self) -> bool:
        return time.monotonic() < self._until

    async def speak(self, text, record_transcript=True):
        self.spoken.append((time.monotonic(), text))
        return True


def _room(live: FakeLive) -> tuple[WarRoom, list[dict]]:
    incident = NS(
        hypotheses=[NS(title="TXN_B02.csv was loaded twice", confidence=0.98)],
        recommended_remedy="reverse_duplicate_load",
    )
    hub = NS(store=NS(get_incident=lambda _id: incident), public_incident=lambda inc: {"id": "INC-1"})
    room = WarRoom(hub, "INC-1", "hi-en")
    sent: list[dict] = []

    async def send(payload):
        sent.append(payload)

    room.participants["a"] = Participant(id="a", name="Alex", send_json=send)
    room.live, room.live_ok = live, True
    return room, sent


def test_diagnosis_finding_is_narrated():
    text = narrate_event("initial_rca", "gemini-4-argon",
                         {"finding": "TXN_B02.csv was loaded twice", "confidence": 98, "remedy": "reverse_duplicate_load"})
    assert text == ("The diagnosis just finished: TXN_B02.csv was loaded twice (98% confidence). "
                    "Recommended fix: reverse duplicate load.")
    assert narrate_event("initial_rca", "x", {}) is None  # nothing found, nothing to announce


def test_people_can_join_while_the_diagnosis_runs():
    from app.agents.voice_war_room import diagnosis_running
    from app.models import IncidentStatus
    assert diagnosis_running(NS(status=IncidentStatus.ANALYZING))
    assert diagnosis_running(NS(status="TRIAGING"))
    assert not diagnosis_running(NS(status=IncidentStatus.VOICE_BRIDGE_ACTIVE))


def test_priority_finding_interrupts_even_right_after_another_announcement():
    live = FakeLive()
    room, sent = _room(live)
    room._last_spoken_narration = time.monotonic()  # an ordinary announcement was just spoken
    asyncio.run(room._after_audit("gemini-4-argon", "initial_rca", {"evidence_count": 3}))
    assert len(live.spoken) == 1
    assert live.spoken[0][1].startswith("[PRIORITY ROOM UPDATE] The diagnosis just finished: TXN_B02.csv")
    assert "Hinglish" in live.spoken[0][1]
    assert "diagnosis is now complete" in live.spoken[0][1]  # lifts the "still running" note it joined with
    ann = [m for m in sent if m["type"] == "announcement"]
    assert ann and ann[0]["priority"] is True


def test_priority_finding_waits_for_a_person_to_finish_speaking(monkeypatch):
    monkeypatch.setattr(war_room_hub, "PRIORITY_WAIT_FOR_SPEAKER_SEC", 2.0)
    live = FakeLive(speaking_for=0.6)
    room, _ = _room(live)
    start = time.monotonic()
    asyncio.run(room._after_audit("gemini-4-argon", "initial_rca", {}))
    waited = live.spoken[0][0] - start
    assert 0.5 <= waited < 1.5, waited


def test_priority_finding_does_not_wait_forever(monkeypatch):
    monkeypatch.setattr(war_room_hub, "PRIORITY_WAIT_FOR_SPEAKER_SEC", 0.5)
    live = FakeLive(speaking_for=10.0)
    room, _ = _room(live)
    start = time.monotonic()
    asyncio.run(room._after_audit("gemini-4-argon", "initial_rca", {}))
    assert live.spoken and live.spoken[0][0] - start < 1.5


def test_room_does_not_wait_for_a_running_diagnosis():
    """The analysis holds the incident's lock for its whole run: the room must not stall on it. Speech is saved
    in order once the analysis ends, and tools answer "still running" straight away."""
    async def scenario():
        incident = NS(status="ANALYZING", hypotheses=[], recommended_remedy=None)
        analysis_done = asyncio.Event()
        saved: list[str] = []

        async def record_spoken_transcript(_id, speaker, text, **_kw):
            await analysis_done.wait()  # stands in for the incident lock held by the analysis
            saved.append(text)
            return incident

        async def voice_tool(*_a):
            raise AssertionError("tools must not run (and wait) while the diagnosis runs")

        hub = NS(store=NS(get_incident=lambda _id: incident), public_incident=lambda inc: {"id": "INC-1"},
                 graph=NS(record_spoken_transcript=record_spoken_transcript, voice_tool=voice_tool))
        room = WarRoom(hub, "INC-1", "en-IN")

        await asyncio.wait_for(room.on_transcript("sre", "first"), 1)
        await asyncio.wait_for(room.on_transcript("bot", "second"), 1)
        result = await asyncio.wait_for(room.on_live_tool("query_audit_table", {}), 1)
        assert "still running" in result["error"]
        assert saved == []

        analysis_done.set()
        await asyncio.gather(*room._writes)
        assert saved == ["first", "second"]

    asyncio.run(scenario())
