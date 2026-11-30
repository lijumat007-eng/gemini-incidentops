"""
Real Gemini Live smoke test for the War Room voice path (the one thing the unit tests can't cover).

It drives the same ``LiveVoiceLink`` the War Room uses, against the real Live model from your .env
(GEMINI_MODE=adc or live), and checks, step by step:

  1. connect       - the Live session opens; which optional features (affective dialog, proactive audio,
                     tuned VAD) the model accepted, or whether it fell back to the basic config
  2. speak         - a text turn comes back as audio + an output transcription; time to first audio
  3. tool call     - the model calls a War Room tool (show_on_screen) and continues after the result
  4. screen        - a "shared screen" frame (a generated image with a number on it) is read correctly
  5. mic path      - the assistant's own recorded audio, resampled to 16 kHz, is sent as microphone
                     input; Gemini's input transcription must hear it
  6. resumption    - whether a session-resumption handle was issued (info only)

Cost: a few short Live turns (well under a minute of audio) on your GCP credits.

Run from backend/ in PowerShell:
    uv run python scripts/live_smoke_test.py
Optional: --report eval/baselines/<date>_live-smoke.md to save the results.
"""
import argparse
import asyncio
import base64
import struct
import sys
import time
import zlib
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.live_voice import LiveVoiceLink  # noqa: E402
from app.config import settings  # noqa: E402

STEP_TIMEOUT = 30.0
SCREEN_NUMBER = "4711"

INSTRUCTION = (
    "You are the IncidentOps War Room voice assistant in a test. Reply in English, in one short sentence. "
    "When asked to show something on screen, call the show_on_screen tool. You may receive frames of the "
    "user's shared screen as video; when asked about it, read what is on it exactly."
)

# ----------------------------------------------------------------------------- a tiny PNG with digits

_FONT = {  # 5x7 bitmap digits
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
}


def digits_png(text: str, scale: int = 24, pad: int = 2) -> bytes:
    """A black-on-white grayscale PNG of the digits in ``text`` (no imaging library needed)."""
    cols = len(text) * 6 - 1 + 2 * pad
    rows = 7 + 2 * pad
    grid = [[255] * cols for _ in range(rows)]
    for i, ch in enumerate(text):
        for y, line in enumerate(_FONT[ch]):
            for x, bit in enumerate(line):
                if bit == "1":
                    grid[pad + y][pad + i * 6 + x] = 0
    width, height = cols * scale, rows * scale
    raw = bytearray()
    for row in grid:
        line = bytes(v for v in row for _ in range(scale))
        for _ in range(scale):
            raw += b"\x00" + line

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + chunk(b"IEND", b"")
    )


def resample_24k_to_16k(pcm: bytes) -> bytes:
    """Linear-interpolation resample of 16-bit mono PCM from 24 kHz to 16 kHz."""
    n = len(pcm) // 2
    src = struct.unpack(f"<{n}h", pcm[: n * 2])
    out = []
    pos = 0.0
    while pos < n - 1:
        i = int(pos)
        frac = pos - i
        out.append(int(src[i] * (1 - frac) + src[i + 1] * frac))
        pos += 1.5
    return struct.pack(f"<{len(out)}h", *out)


# ----------------------------------------------------------------------------- the probe


class Probe:
    def __init__(self) -> None:
        self.turn_done = asyncio.Event()
        self.audio = bytearray()
        self.first_audio_at: float | None = None
        self.transcripts: list[tuple[str, str]] = []
        self.tool_calls: list[tuple[str, dict]] = []
        self.unavailable: list[str] = []
        self.resumption_handles = 0

    def reset_turn(self) -> None:
        self.turn_done.clear()
        self.audio = bytearray()
        self.first_audio_at = None

    async def send_json(self, msg: dict[str, Any]) -> None:
        kind = msg.get("type")
        if kind == "audio_chunk":
            if self.first_audio_at is None:
                self.first_audio_at = time.perf_counter()
            self.audio += base64.b64decode(msg["data"])
        elif kind == "turn_complete":
            self.turn_done.set()
        elif kind in {"live_unavailable", "error"}:
            self.unavailable.append(msg.get("message", kind))

    async def on_transcript(self, speaker: str, text: str) -> None:
        self.transcripts.append((speaker, text))

    async def on_tool(self, name: str, args: dict) -> dict:
        self.tool_calls.append((name, args))
        return {
            "panel": args.get("panel", "overview"),
            "title": "Pre-Checks & Rollback Plan",
            "now_showing": {"rollback_plan": "Revert batch_table_registry.yaml and re-trigger the previous job."},
        }

    def said(self, speaker: str, since: int = 0) -> str:
        return " ".join(t for s, t in self.transcripts[since:] if s == speaker)


class SmokeLink(LiveVoiceLink):
    """The real link, also counting session-resumption updates."""

    probe: Probe

    async def _handle_event(self, event: Any) -> None:
        if getattr(event, "live_session_resumption_update", None) is not None:
            self.probe.resumption_handles += 1
        await super()._handle_event(event)


async def wait_turn(probe: Probe, timeout: float = STEP_TIMEOUT) -> bool:
    try:
        await asyncio.wait_for(probe.turn_done.wait(), timeout)
        return True
    except asyncio.TimeoutError:
        return False


