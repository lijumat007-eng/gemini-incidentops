"""
The shared War Room: one Gemini Live session per incident, several participants, screen frames to Gemini,
announcements of workflow events, and the optional Live features with their fallback.

Uses the scripted fake Live model from test_live_voice_resilience, so it runs offline.
"""
import base64

import test_live_voice_resilience as lv
from conftest import recv, token_from_outbox
from test_live_voice_resilience import _recv_until, _wait_for, live_client  # noqa: F401 (fixture)


def _turns(client, incident_id):
    return client.get(f"/api/incidents/{incident_id}").json()["voice_turns"]


def test_two_participants_share_one_live_session(live_client):
    inc = live_client.post("/api/demo/trigger").json()
    with live_client.websocket_connect(f"/ws/voice/{inc['id']}?lang=en-IN&name=Anna") as anna:
        ready_a = recv(anna)
        assert ready_a["native_audio"] is True and ready_a["you"]["name"] == "Anna"
        with live_client.websocket_connect(f"/ws/voice/{inc['id']}?lang=hi-en&name=Liju") as liju:
            ready_b = recv(liju)
            assert lv.STATE["connects"] == 1  # the second person joins the same Live session
            assert [p["name"] for p in ready_b["participants"]] == ["Anna", "Liju"]
            assert ready_b["language_hint"] == "en-IN"  # the room's language, not the joiner's
            # Anna sees Liju arrive, and the assistant welcomes them on its own.
            joined = recv(anna, skip=set())
            while joined["type"] != "presence" or joined.get("joined") != "Liju":
                joined = recv(anna, skip=set())
            assert len(joined["participants"]) == 2
            _wait_for(lambda: any("Liju just joined" in t for t in lv.STATE["spoken"]))

            # Anna types; the question goes to the shared Live session, and both see it in the transcript.
            anna.send_json({"type": "voice_text", "text": "What is the most likely cause?"})
            _recv_until(anna, "live_thinking", limit=40)
            upd = _recv_until(liju, "incident_updated", limit=40)
            while not any(t.get("speaker_name") == "Anna" for t in upd["incident"]["voice_turns"]):
                upd = _recv_until(liju, "incident_updated", limit=40)
            _wait_for(lambda: any("Anna typed in the War Room" in t for t in lv.STATE["spoken"]))

    turns = _turns(live_client, inc["id"])
    assert any(t["speaker_name"] == "Anna" and "most likely cause" in t["text"] for t in turns)


def test_spoken_words_are_attributed_to_the_participant_who_spoke(live_client):
    from google.adk.models.llm_response import LlmResponse
    from google.genai import types

    inc = live_client.post("/api/demo/trigger").json()
    with live_client.websocket_connect(f"/ws/voice/{inc['id']}?name=Anna") as anna:
        recv(anna)
        with live_client.websocket_connect(f"/ws/voice/{inc['id']}?name=Liju") as liju:
            recv(liju)
            liju.send_json({"type": "audio_in", "data": "AAAA"})
            _wait_for(lambda: lv.STATE["audio_chunks"] >= 1)
            lv._push(LlmResponse(input_transcription=types.Transcription(text="Did the job finish?", finished=True)))
            delta = _recv_until(anna, "live_transcript_delta", limit=40)
            assert delta["name"] == "Liju"
            _wait_for(lambda: any(t["speaker_name"] == "Liju" for t in _turns(live_client, inc["id"])))


def test_screen_share_reaches_gemini_and_the_room(live_client):
    inc = live_client.post("/api/demo/trigger").json()
    frame = base64.b64encode(b"\xff\xd8\xff fake jpeg frame").decode()
    with live_client.websocket_connect(f"/ws/voice/{inc['id']}?name=Anna") as anna:
        recv(anna)
        with live_client.websocket_connect(f"/ws/voice/{inc['id']}?name=Liju") as liju:
            recv(liju)
            anna.send_json({"type": "screen_share_start"})
            assert _recv_until(liju, "screen_share_started", limit=40)["participant"]["name"] == "Anna"

            anna.send_json({"type": "video_frame", "data": frame})
            shown = _recv_until(liju, "screen_frame", limit=40)
            assert shown["name"] == "Anna" and shown["data"] == frame
            _wait_for(lambda: "image/jpeg" in lv.STATE["blobs"])
            # After the first frame, the assistant is asked to say what it sees.
            _wait_for(lambda: any("sharing their screen" in t for t in lv.STATE["spoken"]))

            # Only one sharer at a time.
            liju.send_json({"type": "screen_share_start"})
            assert "already sharing" in _recv_until(liju, "error", limit=40)["message"]

            # Frames from someone who isn't sharing are ignored.
            before = lv.STATE["blobs"].count("image/jpeg")
            liju.send_json({"type": "video_frame", "data": frame})
            anna.send_json({"type": "screen_share_stop"})
            assert _recv_until(liju, "screen_share_stopped", limit=40)["participant"]["name"] == "Anna"
            assert lv.STATE["blobs"].count("image/jpeg") == before


