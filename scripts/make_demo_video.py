"""
Automated 1080p narrated demo video builder for Gemini IncidentOps.

Drives the live Cloud Run app + ServiceNow PDI in Chromium via Playwright, synthesizes
scene-by-scene narration using Google Cloud Text-to-Speech (Studio voice over ADC),
and muxes video + timed audio + optional subtitles with bundled FFmpeg.

Usage (from repo root):
    uv run --with playwright --with imageio-ffmpeg --with google-auth --with requests --with httpx \
        python scripts/make_demo_video.py
"""
import argparse
import asyncio
import base64
import datetime as dt
import html
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import wave
from typing import Any

import google.auth
import google.auth.transport.requests
import httpx
import imageio_ffmpeg
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "demo_output"
AUDIO_DIR = OUT_DIR / "audio"
VIDEO_RAW_DIR = OUT_DIR / "raw_video"
CARD_HTML = OUT_DIR / "_stage_card.html"
SN_STATE_FILE = OUT_DIR / "sn_state.json"

CLOUDRUN_URL = "https://gemini-incidentops-605009415971.us-central1.run.app"
SN_URL = "https://dev403416.service-now.com"
SN_USER = "incidentops.integration"
SN_GROUP_SYS_ID = "aeea81ee93fc13103bbe74418bba106f"
SN_GROUP_NAME = "IncidentOps Batch SRE"
GCP_PROJECT = "gemini-inc-ops-hackathon"
TTS_VOICE = "en-US-Studio-Q"

# Narration for a 1:50-2:00 cut. The War Room scene is short on purpose: after it, the narrator is silent
# and the real Gemini Live voice (captured from the app's WebSocket) carries the scene.
SCENES: list[dict[str, str]] = [
    {
        "id": "00_intro",
        "text": (
            "Two A M. A P1 settlement batch job fails. Normally that means forty-five minutes across ServiceNow, "
            "logs, runbooks and the database. Watch Gemini IncidentOps handle it."
        ),
    },
    {
        "id": "01_servicenow_intake",
        "text": (
            "The ticket lands in ServiceNow. Within seconds, IncidentOps on Cloud Run picks it up, "
            "links it, and moves it to In Progress."
        ),
    },
    {
        "id": "02_rag_diagnosis",
        "text": (
            "Gemini 4 Hydrogen triages it. Read-only Cloud SQL checks find the same file loaded twice. "
            "Vertex AI Search pulls the matching runbook PDF, and Gemini 4 Argon cites it to recommend "
            "reversing the duplicate load."
        ),
    },
    {
        "id": "03_war_room",
        "text": "Now the on-call engineer joins the Live War Room, and just talks to it, in Hinglish.",
    },
    {
        "id": "04_hitl_fix_learn",
        "text": (
            "Voice can never change production. A person approves; the fix runs under a write-limited role, "
            "post-checks pass, and a learning card is saved for next time."
        ),
    },
    {
        "id": "05_servicenow_resolved",
        "text": "ServiceNow is resolved automatically, with the close code and audit notes.",
    },
    {
        "id": "06_enterprise_outro",
        "text": (
            "From alert to verified fix in minutes, governed end to end, on the Gemini Enterprise Agent Platform. "
            "That's Gemini IncidentOps."
        ),
    },
]

# The engineer's spoken question in the War Room (fed to Chrome as its microphone), and its on-screen gloss.
MIC_QUESTION = "बैच रन ऑडिट टेबल चेक करो, और रोलबैक प्लान स्क्रीन पर दिखाओ।"
MIC_QUESTION_CAPTION = "Engineer (voice): \"BATCH_RUN_AUDIT check karo, aur rollback plan screen par dikhao.\""
MIC_VOICE = ("hi-IN", "hi-IN-Wavenet-B")
TYPED_CONFIRM = "Theek hai, reverse duplicate load fix approval ke liye bhejo."
ROOM_LANGUAGE = "hi-en"  # Hinglish


def get_secret(name: str) -> str:
    cmd = ["gcloud.cmd", "secrets", "versions", "access", "latest", f"--secret={name}", f"--project={GCP_PROJECT}"]
    return subprocess.check_output(cmd, text=True).strip()


def reset_cloudsql_duplicate_file(proxy_port: int | None = None) -> None:
    print("[setup] Resetting Cloud SQL bankops schema and seeding duplicate_file scenario for today...")
    env = os.environ.copy()
    if proxy_port:
        # Same database, user and password as backend/.env, but through a local Cloud SQL Auth Proxy, which
        # connects with your Google login instead of an allow-listed IP address.
        env_path = ROOT / "backend" / ".env"
        url = ""
        if env_path.exists():
            for raw_line in env_path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() == "POSTGRES_ADMIN_URL":
                        url = v.strip().strip('"').strip("'")
                        break
        parts = urllib.parse.urlsplit(url)
        netloc = parts.netloc.rsplit("@", 1)
        creds = netloc[0] + "@" if len(netloc) == 2 else ""
        # The proxy encrypts the link to Cloud SQL itself; the local hop to it is plain TCP.
        query = [kv for kv in urllib.parse.parse_qsl(parts.query) if kv[0] != "sslmode"] + [("sslmode", "disable")]
        env["PG_SETUP_ADMIN_URL"] = urllib.parse.urlunsplit(
            parts._replace(netloc=f"{creds}127.0.0.1:{proxy_port}", query=urllib.parse.urlencode(query))
        )
        print(f"[setup] Using the Cloud SQL Auth Proxy on 127.0.0.1:{proxy_port}")
    subprocess.run(
        ["uv", "run", "--no-sync", "python", "scripts/pg_setup.py", "seed"],
        cwd=ROOT / "backend",
        check=True,
        env=env,
    )
    subprocess.run(
        ["uv", "run", "--no-sync", "python", "scripts/pg_setup.py", "scenario", "duplicate_file"],
        cwd=ROOT / "backend",
        check=True,
        env=env,
    )