async def settle(probe: Probe, quiet: float = 3.0) -> None:
    """Let any follow-up turn (e.g. the reply after a tool result) finish before the next step."""
    while True:
        probe.reset_turn()
        if not await wait_turn(probe, quiet):
            return


async def main(report: str | None) -> int:
    if settings.gemini_mode.lower() not in {"adc", "live"}:
        print("GEMINI_MODE is 'mock'. Set GEMINI_MODE=adc (or live) in backend/.env to test real Gemini Live.")
        return 2

    probe = Probe()
    link = SmokeLink(
        settings, lambda: INSTRUCTION, probe.send_json, label="live-smoke",
        on_tool_call=probe.on_tool, on_transcript=probe.on_transcript,
    )
    link.probe = probe
    results: list[tuple[str, bool | None, str]] = []

    def record(step: str, ok: bool | None, detail: str) -> None:
        results.append((step, ok, detail))
        mark = "PASS" if ok else ("INFO" if ok is None else "FAIL")
        print(f"[{mark}] {step}: {detail}", flush=True)

    print(f"Model {settings.gemini_live_model} in {settings.gcp_live_location} (mode {settings.gemini_mode})\n")
    try:
        # 1. connect
        t0 = time.perf_counter()
        ok = await link.connect()
        record("connect", ok, f"{(time.perf_counter() - t0) * 1000:.0f} ms; features {link.features}")
        if not ok:
            return 1

        # 2. speak: text in, audio + transcript out
        probe.reset_turn()
        mark = len(probe.transcripts)
        sent = time.perf_counter()
        await link.speak("Say exactly this sentence: Please check the batch run audit table.")
        done = await wait_turn(probe)
        ttfa = (probe.first_audio_at - sent) * 1000 if probe.first_audio_at else None
        spoken_audio = bytes(probe.audio)
        heard = probe.said("bot", mark)
        record(
            "speak",
            done and len(spoken_audio) > 0 and bool(heard),
            f"time to first audio {ttfa:.0f} ms, {len(spoken_audio) / 48000:.1f} s of audio, transcript: {heard!r}"
            if ttfa else f"no audio (turn complete: {done})",
        )

        # 3. tool call
        probe.reset_turn()
        await link.speak("Show the rollback plan on screen now, using your tool.")
        await wait_turn(probe)
        await settle(probe)  # the reply to the tool result comes in a follow-up turn
        record("tool call", bool(probe.tool_calls), f"calls: {probe.tool_calls}")

        # 4. screen: send frames of a number, then ask for it
        frame = digits_png(SCREEN_NUMBER)
        for _ in range(3):
            await link.send_video(frame, mime_type="image/png")
            await asyncio.sleep(0.5)
        probe.reset_turn()
        mark = len(probe.transcripts)
        await link.speak("What number is written on my shared screen right now? Answer with just the number.")
        await wait_turn(probe)
        answer = probe.said("bot", mark)
        record("screen", SCREEN_NUMBER in answer.replace(" ", "").replace(",", ""), f"answer: {answer!r}")

        await settle(probe)

        # 5. mic path: feed the assistant's own sentence back in as 16 kHz microphone audio
        if spoken_audio:
            mic = resample_24k_to_16k(spoken_audio)
            mark = len(probe.transcripts)
            probe.reset_turn()
            chunk = 3200  # 100 ms at 16 kHz, 16-bit
            for i in range(0, len(mic), chunk):
                await link.send_audio(mic[i: i + chunk])
                await asyncio.sleep(0.1)
            for _ in range(15):  # 1.5 s of silence so voice activity detection ends the turn
                await link.send_audio(b"\x00" * chunk)
                await asyncio.sleep(0.1)
            await link.send_activity_end()
            await wait_turn(probe)
            heard_in = probe.said("sre", mark)
            record("mic path", "audit" in heard_in.lower(), f"input transcription: {heard_in!r}")
        else:
            record("mic path", False, "skipped: no audio from step 2 to replay")

        # 6. resumption handle (info)
        record("resumption", None, f"{probe.resumption_handles} session-resumption update(s) seen")
        if probe.unavailable:
            record("errors", False, "; ".join(probe.unavailable))
    finally:
        await link.close()

    passed = sum(1 for _, ok, _ in results if ok)
    checked = sum(1 for _, ok, _ in results if ok is not None)
    print(f"\n{passed}/{checked} checks passed")
    if report:
        lines = [
            f"# Gemini Live smoke test: {settings.gemini_live_model}",
            "",
            f"Date: {time.strftime('%Y-%m-%d %H:%M')} · region {settings.gcp_live_location} · mode {settings.gemini_mode}",
            "",
            "| Step | Result | Detail |",
            "|---|---|---|",
        ]
        for step, ok, detail in results:
            mark = "PASS" if ok else ("info" if ok is None else "FAIL")
            lines.append(f"| {step} | {mark} | {detail.replace('|', '/')} |")
        lines += ["", f"**{passed}/{checked} checks passed.**", ""]
        Path(report).write_text("\n".join(lines), encoding="utf-8")
        print(f"Report saved to {report}")
    return 0 if passed == checked else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--report", help="write a Markdown report to this path")
    raise SystemExit(asyncio.run(main(parser.parse_args().report)))
