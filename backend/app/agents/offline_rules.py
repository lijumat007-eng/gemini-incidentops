"""
OFFLINE DEMO RULES: the stand-in "model" used only when GEMINI_MODE=mock (tests, offline demos, evals).

These rules know the two bundled demo projects (settlement-batch on AutoSys, analytics-snowflake on Airflow):
their audit columns, the v2.14.0 deploy story, the runbook IDs. They are deliberately kept out of the real
path. With GEMINI_MODE=live/adc the agents always ask Gemini, and when Gemini is unavailable they use the
generic, data-derived fallbacks in gemini_clients.py, which never mention any demo project.

A team adopting IncidentOps for its own applications never needs to touch this file.
"""
from typing import Any

from app.models import RCAHypothesis, TriageResult



def _regexes():
    # Shared with the real path; imported lazily (gemini_clients imports this module).
    from app.agents.gemini_clients import DUPLICATE_LOAD_RE, ENVIRONMENTAL_RE

    return ENVIRONMENTAL_RE, DUPLICATE_LOAD_RE


def demo_classify(
    job_id: str, title: str, description: str, severity: str,
    project_id: str, default_service: str, owner_team: str,
) -> TriageResult:
    env_re, _ = _regexes()
    is_environmental = bool(env_re.search(f"{title} {description}"))
    is_snowflake = project_id == "analytics-snowflake" or "snowflake" in title.lower() or "warehouse" in description.lower()
    is_batch = "autosys" in job_id.lower() or "batch" in title.lower() or "eod" in job_id.lower()
    in_scope = is_batch or is_snowflake or is_environmental or project_id != "settlement-batch"
    family = (
        "environmental_transient" if is_environmental
        else "warehouse_saturated" if is_snowflake
        else "batch_failure" if is_batch
        else "infra_alert"
    )
    return TriageResult(
        incident_family=family if in_scope else "other_unknown",
        affected_service=default_service if in_scope else "unknown-service",
        owner_team=owner_team,
        severity=severity if severity in {"P1", "P2", "P3"} else "P1",
        confidence=0.92 if in_scope else 0.45,
        is_in_scope=in_scope,
        routed_subagent=f"{project_id}-rca-argon" if in_scope else "human-triage",
        rationale=f"Closed-set Decision 1 matched '{job_id}' under project '{project_id}' ({family}).",
    )


def _demo_audit_rca(job_id: str, top: dict[str, Any]) -> list[RCAHypothesis] | None:
    if top.get("mapping_status") == "MISSING_TABLE_MAPPING":
        return [
            RCAHypothesis(
                id="HYP-MAPPING-01",
                title=f"Missing table mapping for {top.get('target_table')} after v2.14.0 deploy",
                summary=(
                    f"Verified via BATCH_RUN_AUDIT ({top.get('job_id')} / {top.get('business_date')}): "
                    f"mapping_status={top.get('mapping_status')} ({top.get('error_code')}). {top.get('detail', '')}"
                ),
                confidence=0.96,
                evidence_for=[
                    f"DB-AUDIT-{job_id}-{top.get('business_date')}: {top.get('detail', '')}",
                    "DEP-20261126-14: v2.14.0 modified config/batch_table_registry.yaml",
                    "RB-BATCH-001: Runbook confirms registry PR fix for MISSING_TABLE_MAPPING",
                ],
            ),
            RCAHypothesis(
                id="HYP-TIMEOUT-02",
                title="Transient DB connection timeout",
                summary="Initial log warning mentioned 30s wait, but BATCH_RUN_AUDIT proves deterministic mapping error.",
                confidence=0.12,
                evidence_for=[f"LOG-{job_id}: Upstream query wait exceeded 30s threshold"],
                evidence_against=[f"DB-AUDIT-{job_id}: error_code=ERR_MAP_404 (MISSING_TABLE_MAPPING)"],
            ),
        ]
    if top.get("status") == "WAREHOUSE_SATURATED":
        return [
            RCAHypothesis(
                id="HYP-SNOW-WH-01",
                title=f"Snowflake warehouse {top.get('warehouse_name')} saturated ({top.get('queued_overload_sec')}s queue)",
                summary=f"Verified via ETL_PIPELINE_AUDIT ({top.get('dag_id')}): {top.get('detail', '')}",
                confidence=0.95,
                evidence_for=[
                    f"DB-AUDIT-{job_id}: {top.get('detail', '')}",
                    "RB-SNOW-001: Runbook recommends multi-cluster scale-out for queued overload.",
                ],
            )
        ]
    return None


def demo_rca(
    job_id: str, description: str, project_id: str, evidence: str = "", audit_rows: list[dict[str, Any]] | None = None,
) -> list[RCAHypothesis]:
    env_re, dup_re = _regexes()
    dup = dup_re.search(evidence or "")
    if dup:
        line = next((ln for ln in evidence.splitlines() if "duplicate_file_loads" in ln), dup.group(0))
        return [
            RCAHypothesis(
                id="HYP-DUPLICATE-LOAD-01",
                title=f"Upstream file loaded twice: {job_id} control totals inflated",
                summary=f"The data-quality check found the same upstream file loaded more than once. {line[:300]}",
                confidence=0.9,
                evidence_for=[line[:200]],
                unresolved_questions=["Why did the loader accept a file with an already-loaded checksum?"],
            )
        ]
    # A specific data-check finding beats a generic audit status; the audit story comes next.
    if audit_rows:
        known = _demo_audit_rca(job_id, audit_rows[0])
        if known:
            return known
    if env_re.search(description or ""):
        return [
            RCAHypothesis(
                id="HYP-ENV-01",
                title=f"Environmental failure of {job_id}, not a code defect",
                summary=f"Reported symptom points at the environment, not the job: {description[:200]}",
                confidence=0.85,
                evidence_for=[f"LOG-{job_id}: {description[:140]}"],
                unresolved_questions=["Did the job's work complete before the failure (audit table)?"],
            )
        ]
    if project_id == "analytics-snowflake":
        return [
            RCAHypothesis(
                id="HYP-SNOW-01",
                title=f"Snowflake warehouse contention impacting {job_id}",
                summary=f"Reported symptom: {description}. ETL_PIPELINE_AUDIT has not been queried yet.",
                confidence=0.68,
                evidence_for=[f"LOG-{job_id}: {description[:140]}"],
                unresolved_questions=["Has ETL_PIPELINE_AUDIT been checked for queued overload?"],
            )
        ]
    return [
        RCAHypothesis(
            id="HYP-TIMEOUT-01",
            title="Upstream DB query timeout during EOD batch execution",
            summary=(
                f"AutoSys job {job_id} exited with code 127 after a 30s upstream query wait warning. "
                "Recent deploy v2.14.0 also touched batch_table_registry.yaml; BATCH_RUN_AUDIT has not been queried yet."
            ),
            confidence=0.62,
            evidence_for=[f"LOG-{job_id}: Upstream query wait exceeded 30s threshold"],
            evidence_against=["DEP-20261126-14: v2.14.0 changed config/batch_table_registry.yaml"],
            unresolved_questions=["Has BATCH_RUN_AUDIT been checked by job_id and business_date?"],
        )
    ]
