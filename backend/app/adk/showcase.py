"""
Startup showcase seed for Cloud Run (``APP_ENV=cloudrun`` or ``SEED_SHOWCASE_ON_EMPTY=true``).

When a new Cloud Run revision starts with an empty container SQLite database, this seeds two
realistic showcase incidents (one resolved with a published Learning Card, one active in the
Voice War Room) through ``IncidentStateStore`` so judges never land on an empty dashboard.
``servicenow_sys_id`` is kept ``None`` so showcase incidents never mutate external ServiceNow tickets.
"""
from datetime import date
import logging

from app.adk.state_store import IncidentStateStore
from app.agents.voice_war_room import VoiceWarRoomBridge
from app.config import Settings
from app.config_loader import ProjectRegistry
from app.models import (
    ActionProposal,
    AgentHandoff,
    EmailApprovalRecord,
    EvidenceReference,
    ExecutionResult,
    IncidentRecord,
    IncidentStatus,
    LearningCard,
    RCAHypothesis,
    SharedCanvasState,
    TriageResult,
    VoiceTranscriptTurn,
)
from app.store.database import IncidentStore

logger = logging.getLogger(__name__)


async def seed_showcase_if_empty(
    state_store: IncidentStateStore,
    store: IncidentStore,
    registry: ProjectRegistry,
    settings: Settings,
) -> int:
    """Populate two showcase incidents and one published Learning Card when no incidents exist."""
    if store.list_incidents():
        return 0

    today = date.today().isoformat()
    proj = registry.get_project("settlement-batch")
    datastore_id = (
        (proj.grounding.rag or {}).get("datastore_id") if proj else None
    ) or "ds-settlement-runbooks-v1_1796298494487"
    stakeholders = [s.model_dump() for s in proj.stakeholders] if proj else []
    meeting_link = proj.meeting_url if proj else ""

    voice_bridge = VoiceWarRoomBridge(settings)

    # 1. Resolved showcase incident (shows end-to-end grounded RCA, War Room, live fix, Learning Card)
    inc1 = IncidentRecord(
        id="INCOPS-DEMO-001",
        idempotency_key="showcase-duplicate-load-001",
        project_id="settlement-batch",
        servicenow_number="DEMO-INC001",
        source_system="showcase",
        job_id="AUTOSYS_EOD_SETTLEMENT",
        business_date=today,
        service_name="settlement-batch-service",
        severity="P1",
        title="AutoSys P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited with code 2",
        description=(
            f"Job AUTOSYS_EOD_SETTLEMENT failed with exit code 2: control total mismatch, the "
            f"settlement total does not match the upstream manifest. Business date {today}."
        ),
        status=IncidentStatus.VERIFIED_RESOLVED,
        current_stage="06_HITL_FIX_AND_LEARN",
        active_agent="learning-memory-agent",
        voice_required=True,
        meeting_link=meeting_link,
        stakeholders=stakeholders,
        recommended_remedy="reverse_duplicate_load",
        remedy_rationale=(
            "Upstream file TXN_B02.csv was loaded twice; business logic PDF mandates reversing "
            "duplicate loads while keeping earliest ingestion ACTIVE, then re-running settlement."
        ),
        triage=TriageResult(
            incident_family="duplicate_data_load",
            affected_service="settlement-batch-service",
            owner_team="batch-platform-sre",
            severity="P1",
            confidence=0.98,
            is_in_scope=True,
            routed_subagent="batch-failure-agent",
            rationale="Duplicate upstream transaction file load tripped control-total manifest check.",
        ),
        evidence=[
            EvidenceReference(
                source_id=f"DQ-duplicate_file_loads-{today}",
                source_type="data_check",
                title="Data check FAILED: duplicate_file_loads",
                snippet="file_name=TXN_B02.csv, loads=2, first_load_id=14, last_load_id=17",
            ),
            EvidenceReference(
                source_id="DS-01-duplicate_data_load_rules",
                source_type="datastore_rag",
                title="Grounded Business Logic: duplicate_data_load_rules",
                snippet=(
                    "Keep earliest load_id ACTIVE and mark subsequent duplicate load_id rows in "
                    "UPSTREAM_FILES and TRANSACTIONS as REVERSED via reverse_duplicate_load, then rerun."
                ),
                citation_url="gs://incidentops-kb-gemini-inc-ops-hackathon/settlement-batch/duplicate_data_load_rules.pdf",
                version="gcs-rag",
            ),
            EvidenceReference(
                source_id=f"DB-AUDIT-AUTOSYS_EOD_SETTLEMENT-{today}",
                source_type="db_audit",
                title="Read-Only Query: BATCH_RUN_AUDIT",
                snippet="mapping_status=CONTROL_TOTAL_MISMATCH, error_code=CTRL_TOTAL_MISMATCH, rows_loaded=0",
            ),
        ],
        hypotheses=[
            RCAHypothesis(
                id="HYP-01",
                title="Duplicate upstream file load caused control total mismatch",
                summary=(
                    "TXN_B02.csv was ingested twice (load_id 14 and 17), doubling branch totals. "
                    "Per grounded duplicate_data_load_rules.pdf, reverse load_id 17 and re-run AUTOSYS_EOD_SETTLEMENT."
                ),
                confidence=0.95,
                evidence_for=[
                    f"DQ-duplicate_file_loads-{today}",
                    "DS-01-duplicate_data_load_rules",
                    f"DB-AUDIT-AUTOSYS_EOD_SETTLEMENT-{today}",
                ],
                is_confirmed=True,
            )
        ],
        voice_turns=[
            VoiceTranscriptTurn(
                speaker="bot",
                text=(
                    "Hello! DEMO-INC001 is active. Duplicate upstream file TXN_B02.csv caused a "
                    "control total mismatch (95% confidence). Shall I send reverse_duplicate_load for approval?"
                ),
                language_hint="en-IN",
                kind="briefing",
            ),
            VoiceTranscriptTurn(
                speaker="sre",
                speaker_name="Liju",
                text="Yes, send the duplicate-load reversal for HITL approval.",
                language_hint="en-IN",
            ),
        ],
        action_proposal=ActionProposal(
            proposal_id="PROP-DEMO001",
            remedy="reverse_duplicate_load",
            executor="actions",
            approve_label="Approve duplicate reversal",
            action_type="data_reverse_duplicate_load",
            target_env="prod-batch",
            title=f"Reverse duplicate upstream load for {today} and re-run AUTOSYS_EOD_SETTLEMENT",
            diff_summary="SELECT reverse_duplicate_loads(:business_date, :approver, :incident_id); SELECT simulate_job_run('AUTOSYS_EOD_SETTLEMENT', :business_date, :approver);",
            pre_checks=["Confirm duplicate load_id shares identical checksum in UPSTREAM_FILES"],
            rollback_plan="Re-activate reversed load_id rows in UPSTREAM_FILES if needed.",
            post_checks=["BATCH_RUN_AUDIT mapping_status = OK and duplicate_file_loads = 0 rows"],
            sandbox_dry_run_passed=True,
            sandbox_dry_run_summary="Pre-check PASSED: duplicate rows confirmed with identical checksum.",
        ),
        email_approval=EmailApprovalRecord(
            proposal_id="PROP-DEMO001",
            recipient="oncall-sre@example.com",
            subject=f"[P1] RCA & Approval Required: DEMO-INC001 (AUTOSYS_EOD_SETTLEMENT)",
            html_body="<p>Approved duplicate reversal &amp; settlement job re-run completed.</p>",
            approve_url="#approved-showcase",
            approved_by="oncall-sre",
            status="APPROVED",
        ),
        execution=ExecutionResult(
            remedy="reverse_duplicate_load",
            action_summary="Reversed duplicate upstream load and verified AUTOSYS_EOD_SETTLEMENT completed cleanly.",
            scheduler_action_id="ACT-DEMO001",
            post_check_passed=True,
            post_check_summary="Post-check PASSED: BATCH_RUN_AUDIT mapping_status=OK; data checks clean.",
        ),
        learning_card_id="LC-DEMO-001",
    )

    # 2. Active War Room incident ready for judges to open Live Voice / Approve immediately
    inc2 = IncidentRecord(
        id="INCOPS-DEMO-002",
        idempotency_key="showcase-missing-mapping-002",
        project_id="settlement-batch",
        servicenow_number="DEMO-INC002",
        source_system="showcase",
        job_id="AUTOSYS_EOD_SETTLEMENT",
        business_date=today,
        service_name="settlement-batch-service",
        severity="P1",
        title="P1 Batch Fail: AUTOSYS_EOD_SETTLEMENT exited 127 after v2.14.0",
        description=(
            f"Job AUTOSYS_EOD_SETTLEMENT failed post-deploy v2.14.0 with exit code 127 "
            f"(ERR_MAP_404): stage 2 could not resolve target_table SETTLEMENT_LEDGER_V2. Business date {today}."
        ),
        status=IncidentStatus.VOICE_BRIDGE_ACTIVE,
        current_stage="04_VOICE_WAR_ROOM",
        active_agent="gemini-3.8-live",
        voice_required=True,
        meeting_link=meeting_link,
        stakeholders=stakeholders,
        recommended_remedy="code_fix_pr",
        remedy_rationale=(
            "Grounds against missing_table_mapping_rules.pdf: release v2.14.0 renamed ledger to "
            "SETTLEMENT_LEDGER_V2 without updating batch_table_registry.yaml."
        ),
        triage=TriageResult(
            incident_family="missing_table_mapping",
            affected_service="settlement-batch-service",
            owner_team="batch-platform-sre",
            severity="P1",
            confidence=0.96,
            is_in_scope=True,
            routed_subagent="batch-failure-agent",
            rationale="Exit 127 post-deploy after v2.14.0 matches missing_table_mapping.",
        ),
        evidence=[
            EvidenceReference(
                source_id="DS-01-missing_table_mapping_rules",
                source_type="datastore_rag",
                title="Grounded Business Logic: missing_table_mapping_rules",
                snippet=(
                    "Verify BATCH_TABLE_REGISTRY against recent deploy v2.14.0 renaming target to "
                    "PROD_FINANCE.SETTLEMENT_LEDGER_V2; propose code_fix_pr or db_config_fix."
                ),
                citation_url="gs://incidentops-kb-gemini-inc-ops-hackathon/settlement-batch/missing_table_mapping_rules.pdf",
                version="gcs-rag",
            ),
            EvidenceReference(
                source_id=f"LOG-AUTOSYS_EOD_SETTLEMENT-{today}",
                source_type="log",
                title="AutoSys Execution Log (AUTOSYS_EOD_SETTLEMENT)",
                snippet="EXIT 127: target_table handle unresolved (ERR_MAP_404) after deploy v2.14.0.",
            ),
            EvidenceReference(
                source_id="DEP-20261126-14",
                source_type="deploy",
                title="Recent Deployment v2.14.0 (settlement-batch-service)",
                snippet="Updated eod_settlement.sql to reference SETTLEMENT_LEDGER_V2.",
            ),
        ],
        hypotheses=[
            RCAHypothesis(
                id="HYP-01",
                title="Missing SETTLEMENT_LEDGER_V2 mapping in batch_table_registry after v2.14.0",
                summary=(
                    "Deploy v2.14.0 switched settlement SQL to SETTLEMENT_LEDGER_V2 without registering the "
                    "table mapping (ERR_MAP_404). Open the War Room to inspect with Gemini Live Aoede or dispatch a PR."
                ),
                confidence=0.93,
                evidence_for=[
                    "DS-01-missing_table_mapping_rules",
                    f"LOG-AUTOSYS_EOD_SETTLEMENT-{today}",
                    "DEP-20261126-14",
                ],
                is_confirmed=False,
            )
        ],
        agent_handoffs=[
            AgentHandoff(
                from_agent="gemini-4-argon",
                to_agent="gemini-3.8-live",
                summary="Initial RCA ready with grounded PDF rules; handing off to Live Voice War Room.",
            )
        ],
        shared_canvas=SharedCanvasState(
            active_panel="overview",
            title="Initial Triage & Grounded Evidence (settlement-batch)",
            presenter_agent="gemini-4-argon",
            payload={
                "project_id": "settlement-batch",
                "job_id": "AUTOSYS_EOD_SETTLEMENT",
                "issue_type": "missing_table_mapping",
                "datastore": datastore_id,
            },
        ),
        context_budget={
            "total_chars": 640,
            "budget_chars": 12000,
            "dropped_evidence_count": 0,
            "allowed_tables": ["BATCH_RUN_AUDIT", "AUTOSYS_JOB_STATUS", "BATCH_TABLE_REGISTRY", "UPSTREAM_FILES"],
            "grounding": {
                "project_id": "settlement-batch",
                "rag_datastore": datastore_id,
                "datastore_search": {
                    "enabled": True,
                    "datastore_id": datastore_id,
                    "query": "settlement-batch AUTOSYS_EOD_SETTLEMENT missing table mapping",
                    "hits": 1,
                },
            },
        },
    )
    inc2.voice_turns.append(voice_bridge.initial_briefing(inc2, language_hint="en-IN"))

    await state_store.commit_state(inc1, author="showcase-seed")
    await state_store.record(
        inc1.id, "03_ANALYZE", "vertex-search-rag", "rag_datastore_queried",
        {"datastore_id": datastore_id, "hits": 1, "docs": ["Grounded Business Logic: duplicate_data_load_rules"]},
    )
    await state_store.record(
        inc1.id, "06_HITL_FIX_AND_LEARN", "oncall-sre", "pr_approved",
        {"proposal_id": "PROP-DEMO001", "channel": "dashboard", "remedy": "reverse_duplicate_load"},
    )
    await state_store.record(
        inc1.id, "06_HITL_FIX_AND_LEARN", "adk-graph", "resolved_and_card_drafted",
        {"card_id": "LC-DEMO-001"},
    )
    store.save_learning_card(
        LearningCard(
            card_id="LC-DEMO-001",
            version=1,
            symptom_fingerprint="AUTOSYS_EOD_SETTLEMENT|exit_2|CTRL_TOTAL_MISMATCH",
            service_name="settlement-batch-service",
            job_id="AUTOSYS_EOD_SETTLEMENT",
            root_cause="Duplicate upstream transaction file load doubled branch control totals.",
            approved_remedy="reverse_duplicate_load",
            preconditions=["Duplicate UPSTREAM_FILES rows share identical file_name and checksum"],
            evidence_sources=[
                f"DQ-duplicate_file_loads-{today}",
                "DS-01-duplicate_data_load_rules",
            ],
            status="PUBLISHED",
            owner="batch-platform-sre",
        )
    )

    await state_store.commit_state(inc2, author="showcase-seed")
    await state_store.record(
        inc2.id, "03_ANALYZE", "vertex-search-rag", "rag_datastore_queried",
        {"datastore_id": datastore_id, "hits": 1, "docs": ["Grounded Business Logic: missing_table_mapping_rules"]},
    )
    await state_store.record(
        inc2.id, "04_VOICE_WAR_ROOM", "gemini-3.8-live", "voice_bridge_opened", {"latency_ms": 420}
    )

    logger.info("Seeded 2 showcase incidents (INCOPS-DEMO-001, INCOPS-DEMO-002) into empty store.")
    return 2
