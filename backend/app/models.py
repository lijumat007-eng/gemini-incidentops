from datetime import datetime, timezone
from enum import Enum
from typing import Any
from pydantic import BaseModel, Field


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IncidentStatus(str, Enum):
    IN_PROGRESS = "IN_PROGRESS"
    TRIAGING = "TRIAGING"
    ANALYZING = "ANALYZING"
    VOICE_BRIDGE_ACTIVE = "VOICE_BRIDGE_ACTIVE"
    AWAITING_EMAIL_APPROVAL = "AWAITING_EMAIL_APPROVAL"
    EXECUTING = "EXECUTING"
    VERIFIED_RESOLVED = "VERIFIED_RESOLVED"
    ESCALATED = "ESCALATED"
    FAILED = "FAILED"
    # Handed to another project (a new incident) or another ServiceNow group; this incident is closed.
    REASSIGNED = "REASSIGNED"
    # Resolved, closed or cancelled by someone in ServiceNow before IncidentOps finished.
    CLOSED_EXTERNALLY = "CLOSED_EXTERNALLY"


class RemediationFailedError(RuntimeError):
    """An approved fix could not be applied or its post-check failed. The incident is marked FAILED."""


class InvalidStateError(Exception):
    """Raised when an action is not allowed in the incident's current state (HTTP 409)."""


class TriageResult(BaseModel):
    incident_family: str
    affected_service: str
    owner_team: str
    severity: str
    confidence: float
    is_in_scope: bool = True
    routed_subagent: str
    rationale: str


class EvidenceReference(BaseModel):
    source_id: str
    source_type: str  # "runbook" | "log" | "db_audit" | "deploy" | "learning_card" | "servicenow"
    title: str
    snippet: str
    citation_url: str = ""
    version: str = "v1"
    timestamp: str = Field(default_factory=utc_now)


class RCAHypothesis(BaseModel):
    id: str
    title: str
    summary: str
    confidence: float
    evidence_for: list[str] = Field(default_factory=list)
    evidence_against: list[str] = Field(default_factory=list)
    unresolved_questions: list[str] = Field(default_factory=list)
    is_confirmed: bool = False


class VoiceTranscriptTurn(BaseModel):
    speaker: str  # "bot" | "sre" | "manager"
    speaker_name: str = ""  # display name of the human speaker in a shared War Room
    text: str
    language_hint: str = "en-IN"
    is_barge_in: bool = False
    latency_ms: int | None = None
    triggered_check: str | None = None
    kind: str = "message"  # "message" | "briefing" (the War Room's opening summary, re-localizable)
    timestamp: str = Field(default_factory=utc_now)


class ActionProposal(BaseModel):
    proposal_id: str
    # Which remedy from the project's catalog this proposal applies, and what approval executes.
    remedy: str = "code_fix_pr"  # code_fix_pr | force_success | rerun_job | close_no_action | <project-defined>
    executor: str = "git_pr_and_change"  # git_pr_and_change | actions | close_no_action
    approve_label: str = ""  # from the remedy's config; the UI and email fall back to a default
    blocking_precheck: bool = False  # a failed pre-check blocks this proposal
    action_type: str  # "git_pr_and_restart" | "scheduler_change_status" | "scheduler_rerun" | "close_incident" ...
    target_env: str = "prod-batch"
    title: str
    diff_summary: str
    pre_checks: list[str] = Field(default_factory=list)
    rollback_plan: str
    post_checks: list[str] = Field(default_factory=list)
    sandbox_dry_run_passed: bool = False
    sandbox_dry_run_summary: str = ""


class AgentHandoff(BaseModel):
    from_agent: str
    to_agent: str
    summary: str
    timestamp: str = Field(default_factory=utc_now)


class SharedCanvasState(BaseModel):
    active_panel: str = "overview"  # "overview" | "db_audit" | "diff_preview"
    title: str = "Incident Investigation Canvas"
    presenter_agent: str = "adk-orchestrator"
    payload: dict[str, Any] = Field(default_factory=dict)
    updated_at: str = Field(default_factory=utc_now)