def test_phone_camera_share_is_labelled_as_a_camera(live_client):
    """A phone's back camera pointed at a monitor uses the same frame path; the room and Gemini are told it's a camera."""
    inc = live_client.post("/api/demo/trigger").json()
    frame = base64.b64encode(b"\xff\xd8\xff fake camera frame").decode()
    with live_client.websocket_connect(f"/ws/voice/{inc['id']}?name=Anna") as anna:
        recv(anna)
        with live_client.websocket_connect(f"/ws/voice/{inc['id']}?name=Liju") as liju:
            recv(liju)
            anna.send_json({"type": "screen_share_start", "kind": "camera"})
            assert _recv_until(liju, "screen_share_started", limit=40)["kind"] == "camera"
            anna.send_json({"type": "video_frame", "data": frame})
            assert _recv_until(liju, "screen_frame", limit=40)["kind"] == "camera"
            _wait_for(lambda: any("phone camera" in t for t in lv.STATE["spoken"]))
            liju.send_json({"type": "screen_share_start"})
            assert "already sharing their camera" in _recv_until(liju, "error", limit=40)["message"]
            anna.send_json({"type": "screen_share_stop"})
            _wait_for(lambda: any("stopped sharing their camera" in t for t in lv.STATE["spoken"]))


def test_live_options_are_requested(live_client):
    inc = live_client.post("/api/demo/trigger").json()
    with live_client.websocket_connect(f"/ws/voice/{inc['id']}") as ws:
        ready = recv(ws)
        assert ready["live_features"]["affective_dialog"] is True
        assert ready["live_features"]["proactive_audio"] is True
        assert ready["live_features"]["fallback_used"] is False
    cfg = lv.STATE["configs"][0]
    assert cfg.enable_affective_dialog is True
    assert cfg.proactivity.proactive_audio is True
    vad = cfg.realtime_input_config.automatic_activity_detection
    assert vad.silence_duration_ms == 700


def test_live_options_fall_back_when_the_model_rejects_them(live_client):
    lv.STATE["reject_advanced"] = True
    inc = live_client.post("/api/demo/trigger").json()
    with live_client.websocket_connect(f"/ws/voice/{inc['id']}") as ws:
        ready = recv(ws)
        assert ready["native_audio"] is True  # still connected, on the basic config
        assert ready["live_features"]["fallback_used"] is True
        assert ready["live_features"]["affective_dialog"] is False
    assert lv.STATE["configs"][-1].enable_affective_dialog in (None, False)


def test_approval_from_outside_the_room_is_announced(client):
    """Approving from the email link (not in the room) is announced to everyone in the War Room."""
    inc = client.post("/api/demo/trigger").json()
    with client.websocket_connect(f"/ws/voice/{inc['id']}?name=Anna") as ws:
        recv(ws)
        ws.send_json({"type": "voice_text", "text": "Check BATCH_RUN_AUDIT, then email me the PR."})
        while recv(ws, skip={"presence"})["type"] != "bot_response":
            pass
        token = token_from_outbox(client, inc["id"])
        assert client.post(f"/api/incidents/{inc['id']}/approve-email?token={token}").status_code == 200
        texts = []
        for _ in range(30):
            msg = recv(ws, skip={"presence"})
            if msg["type"] == "announcement":
                texts.append(msg["text"])
                if msg["action"] == "resolved_and_card_drafted":
                    break
        assert any("approved the proposal" in t for t in texts)
        assert any("resolved" in t for t in texts)


def test_typed_turn_in_the_room_is_not_announced_twice(client):
    """Events the room itself caused (a typed request) are answered by the reply, not announced again."""
    inc = client.post("/api/demo/trigger").json()
    with client.websocket_connect(f"/ws/voice/{inc['id']}?name=Anna") as ws:
        recv(ws)
        ws.send_json({"type": "voice_text", "text": "Check BATCH_RUN_AUDIT, then email me the PR."})
        seen = []
        while True:
            msg = recv(ws, skip={"presence"})
            seen.append(msg)
            if msg["type"] == "bot_response":
                break
        ws.send_json({"type": "ping", "client_ts": 1})
        while (msg := recv(ws, skip={"presence"}))["type"] != "pong":
            seen.append(msg)
        assert not [m for m in seen if m["type"] == "announcement"]
