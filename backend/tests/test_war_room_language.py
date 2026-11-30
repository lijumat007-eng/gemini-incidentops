"""The War Room answers in the language the engineer chose (English used to come back as Hinglish)."""
from conftest import recv
import pytest

from app.adk.eval_metrics import non_english_words
from app.agents.voice_war_room import LANGUAGES, VoiceWarRoomBridge, language_label, language_rule, normalize_language
from app.config import settings
from app.models import IncidentRecord


def _incident() -> IncidentRecord:
    return IncidentRecord(
        id="INC-T", idempotency_key="k", job_id="AUTOSYS_EOD_SETTLEMENT", business_date="2026-11-26",
        service_name="settlement-batch-service", title="t", description="d",
    )


def test_english_instruction_asks_for_english_only():
    text = VoiceWarRoomBridge(settings).build_system_instruction(_incident(), language_hint="en-IN")
    assert "Reply ONLY in plain English only" in text
    assert "Hinglish" not in text
    assert text.rstrip().endswith("Keep table names, job IDs, error codes and file names exactly as written.")


@pytest.mark.parametrize("hint,word", [("hi-en", "Hinglish"), ("ml-en", "Manglish"), ("ta-en", "Tanglish")])
def test_each_language_gets_its_own_rule(hint, word):
    text = VoiceWarRoomBridge(settings).build_system_instruction(_incident(), language_hint=hint)
    assert word in language_rule(hint) and word in text


def test_unknown_language_code_falls_back_to_english():
    assert normalize_language("fr-FR") == "en-IN"
    assert normalize_language(None) == "en-IN"
    assert language_label("xx") == "English"
    assert set(LANGUAGES) == {"en-IN", "hi-en", "ml-en", "ta-en"}


def test_english_template_replies_are_english(client):
    """Mock mode uses template replies; in English they must contain no Hinglish/Manglish words."""
    inc = client.post("/api/demo/trigger").json()
    out = client.post(
        f"/api/incidents/{inc['id']}/voice-turn",
        json={"text": "Stop. Check BATCH_RUN_AUDIT, then send the PR email.", "language_hint": "en-IN"},
    ).json()
    reply = out["bot_reply"]["text"]
    assert out["bot_reply"]["language_hint"] == "en-IN"
    assert "BATCH_RUN_AUDIT" in reply
    assert non_english_words(reply) == [], reply


def test_briefing_is_written_in_the_requested_language():
    bridge = VoiceWarRoomBridge(settings)
    en = bridge.initial_briefing(_incident())
    assert en.kind == "briefing" and en.language_hint == "en-IN"
    assert en.text.startswith("Hello!") and non_english_words(en.text) == []
    for hint, greeting in (("hi-en", "Namaste!"), ("ml-en", "Namaskaram!"), ("ta-en", "Vanakkam!")):
        turn = bridge.initial_briefing(_incident(), hint)
        assert turn.text.startswith(greeting) and turn.language_hint == hint


def test_war_room_shows_briefing_in_chosen_language_until_conversation_starts(client):
    inc = client.post("/api/demo/trigger").json()
    assert inc["voice_turns"][0]["kind"] == "briefing"
    assert inc["voice_turns"][0]["text"].startswith("Hello!")  # nobody has chosen a language yet: English

    with client.websocket_connect(f"/ws/voice/{inc['id']}?lang=hi-en") as ws:
        ready = recv(ws)
        assert ready["type"] == "session_ready"
        assert ready["incident"]["voice_turns"][0]["text"].startswith("Namaste!")

        ws.send_json({"type": "set_mode", "text_only": True, "language_hint": "ml-en"})
        updated = recv(ws)
        assert updated["type"] == "incident_updated"
        assert updated["incident"]["voice_turns"][0]["text"].startswith("Namaskaram!")
        assert recv(ws)["type"] == "mode_updated"

        # Once the engineer has spoken, history is never rewritten.
        ws.send_json({"type": "voice_text", "text": "What is the most likely cause?", "language_hint": "ml-en"})
        while recv(ws)["type"] != "bot_response":
            pass
        ws.send_json({"type": "set_mode", "text_only": True, "language_hint": "en-IN"})
        assert recv(ws)["type"] == "mode_updated"

    turns = client.get(f"/api/incidents/{inc['id']}").json()["voice_turns"]
    assert turns[0]["text"].startswith("Namaskaram!")
    assert sum(1 for t in turns if t["kind"] == "briefing") == 1


def test_old_hinglish_briefing_is_relocalized(client):
    """Incidents created before briefings were marked still get their opening translated."""
    import asyncio

    graph = client.app.state.graph
    inc = client.post("/api/demo/trigger").json()
    legacy = graph.store.get_incident(inc["id"])
    legacy.voice_turns[0].kind = "message"
    legacy.voice_turns[0].text = "Namaste! INC4092 (settlement-batch) active hai — old style."
    asyncio.run(graph.state.commit_state(legacy))

    updated = asyncio.run(graph.localize_briefing(inc["id"], "en-IN"))
    assert updated is not None and updated.voice_turns[0].text.startswith("Hello!")
    assert updated.voice_turns[0].kind == "briefing"


def test_hinglish_template_replies_stay_hinglish(client):
    inc = client.post("/api/demo/trigger").json()
    out = client.post(
        f"/api/incidents/{inc['id']}/voice-turn",
        json={"text": "Ruko, BATCH_RUN_AUDIT check karo", "language_hint": "hi-en"},
    ).json()
    assert non_english_words(out["bot_reply"]["text"]), "Hinglish session should get a Hinglish reply"
