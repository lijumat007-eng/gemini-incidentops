"""
Portability: nothing demo-specific on the real path. With GEMINI_MODE=live/adc the agents always ask Gemini; the
bundled demo stories (v2.14.0 deploy, runbook IDs, BATCH_RUN_AUDIT wording) exist only in the offline stand-in
(app/agents/offline_rules.py). Fallbacks for when Gemini is unavailable are built from the data alone.
"""
import asyncio
import time

import pytest

from app.agents.gemini_clients import GeminiAgentSuite, RCAResult
from app.agents.voice_war_room import VoiceWarRoomBridge
from app.config import settings
from app.models import EvidenceReference, IncidentRecord, RCAHypothesis

DEMO_WORDS = ("v2.14.0", "DEP-20261126", "RB-BATCH", "BATCH_RUN_AUDIT", "SETTLEMENT", "settlement-batch")
MAPPING_ROW = {
    "job_id": "ORDERS_NIGHTLY", "business_date": "2026-11-29", "target_table": "ORDERS_V3",
    "mapping_status": "MISSING_TABLE_MAPPING", "error_code": "ERR_MAP_404", "detail": "no route for ORDERS_V3",
}


@pytest.fixture
def real_suite(monkeypatch):
    """A suite in real-Gemini mode; _run_agent is replaced per test, so nothing reaches the network."""
    monkeypatch.setattr(settings, "gemini_mode", "adc")
    suite = GeminiAgentSuite(settings)
    suite._client = None
    return suite


def _no_demo_text(hyps):
    text = " ".join(f"{h.id} {h.title} {h.summary} {h.evidence_for}" for h in hyps)
    return not any(w in text for w in DEMO_WORDS)


def test_real_path_always_asks_the_model_even_for_the_demo_audit_status(real_suite, monkeypatch):
    seen = {}

    async def fake_run_agent(agent, prompt, schema, label):
        seen["prompt"] = prompt
        return RCAResult(hypotheses=[RCAHypothesis(id="H1", title="Orders router lost ORDERS_V3", summary="s", confidence=0.8)])

    monkeypatch.setattr(real_suite, "_run_agent", fake_run_agent)
    hyps = asyncio.run(real_suite.synthesize_rca("ORDERS_NIGHTLY", "nightly orders failed", [], audit_rows=[MAPPING_ROW],
                                                 project_id="orders-platform"))
    assert [h.id for h in hyps] == ["H1"]  # the model's answer, not a canned demo hypothesis
    assert '"mapping_status": "MISSING_TABLE_MAPPING"' in seen["prompt"]  # audit rows reach the model as data


def test_rca_fallback_is_generic_and_low_confidence(real_suite, monkeypatch):
    async def unavailable(*a, **k):
        return None

    monkeypatch.setattr(real_suite, "_run_agent", unavailable)
    dq = EvidenceReference(source_id="DQ-x", source_type="data_check", title="Data check FAILED: orders_dupes",
                           snippet="2 duplicate orders", citation_url="pg://x", version="live")
    hyps = asyncio.run(real_suite.synthesize_rca("ORDERS_NIGHTLY", "nightly orders failed", [dq],
                                                 audit_rows=[MAPPING_ROW], project_id="orders-platform"))
    assert {h.id for h in hyps} == {"HYP-AUDIT-01", "HYP-DATA-01"}
    assert all(h.confidence <= 0.6 for h in hyps) and _no_demo_text(hyps)
    assert "MISSING_TABLE_MAPPING" in hyps[0].title  # read from the row itself

    nothing = asyncio.run(real_suite.synthesize_rca("ORDERS_NIGHTLY", "it broke", [], project_id="orders-platform"))
    assert nothing[0].id == "HYP-UNKNOWN-01" and nothing[0].confidence < 0.5


def test_triage_fallback_sends_the_incident_to_a_person(real_suite, monkeypatch):
    async def unavailable(*a, **k):
        return None

    monkeypatch.setattr(real_suite, "_run_agent", unavailable)
    t = asyncio.run(real_suite.classify_incident("ORDERS_NIGHTLY", "Orders failed", "exit 1", "P2",
                                                 project_id="orders-platform", default_service="orders-svc"))
    assert t.confidence < 0.70 and t.routed_subagent == "human-triage"  # the workflow escalates below 0.70
    assert t.affected_service == "orders-svc" and "settlement" not in t.rationale


def test_offline_stand_in_still_tells_the_demo_story():
    from app.agents.offline_rules import demo_rca

    hyps = demo_rca("AUTOSYS_EOD_SETTLEMENT", "failed", "settlement-batch", audit_rows=[
        {**MAPPING_ROW, "job_id": "AUTOSYS_EOD_SETTLEMENT", "target_table": "SETTLEMENT_LEDGER_V2"}])
    assert hyps[0].id == "HYP-MAPPING-01" and hyps[0].confidence >= 0.95


@pytest.mark.parametrize("lang", ["en-IN", "hi-en", "ml-en", "ta-en"])
def test_war_room_audit_reply_names_the_projects_own_table(lang):
    inc = IncidentRecord(
        id="INC-1", project_id="orders-platform", idempotency_key="k", job_id="ORDERS_NIGHTLY",
        business_date="2026-11-29", service_name="orders-svc", title="t", description="d", severity="P2",
        hypotheses=[RCAHypothesis(id="H1", title="Orders router lost ORDERS_V3", summary="s", confidence=0.9)],
    )
    reply = VoiceWarRoomBridge(settings).format_recheck_reply(
        inc, [MAPPING_ROW], time.perf_counter(), language_hint=lang, audit_table="ORDERS_AUDIT")
    assert "ORDERS_AUDIT" in reply.text and "Orders router lost ORDERS_V3 (90%)" in reply.text
    assert "BATCH_RUN_AUDIT" not in reply.text and "96%" not in reply.text
    assert reply.triggered_check == "query_orders_audit"


def test_a_stuck_model_call_times_out_to_the_safe_fallback(real_suite, monkeypatch):
    """A hung Gemini call (network stall, laptop sleep) must not block intake: the call is abandoned."""
    monkeypatch.setattr(settings, "gemini_call_timeout_sec", 1)

    class StuckRunner:
        def __init__(self, *a, **k):
            pass

        async def run_async(self, **kwargs):
            await asyncio.sleep(30)
            yield None

    import google.adk.runners as runners

    monkeypatch.setattr(runners, "Runner", StuckRunner)
    t0 = time.perf_counter()
    triage = asyncio.run(real_suite.classify_incident("JOB_X", "t", "d", "P2", project_id="p"))
    assert time.perf_counter() - t0 < 10
    assert triage.routed_subagent == "human-triage"  # the generic fallback sends it to a person
