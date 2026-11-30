"""
ADK dev UI (adk web) entry: the real incident lifecycle Workflow, on a throwaway IncidentOps app.

Type an incident in the chat (plain text, or JSON such as
{"job_id": "AUTOSYS_FX_RECON", "description": "AutoSys agent restarted after the job finished"}) and watch every
node, route, agent call and pause in the Events / Trace views. Data lives in backend/data/devui/, never the real DB.
"""
from pathlib import Path

from google.adk.apps import App
from google.adk.apps._configs import ResumabilityConfig

from app.adk.eval_harness import build_scratch_graph

_SCRATCH = Path(__file__).resolve().parents[2] / "data" / "devui" / "incident_lifecycle"
_graph = build_scratch_graph(_SCRATCH)

# Resumable, so the pauses (human_triage / war_room / approval_gate) can be answered from the dev UI.
app = App(
    name="incident_lifecycle",
    root_agent=_graph.workflow,
    resumability_config=ResumabilityConfig(is_resumable=True),
)
