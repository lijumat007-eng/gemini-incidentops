"""
Custom ADK eval metrics (ADK migration Phase 4). Referenced from eval/*/test_config.json by dotted path.

triage_fields_match: scores the triage agent's structured answer against the expected one. Exact text
matching (ROUGE) is the wrong tool for JSON whose rationale wording legitimately varies; what matters is
the routing decision: incident family, whether it is in scope, and whether confidence lands on the right
side of the 0.70 escalation threshold the workflow uses.
"""
import json
import re
from typing import Any, Optional

from google.adk.evaluation.eval_case import Invocation
from google.adk.evaluation.eval_metrics import EvalMetric
from google.adk.evaluation.evaluator import EvalStatus, EvaluationResult, PerInvocationResult

ESCALATION_CONFIDENCE = 0.70


def _response_json(invocation: Optional[Invocation]) -> dict[str, Any]:
    if invocation is None or invocation.final_response is None:
        return {}
    text = "".join(p.text or "" for p in (invocation.final_response.parts or []))
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _score_triage(actual: dict[str, Any], expected: dict[str, Any]) -> float:
    if not actual:
        return 0.0
    checks = []
    if "incident_family" in expected:
        checks.append(actual.get("incident_family") == expected["incident_family"])
    if "is_in_scope" in expected:
        checks.append(bool(actual.get("is_in_scope")) == bool(expected["is_in_scope"]))
        try:
            confident = float(actual.get("confidence", 0.0)) >= ESCALATION_CONFIDENCE
        except (TypeError, ValueError):
            confident = False
        # In scope must clear the threshold (no needless escalation); out of scope must not.
        checks.append(confident == bool(expected["is_in_scope"]))
    return sum(checks) / len(checks) if checks else 0.0


# Common Hindi / Malayalam / Tamil words seen in Romanised War Room replies (whole-word match only). Used to
# check that an English War Room session answers in English (the 2026-11-29 baseline caught Hinglish replies).
_NON_ENGLISH_MARKERS = re.compile(
    r"\b("
    r"hai|hain|kiya|kiye|karo|karna|kar|gaya|gayi|raha|rahi|rahe|mein|liye|aur|nahi|kya|kyunki|abhi|maine|"
    r"hisaab|saath|hoon|chahiye|kijiye|"
    r"aanu|cheythu|cheyyu|cheyyuka|ayakkunnu|ayachittund|illa|undu|sheri|"
    r"panniten|pannunga|anuppuren|irukku|aachu|puriyudhu"
    r")\b",
    re.IGNORECASE,
)


def non_english_words(text: str) -> list[str]:
    return sorted({m.group(0).lower() for m in _NON_ENGLISH_MARKERS.finditer(text or "")})


def reply_is_english(
    eval_metric: EvalMetric,
    actual_invocations: list[Invocation],
    expected_invocations: Optional[list[Invocation]] = None,
    conversation_scenario: Any = None,
) -> EvaluationResult:
    """1.0 when the agent's final reply contains none of the non-English marker words."""
    results: list[PerInvocationResult] = []
    for i, actual in enumerate(actual_invocations):
        text = ""
        if actual.final_response is not None:
            text = "".join(p.text or "" for p in (actual.final_response.parts or []))
        score = 0.0 if non_english_words(text) else 1.0
        expected = expected_invocations[i] if expected_invocations and i < len(expected_invocations) else None
        results.append(PerInvocationResult(
            actual_invocation=actual,
            expected_invocation=expected,
            score=score,
            eval_status=EvalStatus.PASSED if score >= 1.0 else EvalStatus.FAILED,
        ))
    overall = sum(r.score for r in results) / len(results) if results else 0.0
    return EvaluationResult(
        overall_score=overall,
        overall_eval_status=EvalStatus.PASSED if results and overall >= 1.0 else EvalStatus.FAILED,
        per_invocation_results=results,
    )


def triage_fields_match(
    eval_metric: EvalMetric,
    actual_invocations: list[Invocation],
    expected_invocations: Optional[list[Invocation]] = None,
    conversation_scenario: Any = None,
) -> EvaluationResult:
    expected_invocations = expected_invocations or []
    results: list[PerInvocationResult] = []
    for i, actual in enumerate(actual_invocations):
        expected = expected_invocations[i] if i < len(expected_invocations) else None
        score = _score_triage(_response_json(actual), _response_json(expected))
        results.append(PerInvocationResult(
            actual_invocation=actual,
            expected_invocation=expected,
            score=score,
            eval_status=EvalStatus.PASSED if score >= 1.0 else EvalStatus.FAILED,
        ))
    overall = sum(r.score for r in results) / len(results) if results else 0.0
    return EvaluationResult(
        overall_score=overall,
        overall_eval_status=EvalStatus.PASSED if results and overall >= 1.0 else EvalStatus.FAILED,
        per_invocation_results=results,
    )