def synthesize_audio(ffmpeg_exe: str, skip_existing: bool = False) -> dict[str, dict[str, Any]]:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    creds, proj = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(google.auth.transport.requests.Request())
    headers = {
        "Authorization": f"Bearer {creds.token}",
        "x-goog-user-project": proj or GCP_PROJECT,
    }

    out: dict[str, dict[str, Any]] = {}
    for scene in SCENES:
        mp3_path = AUDIO_DIR / f"{scene['id']}.mp3"
        if not (skip_existing and mp3_path.exists() and mp3_path.stat().st_size > 1000):
            print(f"[tts] Synthesizing {scene['id']}...")
            resp = httpx.post(
                "https://texttospeech.googleapis.com/v1/text:synthesize",
                headers=headers,
                json={
                    "input": {"text": scene["text"]},
                    "voice": {"languageCode": "en-US", "name": TTS_VOICE},
                    "audioConfig": {"audioEncoding": "MP3", "speakingRate": 1.03},
                },
                timeout=30,
            )
            resp.raise_for_status()
            mp3_path.write_bytes(base64.b64decode(resp.json()["audioContent"]))

        dur = probe_duration(ffmpeg_exe, mp3_path)
        print(f"[tts] {scene['id']}: {dur:.2f}s ({mp3_path.name})")
        out[scene["id"]] = {"path": mp3_path, "duration": dur, "text": scene["text"]}
    return out


def synthesize_mic_question(ffmpeg_exe: str) -> Path:
    """The engineer's spoken War Room question as a 48 kHz mono 16-bit WAV, played once as Chrome's fake
    microphone. Half a second of silence before, three after (so Gemini's VAD ends the turn). Replace
    demo_output/audio/mic_question_raw.wav with your own recording to use your own voice."""
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    raw = AUDIO_DIR / "mic_question_raw.wav"
    out = AUDIO_DIR / "mic_question.wav"
    if not raw.exists():
        creds, proj = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(google.auth.transport.requests.Request())
        resp = httpx.post(
            "https://texttospeech.googleapis.com/v1/text:synthesize",
            headers={"Authorization": f"Bearer {creds.token}", "x-goog-user-project": proj or GCP_PROJECT},
            json={
                "input": {"text": MIC_QUESTION},
                "voice": {"languageCode": MIC_VOICE[0], "name": MIC_VOICE[1]},
                "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": 24000, "speakingRate": 1.0},
            },
            timeout=30,
        )
        resp.raise_for_status()
        raw.write_bytes(base64.b64decode(resp.json()["audioContent"]))
    subprocess.run(
        [ffmpeg_exe, "-v", "error", "-y", "-i", str(raw), "-af", "adelay=500|500,apad=pad_dur=3",
         "-ar", "48000", "-ac", "1", "-c:a", "pcm_s16le", str(out)],
        check=True,
    )
    return out


class LiveAudioCapture:
    """Collects Gemini Live's spoken audio from the War Room WebSocket (Playwright does not record page audio)
    and lays it on the video timeline. Chunks arrive faster than real time, so each one starts when the previous
    one ends, or when it arrived, whichever is later. Also keeps Gemini's transcript per turn for captions."""

    RATE = 24000

    def __init__(self, t0: float):
        self.t0 = t0
        self.lock = threading.Lock()
        self.segments: list[tuple[float, bytes]] = []
        self.cursor = 0.0
        self.turns_completed = 0
        self.captions: list[dict[str, Any]] = []
        self._turn_start: float | None = None
        self._turn_text = ""

    def on_frame(self, payload: Any) -> None:
        if not isinstance(payload, str) or '"type"' not in payload:
            return
        if '"audio_chunk"' not in payload and '"turn_complete"' not in payload and '"live_transcript_delta"' not in payload                 and '"tts_cancelled"' not in payload:
            return
        try:
            msg = json.loads(payload)
        except ValueError:
            return
        now = time.monotonic() - self.t0
        with self.lock:
            kind = msg.get("type")
            if kind == "audio_chunk":
                pcm = base64.b64decode(msg.get("data", ""))
                start = max(self.cursor, now)
                if self._turn_start is None:
                    self._turn_start = start
                self.segments.append((start, pcm))
                self.cursor = start + len(pcm) / (2 * self.RATE)
            elif kind == "live_transcript_delta" and msg.get("speaker") == "bot":
                self._turn_text = msg.get("text", "") or self._turn_text
            elif kind == "tts_cancelled":
                self.cursor = now  # the browser stops playback on barge-in
                self._close_turn()
            elif kind == "turn_complete":
                self.turns_completed += 1
                self._close_turn()

    def _close_turn(self) -> None:
        if self._turn_start is not None and self._turn_text.strip():
            self.captions.append({"start": self._turn_start, "end": self.cursor, "text": "Gemini Live: " + self._turn_text.strip()})
        self._turn_start = None
        self._turn_text = ""

    def speaking_until(self) -> float:
        with self.lock:
            return self.cursor

    def write_wav(self, path: Path) -> bool:
        with self.lock:
            if not self.segments:
                return False
            total = int(self.cursor * self.RATE) + self.RATE
            buf = bytearray(total * 2)
            for start, pcm in self.segments:
                off = int(start * self.RATE) * 2
                buf[off:off + len(pcm)] = pcm[: max(0, len(buf) - off)]
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(self.RATE)
            w.writeframes(bytes(buf))
        return True


