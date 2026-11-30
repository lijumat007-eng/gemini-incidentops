"""
ADK dev UI (adk web) entry: the War Room assistant (same agent as live voice, text mode) with its real tools,
acting on a demo P1 incident in a throwaway app (backend/data/devui/war_room). Try "check BATCH_RUN_AUDIT",
"show me the rollback plan on screen", or "it was environmental, just force success".
"""
from pathlib import Path

from app.adk.eval_harness import build_war_room_playground_agent

root_agent = build_war_room_playground_agent(Path(__file__).resolve().parents[2] / "data" / "devui" / "war_room")
