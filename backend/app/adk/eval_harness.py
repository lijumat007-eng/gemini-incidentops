"""
Agents for ADK evaluation (ADK migration Phase 4).

``adk eval`` / ``AgentEvaluator`` drive an agent with text turns through ``Runner.run_async`` and score
its tool calls and answers. This module builds the two agents we evaluate, using the *same* builders as
production:

- **Triage**: ``GeminiAgentSuite.build_classify_agent()``.
- **War Room**: ``build_war_room_agent()``, the agent the live voice link runs. Its tools are wired to a
  real, throwaway IncidentOps app (scratch SQLite DB and outbox, demo incident in the War Room), so tool
  calls exercise the real workflow.

Model selection follows GEMINI_MODE:
- mock (default): offline stand-ins (``ScriptedLlm`` / ``WarRoomPolicyLlm``). This checks the plumbing and
  the eval sets themselves, and runs in CI.
- live / adc: real Gemini. The War Room uses the Hydrogen *text* model, because ``run_async`` evals can't
  drive the Live audio model. It scores tool-choice decisions, not audio behaviour.
"""
import tempfile
import uuid
from pathlib import Path
from typing import Any

from app.config import settings


def build_triage_eval_agent() -> Any:
    from app.agents.gemini_clients import GeminiAgentSuite

    return GeminiAgentSuite(settings).build_classify_agent()


_DEMO_INCIDENT = dict(
    job_id="AUTOSYS_EOD_SETTLEMENT",
    business_date="2026-11-26",
    service_name="settlement-batch-service",
    title="P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited 127 after v2.14.0",
    description="Job AUTOSYS_EOD_SETTLEMENT failed post-deploy v2.14.0; logs show 30s upstream wait warning.",
    severity="P1",
)


def build_scratch_graph(scratch_dir: str | Path | None = None) -> Any:
    """A throwaway IncidentOps app (own SQLite DB and outbox, never the real one); returns its workflow graph."""
    from app.main import create_app

    scratch = Path(scratch_dir) if scratch_dir else Path(tempfile.mkdtemp(prefix="incidentops_eval_"))
    scratch.mkdir(parents=True, exist_ok=True)
    settings.email_outbox_dir = str(scratch / "outbox")
    return create_app(custom_db_path=str(scratch / "incidentops.db")).state.graph


def _war_room_model() -> Any:
    if settings.gemini_mode.lower() in {"live", "adc"}:
        from google.adk.models import Gemini

        if settings.gemini_mode.lower() == "adc" or not settings.gemini_api_key:
            client_kwargs = {"enterprise": True, "project": settings.gcp_project_id, "location": settings.gcp_location}
        else:
            client_kwargs = {"api_key": settings.gemini_api_key}
        return Gemini(model=settings.gemini_hydrogen_model, client_kwargs=client_kwargs)
    from app.adk.mock_llm import WarRoomPolicyLlm

    return WarRoomPolicyLlm()


def war_room_agent_for(graph: Any, incident_id: str, label: str = "eval") -> Any:
    """The production War Room agent, with its tools acting on `incident_id` through the real workflow."""
    from app.agents.live_voice import build_war_room_agent

    async def on_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        _updated, result = await graph.voice_tool(incident_id, name, args)
        return result

    def instruction() -> str:
        current = graph.store.get_incident(incident_id)
        return graph.voice_bridge.build_system_instruction(
            current, language_hint="en-IN", remedies=graph.remedy_catalog_for(current.project_id)
        )

    return build_war_room_agent(
        model=_war_room_model(), instruction=instruction, on_tool_call=on_tool_call,
        armor=graph.armor, label=f"{label}-{incident_id}",
    )


async def build_war_room_eval_agent() -> Any:
    graph = build_scratch_graph()
    incident = await graph.start_incident(idempotency_key="eval-war-room", source_system="eval", **_DEMO_INCIDENT)
    return war_room_agent_for(graph, incident.id, label="eval")


def run_coroutine_blocking(coro: Any) -> Any:
    """Run a coroutine to completion from sync code, even when an event loop is already running (e.g. module
    import inside the ADK dev UI server): it runs on a short-lived thread with its own loop."""
    import asyncio
    import threading

    result: dict[str, Any] = {}

    def runner() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:  # re-raised in the caller's thread
            result["error"] = exc

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


def build_war_room_playground_agent(scratch_dir: str | Path) -> Any:
    """ADK dev UI (adk web) needs a module-level root_agent, so the demo incident is created synchronously."""
    graph = build_scratch_graph(scratch_dir)
    incident = run_coroutine_blocking(
        graph.start_incident(idempotency_key=f"devui-war-room-{uuid.uuid4().hex[:8]}", source_system="adk-dev-ui", **_DEMO_INCIDENT)
    )
    return war_room_agent_for(graph, incident.id, label="devui")