def probe_duration(ffmpeg_exe: str, media_path: Path) -> float:
    proc = subprocess.run(
        [ffmpeg_exe, "-i", str(media_path)],
        capture_output=True,
        text=True,
    )
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", proc.stderr)
    if not m:
        raise RuntimeError(f"Could not read duration for {media_path}: {proc.stderr[-300:]}")
    h, mn, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mn * 60 + s


def write_stage_card(
    badge: str,
    title: str,
    subtitle: str,
    cards: list[tuple[str, str, str]],
    footer: str = "",
) -> str:
    card_html = "\n".join(
        f"""
        <div class="mini-card">
          <div class="mini-kicker">{html.escape(k)}</div>
          <div class="mini-val">{html.escape(v)}</div>
          <div class="mini-sub">{html.escape(s)}</div>
        </div>
        """
        for k, v, s in cards
    )
    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: radial-gradient(circle at 20% 20%, #1e293b 0%, #0f172a 55%, #020617 100%);
    color: #f8fafc;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 56px;
  }}
  .wrap {{
    width: 100%;
    max-width: 1280px;
    background: rgba(15, 23, 42, 0.78);
    border: 1px solid rgba(148, 163, 184, 0.22);
    border-radius: 24px;
    padding: 48px 56px;
    box-shadow: 0 28px 80px rgba(0, 0, 0, 0.45);
  }}
  .badge {{
    display: inline-block;
    padding: 7px 14px;
    border-radius: 999px;
    background: rgba(37, 99, 235, 0.22);
    border: 1px solid rgba(96, 165, 250, 0.45);
    color: #93c5fd;
    font-size: 15px;
    font-weight: 600;
    letter-spacing: 0.03em;
    margin-bottom: 20px;
  }}
  h1 {{
    margin: 0 0 14px;
    font-size: 46px;
    line-height: 1.15;
    letter-spacing: -0.02em;
  }}
  .sub {{
    margin: 0 0 36px;
    font-size: 21px;
    line-height: 1.5;
    color: #cbd5e1;
    max-width: 980px;
  }}
  .grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
    gap: 18px;
  }}
  .mini-card {{
    background: rgba(30, 41, 59, 0.72);
    border: 1px solid rgba(148, 163, 184, 0.2);
    border-radius: 16px;
    padding: 20px 22px;
  }}
  .mini-kicker {{
    font-size: 13px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #94a3b8;
    margin-bottom: 8px;
  }}
  .mini-val {{
    font-size: 20px;
    font-weight: 700;
    color: #f8fafc;
    margin-bottom: 6px;
    overflow-wrap: anywhere;
  }}
  .mini-sub {{
    font-size: 14px;
    line-height: 1.45;
    color: #cbd5e1;
    overflow-wrap: anywhere;
  }}
  .foot {{
    margin-top: 28px;
    font-size: 15px;
    color: #94a3b8;
  }}
</style>
</head>
<body>
  <div class="wrap">
    <div class="badge">{html.escape(badge)}</div>
    <h1>{html.escape(title)}</h1>
    <p class="sub">{html.escape(subtitle)}</p>
    <div class="grid">{card_html}</div>
    {f'<div class="foot">{html.escape(footer)}</div>' if footer else ''}
  </div>
