"""ADK dev UI (adk web) entry: the triage (classify) agent on its own. Paste an incident report to see its routing."""
from app.adk.eval_harness import build_triage_eval_agent

root_agent = build_triage_eval_agent()
