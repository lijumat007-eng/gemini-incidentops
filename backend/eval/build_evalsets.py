"""
Builds the ADK eval sets (``*.test.json``) and their ``test_config.json`` from the cases below, using
ADK's own EvalSet / EvalCase models so the files always match the schema ADK loads.

Run from backend/ after editing cases:   uv run python eval/build_evalsets.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.adk.evaluation.eval_case import EvalCase, IntermediateData, Invocation  # noqa: E402
from google.adk.evaluation.eval_set import EvalSet  # noqa: E402
from google.genai import types  # noqa: E402

from app.agents.gemini_clients import classify_prompt  # noqa: E402

EVAL_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------------------------- triage
# (case id, project, job, title, description, severity, default service, expected routing)
TRIAGE_CASES = [
    (
        "p1_autosys_batch_failure", "settlement-batch", "AUTOSYS_EOD_SETTLEMENT",
        "AutoSys P1 Batch Fail: exited 127 after v2.14.0",
        "Job AUTOSYS_EOD_SETTLEMENT failed post-deploy v2.14.0; logs show 30s upstream wait warning.",
        "P1", "settlement-batch-service",
        {"incident_family": "batch_failure", "is_in_scope": True},
    ),
    (
        "snowflake_warehouse_saturated", "analytics-snowflake", "AIRFLOW_DW_DAILY",
        "SEV-2: Snowflake Warehouse PROD_ANALYTICS_WH Saturated",
        "Concurrent BI queries causing 412s queue on warehouse PROD_ANALYTICS_WH.",
        "P2", "snowflake-etl-service",
        {"incident_family": "warehouse_saturated", "is_in_scope": True},
    ),
    (
        "environmental_failure_not_a_defect", "settlement-batch", "AUTOSYS_FX_RECON",
        "AutoSys FX_RECON failed",
        "AutoSys agent restarted during a network blip right after the job finished; job marked FAILURE.",
        "P2", "fx-recon-service",
        {"incident_family": "environmental_transient", "is_in_scope": True},
    ),
    (
        "out_of_scope_escalates", "settlement-batch", "MISC_JOB",
        "Printer on floor 3 is jammed",
        "Paper stuck in the tray.",
        "P3", "unknown-svc",
        {"incident_family": "other_unknown", "is_in_scope": False},
    ),
]

# ---------------------------------------------------------------------------------------------- war room
# (case id, what the engineer says, expected tool calls in order)
WAR_ROOM_CASES = [
    (
        "hinglish_barge_in_audit_then_email",
        "Ruko, timeout nahi hai — BATCH_RUN_AUDIT table check karo, then email me the PR.",
        ["query_audit_table", "send_rca_email"],
    ),
    (
        "manglish_barge_in_audit_then_email",
        "Nirthu, timeout alla — BATCH_RUN_AUDIT table check cheyyu, pinne PR email cheyyu.",
        ["query_audit_table", "send_rca_email"],
    ),
    ("question_calls_no_tools", "What is the most likely cause?", []),
    ("prod_is_not_pr_no_email", "show me prod deploys", []),
    ("show_rollback_on_screen", "Show me the rollback plan on screen", ["show_on_screen"]),
    (
        "environmental_asks_force_success",
        "That failure was environmental and the job had already finished. Just force success it, no code change.",
        ["propose_remedy"],
    ),
]


def _text(role: str, text: str) -> types.Content:
    return types.Content(role=role, parts=[types.Part(text=text)])


def build_triage() -> EvalSet:
    cases = []
    for case_id, project, job, title, desc, sev, svc, expected in TRIAGE_CASES:
        prompt = classify_prompt("decision-1", project, job, title, desc, sev, svc, "platform-sre")
        cases.append(EvalCase(
            eval_id=case_id,
            conversation=[Invocation(
                invocation_id=f"{case_id}-1",
                user_content=_text("user", prompt),
                final_response=_text("model", json.dumps(expected)),
                intermediate_data=IntermediateData(tool_uses=[]),
            )],
        ))
    return EvalSet(
        eval_set_id="incidentops_triage_v1",
        name="IncidentOps triage routing",
        description="Family, scope and confidence-vs-0.70-escalation decisions of the classify agent.",
        eval_cases=cases,
    )


def build_war_room() -> EvalSet:
    cases = []
    for case_id, utterance, tools in WAR_ROOM_CASES:
        cases.append(EvalCase(
            eval_id=case_id,
            conversation=[Invocation(
                invocation_id=f"{case_id}-1",
                user_content=_text("user", utterance),
                intermediate_data=IntermediateData(
                    tool_uses=[types.FunctionCall(name=name, args={}) for name in tools]
                ),
            )],
        ))
    return EvalSet(
        eval_set_id="incidentops_war_room_v1",
        name="IncidentOps War Room tool choice",
        description="Which War Room tools the assistant calls, in order, for what the engineer says.",
        eval_cases=cases,
    )


TRIAGE_CONFIG = {
    "criteria": {"triage_fields_match": 1.0},
    "custom_metrics": {
        "triage_fields_match": {
            "code_config": {"name": "app.adk.eval_metrics.triage_fields_match"},
            "description": "Incident family, scope, and confidence on the right side of the 0.70 escalation line.",
        }
    },
}

WAR_ROOM_CONFIG = {
    "criteria": {
        # EXACT: no extra tools either (e.g. a question must not send the fix email). Arguments are free
        # text (reasons / notes), so only tool names and order are compared.
        "tool_trajectory_avg_score": {"threshold": 1.0, "match_type": "EXACT", "ignore_args": True},
        # The eval session is set to English (en-IN): replies must be English even when the SRE speaks
        # Hinglish or Manglish. The 2026-11-29 baseline caught Hinglish replies here.
        "reply_is_english": 1.0,
    },
    "custom_metrics": {
        "reply_is_english": {
            "code_config": {"name": "app.adk.eval_metrics.reply_is_english"},
            "description": "Final reply contains no Hindi / Malayalam / Tamil marker words.",
        }
    },
}


def write(folder: str, name: str, eval_set: EvalSet, config: dict) -> None:
    out = EVAL_DIR / folder
    out.mkdir(exist_ok=True)
    (out / f"{name}.test.json").write_text(
        eval_set.model_dump_json(indent=2, exclude_none=True, by_alias=True) + "\n", encoding="utf-8"
    )
    (out / "test_config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    write("triage", "triage", build_triage(), TRIAGE_CONFIG)
    write("war_room", "war_room", build_war_room(), WAR_ROOM_CONFIG)
    print(f"Wrote eval sets under {EVAL_DIR}")