</body>
</html>
"""
    CARD_HTML.write_text(doc, encoding="utf-8")
    return CARD_HTML.resolve().as_uri()


def wait_until(t0: float, target_end: float) -> None:
    rem = target_end - (time.monotonic() - t0)
    if rem > 0:
        time.sleep(rem)


def create_servicenow_incident(sn_pw: str, today: str) -> dict[str, Any]:
    resp = httpx.post(
        f"{SN_URL}/api/now/table/incident",
        auth=(SN_USER, sn_pw),
        json={
            "short_description": "AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2",
            "description": (
                f"Job AUTOSYS_EOD_SETTLEMENT failed with exit code 2: control total mismatch, the "
                f"settlement total does not match the upstream manifest. Business date {today}."
            ),
            "urgency": "1",
            "impact": "1",
            "assignment_group": SN_GROUP_SYS_ID,
        },
        timeout=25,
    )
    resp.raise_for_status()
    return resp.json()["result"]


def fetch_servicenow_incident(sn_pw: str, sys_id: str) -> dict[str, Any]:
    resp = httpx.get(
        f"{SN_URL}/api/now/table/incident/{sys_id}",
        auth=(SN_USER, sn_pw),
        params={
            "sysparm_fields": "sys_id,number,state,assignment_group,short_description,close_code,close_notes,resolved_at,work_notes",
            "sysparm_display_value": "all",
        },
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()["result"]


SN_LIST_URL = (
    f"{SN_URL}/incident_list.do?"
    f"sysparm_query=assignment_group.name%3D{urllib.parse.quote(SN_GROUP_NAME)}%5EORDERBYDESCsys_created_on"
)


def _sn_is_authenticated(page: Any) -> bool:
    """Return True when the active Playwright page holds an authenticated ServiceNow session."""
    url = (page.url or "").lower()
    if not url.startswith(SN_URL.lower()):
        return False
    if any(tok in url for tok in ("login", "auth_redirect", "saml", "logout")):
        return False
    try:
        if page.locator("input#user_name, input[name='user_name'], button#sysverb_login").count() > 0:
            return False
        title = (page.title() or "").lower()
        if "hibernat" in title or "log in" in title:
            return False
    except Exception:
        return False
    return url.rstrip("/") == SN_URL.lower() or any(
        tok in url for tok in ("incident", "nav_to", "navpage", "home", "now/", "welcome")
    )


def _sn_content_target(page: Any) -> Any:
    """Return ServiceNow main content frame when wrapped in Polaris, otherwise the page itself."""
    return page.frame(name="gsft_main") or page


def _apply_sn_zoom(page: Any, zoom: float = 1.18) -> None:
    """Scale classic ServiceNow form/list typography slightly for legible 1080p capture."""
    try:
        target = _sn_content_target(page)
        target.evaluate(
            "(z) => { if (document.documentElement) document.documentElement.style.zoom = String(z); }",
            zoom,
        )
    except Exception:
        pass


def _open_sn_page(page: Any, url: str, zoom: float = 1.18) -> bool:
    """Navigate to a ServiceNow URL and verify the UI session stayed authenticated."""
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(700)
        if not _sn_is_authenticated(page):
            return False
        _apply_sn_zoom(page, zoom)
        return True
    except Exception as exc:
        print(f"[sn-ui] Navigation fallback triggered for {url}: {exc}")
        return False


def ensure_servicenow_ui_session(refresh: bool = False, interactive: bool = True) -> bool:
    """Verify saved ServiceNow UI storage_state or open Chromium once for interactive login."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        if SN_STATE_FILE.exists() and not refresh:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context(
                    viewport={"width": 1920, "height": 1080},
                    storage_state=str(SN_STATE_FILE),
                )
                page = ctx.new_page()
                if _open_sn_page(page, SN_LIST_URL, zoom=1.0):
                    ctx.storage_state(path=str(SN_STATE_FILE))
                    print(f"[sn-auth] Verified saved ServiceNow UI session: {SN_STATE_FILE}")
                    return True
                print("[sn-auth] Saved ServiceNow UI session expired or redirected to login.")
            finally:
                browser.close()

        if not interactive:
            return False

        print("[sn-auth] Opening Chrome for one-time ServiceNow PDI UI sign-in...")
        print(f"[sn-auth] Target queue: {SN_LIST_URL}")
        print("[sn-auth] Waiting up to 300s for sign-in to complete...")
        browser = p.chromium.launch(headless=False)
        try:
            ctx = browser.new_context(viewport={"width": 1366, "height": 860})
            page = ctx.new_page()
            page.goto(SN_LIST_URL, wait_until="domcontentloaded", timeout=45000)
            try:
                page.bring_to_front()
            except Exception:
                pass
            deadline = time.monotonic() + 300.0
            logged_in = False
            while time.monotonic() < deadline:
                if page.is_closed():
                    print("[sn-auth] Browser window closed before sign-in completed.")
                    return False
                if _sn_is_authenticated(page):
                    page.wait_for_timeout(1500)
                    if "incident_list.do" not in (page.url or "").lower():
                        page.goto(SN_LIST_URL, wait_until="domcontentloaded", timeout=35000)
                        page.wait_for_timeout(1200)
                    if _sn_is_authenticated(page):
                        logged_in = True
                        break
                time.sleep(1.0)
            if not logged_in:
                print("[sn-auth] Timed out waiting for ServiceNow UI sign-in.")
                return False
            ctx.storage_state(path=str(SN_STATE_FILE))
            print(f"[sn-auth] Saved ServiceNow UI session to {SN_STATE_FILE}")
            return True
        finally:
            browser.close()


def _build_browser_storage_state(op_key: str, use_sn_ui: bool) -> dict[str, Any]:
    """Assemble in-memory Playwright storage_state (ServiceNow cookies + Cloud Run localStorage)."""
    state: dict[str, Any] = {"cookies": [], "origins": []}
    if use_sn_ui and SN_STATE_FILE.exists():
        loaded = json.loads(SN_STATE_FILE.read_text(encoding="utf-8"))
        state["cookies"] = list(loaded.get("cookies", []))
        state["origins"] = list(loaded.get("origins", []))
    # Pre-seed operator key and SRE name for Cloud Run without mutating SN_STATE_FILE on disk.
    state["origins"] = [o for o in state["origins"] if o.get("origin") != CLOUDRUN_URL]
    state["origins"].append(
        {
            "origin": CLOUDRUN_URL,
            "localStorage": [
                {"name": "incidentops_operator_key", "value": op_key},
                {"name": "incidentops_approver", "value": "Alex (On-Call SRE)"},
                {"name": "incidentops_name", "value": "Alex"},
                {"name": "incidentops_project", "value": "ALL"},
                {"name": "incidentops_lang", "value": ROOM_LANGUAGE},
            ],
        }
    )
    return state


