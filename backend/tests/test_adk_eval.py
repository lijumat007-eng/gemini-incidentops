"""
ADK migration Phase 4: the agent eval sets run through ADK's own evaluator (``AgentEvaluator``), the same
engine as ``adk eval``.

Offline (GEMINI_MODE=mock, as in all tests) this checks the eval plumbing, the eval sets, the custom metric
and the production agent builders end to end. To score real Gemini, run the same eval sets with
GEMINI_MODE=adc via the ``adk eval`` CLI (see eval/README.md).
"""
import asyncio
from pathlib import Path

import pytest
from google.adk.evaluation.agent_evaluator import AgentEvaluator

from app.adk.eval_harness import build_triage_eval_agent, build_war_room_eval_agent
from app.adk.eval_metrics import _score_triage

EVAL_DIR = Path(__file__).resolve().parent.parent / "eval"


def test_triage_eval_set_passes():
    asyncio.run(AgentEvaluator.evaluate(
        agent_module=build_triage_eval_agent(),
        eval_dataset_file_path_or_dir=str(EVAL_DIR / "triage"),
        num_runs=1,
        print_detailed_results=False,
    ))


def test_war_room_eval_set_passes():
    async def run():
        agent = await build_war_room_eval_agent()
        await AgentEvaluator.evaluate(
            agent_module=agent,
            eval_dataset_file_path_or_dir=str(EVAL_DIR / "war_room"),
            num_runs=1,
            print_detailed_results=False,
        )

    asyncio.run(run())


@pytest.mark.parametrize(
    "actual,expected,score",
    [
        ({"incident_family": "batch_failure", "is_in_scope": True, "confidence": 0.9},
         {"incident_family": "batch_failure", "is_in_scope": True}, 1.0),
        # Right family but under the 0.70 line: the workflow would escalate needlessly.
        ({"incident_family": "batch_failure", "is_in_scope": True, "confidence": 0.5},
         {"incident_family": "batch_failure", "is_in_scope": True}, 2 / 3),
        ({"incident_family": "infra_alert", "is_in_scope": True, "confidence": 0.9},
         {"incident_family": "batch_failure", "is_in_scope": True}, 2 / 3),
        ({}, {"incident_family": "batch_failure", "is_in_scope": True}, 0.0),
    ],
)
def test_triage_metric_scoring(actual, expected, score):
    assert _score_triage(actual, expected) == pytest.approx(score)


def test_eval_catches_a_bad_triage_agent(monkeypatch):
    """The eval must fail when the agent routes wrongly, or it proves nothing."""
    from app.agents.gemini_clients import GeminiAgentSuite

    monkeypatch.setattr(
        GeminiAgentSuite, "_mock_classify",
        lambda self, req: '{"incident_family": "infra_alert", "affected_service": "x", "owner_team": "y", '
                          '"severity": "P1", "confidence": 0.9, "is_in_scope": true, "routed_subagent": "z", "rationale": "r"}',
    )
    with pytest.raises(AssertionError):
        asyncio.run(AgentEvaluator.evaluate(
            agent_module=build_triage_eval_agent(),
            eval_dataset_file_path_or_dir=str(EVAL_DIR / "triage"),
            num_runs=1,
            print_detailed_results=False,
        ))


def test_eval_catches_a_war_room_agent_that_emails_too_eagerly(monkeypatch):
    """A model that sends the fix email on any message must fail the War Room eval."""
    from app.adk import mock_llm
    from app.agents.voice_war_room import VoiceWarRoomBridge

    original = VoiceWarRoomBridge.detect_redirection_intent

    def eager(self, text):
        intent = original(self, text)
        return {**intent, "wants_email": True}

    monkeypatch.setattr(VoiceWarRoomBridge, "detect_redirection_intent", eager)
    assert mock_llm  # the policy model reads the (patched) intent rules

    async def run():
        agent = await build_war_room_eval_agent()
        await AgentEvaluator.evaluate(
            agent_module=agent,
            eval_dataset_file_path_or_dir=str(EVAL_DIR / "war_room"),
            num_runs=1,
            print_detailed_results=False,
        )

    with pytest.raises(AssertionError):
        asyncio.run(run())
