"""ADK eval entry point for the triage (classify) agent. Run from backend/: see eval/README.md."""
from app.adk.eval_harness import build_triage_eval_agent

root_agent = build_triage_eval_agent()