class EmailApprovalRecord(BaseModel):
    # The signed token itself is never stored or returned by the API; it only travels in the email link.
    proposal_id: str = ""
    expires_at: str | None = None
    outbox_path: str | None = None
    recipient: str
    subject: str
    html_body: str
    approve_url: str  # stored with the token stripped
    sent_at: str = Field(default_factory=utc_now)
    approved_at: str | None = None
    approved_by: str | None = None
    # PENDING | APPROVED | REJECTED | SUPERSEDED | BLOCKED (failed pre-check: never emailed, can't be approved)
    status: str = "PENDING"
    rejected_reason: str | None = None


class ExecutionResult(BaseModel):
    remedy: str = "code_fix_pr"
    action_summary: str = ""  # what was done, in words (e.g. "AutoSys job X forced to SUCCESS")
    scheduler_action_id: str | None = None
    pr_number: str | None = None
    pr_url: str | None = None
    servicenow_change_number: str | None = None
    post_check_passed: bool = False
    post_check_summary: str = ""
    executed_at: str = Field(default_factory=utc_now)


class LearningCard(BaseModel):
    card_id: str
    version: int = 1
    symptom_fingerprint: str
    service_name: str
    job_id: str
    root_cause: str
    approved_remedy: str
    preconditions: list[str] = Field(default_factory=list)
    evidence_sources: list[str] = Field(default_factory=list)
    status: str = "DRAFT"  # "DRAFT" | "PUBLISHED" | "EXPIRED"
    owner: str = "batch-platform-sre"
    created_at: str = Field(default_factory=utc_now)


class AuditEvent(BaseModel):
    event_id: str
    incident_id: str
    stage: str
    actor: str
    action: str
    details: dict[str, Any] = Field(default_factory=dict)
    timestamp: str = Field(default_factory=utc_now)


class ReassignmentProposal(BaseModel):
    """Move this incident to another project and/or ServiceNow assignment group. Suggested by an agent (routing
    or the War Room) and applied only when a person approves; a person can also reassign directly."""

    project_id: str | None = None
    assignment_group: str = ""
    reason: str = ""
    suggested_by: str = ""
    confidence: float = 0.0
    status: str = "PENDING"  # PENDING | APPROVED | REJECTED
    created_at: str = Field(default_factory=utc_now)
    decided_by: str = ""
    decided_at: str = ""


class IncidentRecord(BaseModel):
    id: str
    idempotency_key: str
    project_id: str = "unassigned"
    servicenow_sys_id: str | None = None
    servicenow_number: str | None = None
    source_system: str = "autosys"
    job_id: str
    business_date: str
    service_name: str
    severity: str = "P1"
    title: str
    description: str
    status: IncidentStatus = IncidentStatus.IN_PROGRESS
    current_stage: str = "01_INTAKE"
    active_agent: str = "adk-orchestrator"
    voice_required: bool = False
    armor_flags: list[str] = Field(default_factory=list)
    context_budget: dict[str, Any] = Field(default_factory=dict)
    meeting_link: str | None = None
    stakeholders: list[dict[str, str]] = Field(default_factory=list)
    agent_handoffs: list[AgentHandoff] = Field(default_factory=list)
    shared_canvas: SharedCanvasState = Field(default_factory=SharedCanvasState)
    triage: TriageResult | None = None
    evidence: list[EvidenceReference] = Field(default_factory=list)
    hypotheses: list[RCAHypothesis] = Field(default_factory=list)
    voice_turns: list[VoiceTranscriptTurn] = Field(default_factory=list)
    action_proposal: ActionProposal | None = None
    email_approval: EmailApprovalRecord | None = None
    execution: ExecutionResult | None = None
    learning_card_id: str | None = None
    last_error: str | None = None
    # Interrupt id the ADK incident Workflow is paused on (e.g. "approval-PROP-1A2B"), or None when the
    # workflow isn't waiting / the incident predates the Workflow (ADK migration Phase 3).
    pending_interrupt: str | None = None
    # Remedy the diagnosis recommends (from the project's catalog) and why; people can override it.
    recommended_remedy: str | None = None
    remedy_rationale: str = ""
    # Reassignment: a pending/decided suggestion, and links between the old and the new incident.
    reassignment: ReassignmentProposal | None = None
    reassigned_to: str | None = None
    reassigned_from: str | None = None
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
