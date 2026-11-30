"""ADK eval entry point for the War Room agent (real tools on a throwaway incident). See eval/README.md."""
from contextlib import AsyncExitStack

from app.adk.eval_harness import build_war_room_eval_agent


async def get_agent_async():
    # ADK's contract (adk eval CLI and AgentEvaluator): return (agent, cleanup handle).
    return await build_war_room_eval_agent(), AsyncExitStack()