def record_browser_session(
    audio_info: dict[str, dict[str, Any]],
    sn_pw: str,
    op_key: str,
    mic_wav: Path,
    mic_dur: float,
    use_sn_ui: bool = True,
) -> tuple[Path, list[dict[str, Any]], "LiveAudioCapture", list[dict[str, Any]], float | None]:
    VIDEO_RAW_DIR.mkdir(parents=True, exist_ok=True)
    for old in VIDEO_RAW_DIR.glob("*.webm"):
        old.unlink()

    timeline: list[dict[str, Any]] = []
    today = dt.date.today().isoformat()
    sn_ticket: dict[str, Any] = {}
    incident_id: str = ""

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            slow_mo=60,
            args=[
                # The engineer's spoken question is played once as the microphone.
                "--use-fake-ui-for-media-stream",
                "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={mic_wav.resolve()}%noloop",
                "--autoplay-policy=no-user-gesture-required",
            ],
        )
        context = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            record_video_dir=str(VIDEO_RAW_DIR),
            record_video_size={"width": 1920, "height": 1080},
            permissions=["microphone"],
            storage_state=_build_browser_storage_state(op_key, use_sn_ui),
        )
        page = context.new_page()
        video = page.video
        t0 = time.monotonic()
        live = LiveAudioCapture(t0)
        page.on("websocket", lambda ws: ws.on("framereceived", live.on_frame))
        extra_captions: list[dict[str, Any]] = []
        mic_start: float | None = None
        ticket_created_at = 0.0
        fix_verified_at = 0.0

        def now() -> float:
            return time.monotonic() - t0

        def wait_for(pred, timeout: float, step: float = 0.4) -> bool:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if pred():
                    return True
                page.wait_for_timeout(int(step * 1000))
            return False

        def wait_live_quiet(timeout: float = 20.0) -> None:
            """Wait until Gemini has finished speaking what it already sent (plus a short beat)."""
            wait_for(lambda: now() > live.speaking_until() + 0.6, timeout)

        def begin_scene(scene_id: str) -> float:
            start = time.monotonic() - t0
            dur = audio_info[scene_id]["duration"]
            timeline.append(
                {
                    "id": scene_id,
                    "start": start,
                    "duration": dur,
                    "path": audio_info[scene_id]["path"],
                    "text": audio_info[scene_id]["text"],
                }
            )
            print(f"[rec] Scene {scene_id} starts at {start:.2f}s (audio {dur:.2f}s)")
            return start

        # ------------------------------------------------------------------ 00_intro
        intro_uri = write_stage_card(
            badge="02:07 AM • P1 • AUTOSYS_EOD_SETTLEMENT exited with code 2",
            title="Gemini IncidentOps — Voice-First Enterprise War Room",
            subtitle="From ServiceNow alert to grounded root cause, a live multilingual voice war room, and a human-approved fix.",
            cards=[
                ("Triage & Classification", "gemini-4-hydrogen", "Classifies scope, family & routes incidents via ADK 2.0 Workflow"),
                ("Root Cause Analysis", "gemini-4-argon", "Synthesizes Cloud SQL diagnostics & Vertex AI Search PDF runbooks"),
                ("Live Voice War Room", "gemini-3.8-live (Aoede)", "Multilingual WebSocket voice, barge-in, screen share & Shared Canvas"),
                ("Guardrails & Persistence", "Model Armor + sqlglot", "Prompt/PII defense, SELECT-only SQL & Cloud SQL least-privilege roles"),
            ],
            footer=f"Live Environment: {CLOUDRUN_URL}",
        )
        s0 = begin_scene("00_intro")
        page.goto(intro_uri, wait_until="load")
        wait_until(t0, s0 + audio_info["00_intro"]["duration"] + 0.8)

        # ------------------------------------------------------------------ 01_servicenow_intake
        s1 = begin_scene("01_servicenow_intake")
        sn_ticket = create_servicenow_incident(sn_pw, today)
        ticket_created_at = now()
        sn_num = sn_ticket["number"]
        sn_sys_id = sn_ticket["sys_id"]
        print(f"[sn] Created ServiceNow ticket {sn_num} ({sn_sys_id})")

        sn_form_url = f"{SN_URL}/incident.do?sys_id={sn_sys_id}"
        sn_ui_active = bool(use_sn_ui and _open_sn_page(page, SN_LIST_URL))
        if sn_ui_active:
            time.sleep(1.3)
            sn_target = _sn_content_target(page)
            row_link = sn_target.locator("a", has_text=sn_num)
            if row_link.count():
                row_link.first.click()
                page.wait_for_load_state("domcontentloaded", timeout=25000)
                page.wait_for_timeout(700)
                if _sn_is_authenticated(page):
                    _apply_sn_zoom(page, 1.18)
                else:
                    sn_ui_active = False
            else:
                sn_ui_active = _open_sn_page(page, sn_form_url)
            if sn_ui_active:
                time.sleep(1.2)
        if not sn_ui_active:
            sn_new_uri = write_stage_card(
                badge=f"LIVE SERVICENOW PDI • {SN_URL}",
                title=f"New ServiceNow Incident: {sn_num}",
                subtitle=f"AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2 (Business date {today})",
                cards=[
                    ("Ticket Number", sn_num, f"Assignment group: {SN_GROUP_NAME}"),
                    ("Initial State", "New (1)", "Waiting for IncidentOps poller on Cloud Run"),
                    ("Action", "Polling Cloud Run...", "POST /api/servicenow/poll -> triage & link"),
                ],
                footer="IncidentOps links the live ServiceNow sys_id and updates ServiceNow automatically.",
            )
            page.goto(sn_new_uri, wait_until="load")
            time.sleep(1.5)

        poll_resp = httpx.post(
            f"{CLOUDRUN_URL}/api/servicenow/poll",
            headers={"X-Operator-Key": op_key},
            timeout=90,
        )
        poll_resp.raise_for_status()
        picked = poll_resp.json().get("picked_up", [])
        for item in picked:
            if item.get("ticket") == sn_num:
                incident_id = item.get("incident_id", "")
        if not incident_id:
            incs = httpx.get(f"{CLOUDRUN_URL}/api/incidents", timeout=20).json()
            for inc in incs:
                if inc.get("servicenow_number") == sn_num:
                    incident_id = inc["id"]
                    break
        print(f"[cloudrun] Polled {sn_num} -> incident {incident_id}")

        sn_live_after_poll = fetch_servicenow_incident(sn_pw, sn_sys_id)
        if sn_ui_active:
            wait_for(
                lambda: fetch_servicenow_incident(sn_pw, sn_sys_id)["state"]["display_value"] != "New",
                timeout=6.0,
                step=0.6,
            )
            sn_ui_active = _open_sn_page(page, sn_form_url)
            if sn_ui_active:
                page.wait_for_timeout(700)
                page.mouse.wheel(0, 260)
        if not sn_ui_active:
            sn_inprog_uri = write_stage_card(
                badge=f"LIVE SERVICENOW PDI • {SN_URL}",
                title=f"{sn_num} Linked & In Progress",
                subtitle=f"IncidentOps created workflow {incident_id or 'INCOPS'} and posted initial diagnosis back to ServiceNow.",
                cards=[
                    ("Ticket Number", sn_num, f"State: {sn_live_after_poll['state']['display_value']}"),
                    ("Assignment Group", SN_GROUP_NAME, "Two-way sync active"),
                    ("Latest Work Note", "Auto-triaged & RCA started", "Live updates posted at every workflow milestone"),
                ],
                footer="Switching to the IncidentOps Console on Cloud Run...",
            )
            page.goto(sn_inprog_uri, wait_until="load")
        wait_until(t0, s1 + audio_info["01_servicenow_intake"]["duration"] + 0.8)

        # ------------------------------------------------------------------ 02_rag_diagnosis
        s2 = begin_scene("02_rag_diagnosis")
        page.goto(CLOUDRUN_URL, wait_until="networkidle")
        if not page.evaluate("localStorage.getItem('incidentops_operator_key')"):
            page.evaluate(
                """([key, lang]) => {
                    localStorage.setItem('incidentops_operator_key', key);
                    localStorage.setItem('incidentops_approver', 'Alex (On-Call SRE)');
                    localStorage.setItem('incidentops_name', 'Alex');
                    localStorage.setItem('incidentops_project', 'ALL');
                    localStorage.setItem('incidentops_lang', lang);
                }""",
                [op_key, ROOM_LANGUAGE],
            )
            page.goto(CLOUDRUN_URL, wait_until="networkidle")
        page.wait_for_selector("table.table tbody tr", timeout=20000)
        time.sleep(1.5)

        if incident_id:
            page.goto(f"{CLOUDRUN_URL}/#incident/{incident_id}", wait_until="networkidle")
        else:
            page.locator("table.table tbody tr", has_text=sn_num).first.click()

        page.wait_for_selector("text=Diagnosis", timeout=20000)
        time.sleep(2.0)

        ev_btn = page.locator("button.link-btn", has_text="Show evidence")
        if ev_btn.count():
            ev_btn.first.click()
            time.sleep(1.2)
            page.mouse.wheel(0, 560)
        wait_until(t0, s2 + audio_info["02_rag_diagnosis"]["duration"] + 0.8)

        # ------------------------------------------------------------------ 03_war_room
        # One narrated line, then the narrator is silent and the real Gemini Live voice carries the scene.
        s3 = begin_scene("03_war_room")
        page.mouse.wheel(0, -560)
        wait_until(t0, s3 + audio_info["03_war_room"]["duration"] + 0.3)
        page.locator("button", has_text="Open War Room").first.click()
        panel = page.locator("aside[aria-label='War Room']")
        panel.wait_for(state="visible", timeout=15000)

        # Gemini greets the engineer and speaks the briefing in Hinglish; let it finish.
        wait_for(lambda: live.turns_completed >= 1, 25)
        wait_live_quiet()

        # The engineer asks out loud (Chrome's fake microphone plays the recorded question once).
        msg_input = panel.locator("input[aria-label='Message']")
        turns_before = live.turns_completed
        mic_btn = panel.locator("button[aria-label='Speak']")
        answered = False
        if mic_btn.count():
            mic_btn.first.click()
            mic_start = now()
            extra_captions.append({"start": mic_start + 0.5, "end": mic_start + mic_dur - 2.5, "text": MIC_QUESTION_CAPTION})
            answered = wait_for(lambda: live.turns_completed > turns_before and now() > mic_start + mic_dur - 2.5, 35)
            stop_btn = panel.locator("button[aria-label='Stop microphone']")
            wait_live_quiet()
            if stop_btn.count():
                stop_btn.first.click()
        if not answered:
            print("[warroom] No spoken answer; asking by text instead.")
            mic_start = None  # nothing was heard: leave the mic question out of the soundtrack
            extra_captions = [c for c in extra_captions if c["text"] != MIC_QUESTION_CAPTION]
            msg_input.fill("BATCH_RUN_AUDIT check karo, aur rollback plan screen par dikhao.")
            msg_input.press("Enter")
            wait_for(lambda: live.turns_completed > turns_before, 25)
            wait_live_quiet()

        # Typed confirmation: Gemini sends the fix for approval (the workflow pauses at the Approval Gate).
        turns_before = live.turns_completed
        msg_input.fill(TYPED_CONFIRM)
        msg_input.press("Enter")

        def waiting_for_approval() -> bool:
            sub = panel.locator(".panel-sub")
            return bool(sub.count()) and "Waiting for approval" in sub.inner_text()

        approved_ready = wait_for(waiting_for_approval, 25)
        if not approved_ready and incident_id:
            # Fallback if Live asked a clarifying question instead of calling send_rca_email.
            httpx.post(
                f"{CLOUDRUN_URL}/api/incidents/{incident_id}/remedy",
                headers={"X-Operator-Key": op_key},
                json={"remedy": "reverse_duplicate_load", "reason": "Confirmed in the War Room"},
                timeout=30,
            )
        wait_for(lambda: live.turns_completed > turns_before, 15)
        wait_live_quiet()

        close_wr = panel.locator("button[aria-label='Close War Room']")
        if close_wr.count():
            close_wr.click()

        # ------------------------------------------------------------------ 04_hitl_fix_learn
        s4 = begin_scene("04_hitl_fix_learn")
        # Wait specifically for the Approval Gate input (not "Open War Room" which is also .btn-primary).
        page.wait_for_selector(".next input[aria-label='Your name']", timeout=20000)
        time.sleep(1.5)

        # Click Approve button on the NextAction card.
        approve_btn = page.locator(".next button.btn-primary").first
        approve_btn.click()

        # Wait for VERIFIED_RESOLVED ("Resolved" card + "Save as learning" button).
        page.wait_for_selector("text=Save as learning", timeout=45000)
        fix_verified_at = now()
        time.sleep(2.0)

        save_btn = page.locator("button", has_text="Save as learning").first
        save_btn.click()
        page.wait_for_selector("text=Saved as learning", timeout=15000)
        time.sleep(1.5)
        page.mouse.wheel(0, 320)
        wait_until(t0, s4 + audio_info["04_hitl_fix_learn"]["duration"] + 0.8)

        # ------------------------------------------------------------------ 05_servicenow_resolved
        s5 = begin_scene("05_servicenow_resolved")
        sn_final: dict[str, Any] = {}
        for _ in range(8):
            sn_final = fetch_servicenow_incident(sn_pw, sn_sys_id)
            if "resolv" in (sn_final.get("state", {}).get("display_value") or "").lower():
                break
            time.sleep(0.7)

        sn_resolved_ui = bool(use_sn_ui and _open_sn_page(page, f"{SN_URL}/incident.do?sys_id={sn_sys_id}"))
        if sn_resolved_ui:
            page.wait_for_timeout(1000)
            sn_target = _sn_content_target(page)
            res_tab = sn_target.locator(
                "span.tab_caption_text, .tabs2_tab, [role='tab']",
                has_text="Resolution Information",
            )
            if res_tab.count():
                res_tab.first.click()
                page.wait_for_timeout(600)
            page.mouse.wheel(0, 260)
        else:
            sn_done_uri = write_stage_card(
                badge="LIVE SERVICENOW PDI • AUTO-UPDATED",
                title=f"{sn_num} Resolved in ServiceNow",
                subtitle="IncidentOps closed the loop directly in ServiceNow with resolution codes and live post-check audit details.",
                cards=[
                    ("Ticket State", sn_final["state"]["display_value"], f"Resolved at: {sn_final['resolved_at']['display_value'] or 'just now'}"),
                    ("Resolution Code", sn_final["close_code"]["display_value"] or "Solution provided", "Required ServiceNow ITIL close code set"),
                    ("Close Notes", (sn_final["close_notes"]["display_value"] or "Post-check passed")[:180], "Synced automatically from live Cloud SQL check"),
                ],
                footer="Zero manual ticket updates needed by the on-call engineer.",
            )
            page.goto(sn_done_uri, wait_until="load")
        wait_until(t0, s5 + max(audio_info["05_servicenow_resolved"]["duration"] + 1.0, 5.5))

        # ------------------------------------------------------------------ 06_enterprise_outro
        s6 = begin_scene("06_enterprise_outro")
        elapsed = max(0.0, fix_verified_at - ticket_created_at)
        elapsed_txt = f"{int(elapsed // 60)} min {int(elapsed % 60)} s"

        outro_uri = write_stage_card(
            badge="MEASURED IN THIS RECORDING",
            title=f"ServiceNow ticket → verified fix: {elapsed_txt}",
            subtitle="Typical manual triage: ~45 minutes. Zero-code YAML onboarding • Model Armor • read-only SQL guardrails • Vertex AI Search RAG • Google ADK 2.0",
            cards=[
                ("Multi-Project Config", "YAML + Admin UI", "Postgres, Snowflake, BigQuery, Oracle & SQLite connectors"),
                ("Any Alert Source", "Config-Driven Intake", "ServiceNow, AutoSys, Airflow, Alertmanager, PagerDuty"),
                ("Full Governance", "ADK Session Audit", "Voice proposes; signed HITL executes & documents learnings"),
            ],
            footer=f"Live App: {CLOUDRUN_URL}",
        )
        page.goto(outro_uri, wait_until="load")
        wait_until(t0, s6 + audio_info["06_enterprise_outro"]["duration"] + 1.5)

        context.close()
        raw_webm = Path(video.path())
        browser.close()

    return raw_webm, timeline, live, extra_captions, mic_start


def write_srt(timeline: list[dict[str, Any]], srt_path: Path, extra: list[dict[str, Any]] | None = None) -> None:
    lines: list[str] = []
    idx = 1

    def fmt_ts(sec: float) -> str:
        ms = int(round(sec * 1000))
        h, rem = divmod(ms, 3600000)
        m, rem = divmod(rem, 60000)
        s, ms = divmod(rem, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    cues: list[tuple[float, float, str]] = []
    for entry in timeline:
        words = entry["text"].split()
        total_words = max(1, len(words))
        chunk_size = 10
        start = entry["start"]
        dur = entry["duration"]
        for i in range(0, total_words, chunk_size):
            chunk = words[i : i + chunk_size]
            c_start = start + dur * (i / total_words)
            c_end = start + dur * (min(total_words, i + chunk_size) / total_words)
            cues.append((c_start, c_end, " ".join(chunk)))

    # Live War Room captions: the engineer's question and Gemini's answers, a few words at a time.
    for cap in extra or []:
        words = cap["text"].split()
        span = max(0.5, cap["end"] - cap["start"])
        for i in range(0, len(words), 12):
            c_start = cap["start"] + span * (i / len(words))
            c_end = cap["start"] + span * (min(len(words), i + 12) / len(words))
            cues.append((c_start, c_end, " ".join(words[i : i + 12])))

    for c_start, c_end, text in sorted(cues):
        lines.append(f"{idx}\n{fmt_ts(c_start)} --> {fmt_ts(c_end)}\n{text}\n")
        idx += 1

    srt_path.write_text("\n".join(lines), encoding="utf-8")


def mux_final_video(
    ffmpeg_exe: str,
    raw_webm: Path,
    timeline: list[dict[str, Any]],
    live_wav: Path | None = None,
    mic: tuple[Path, float] | None = None,
    extra_captions: list[dict[str, Any]] | None = None,
) -> tuple[Path, Path]:
    final_mp4 = OUT_DIR / "incidentops_demo.mp4"
    captioned_mp4 = OUT_DIR / "incidentops_demo_captioned.mp4"
    srt_path = OUT_DIR / "incidentops_demo.srt"
    write_srt(timeline, srt_path, extra_captions)

    # Every audio track with its start on the video timeline: narration, Gemini Live's voice, the mic question.
    tracks: list[tuple[Path, float]] = [(entry["path"], entry["start"]) for entry in timeline]
    if live_wav is not None:
        tracks.append((live_wav, 0.0))
    if mic is not None:
        tracks.append(mic)

    inputs = ["-i", str(raw_webm)]
    filter_parts: list[str] = []
    mix_labels: list[str] = []
    for idx, (path, start) in enumerate(tracks, start=1):
        inputs.extend(["-i", str(path)])
        delay_ms = max(0, int(round(start * 1000)))
        filter_parts.append(f"[{idx}:a]aresample=48000,adelay={delay_ms}|{delay_ms}[a{idx}]")
        mix_labels.append(f"[a{idx}]")

    filter_parts.append(f"{''.join(mix_labels)}amix=inputs={len(tracks)}:normalize=0[aout]")
    filter_complex = ";".join(filter_parts)

    cmd = [
        ffmpeg_exe,
        "-y",
        *inputs,
        "-filter_complex",
        filter_complex,
        "-map",
        "0:v",
        "-map",
        "[aout]",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-shortest",
        str(final_mp4),
    ]
    print("[mux] Rendering clean 1080p MP4...")
    subprocess.run(cmd, check=True)

    # Burn crisp bottom subtitles using a relative cwd so Windows drive colons don't break ffmpeg subtitles filter.
    cmd_sub = [
        ffmpeg_exe,
        "-y",
        "-i",
        final_mp4.name,
        "-vf",
        (
            f"subtitles={srt_path.name}:force_style="
            "'FontName=Segoe UI,FontSize=12,PrimaryColour=&H00FFFFFF,BackColour=&H80000000,"
            "BorderStyle=4,Outline=0,Shadow=0,MarginV=20'"
        ),
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "20",
        "-c:a",
        "copy",
        captioned_mp4.name,
    ]
    print("[mux] Rendering captioned 1080p MP4...")
    subprocess.run(cmd_sub, cwd=OUT_DIR, check=True)
    return final_mp4, captioned_mp4


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-tts", action="store_true", help="Reuse cached scene MP3s in demo_output/audio/")
    parser.add_argument("--skip-pg-reset", action="store_true", help="Do not reset Cloud SQL bankops before recording")
    parser.add_argument("--pg-proxy-port", type=int, default=None,
                        help="Reset Cloud SQL through a local Cloud SQL Auth Proxy on this port (no IP allow-list needed)")
    parser.add_argument(
        "--sn-auth-only",
        action="store_true",
        help="Open Chromium to verify or capture ServiceNow UI login session (demo_output/sn_state.json) and exit",
    )
    parser.add_argument(
        "--refresh-sn-auth",
        action="store_true",
        help="Force interactive ServiceNow UI re-login and refresh demo_output/sn_state.json",
    )
    parser.add_argument(
        "--no-sn-ui",
        action="store_true",
        help="Use summary stage cards instead of live ServiceNow PDI UI captures",
    )
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if args.sn_auth_only:
        ok = ensure_servicenow_ui_session(refresh=args.refresh_sn_auth, interactive=True)
        return 0 if ok else 1

    use_sn_ui = not args.no_sn_ui
    if use_sn_ui:
        ok = ensure_servicenow_ui_session(refresh=args.refresh_sn_auth, interactive=True)
        if not ok:
            print("[sn-auth] Live ServiceNow UI session unavailable; falling back to summary stage cards.")
            use_sn_ui = False

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    audio_info = synthesize_audio(ffmpeg_exe, skip_existing=args.skip_tts)

    if not args.skip_pg_reset:
        reset_cloudsql_duplicate_file(args.pg_proxy_port)

    sn_pw = get_secret("servicenow-pdi-password")
    op_key = get_secret("incidentops-operator-api-key")

    mic_wav = synthesize_mic_question(ffmpeg_exe)
    mic_dur = probe_duration(ffmpeg_exe, mic_wav)

    raw_webm, timeline, live, extra_captions, mic_start = record_browser_session(
        audio_info, sn_pw, op_key, mic_wav, mic_dur, use_sn_ui=use_sn_ui
    )
    live_wav = AUDIO_DIR / "gemini_live_capture.wav"
    has_live = live.write_wav(live_wav)
    print(f"[live] Captured {len(live.segments)} Gemini Live audio chunks; {len(live.captions)} spoken turn(s)")
    final_mp4, captioned_mp4 = mux_final_video(
        ffmpeg_exe,
        raw_webm,
        timeline,
        live_wav=live_wav if has_live else None,
        mic=(mic_wav, mic_start) if mic_start is not None else None,
        extra_captions=extra_captions + live.captions,
    )

    dur = probe_duration(ffmpeg_exe, final_mp4)
    print(f"\nDONE! Total video length: {dur:.1f}s")
    print(f"  Clean MP4:     {final_mp4}")
    print(f"  Captioned MP4: {captioned_mp4}")
    print(f"  Subtitles SRT: {OUT_DIR / 'incidentops_demo.srt'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
