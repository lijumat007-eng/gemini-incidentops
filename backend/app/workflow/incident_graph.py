import asyncio
from datetime import datetime, timezone
from html import escape
import json
import logging
import re
import time
import uuid
from collections import defaultdict
from typing import Any

from google.adk.apps import App
from google.adk.apps._configs import ResumabilityConfig
from google.adk.events import Event
from google.adk.events.request_input import RequestInput
from google.adk.runners import Runner

from app.adk.callbacks import ModelArmorGuard
from app.adk.context_scoper import ContextScoper
from app.tools.data_access import ProjectDataAccess, demo_business_date
from app.adk.grounding import ProjectGroundingLoader
from app.adk.state_store import IncidentStateStore
from app.agents.gemini_clients import GeminiAgentSuite, audit_row_is_clean
from app.agents.voice_war_room import VoiceWarRoomBridge
from app.config import Settings
from app.config_loader import LEGACY_ACTION_EXECUTORS, ProjectConfig, ProposalTemplate, ProjectRegistry, RemediationConfig
from app.models import (
    ActionProposal,
    AgentHandoff,
    EmailApprovalRecord,
    EvidenceReference,
    ExecutionResult,
    IncidentRecord,
    IncidentStatus,
    InvalidStateError,
    LearningCard,
    ReassignmentProposal,
    RemediationFailedError,
    SharedCanvasState,
    TriageResult,
    VoiceTranscriptTurn,
    utc_now,
)
from app.store.database import IncidentStore
from app.workflow.incident_workflow import (
    REQUEST_INPUT_NAME,
    WORKFLOW_APP_NAME,
    WORKFLOW_USER_ID,
    build_incident_workflow,
    triage_interrupt,
    war_room_interrupt,
    approval_interrupt,
)
from app.tools.diagnostics import DiagnosticsTool
from app.tools.email_and_pr import EmailAndPRAdapter
from app.tools.sandbox_dry_run import SandboxDryRunTool
from app.tools.action_runner import ActionRunner
from app.tools.alert_mapping import AlertSourceConfig, get_path, map_alert
from app.tools.servicenow_adapter import ServiceNowAdapter

logger = logging.getLogger(__name__)

# Project id of incidents no project claims (they go to a person).
UNASSIGNED_PROJECT = "unassigned"

# States in which the incident is finished or being changed in production; no further conversation-driven
# transitions are allowed from these.
_TERMINAL_OR_EXECUTING = {
    IncidentStatus.EXECUTING, IncidentStatus.VERIFIED_RESOLVED, IncidentStatus.REASSIGNED,
    IncidentStatus.CLOSED_EXTERNALLY,
}
# ServiceNow states that mean someone else finished the ticket (6 Resolved, 7 Closed, 8 Canceled).
_SN_FINISHED = {"6": "Resolved", "7": "Closed", "8": "Canceled"}


def _parse_sn_timestamp(raw: Any) -> str:
    """Convert a ServiceNow UTC timestamp ('YYYY-MM-DD HH:MM:SS') into ISO-8601 UTC."""
    text = str(raw or "").strip()
    if not text:
        return utc_now()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).replace(tzinfo=timezone.utc).isoformat()
        except ValueError:
            continue
    return text if ("T" in text and ("+" in text or text.endswith("Z"))) else utc_now()

# A proposal that is still "open": waiting for approval, or blocked by a failed pre-check. Either can be
# replaced by another remedy or sent back to the War Room.
_OPEN_PROPOSAL = {"PENDING", "BLOCKED"}


class IncidentWorkflowGraph:
    """
    Front door of the incident lifecycle. The lifecycle itself is an ADK Workflow graph
    (app/workflow/incident_workflow.py); this class starts it, resumes it from the API / War Room, and holds
    the node bodies (``_wf_*``) and shared helpers.

    Stages: 01_INTAKE -> 02_CLASSIFY -> 03_ANALYZE -> 04_VOICE_WAR_ROOM -> 05_EMAIL_REPORT -> 06_HITL_FIX_AND_LEARN

    Project-specific behaviour (audit table/query, agent names, remediation proposal, dry-run strategy)
    comes from config/projects/<project>.yaml -> `remediation`, not from code.
    """

    def __init__(
        self,
        settings: Settings,
        store: IncidentStore,
        servicenow: ServiceNowAdapter,
        diagnostics: DiagnosticsTool,
        email_pr: EmailAndPRAdapter,
        gemini: GeminiAgentSuite,
        voice_bridge: VoiceWarRoomBridge,
        registry: ProjectRegistry | None = None,
        state: IncidentStateStore | None = None,
        scheduler: ActionRunner | None = None,
    ):
        self.settings = settings
        self.store = store
        self.servicenow = servicenow
        self.diagnostics = diagnostics
        self.email_pr = email_pr
        self.gemini = gemini
        self.voice_bridge = voice_bridge
        self.registry = registry or ProjectRegistry()
        # Single writer of incident state: every save and audit entry is an ADK session event (Phase 2, D3).
        self.state = state or IncidentStateStore(store)
        # Runs remedies' declarative fix actions (SQL / HTTP / command) from the project YAML. Records only in
        # mock mode. Kept as .scheduler for older callers.
        self.scheduler = scheduler or ActionRunner(settings, store)
        # The target application's databases, from the project YAML: connections, agent context, data checks.
        self.data = ProjectDataAccess(store.db_path, blocked_keywords=getattr(diagnostics, "blocked_keywords", None))
        self.gemini.data_sources_for = lambda pid: self.data.describe(self.registry.get_project(pid))
        self.armor = ModelArmorGuard(self.registry.global_policies.model_armor)
        self.scoper = ContextScoper(self.registry.global_policies.context_budgets)
        self.grounding_loader = ProjectGroundingLoader()
        self.sandbox_dry_run = SandboxDryRunTool()
        # Per-incident locks serialize state-changing actions (approve / reject / voice turns) so that
        # e.g. two concurrent approvals cannot create two PRs. Single-process only; a multi-instance
        # deployment needs a DB-level compare-and-swap instead.
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # The incident lifecycle as an ADK Workflow graph (Phase 3). Its runs live in their own ADK sessions
        # (app incidentops-workflow, session id = incident id), separate from the incident-state sessions.
        self.workflow = build_incident_workflow(self)
        self._wf_runner = Runner(
            app=App(
                name=WORKFLOW_APP_NAME,
                root_agent=self.workflow,
                resumability_config=ResumabilityConfig(is_resumable=True),
            ),
            session_service=self.state.sessions,
        )

    @property
    def actions(self) -> ActionRunner:
        """The fix-action runner (same object as .scheduler)."""
        return self.scheduler

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _build_meeting_link(provider: str, incident_id: str, configured_url: str = "") -> str:
        if configured_url.strip():
            return configured_url.strip()
        slug = incident_id.lower().replace("_", "-")
        if provider == "teams":
            return f"https://teams.microsoft.com/l/meetup-join/incidentops-{slug}"
        return f"https://meet.google.com/inc-{slug[:8]}"

    async def _audit(self, incident_id: str, stage: str, actor: str, action: str, details: dict[str, Any] | None = None) -> None:
        await self.state.record(incident_id, stage, actor, action, details)
        # Listeners (the shared War Room hub) react to workflow events, e.g. to narrate an approval.
        # They must not block: they run while this incident's lock is held.
        for listener in list(getattr(self, "_audit_listeners", [])):
            try:
                listener(incident_id, stage, actor, action, details or {})
            except Exception:
                logger.exception("Audit listener failed for %s", incident_id)

    def add_audit_listener(self, listener: Any) -> None:
        """Register ``listener(incident_id, stage, actor, action, details)``; called after each audit event."""
        if not hasattr(self, "_audit_listeners"):
            self._audit_listeners = []
        self._audit_listeners.append(listener)

    async def _save(self, incident: IncidentRecord) -> None:
        await self.state.commit_state(incident, author=incident.active_agent)

    def _remediation(self, project_id: str) -> tuple[ProjectConfig | None, RemediationConfig]:
        cfg = self.registry.get_project(project_id)
        return cfg, (cfg.remediation if cfg else RemediationConfig())

    def remedy_catalog_for(self, project_id: str) -> dict[str, str]:
        """Remedy name -> description for a project (for the remedy agent, the War Room and the UI)."""
        _, remediation = self._remediation(project_id)
        return {name: t.description or t.title for name, t in remediation.remedy_catalog().items()}

    async def _recommend_remedy(
        self, incident: IncidentRecord, remediation: RemediationConfig, audit_rows: list[dict[str, Any]] | None
    ) -> Any:
        top = incident.hypotheses[0] if incident.hypotheses else None
        choice = await self.gemini.recommend_remedy(
            incident.job_id,
            incident.description,
            f"{top.title}: {top.summary}" if top else "",
            audit_rows,
            incident.project_id,
            self.remedy_catalog_for(incident.project_id),
            remediation.default_remedy,
        )
        incident.recommended_remedy = choice.remedy
        incident.remedy_rationale = choice.rationale
        await self._audit(
            incident.id, "03_ANALYZE", "remedy-agent", "remedy_recommended",
            {"remedy": choice.remedy, "confidence": choice.confidence, "rationale": choice.rationale,
             "with_audit_data": audit_rows is not None},
        )
        return choice

    async def _mark_failed(self, incident: IncidentRecord, stage: str, exc: Exception) -> IncidentRecord:
        logger.exception("Incident %s failed at %s", incident.id, stage)
        incident.status = IncidentStatus.FAILED
        incident.last_error = f"{stage}: {type(exc).__name__}: {exc}"
        await self._save(incident)
        await self._audit(incident.id, stage, "adk-graph", "stage_failed", {"error": incident.last_error})
        return incident

    def screen_input(self, text: str, what: str) -> str:
        """Model Armor screening of human input, without the incident's lock (raises PermissionError)."""
        return self._screen_text(text, what)[0]

    def _screen_text(self, text: str, what: str) -> tuple[str, list[str]]:
        verdict = self.armor.inspect_and_sanitize(text)
        if not verdict.allowed:
            raise PermissionError(f"Model Armor blocked {what}: {verdict.flags}")
        return verdict.sanitized_text, verdict.flags

    # ------------------------------------------------------------------ ADK Workflow plumbing (Phase 3)

    async def _drive(self, incident_id: str, message: Any) -> None:
        """Run the incident Workflow until it finishes or pauses on a RequestInput.

        The caller holds the incident's lock; workflow nodes never take it."""
        async for _event in self._wf_runner.run_async(
            user_id=WORKFLOW_USER_ID, session_id=incident_id, new_message=message
        ):
            pass

    async def _resume(self, incident_id: str, interrupt_id: str, response: dict[str, Any]) -> IncidentRecord:
        """Answer the interrupt the Workflow is paused on, run it to its next pause or end, return the incident."""
        from google.genai import types

        message = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            id=interrupt_id, name=REQUEST_INPUT_NAME, response=response,
        ))])
        await self._drive(incident_id, message)
        incident = self.store.get_incident(incident_id)
        if incident is None:
            raise ValueError(f"Incident {incident_id} not found")
        return incident

    def _load(self, ctx: Any) -> IncidentRecord:
        incident = self.store.get_incident(ctx.state["incident_id"])
        if incident is None:
            raise ValueError(f"Incident {ctx.state['incident_id']} not found")
        return incident

    async def _pause(self, incident: IncidentRecord, interrupt_id: str, message: str, payload: dict[str, Any]):
        """Record where the workflow waits, then return the RequestInput the node yields to pause the run."""
        incident.pending_interrupt = interrupt_id
        await self._save(incident)
        return RequestInput(interrupt_id=interrupt_id, message=message, payload=payload)

    # ------------------------------------------------------------------ 01 intake (front door)

    async def start_incident(
        self,
        idempotency_key: str,
        job_id: str,
        business_date: str,
        service_name: str,
        title: str,
        description: str,
        severity: str = "P1",
        existing_sn_number: str | None = None,
        existing_sn_sys_id: str | None = None,
        existing_sn_state: str | None = None,
        skip_voice_if_clear: bool = False,
        preferred_project_id: str | None = None,
        source_system: str = "autosys",
        created_at: str | None = None,
    ) -> IncidentRecord:
        existing = self.store.get_incident_by_idempotency(idempotency_key)
        if existing:
            return existing

        intake = self.prepare_intake(
            idempotency_key=idempotency_key,
            job_id=job_id,
            business_date=business_date,
            service_name=service_name,
            title=title,
            description=description,
            severity=severity,
            existing_sn_number=existing_sn_number,
            existing_sn_sys_id=existing_sn_sys_id,
            existing_sn_state=existing_sn_state,
            skip_voice_if_clear=skip_voice_if_clear,
            preferred_project_id=preferred_project_id,
            source_system=source_system,
            created_at=created_at,
        )
        incident_id = intake["incident_id"]

        from google.genai import types

        async with self._locks[incident_id]:
            await self.state.sessions.create_session(
                app_name=WORKFLOW_APP_NAME, user_id=WORKFLOW_USER_ID, session_id=incident_id, state={}
            )
            try:
                await self._drive(
                    incident_id,
                    types.Content(role="user", parts=[types.Part(text=json.dumps(intake))]),
                )
            except Exception as exc:
                incident = self.store.get_incident(incident_id)
                if incident is None:
                    raise  # failed before the incident existed (e.g. ServiceNow down): surface to the caller
                if incident.status != IncidentStatus.FAILED:
                    # Any failure after intake must not leave the incident stuck mid-flow.
                    return await self._mark_failed(incident, incident.current_stage, exc)
                return incident
            incident = self.store.get_incident(incident_id)
            if incident is None:
                raise ValueError(f"Incident {incident_id} was not created")
            return incident

    def prepare_intake(
        self,
        idempotency_key: str,
        job_id: str,
        business_date: str,
        service_name: str,
        title: str,
        description: str,
        severity: str = "P1",
        existing_sn_number: str | None = None,
        existing_sn_sys_id: str | None = None,
        existing_sn_state: str | None = None,
        skip_voice_if_clear: bool = False,
        preferred_project_id: str | None = None,
        source_system: str = "autosys",
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Screen the report (Model Armor; raises PermissionError) and build the intake payload the Workflow's
        intake node expects. Shared by the API front door and the ADK dev UI playground."""
        title, title_flags = self._screen_text(title, "intake title")
        description, desc_flags = self._screen_text(description, "intake description")

        project_cfg = self.registry.resolve_project(
            job_id, service_name, preferred_project_id=preferred_project_id, text=f"{title} {description}"
        )
        # No project claims it: keep it visible as unassigned and send it to a person (see _wf_classify).
        project_id = project_cfg.project_id if project_cfg else UNASSIGNED_PROJECT
        incident_id = f"INCOPS-{uuid.uuid4().hex[:8].upper()}"
        return {
            "incident_id": incident_id,
            "idempotency_key": idempotency_key,
            "project_id": project_id,
            "job_id": job_id,
            "business_date": business_date,
            "service_name": service_name,
            "severity": severity,
            "title": title,
            "description": description,
            "armor_flags": title_flags + desc_flags,
            "meeting_link": self._build_meeting_link(
                project_cfg.meeting_provider if project_cfg else "google_meet",
                incident_id,
                project_cfg.meeting_url if project_cfg else "",
            ),
            "stakeholders": [s.model_dump() for s in project_cfg.stakeholders] if project_cfg else [],
            "source_system": source_system,
            "existing_sn_number": existing_sn_number,
            "existing_sn_sys_id": existing_sn_sys_id,
            "existing_sn_state": existing_sn_state,
            "created_at": created_at,
            "skip_voice": skip_voice_if_clear,
        }

    # ------------------------------------------------------------------ workflow nodes (see incident_workflow.py)

    async def _wf_intake(self, ctx: Any, node_input: Any) -> dict[str, Any]:
        text = node_input.parts[0].text if hasattr(node_input, "parts") else str(node_input)
        data = self._parse_intake(text)
        ctx.state["incident_id"] = data["incident_id"]
        ctx.state["skip_voice"] = bool(data.get("skip_voice"))

        sn_res = await self.servicenow.create_or_link_incident(
            short_description=data["title"],
            description=data["description"],
            severity="1" if data["severity"] == "P1" else "2",
            existing_number=data.get("existing_sn_number"),
            existing_sys_id=data.get("existing_sn_sys_id"),
            existing_state=data.get("existing_sn_state"),
        )
        incident = IncidentRecord(
            id=data["incident_id"],
            idempotency_key=data["idempotency_key"],
            project_id=data["project_id"],
            servicenow_sys_id=sn_res["sys_id"],
            servicenow_number=sn_res["number"],
            job_id=data["job_id"],
            business_date=data["business_date"],
            service_name=data["service_name"],
            severity=data["severity"],
            title=data["title"],
            description=data["description"],
            status=IncidentStatus.TRIAGING,
            current_stage="02_CLASSIFY",
            armor_flags=data["armor_flags"],
            meeting_link=data["meeting_link"],
            stakeholders=data["stakeholders"],
            source_system=data["source_system"],
            created_at=data.get("created_at") or utc_now(),
        )
        await self._save(incident)
        await self._audit(incident.id, "01_INTAKE", "adk-graph", "incident_intake", {"servicenow": sn_res, "project_id": incident.project_id})
        return {"incident_id": incident.id, "servicenow_number": incident.servicenow_number}

    def _parse_intake(self, text: str) -> dict[str, Any]:
        """The API sends a full intake payload (JSON with incident_id). From the ADK dev UI you can type plain
        text, or partial JSON such as {"job_id": "AUTOSYS_FX_RECON", "description": "..."}; the missing fields
        get demo defaults and go through the same screening as the API (prepare_intake)."""
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            data = None
        if isinstance(data, dict) and data.get("incident_id"):
            return data
        given = data if isinstance(data, dict) else {}
        description = str(given.get("description") or text or "").strip() or "Incident reported from the ADK dev UI"
        return self.prepare_intake(
            idempotency_key=str(given.get("idempotency_key") or f"devui-{uuid.uuid4().hex[:8]}"),
            job_id=str(given.get("job_id") or "AUTOSYS_EOD_SETTLEMENT"),
            business_date=str(given.get("business_date") or demo_business_date(self.registry.get_project("settlement-batch"))),
            service_name=str(given.get("service_name") or "settlement-batch-service"),
            title=str(given.get("title") or description.splitlines()[0][:120]),
            description=description,
            severity=str(given.get("severity") or "P1"),
            skip_voice_if_clear=bool(given.get("skip_voice")),
            preferred_project_id=given.get("project_id"),
            source_system="adk-dev-ui",
        )

    async def _wf_classify(self, ctx: Any) -> Event:
        incident = self._load(ctx)
        project_cfg, _ = self._remediation(incident.project_id)
        if project_cfg is None:
            # Nobody's project: don't diagnose or fix it with another project's databases and remedies.
            triage = TriageResult(
                incident_family="other_unknown", affected_service=incident.service_name or "unknown-service",
                owner_team="unassigned", severity=incident.severity if incident.severity in {"P1", "P2", "P3"} else "P2",
                confidence=0.0, is_in_scope=False, routed_subagent="human-triage",
                rationale=(f"No project claims job '{incident.job_id}' or service '{incident.service_name}'. "
                           "A person must assign it (or add a job pattern / routing keyword to the right project)."),
            )
        else:
            triage = await self.gemini.classify_incident(
                incident.job_id,
                incident.title,
                incident.description,
                incident.severity,
                project_id=incident.project_id,
                default_service=incident.service_name,
                owner_team=project_cfg.owner_team,
                families=self.registry.incident_families(project_cfg),
            )
        incident.triage = triage
        await self._audit(incident.id, "02_CLASSIFY", "decisions-api", "classified", triage.model_dump())

        if not triage.is_in_scope or triage.confidence < 0.70:
            incident.status = IncidentStatus.ESCALATED
            incident.current_stage = "02_ESCALATED_HUMAN"
            if project_cfg is None:
                await self._suggest_project(incident)
            await self._save(incident)
            await self._audit(
                incident.id, "02_CLASSIFY", "decisions-api", "escalated_to_human",
                {"in_scope": triage.is_in_scope, "confidence": triage.confidence},
            )
            return Event(route="escalate")

        incident.status = IncidentStatus.ANALYZING
        incident.current_stage = "03_ANALYZE"
        await self._save(incident)
        return Event(route="analyze")

    async def _wf_human_triage(self, ctx: Any):
        incident = self._load(ctx)
        iid = triage_interrupt(incident.id)
        answer = ctx.resume_inputs.get(iid)
        if answer is None:
            yield await self._pause(incident, iid, "A person needs to take over this incident.", {"incident_id": incident.id})
            return
        incident.pending_interrupt = None
        await self._apply_open_war_room(incident, actor=answer.get("actor", "user"))
        await self._save(incident)
        yield Event(route="discuss")

    async def _wf_fetch_logs(self, ctx: Any) -> list[dict[str, Any]]:
        incident = self._load(ctx)
        ref = self.diagnostics.get_autosys_logs(
            incident.job_id, incident.business_date, project_id=incident.project_id, description=incident.description
        )
        return [ref.model_dump(mode="json")]

    async def _wf_fetch_deploys(self, ctx: Any) -> list[dict[str, Any]]:
        incident = self._load(ctx)
        service = incident.triage.affected_service if incident.triage else incident.service_name
        return [r.model_dump(mode="json") for r in self.diagnostics.get_recent_deploys(service)]

    async def _wf_fetch_runbooks(self, ctx: Any) -> list[dict[str, Any]]:
        incident = self._load(ctx)
        project_cfg, _ = self._remediation(incident.project_id)
        service = incident.triage.affected_service if incident.triage else incident.service_name
        refs = list(self.diagnostics.search_runbooks_and_memory(service, incident.job_id))
        if project_cfg:
            for svc in project_cfg.service_catalog:
                if svc != service:
                    refs.extend(self.diagnostics.search_runbooks_and_memory(svc, incident.job_id))
        return [r.model_dump(mode="json") for r in refs]

    async def _wf_scope(self, ctx: Any, node_input: Any) -> dict[str, Any]:
        """Join point of the parallel evidence fan-out: run row checks, query grounded datastore for the
        classified family + failing rows, and budget all evidence."""
        incident = self._load(ctx)
        project_cfg, _ = self._remediation(incident.project_id)
        gathered = node_input or {}
        logs_and_deploys = [
            EvidenceReference.model_validate(item)
            for key in ("fetch_logs", "fetch_deploys")
            for item in (gathered.get(key) or [])
        ]
        fallback_runbooks = [
            EvidenceReference.model_validate(item)
            for item in (gathered.get("fetch_runbooks") or [])
        ]
        # Run automatic SQL data checks first so row anomalies (e.g. duplicate_file_loads) can scope RAG.
        checks = self.data.run_data_checks(project_cfg, incident.job_id, incident.business_date)
        context = self.data.run_context_queries(project_cfg, incident.job_id, incident.business_date)
        failed_checks = [c for c in checks if c.title.startswith("Data check FAILED")]

        rag_refs: list[EvidenceReference] = []
        rag_meta: dict[str, Any] = {}
        if project_cfg:
            rag_refs, rag_meta = await self.grounding_loader.search_datastore(
                project_cfg,
                self.settings,
                triage=incident.triage,
                failed_checks=failed_checks,
                job_id=incident.job_id,
            )
            raw = [*logs_and_deploys, *rag_refs, *fallback_runbooks]
            scoped = self.scoper.build_scoped_context(project_cfg, incident.triage, raw)
            incident.evidence = scoped.scoped_evidence
            grounding_info = self.grounding_loader.describe_active_grounding(project_cfg)
            if rag_meta:
                grounding_info["datastore_search"] = rag_meta
            incident.context_budget = {
                "total_chars": scoped.total_chars,
                "budget_chars": scoped.budget_chars,
                "dropped_evidence_count": scoped.dropped_evidence_count,
                "allowed_tables": scoped.allowed_tables,
                "grounding": grounding_info,
            }
        else:
            incident.evidence = [*logs_and_deploys, *fallback_runbooks]
        incident.evidence = [*checks, *context, *incident.evidence]
        await self._save(incident)
        if rag_meta.get("query"):
            await self._audit(
                incident.id,
                "03_ANALYZE",
                "vertex-search-rag",
                "rag_datastore_queried",
                {
                    "datastore_id": rag_meta.get("datastore_id"),
                    "query": rag_meta.get("query"),
                    "hits": rag_meta.get("hits", 0),
                    "docs": [d.get("title") for d in rag_meta.get("docs", [])],
                    **({"error": rag_meta["error"]} if rag_meta.get("error") else {}),
                },
            )
        return {
            "evidence_count": len(incident.evidence),
            "data_checks_failed": len(failed_checks),
            "rag_hits": len(rag_refs),
        }

    async def _wf_rca(self, ctx: Any) -> Event:
        incident = self._load(ctx)
        project_cfg, remediation = self._remediation(incident.project_id)
        job_id, project_id = incident.job_id, incident.project_id

        if ctx.state.get("skip_voice"):
            audit_rows, audit_ref = self.diagnostics.query_project_audit(project_cfg, job_id, incident.business_date)
            incident.evidence.append(audit_ref)
            incident.hypotheses = await self.gemini.synthesize_rca(
                job_id, incident.description, incident.evidence, audit_rows=audit_rows, project_id=project_id
            )
            await self._recommend_remedy(incident, remediation, audit_rows)
            incident.active_agent = "email-hitl-agent"
            incident.voice_required = False
            incident.agent_handoffs.append(
                AgentHandoff(
                    from_agent="gemini-4-argon",
                    to_agent="email-hitl-agent",
                    summary="High-confidence RCA found; bypassed Voice War Room and sent Email HITL directly.",
                )
            )
            await self._save(incident)
            await self._audit(incident.id, "03_ANALYZE", "gemini-4-argon", "initial_rca_auto_clear", {"evidence_count": len(incident.evidence)})
            return Event(route="direct")

        # Real evidence before any diagnosis: the project's audit row for this job and business date.
        audit_rows, audit_ref = self.diagnostics.query_project_audit(project_cfg, job_id, incident.business_date)
        incident.evidence.append(audit_ref)
        incident.hypotheses = await self.gemini.synthesize_rca(
            job_id, incident.description, incident.evidence, audit_rows=audit_rows, project_id=project_id
        )
        choice = await self._recommend_remedy(incident, remediation, audit_rows)
        _, template = remediation.remedy(choice.remedy)
        if template.direct_when_confident and choice.confidence >= 0.8:
            # A confident no-code remedy (e.g. force success after an environmental failure), decided with the
            # audit data: skip the War Room and go straight to approval (its pre-check still runs).
            incident.active_agent = "email-hitl-agent"
            incident.voice_required = False
            incident.agent_handoffs.append(
                AgentHandoff(
                    from_agent="remedy-agent",
                    to_agent="email-hitl-agent",
                    summary=f"{choice.remedy}: {choice.rationale} Decided with the audit data; skipping the War Room.",
                )
            )
            await self._save(incident)
            await self._audit(
                incident.id, "03_ANALYZE", "remedy-agent", "direct_to_approval",
                {"remedy": choice.remedy, "evidence_count": len(incident.evidence)},
            )
            return Event(route="direct")
        top_hyp_title = incident.hypotheses[0].title if incident.hypotheses else incident.title
        infra_agent = remediation.infra_agent
        family = incident.triage.incident_family if incident.triage else "unknown"
        incident.agent_handoffs.extend([
            AgentHandoff(
                from_agent=infra_agent,
                to_agent="app-release-agent",
                summary=f"Analyzed {job_id} ({family}) for {project_id}; collected {len(incident.evidence)} scoped evidence items.",
            ),
            AgentHandoff(
                from_agent="app-release-agent",
                to_agent="gemini-3.8-live",
                summary=f"Initial RCA: {top_hyp_title}. Handing off to Voice War Room.",
            ),
        ])
        incident.shared_canvas = SharedCanvasState(
            active_panel="overview",
            title=f"Initial Triage & Evidence ({project_id})",
            presenter_agent=infra_agent,
            payload={"project_id": project_id, "job_id": job_id, "issue_type": family, "status": "Awaiting War Room review"},
        )
        await self._save(incident)
        await self._audit(incident.id, "03_ANALYZE", "gemini-4-argon", "initial_rca", {"evidence_count": len(incident.evidence), "context_budget": incident.context_budget})
        return Event(route="discuss")

    async def _wf_war_room(self, ctx: Any):
        """Pause until the conversation asks for the fix proposal (voice/text turn, voice tool, or API)."""
        incident = self._load(ctx)
        iid = war_room_interrupt(incident.id)
        answer = ctx.resume_inputs.get(iid)
        if answer is None:
            if incident.status != IncidentStatus.VOICE_BRIDGE_ACTIVE:
                # First arrival from RCA: open the War Room.
                incident.status = IncidentStatus.VOICE_BRIDGE_ACTIVE
                incident.current_stage = "04_VOICE_WAR_ROOM"
                incident.active_agent = "gemini-3.8-live"
                incident.voice_required = True
                briefing = self.voice_bridge.initial_briefing(incident)
                incident.voice_turns.append(briefing)
                await self._audit(incident.id, "04_VOICE_WAR_ROOM", "gemini-3.8-live", "voice_bridge_opened", {"latency_ms": briefing.latency_ms})
            yield await self._pause(incident, iid, "Waiting for the War Room to confirm the diagnosis.", {"incident_id": incident.id})
            return
        incident.pending_interrupt = None
        if answer.get("remedy"):
            ctx.state["selected_remedy"] = answer["remedy"]
        await self._save(incident)
        yield Event(route="propose")

    async def _wf_propose(self, ctx: Any) -> dict[str, Any]:
        incident = self._load(ctx)
        remedy = ctx.state.get("selected_remedy")
        ctx.state["selected_remedy"] = None
        incident = await self._dispatch_email_report(incident, remedy=remedy)
        return {"proposal_id": incident.action_proposal.proposal_id}

    async def _wf_approval_gate(self, ctx: Any):
        """The human approval gate (D2). Routes: approved → executor, discuss (rejected / reopened) → war_room."""
        incident = self._load(ctx)
        if not incident.action_proposal:
            raise ValueError(f"Incident {incident.id} reached the approval gate without a proposal")
        iid = approval_interrupt(incident.action_proposal.proposal_id)
        answer = ctx.resume_inputs.get(iid)
        if answer is None:
            yield await self._pause(
                incident, iid, "Approve or reject the remediation proposal.",
                {"proposal_id": incident.action_proposal.proposal_id, "title": incident.action_proposal.title},
            )
            return
        incident.pending_interrupt = None
        decision = answer.get("decision")
        if decision == "approved":
            await self._save(incident)
            yield Event(route="approved", output=answer)
            return
        if decision == "repropose":
            # Someone picked a different remedy (e.g. "it's environmental, just force success").
            ctx.state["selected_remedy"] = answer.get("remedy")
            if incident.email_approval and incident.email_approval.status in _OPEN_PROPOSAL:
                incident.email_approval.status = "SUPERSEDED"
            await self._save(incident)
            await self._audit(
                incident.id, "05_EMAIL_REPORT", answer.get("actor", "user"), "remedy_changed",
                {"from": incident.action_proposal.remedy, "to": answer.get("remedy"), "reason": answer.get("reason", "")},
            )
            yield Event(route="repropose")
            return
        if decision == "rejected":
            await self._apply_reject(incident, answer.get("reason") or "Needs further investigation", answer.get("actor", "user"))
        else:  # "discuss": War Room reopened while the proposal was pending
            await self._apply_open_war_room(incident, actor=answer.get("actor", "user"))
        await self._save(incident)
        yield Event(route="discuss")

    async def _wf_execute(self, ctx: Any, node_input: Any) -> dict[str, Any]:
        """HITLRemediationExecutorAgent: no model, reachable only via the approved route. Idempotent, because
        ADK guarantees at-least-once on resume."""
        incident = self._load(ctx)
        answer = node_input or {}
        if incident.execution and incident.execution.pr_number:
            # Already executed by an earlier attempt: never create a second PR.
            return {"pr_number": incident.execution.pr_number, "repeat": True}
        if not incident.action_proposal or answer.get("proposal_id") != incident.action_proposal.proposal_id:
            raise PermissionError("Approval does not match the current proposal; refusing to execute")
        incident = await self._execute_fix(incident, answer.get("approver") or "unknown", answer.get("channel", "dashboard"))
        return {"pr_number": incident.execution.pr_number}

    async def _wf_learning_card(self, ctx: Any) -> dict[str, Any]:
        incident = self._load(ctx)
        if not incident.learning_card_id:
            incident = await self._draft_learning_card(incident)
        return {"learning_card_id": incident.learning_card_id}

    # ------------------------------------------------------------------ shared transitions

    async def _apply_open_war_room(self, incident: IncidentRecord, actor: str = "user") -> None:
        """Move an incident into the War Room (mutates and audits; the caller saves)."""
        if incident.email_approval and incident.email_approval.status in _OPEN_PROPOSAL:
            incident.email_approval.status = "SUPERSEDED"
        incident.voice_required = True
        incident.status = IncidentStatus.VOICE_BRIDGE_ACTIVE
        incident.current_stage = "04_VOICE_WAR_ROOM"
        incident.active_agent = "gemini-3.8-live"
        if not incident.voice_turns:
            incident.voice_turns.append(self.voice_bridge.initial_briefing(incident))
        await self._audit(incident.id, "04_VOICE_WAR_ROOM", actor, "war_room_requested", {})

    async def _apply_reject(self, incident: IncidentRecord, reason: str, actor: str) -> None:
        """Reject the pending proposal and send the incident back to discussion (the caller saves)."""
        incident.email_approval.status = "REJECTED"
        incident.email_approval.rejected_reason = reason
        incident.status = IncidentStatus.VOICE_BRIDGE_ACTIVE
        incident.current_stage = "04_VOICE_WAR_ROOM"
        incident.active_agent = "gemini-3.8-live"
        incident.voice_turns.append(
            VoiceTranscriptTurn(
                speaker="sre",
                text=f"Rejected PR proposal: {reason}",
                language_hint="en-IN",
                is_barge_in=True,
                latency_ms=150,
            )
        )
        await self._audit(incident.id, "05_EMAIL_REPORT", actor, "email_pr_rejected", {"reason": reason})

    async def _request_proposal(self, incident: IncidentRecord, actor: str = "user", remedy: str | None = None) -> IncidentRecord:
        """Ask for the fix proposal (optionally a specific remedy): resume the Workflow at the War Room (via
        triage if needed), or use the direct path for incidents that predate the Workflow."""
        await self._save(incident)
        if incident.pending_interrupt and incident.pending_interrupt.startswith("triage-"):
            incident = await self._resume(incident.id, incident.pending_interrupt, {"action": "discuss", "actor": actor})
        if incident.pending_interrupt and incident.pending_interrupt.startswith("war-room-"):
            return await self._resume(incident.id, incident.pending_interrupt, {"action": "propose", "actor": actor, "remedy": remedy})
        if incident.pending_interrupt and incident.pending_interrupt.startswith("approval-"):
            # Waiting at the approval gate (e.g. a blocked force success): replace the proposal through the gate.
            return await self._resume(incident.id, incident.pending_interrupt, {
                "decision": "repropose", "remedy": remedy, "actor": actor, "reason": "new proposal requested",
            })
        return await self._dispatch_email_report(incident, remedy=remedy)

    async def change_remedy(self, incident_id: str, remedy: str, actor: str = "user", reason: str = "") -> IncidentRecord:
        """Propose a specific remedy instead of the current/recommended one (e.g. force success after an
        environmental failure). Works while waiting for approval, in the War Room, or at triage."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING | {IncidentStatus.FAILED}:
                raise InvalidStateError(f"Incident is {incident.status.value}; the remedy can't be changed")
            catalog = self.remedy_catalog_for(incident.project_id)
            if remedy not in catalog:
                raise InvalidStateError(f"Unknown remedy '{remedy}' for {incident.project_id}; choose one of {sorted(catalog)}")
            if reason:
                reason, _ = self._screen_text(reason, "remedy reason")
            pending = incident.pending_interrupt or ""
            if pending.startswith("approval-"):
                return await self._resume(incident_id, pending, {
                    "decision": "repropose", "remedy": remedy, "actor": actor, "reason": reason,
                })
            await self._audit(incident.id, "04_VOICE_WAR_ROOM", actor, "remedy_changed",
                              {"to": remedy, "reason": reason})
            return await self._request_proposal(incident, actor=actor, remedy=remedy)

    # ------------------------------------------------------------------ 04 War Room (front door)

    async def open_war_room(self, incident_id: str, actor: str = "user") -> IncidentRecord:
        """Open the War Room at any non-final stage: resumes the Workflow if it is paused at triage or approval."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING:
                raise InvalidStateError(f"Cannot open War Room: incident is {incident.status.value}")
            pending = incident.pending_interrupt or ""
            if pending.startswith("approval-"):
                return await self._resume(incident_id, pending, {"decision": "discuss", "actor": actor})
            if pending.startswith("triage-"):
                return await self._resume(incident_id, pending, {"action": "discuss", "actor": actor})
            if pending.startswith("war-room-"):
                return incident  # already waiting in the War Room
            # No paused Workflow (incident predates Phase 3, or it failed): change state directly.
            await self._apply_open_war_room(incident, actor=actor)
            await self._save(incident)
            return incident

    async def process_voice_turn(
        self,
        incident_id: str,
        speaker: str,
        text: str,
        language_hint: str = "en-IN",
        latency_ms: int = 580,
        speaker_name: str = "",
    ) -> tuple[IncidentRecord, VoiceTranscriptTurn]:
        started_at = time.perf_counter()
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING:
                raise InvalidStateError(f"Incident is {incident.status.value}; the War Room is closed")

            # Voice/text turns are fed into LLM prompts, so they get the same screening as intake.
            text, _ = self._screen_text(text, "voice turn")

            project_cfg, remediation = self._remediation(incident.project_id)
            intent = self.voice_bridge.detect_redirection_intent(text)
            intent["remedy"] = self.voice_bridge.detect_remedy_intent(text, self.remedy_catalog_for(incident.project_id))
            incident.voice_turns.append(
                VoiceTranscriptTurn(
                    speaker=speaker,
                    speaker_name=speaker_name,
                    text=text,
                    language_hint=language_hint,
                    is_barge_in=intent["is_barge_in"],
                    latency_ms=latency_ms,
                )
            )
            await self._audit(
                incident.id, "04_VOICE_WAR_ROOM", speaker, "voice_turn",
                {"is_barge_in": intent["is_barge_in"], "text": text, **({"name": speaker_name} if speaker_name else {})},
            )

            audit_rows: list[dict[str, Any]] = []
            if intent["wants_audit_check"]:
                audit_rows, audit_ref = self.diagnostics.query_project_audit(project_cfg, incident.job_id, incident.business_date)
                incident.evidence.append(audit_ref)
                incident.hypotheses = await self.gemini.synthesize_rca(
                    incident.job_id,
                    incident.description,
                    incident.evidence,
                    audit_rows=audit_rows,
                    project_id=incident.project_id,
                )
                await self._recommend_remedy(incident, remediation, audit_rows)
                incident.agent_handoffs.append(
                    AgentHandoff(
                        from_agent="gemini-3.8-live",
                        to_agent=remediation.audit_agent,
                        summary=f"Barge-in redirected to {remediation.audit_table} ({len(audit_rows)} row(s) returned).",
                    )
                )
                if audit_rows:
                    incident.shared_canvas = SharedCanvasState(
                        active_panel="db_audit",
                        title=f"Live Screen Share: {remediation.audit_table} Row",
                        presenter_agent=remediation.audit_agent,
                        payload=audit_rows[0],
                    )
                await self._audit(
                    incident.id, "04_VOICE_WAR_ROOM", "subagent-readonly", "audit_table_checked",
                    {"table": remediation.audit_table, "rows": len(audit_rows)},
                )
            elif screen_panel := self.voice_bridge.detect_screen_panel(text):
                self._apply_shared_canvas(incident, screen_panel)

            data_finding = None
            if intent.get("wants_data_check") and not intent["wants_audit_check"]:
                data_finding = self._typed_data_check(incident, project_cfg)

            bot_reply = await self.voice_bridge.generate_reply(
                incident, text, intent, audit_rows, started_at, language_hint=language_hint,
                audit_table=remediation.audit_table,
            )
            if data_finding:
                bot_reply.text = data_finding
                bot_reply.triggered_check = "data_checks"
            incident.voice_turns.append(bot_reply)

            # A hypothesis is only "confirmed" when backed by audit evidence, never just because the user
            # asked for the email.
            if audit_rows and incident.hypotheses:
                incident.hypotheses[0].is_confirmed = True

            already_pending = (
                incident.status == IncidentStatus.AWAITING_EMAIL_APPROVAL
                and incident.email_approval is not None
                and incident.email_approval.status == "PENDING"
            )
            remedy = intent["remedy"]
            if remedy and not (already_pending and incident.action_proposal and incident.action_proposal.remedy == remedy):
                if already_pending:
                    await self._save(incident)
                    incident = await self._resume(incident.id, incident.pending_interrupt, {
                        "decision": "repropose", "remedy": remedy, "actor": speaker, "reason": text[:200],
                    }) if (incident.pending_interrupt or "").startswith("approval-") else await self._request_proposal(
                        incident, actor=speaker, remedy=remedy
                    )
                else:
                    incident = await self._request_proposal(incident, actor=speaker, remedy=remedy)
            elif (intent["wants_email"] or audit_rows) and not already_pending:
                incident = await self._request_proposal(incident, actor=speaker)
            else:
                await self._save(incident)

            return incident, bot_reply

    def _typed_data_check(self, incident: IncidentRecord, project_cfg: Any) -> str | None:
        """A typed War Room question about the data (offline / text path): run the project's data checks and
        put the first failing one on the shared screen. Live voice uses the query_data tool instead."""
        results = self.data.check_results(project_cfg, incident.job_id, incident.business_date)
        if not results:
            return None
        failing = [r for r in results if r["rows"]]
        if not failing:
            names = ", ".join(r["check"].name for r in results)
            return f"I checked the data for {incident.business_date}: all data checks pass ({names})."
        first = failing[0]
        check = first["check"]
        self._show_query_result(incident, first["rows"], check.sql, check.name, first["db"].id)
        row = first["rows"][0]
        detail = ", ".join(f"{k}={v}" for k, v in row.items())
        return (f"I checked the data: {check.description} Found {len(first['rows'])} finding(s), e.g. {detail}. "
                "The result is on screen.")

    async def localize_briefing(self, incident_id: str, language_hint: str) -> IncidentRecord | None:
        """Rewrite the War Room's opening briefing in the engineer's language.

        The briefing is created before anyone picks a language. Until the conversation starts (no human turn
        yet), it is re-rendered whenever the War Room opens or the language changes. After that, history is
        never rewritten. Returns the updated incident, or None when nothing changed."""
        from app.agents.voice_war_room import normalize_language

        lang = normalize_language(language_hint)
        current = self.store.get_incident(incident_id)
        if not current or not current.voice_turns:
            return None  # nothing to localize; and don't wait for a diagnosis that is still running
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident or not incident.voice_turns:
                return None
            if any(t.speaker != "bot" for t in incident.voice_turns):
                return None  # the conversation has started
            idx = next((i for i, t in enumerate(incident.voice_turns) if self.voice_bridge.is_briefing(t)), None)
            if idx is None:
                return None
            old = incident.voice_turns[idx]
            if old.kind == "briefing" and old.language_hint == lang:
                return None
            fresh = self.voice_bridge.initial_briefing(incident, lang)
            fresh.timestamp = old.timestamp
            incident.voice_turns[idx] = fresh
            await self._save(incident)
            return incident

    async def voice_tool(self, incident_id: str, name: str, args: dict[str, Any]) -> tuple[IncidentRecord | None, dict[str, Any]]:
        """Dispatch a War Room tool call (live voice or eval harness). Returns (updated incident, tool result)."""
        if name == "query_audit_table":
            updated, rows = await self.run_live_tool_audit(incident_id)
            return updated, {"rows": rows[:3], "row_count": len(rows)}
        if name == "show_on_screen":
            updated = await self.switch_shared_canvas(incident_id, str(args.get("panel", "overview")))
            canvas = updated.shared_canvas
            # Return what is now on everyone's screen, so the assistant can walk the room through it.
            content = {k: (v[:600] if isinstance(v, str) else v) for k, v in canvas.payload.items()}
            return updated, {
                "panel": canvas.active_panel,
                "title": canvas.title,
                "now_showing": content,
                "next": "Everyone in the War Room now sees this panel. Explain the key point on it in 1-2 sentences.",
            }
        if name == "propose_remedy":
            updated = await self.change_remedy(
                incident_id, str(args.get("remedy", "")), actor="gemini-3.8-live", reason=str(args.get("reason", ""))
            )
            return updated, {
                "status": updated.status.value,
                "remedy": updated.action_proposal.remedy if updated.action_proposal else None,
                "proposal": updated.action_proposal.title if updated.action_proposal else "",
                "pre_check": updated.action_proposal.sandbox_dry_run_summary if updated.action_proposal else "",
            }
        if name == "propose_reassignment":
            updated = await self.propose_reassignment(
                incident_id, str(args.get("project_id") or "") or None, str(args.get("assignment_group") or ""),
                str(args.get("reason", "")), actor="gemini-3.8-live",
            )
            return updated, {"status": "suggested", "needs": "A person must approve it on the incident page."}
        if name == "query_data":
            return await self.query_data(incident_id, str(args.get("sql", "")), str(args.get("reason", "")))
        if name == "send_rca_email":
            updated = await self.dispatch_email_from_voice(incident_id)
            return updated, {
                "status": updated.status.value,
                "recipient": updated.email_approval.recipient if updated.email_approval else "",
                "sandbox_dry_run": updated.action_proposal.sandbox_dry_run_summary if updated.action_proposal else "",
            }
        return None, {"error": f"Unknown tool '{name}'"}

    async def query_data(
        self, incident_id: str, sql: str, reason: str = "", actor: str = "gemini-3.8-live-tool"
    ) -> tuple[IncidentRecord | None, dict[str, Any]]:
        """An agent's read-only question to the project's database (guarded; see ProjectDataAccess.run_query).
        The result goes on the shared screen and is returned to the model. Refusals come back as {"error"}."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING:
                raise InvalidStateError(f"Incident is {incident.status.value}; the War Room is closed")
            project_cfg, _ = self._remediation(incident.project_id)
            if project_cfg is None:
                return None, {"error": "This project has no databases configured."}
            try:
                rows, db = self.data.run_query(project_cfg, sql)
            except PermissionError as exc:
                await self._audit(incident.id, "04_VOICE_WAR_ROOM", actor, "data_query_refused",
                                  {"sql": sql[:500], "reason": str(exc)[:300]})
                return None, {"error": f"Refused by the SQL guardrail: {exc}"}
            except Exception as exc:
                return None, {"error": f"The query failed: {type(exc).__name__}: {str(exc)[:300]}"}
            self._show_query_result(incident, rows, sql, reason or "Data query", db.id)
            await self._save(incident)
            await self._audit(incident.id, "04_VOICE_WAR_ROOM", actor, "data_queried",
                              {"sql": sql[:500], "rows": len(rows), "database": db.id})
            return incident, {
                "row_count": len(rows),
                "rows": rows[:10],
                "next": "The result is on everyone's screen. Explain what it shows in 1-2 sentences.",
            }

    @staticmethod
    def _show_query_result(incident: IncidentRecord, rows: list[dict[str, Any]], sql: str, title: str, db_id: str) -> None:
        incident.shared_canvas = SharedCanvasState(
            active_panel="query_result",
            title=f"Data: {title}",
            presenter_agent="data-analysis",
            payload={
                "sql": sql, "database": db_id, "row_count": len(rows),
                "columns": list(rows[0].keys()) if rows else [], "rows": rows[:20],
            },
        )

    # ------------------------------------------------------------------ reassignment (HITL)

    async def _suggest_project(self, incident: IncidentRecord) -> None:
        """Nobody claimed it: ask the routing agent which project owns it. Stored as a suggestion for a person."""
        choice = await self.gemini.suggest_project(
            incident.job_id, incident.title, incident.description, self.registry.list_projects()
        )
        if not choice.project_id:
            return
        incident.reassignment = ReassignmentProposal(
            project_id=choice.project_id, reason=choice.rationale, suggested_by="routing-agent",
            confidence=choice.confidence,
        )
        await self._audit(incident.id, "02_CLASSIFY", "routing-agent", "reassignment_suggested",
                          {"to_project": choice.project_id, "reason": choice.rationale[:300]})

    def _check_reassignment_target(self, incident: IncidentRecord, project_id: str | None, group: str) -> None:
        if incident.status in _TERMINAL_OR_EXECUTING:
            raise InvalidStateError(f"Incident is {incident.status.value}; it can't be reassigned")
        if project_id and self.registry.get_project(project_id) is None:
            raise ValueError(f"Unknown project '{project_id}'")
        if not project_id and not group:
            raise ValueError("Give a project, an assignment group, or both")
        if project_id == incident.project_id and not group:
            raise ValueError(f"The incident already belongs to '{project_id}'")

    async def propose_reassignment(
        self, incident_id: str, project_id: str | None, group: str, reason: str, actor: str
    ) -> IncidentRecord:
        """An agent (or anyone) suggests moving the incident; nothing changes until a person approves."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            self._check_reassignment_target(incident, project_id, group)
            reason, _ = self._screen_text(reason or "", "reassignment reason")
            incident.reassignment = ReassignmentProposal(
                project_id=project_id or None, assignment_group=group, reason=reason, suggested_by=actor,
            )
            await self._save(incident)
            await self._audit(incident.id, incident.current_stage, actor, "reassignment_suggested",
                              {"to_project": project_id, "to_group": group, "reason": reason[:300]})
            return incident

    async def decide_reassignment(self, incident_id: str, approve: bool, approver: str) -> IncidentRecord:
        """A person approves or rejects the pending suggestion."""
        incident = self.store.get_incident(incident_id)
        if not incident or not incident.reassignment or incident.reassignment.status != "PENDING":
            raise InvalidStateError("There is no pending reassignment to decide")
        if not approve:
            async with self._locks[incident_id]:
                incident = self.store.get_incident(incident_id)
                incident.reassignment.status = "REJECTED"
                incident.reassignment.decided_by = approver
                incident.reassignment.decided_at = utc_now()
                await self._save(incident)
                await self._audit(incident.id, incident.current_stage, approver, "reassignment_rejected", {})
                return incident
        r = incident.reassignment
        return await self.reassign(incident_id, r.project_id, r.assignment_group, r.reason, approver,
                                   suggested_by=r.suggested_by)

    async def reassign(
        self, incident_id: str, project_id: str | None, group: str, reason: str, actor: str, suggested_by: str = "",
    ) -> IncidentRecord:
        """Move the incident (a person's decision). Another ServiceNow group: the ticket is handed over there with a
        work note. Another project: this incident closes as REASSIGNED and a new one starts under that project,
        linked to the same ticket, so it is analysed with that project's own data, checks and remedies.
        Returns the incident that now owns the work (the new one, or this one when handed off)."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            self._check_reassignment_target(incident, project_id, group)
            reason, _ = self._screen_text(reason or "", "reassignment reason")
            if group and incident.servicenow_sys_id:
                await self.servicenow.set_assignment_group(
                    incident.servicenow_sys_id, group,
                    f"IncidentOps: reassigned to {group} (approved by {actor}). {reason}".strip(),
                )
            if incident.email_approval and incident.email_approval.status in _OPEN_PROPOSAL:
                incident.email_approval.status = "SUPERSEDED"  # its approval link stops working
            incident.reassignment = ReassignmentProposal(
                project_id=project_id or None, assignment_group=group, reason=reason,
                suggested_by=suggested_by or actor, status="APPROVED", decided_by=actor, decided_at=utc_now(),
            )
            incident.status = IncidentStatus.REASSIGNED
            incident.pending_interrupt = None
            await self._save(incident)
            await self._audit(incident.id, incident.current_stage, actor, "reassigned",
                              {"to_project": project_id, "to_group": group, "reason": reason[:300]})
            old = incident
        if not project_id or project_id == old.project_id:
            return old
        n = sum(1 for i in self.store.list_incidents() if i.idempotency_key.startswith(f"{old.idempotency_key}#r")) + 1
        new = await self.start_incident(
            idempotency_key=f"{old.idempotency_key}#r{n}",
            job_id=old.job_id, business_date=old.business_date, service_name=old.service_name,
            title=old.title, description=old.description, severity=old.severity,
            existing_sn_number=old.servicenow_number, existing_sn_sys_id=old.servicenow_sys_id,
            preferred_project_id=project_id, source_system=old.source_system,
        )
        async with self._locks[old.id]:
            old = self.store.get_incident(old.id)
            old.reassigned_to = new.id
            await self._save(old)
        async with self._locks[new.id]:
            new = self.store.get_incident(new.id)
            new.reassigned_from = old.id
            await self._save(new)
        return new

    # ------------------------------------------------------------------ ServiceNow -> IncidentOps

    async def import_finished_servicenow_ticket(
        self, source: str, record: dict[str, Any], cfg: AlertSourceConfig
    ) -> IncidentRecord:
        """Import a historical Resolved/Closed/Canceled ServiceNow ticket without re-running workflows or mutating SN."""
        alert = map_alert(source, cfg, record)
        existing = self.store.get_incident_by_idempotency(alert.idempotency_key)
        if existing:
            return existing

        title, title_flags = self._screen_text(alert.title, "intake title")
        description, desc_flags = self._screen_text(alert.description, "intake description")
        project_cfg = self.registry.resolve_project(
            alert.job_id,
            alert.service_name,
            preferred_project_id=alert.project_id,
            text=f"{title} {description}",
        )
        project_id = project_cfg.project_id if project_cfg else UNASSIGNED_PROJECT
        service = alert.service_name or (project_cfg.service_catalog[0] if project_cfg and project_cfg.service_catalog else alert.job_id)

        sn_state = (alert.external_state or str(get_path(record, "state") or "6")).strip()
        state_label = _SN_FINISHED.get(sn_state, "Resolved")
        status = IncidentStatus.CLOSED_EXTERNALLY if sn_state == "8" else IncidentStatus.VERIFIED_RESOLVED
        close_code = str(get_path(record, "close_code") or "").strip()
        close_notes = str(get_path(record, "close_notes") or "").strip()
        updated_by = str(get_path(record, "sys_updated_by") or "servicenow").strip()
        created_at = _parse_sn_timestamp(get_path(record, "sys_created_on"))
        resolved_ts = get_path(record, "resolved_at") or get_path(record, "sys_updated_on") or get_path(record, "sys_created_on")
        updated_at = _parse_sn_timestamp(resolved_ts)

        pr_match = re.search(r"#\d+", close_notes)
        chg_match = re.search(r"\bCHG\d+\b", close_notes)
        lower_notes = close_notes.lower()
        if "reverse" in lower_notes and "duplicate" in lower_notes:
            remedy = "reverse_duplicate_load"
        elif pr_match or chg_match or "change" in close_code.lower():
            remedy = "code_fix_pr"
        else:
            remedy = "servicenow_resolved"

        incident_id = f"INCOPS-{uuid.uuid4().hex[:8].upper()}"
        incident = IncidentRecord(
            id=incident_id,
            idempotency_key=alert.idempotency_key,
            project_id=project_id,
            servicenow_sys_id=alert.external_id or None,
            servicenow_number=alert.external_number or None,
            source_system=source,
            job_id=alert.job_id,
            business_date=alert.business_date,
            service_name=service,
            severity=alert.severity,
            title=title,
            description=description,
            status=status,
            current_stage="06_HITL_FIX_AND_LEARN",
            active_agent="servicenow-sync",
            armor_flags=title_flags + desc_flags,
            stakeholders=[s.model_dump() for s in project_cfg.stakeholders] if project_cfg else [],
            execution=ExecutionResult(
                remedy=remedy,
                action_summary=close_code or f"{state_label} in ServiceNow",
                pr_number=pr_match.group(0) if pr_match else None,
                servicenow_change_number=chg_match.group(0) if chg_match else None,
                post_check_passed=(sn_state != "8"),
                post_check_summary=close_notes or f"Ticket {state_label.lower()} in ServiceNow.",
                executed_at=updated_at,
            ),
            created_at=created_at,
            updated_at=updated_at,
        )
        async with self._locks[incident.id]:
            await self.state.commit_state(incident, author="servicenow-history", preserve_updated_at=True)
            await self._audit(
                incident.id,
                "06_HITL_FIX_AND_LEARN",
                f"servicenow:{updated_by}",
                "imported_from_servicenow",
                {
                    "ticket": alert.external_number,
                    "state": state_label,
                    "close_code": close_code,
                    "close_notes": close_notes[:300],
                },
            )
        return incident

    async def sync_from_servicenow(self, owner_group: str = "") -> list[dict[str, Any]]:
        """Apply what people did on linked tickets in ServiceNow: resolved/closed/cancelled there, or reassigned to
        a group other than IncidentOps's. Returns the changes made."""
        open_linked = [
            i for i in self.store.list_incidents()
            if i.servicenow_sys_id and i.status not in _TERMINAL_OR_EXECUTING and i.source_system == "servicenow"
        ]
        if not open_linked:
            return []
        tickets = {t["sys_id"]: t for t in await self.servicenow.get_tickets([i.servicenow_sys_id for i in open_linked])}
        changes = []
        for inc in open_linked:
            t = tickets.get(inc.servicenow_sys_id)
            if not t:
                continue
            state = str(t.get("state", ""))
            group = t.get("assignment_group.name") or ""
            if state in _SN_FINISHED:
                changes.append(await self._ticket_finished(inc.id, _SN_FINISHED[state], t))
            elif owner_group and group and group != owner_group:
                changes.append(await self._ticket_handed_off(inc.id, group, t))
        return [c for c in changes if c]

    async def _ticket_finished(self, incident_id: str, state_label: str, ticket: dict[str, Any]) -> dict[str, Any] | None:
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident or incident.status in _TERMINAL_OR_EXECUTING:
                return None
            if incident.email_approval and incident.email_approval.status in _OPEN_PROPOSAL:
                incident.email_approval.status = "SUPERSEDED"
            incident.status = IncidentStatus.CLOSED_EXTERNALLY
            incident.pending_interrupt = None
            incident.last_error = None
            await self._save(incident)
            by = ticket.get("sys_updated_by") or "someone"
            await self._audit(incident.id, incident.current_stage, f"servicenow:{by}", "ticket_closed_in_servicenow",
                              {"state": state_label, "close_code": ticket.get("close_code") or "",
                               "close_notes": (ticket.get("close_notes") or "")[:300]})
            return {"incident_id": incident.id, "ticket": ticket.get("number"), "change": state_label}

    async def _ticket_handed_off(self, incident_id: str, group: str, ticket: dict[str, Any]) -> dict[str, Any] | None:
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident or incident.status in _TERMINAL_OR_EXECUTING:
                return None
            if incident.email_approval and incident.email_approval.status in _OPEN_PROPOSAL:
                incident.email_approval.status = "SUPERSEDED"
            incident.status = IncidentStatus.REASSIGNED
            incident.reassignment = ReassignmentProposal(
                assignment_group=group, reason="Reassigned in ServiceNow", suggested_by="servicenow",
                status="APPROVED", decided_by=ticket.get("sys_updated_by") or "servicenow", decided_at=utc_now(),
            )
            incident.pending_interrupt = None
            await self._save(incident)
            await self._audit(incident.id, incident.current_stage, f"servicenow:{ticket.get('sys_updated_by') or '?'}",
                              "ticket_reassigned_in_servicenow", {"to_group": group})
            return {"incident_id": incident.id, "ticket": ticket.get("number"), "change": f"reassigned to {group}"}

    async def run_live_tool_audit(self, incident_id: str) -> tuple[IncidentRecord, list[dict[str, Any]]]:
        """Execute guarded read-only audit check from a native Gemini Live tool call."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING:
                raise InvalidStateError(f"Incident is {incident.status.value}; read-only check closed")
            project_cfg, remediation = self._remediation(incident.project_id)
            audit_rows, audit_ref = self.diagnostics.query_project_audit(project_cfg, incident.job_id, incident.business_date)
            incident.evidence.append(audit_ref)
            incident.hypotheses = await self.gemini.synthesize_rca(
                incident.job_id, incident.description, incident.evidence, audit_rows=audit_rows, project_id=incident.project_id
            )
            if audit_rows and incident.hypotheses:
                incident.hypotheses[0].is_confirmed = True
            # New data can change the right fix (e.g. code fix -> force success once the audit shows the work done).
            await self._recommend_remedy(incident, remediation, audit_rows)
            incident.agent_handoffs.append(
                AgentHandoff(
                    from_agent="gemini-3.8-live",
                    to_agent=remediation.audit_agent,
                    summary=f"Spoken voice tool call queried {remediation.audit_table} ({len(audit_rows)} row(s)).",
                )
            )
            if audit_rows:
                incident.shared_canvas = SharedCanvasState(
                    active_panel="db_audit",
                    title=f"Live Screen Share: {remediation.audit_table} Row",
                    presenter_agent=remediation.audit_agent,
                    payload=audit_rows[0],
                )
            await self._save(incident)
            await self._audit(incident.id, "04_VOICE_WAR_ROOM", "gemini-3.8-live-tool", "audit_table_checked", {"table": remediation.audit_table, "rows": len(audit_rows)})
            return incident, audit_rows

    def _apply_shared_canvas(self, incident: IncidentRecord, panel: str) -> None:
        _, remediation = self._remediation(incident.project_id)
        allowed = {"overview", "logs", "db_audit", "diff_preview", "rollback"}
        chosen = panel if panel in allowed else "overview"
        if chosen == "logs":
            log_ev = next((e for e in incident.evidence if e.source_type == "log"), None)
            payload = {"source_id": log_ev.source_id if log_ev else "LOG", "snippet": log_ev.snippet if log_ev else incident.description}
            title = f"Live Screen Share: Execution Logs ({incident.job_id})"
        elif chosen == "db_audit":
            db_ev = next((e for e in reversed(incident.evidence) if e.source_type == "db_audit"), None)
            payload = {"table": remediation.audit_table, "summary": db_ev.snippet if db_ev else "Run query_audit_table to inspect rows."}
            title = f"Live Screen Share: {remediation.audit_table}"
        elif chosen == "diff_preview":
            diff = incident.action_proposal.diff_summary if incident.action_proposal else remediation.proposal.diff_template.replace("{job_id}", incident.job_id)
            payload = {"diff": diff, "sandbox_dry_run_summary": incident.action_proposal.sandbox_dry_run_summary if incident.action_proposal else "Pending email dispatch"}
            title = "Live Screen Share: Remediation Patch Diff"
        elif chosen == "rollback":
            rollback = incident.action_proposal.rollback_plan if incident.action_proposal else remediation.proposal.rollback_plan
            pre = incident.action_proposal.pre_checks if incident.action_proposal else remediation.proposal.pre_checks
            payload = {"rollback_plan": rollback, "pre_checks": pre}
            title = "Live Screen Share: Pre-Checks & Rollback Plan"
        else:
            payload = {"project_id": incident.project_id, "job_id": incident.job_id, "status": incident.status.value}
            title = f"Live Screen Share: Overview ({incident.project_id})"

        incident.shared_canvas = SharedCanvasState(
            active_panel=chosen,
            title=title,
            presenter_agent="gemini-3.8-live",
            payload=payload,
        )

    async def switch_shared_canvas(self, incident_id: str, panel: str) -> IncidentRecord:
        """Switch Agent Screen Share panel requested verbally during a Live session."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING:
                raise InvalidStateError(f"Incident is {incident.status.value}; the War Room is closed")
            self._apply_shared_canvas(incident, panel)
            await self._save(incident)
            await self._audit(incident.id, "04_VOICE_WAR_ROOM", "gemini-3.8-live-tool", "screen_share_switched", {"panel": incident.shared_canvas.active_panel})
            return incident

    async def dispatch_email_from_voice(self, incident_id: str) -> IncidentRecord:
        """Send Email HITL report from a native Gemini Live tool call, verifying audit data first if unconfirmed."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING | {IncidentStatus.ESCALATED, IncidentStatus.FAILED}:
                raise InvalidStateError(
                    f"Incident is {incident.status.value}; a fix proposal can't be sent from voice in this state"
                )
            if incident.email_approval and incident.email_approval.status == "PENDING":
                return incident

            has_audit = any(e.source_type == "db_audit" for e in incident.evidence)
            if not has_audit:
                project_cfg, remediation = self._remediation(incident.project_id)
                audit_rows, audit_ref = self.diagnostics.query_project_audit(
                    project_cfg, incident.job_id, incident.business_date
                )
                incident.evidence.append(audit_ref)
                incident.hypotheses = await self.gemini.synthesize_rca(
                    incident.job_id, incident.description, incident.evidence,
                    audit_rows=audit_rows, project_id=incident.project_id,
                )
                if audit_rows and incident.hypotheses:
                    incident.hypotheses[0].is_confirmed = True
                incident.agent_handoffs.append(
                    AgentHandoff(
                        from_agent="gemini-3.8-live",
                        to_agent=remediation.audit_agent,
                        summary=f"Auto-verified {remediation.audit_table} before dispatching Email HITL ({len(audit_rows)} row(s)).",
                    )
                )
            return await self._request_proposal(incident, actor="gemini-3.8-live")

    async def record_spoken_transcript(
        self, incident_id: str, speaker: str, text: str, language_hint: str = "en-IN", speaker_name: str = "",
        channel: str = "spoken",
    ) -> IncidentRecord:
        """Persist a finished Gemini Live transcription (user speech or the assistant's spoken reply)."""
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident:
                raise ValueError(f"Incident {incident_id} not found")
            if incident.status in _TERMINAL_OR_EXECUTING:
                raise InvalidStateError(f"Incident is {incident.status.value}; the War Room is closed")
            # Only the human side is screened: it is input to the model. The assistant's own words are model
            # output; screening them would turn e.g. an explanation of "drop table" into an error.
            if speaker == "bot":
                clean_text = text
            else:
                clean_text, _ = self._screen_text(text, "spoken transcript")
            incident.voice_turns.append(
                VoiceTranscriptTurn(
                    speaker=speaker,
                    speaker_name=speaker_name,
                    text=clean_text,
                    language_hint=language_hint,
                    is_barge_in=False,
                )
            )
            await self._save(incident)
            await self._audit(
                incident.id, "04_VOICE_WAR_ROOM", speaker, "voice_turn",
                {"text": clean_text, "channel": channel, **({"name": speaker_name} if speaker_name else {})},
            )
            return incident

    # ------------------------------------------------------------------ 05

    def _build_proposal(self, incident: IncidentRecord, template: ProposalTemplate, remedy: str = "code_fix_pr") -> ActionProposal:
        fmt = {
            "job_id": incident.job_id,
            "service_name": incident.service_name,
            "business_date": incident.business_date,
            "project_id": incident.project_id,
        }

        def render(value: str) -> str:
            try:
                return value.format(**fmt)
            except (KeyError, IndexError, ValueError):
                logger.warning("Could not render remediation template for %s: %r", incident.project_id, value)
                return value

        if template.dry_run == "yaml_registry":
            dry_ok, dry_msg = self.sandbox_dry_run.validate_registry_patch(
                incident.job_id, template.dry_run_params,
                registry_file=str(template.dry_run_params.get("registry_file", "registry.yaml")),
            )
        elif template.dry_run == "terraform_diff":
            dry_ok, dry_msg = self.sandbox_dry_run.validate_terraform_diff(render(template.diff_template))
        elif template.dry_run == "scheduler_precheck":
            dry_ok, dry_msg = self._scheduler_precheck(incident)
        else:
            dry_ok, dry_msg = False, "No automated dry-run configured for this project; manual review of the diff required."

        return ActionProposal(
            proposal_id=f"PROP-{uuid.uuid4().hex[:8].upper()}",
            remedy=remedy,
            executor="actions" if template.runs_actions else template.executor,
            approve_label=template.approve_label,
            blocking_precheck=template.blocks_on_failed_precheck,
            action_type=template.action_type,
            target_env=template.target_env,
            title=render(template.title),
            diff_summary=render(template.diff_template),
            pre_checks=[render(c) for c in template.pre_checks],
            rollback_plan=render(template.rollback_plan),
            post_checks=[render(c) for c in template.post_checks],
            sandbox_dry_run_passed=dry_ok,
            sandbox_dry_run_summary=dry_msg,
        )

    def _scheduler_precheck(self, incident: IncidentRecord) -> tuple[bool, str]:
        """Before forcing a job to SUCCESS: the audit table must show this business date's run completed cleanly.
        Otherwise downstream jobs would run on missing or broken data."""
        project_cfg, remediation = self._remediation(incident.project_id)
        rows, _ref = self.diagnostics.query_project_audit(project_cfg, incident.job_id, incident.business_date)
        if not rows:
            return False, (
                f"Pre-check FAILED: no {remediation.audit_table} row for {incident.job_id} on {incident.business_date}. "
                "Can't confirm the job's work completed; forcing SUCCESS could let downstream jobs run on missing data."
            )
        bad = [r for r in rows if not audit_row_is_clean(r)]
        if bad:
            row = bad[0]
            status = next((f"{k}={v}" for k, v in row.items() if k.endswith("status")), "")
            return False, (
                f"Pre-check FAILED: {remediation.audit_table} shows {status} error_code={row.get('error_code')} for "
                f"{incident.job_id}. The run did not complete cleanly; fix it instead of forcing SUCCESS."
            )
        return True, (
            f"Pre-check PASSED: {remediation.audit_table} shows {incident.job_id} completed cleanly for "
            f"{incident.business_date}; safe to mark SUCCESS."
        )

    async def _dispatch_email_report(self, incident: IncidentRecord, remedy: str | None = None) -> IncidentRecord:
        _, remediation = self._remediation(incident.project_id)
        remedy_name, template = remediation.remedy(remedy or incident.recommended_remedy)
        proposal = self._build_proposal(incident, template, remedy_name)

        if incident.email_approval and incident.email_approval.status in _OPEN_PROPOSAL:
            incident.email_approval.status = "SUPERSEDED"
        incident.action_proposal = proposal
        incident.agent_handoffs.append(
            AgentHandoff(from_agent="sandbox-dry-run", to_agent="email-hitl-agent", summary=proposal.sandbox_dry_run_summary)
        )
        incident.shared_canvas = SharedCanvasState(
            active_panel="diff_preview",
            title="Live Screen Share: Patch Diff & Sandbox Dry-Run",
            presenter_agent="sandbox-dry-run",
            payload={
                "diff": proposal.diff_summary,
                "sandbox_dry_run_passed": proposal.sandbox_dry_run_passed,
                "sandbox_dry_run_summary": proposal.sandbox_dry_run_summary,
                "meeting_link": incident.meeting_link,
            },
        )
        blocked = proposal.blocking_precheck and not proposal.sandbox_dry_run_passed
        if blocked:
            # Never ask anyone to approve something that would be refused: no email, no approval link.
            email_rec = EmailApprovalRecord(
                proposal_id=proposal.proposal_id,
                recipient="",
                subject=f"Blocked: {proposal.title}",
                html_body=(
                    f"<p><strong>Not sent.</strong> {escape(proposal.sandbox_dry_run_summary)}</p>"
                    "<p>Choose another remedy or send the incident back to the War Room.</p>"
                ),
                approve_url="",
                status="BLOCKED",
            )
        else:
            email_rec = self.email_pr.build_and_send_rca_email(incident, proposal)
        incident.email_approval = email_rec
        incident.status = IncidentStatus.AWAITING_EMAIL_APPROVAL
        incident.current_stage = "05_EMAIL_REPORT"
        incident.active_agent = "email-hitl-agent"
        await self._save(incident)

        if blocked:
            if incident.servicenow_sys_id:
                await self.servicenow.update_incident_state(
                    incident.servicenow_sys_id,
                    state="2",
                    work_note=f"{proposal.title} blocked by pre-check, not sent for approval: {proposal.sandbox_dry_run_summary}",
                )
            await self._audit(
                incident.id, "05_EMAIL_REPORT", "remedy-precheck", "proposal_blocked",
                {"proposal_id": proposal.proposal_id, "remedy": proposal.remedy, "reason": proposal.sandbox_dry_run_summary},
            )
            return incident

        if incident.servicenow_sys_id:
            await self.servicenow.update_incident_state(
                incident.servicenow_sys_id,
                state="2",
                work_note=f"RCA emailed to {email_rec.recipient} with one-click PR approval link.",
            )

        await self._audit(
            incident.id, "05_EMAIL_REPORT", "email-hitl", "rca_email_sent",
            {"recipient": email_rec.recipient, "proposal_id": proposal.proposal_id, "remedy": proposal.remedy,
             "outbox_path": email_rec.outbox_path},
        )
        return incident

    # ------------------------------------------------------------------ 06

    async def approve_via_email(self, incident_id: str, token: str, approver: str | None = None) -> IncidentRecord:
        """Approval from the signed email link. The token must match the *current* pending proposal."""
        return await self._approve(incident_id, approver or "email-link", token=token)

    async def approve_from_dashboard(self, incident_id: str, approver: str) -> IncidentRecord:
        """Approval from the dashboard; the API layer enforces operator authentication."""
        return await self._approve(incident_id, approver, token=None)

    async def _approve(self, incident_id: str, approver: str, token: str | None) -> IncidentRecord:
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident or not incident.email_approval or not incident.action_proposal:
                raise ValueError("Incident or approval proposal not found")
            proposal = incident.action_proposal
            if token is not None and not self.email_pr.verify_token(incident_id, token, expected_proposal_id=proposal.proposal_id):
                raise PermissionError("Invalid, expired, or superseded approval token")
            if incident.email_approval.status == "APPROVED":
                return incident  # idempotent: a second click returns the same result, no second PR
            if incident.email_approval.status == "BLOCKED":
                raise InvalidStateError(
                    f"Blocked, can't be approved: {proposal.sandbox_dry_run_summary} "
                    "Choose another remedy or send it back to the War Room."
                )
            if incident.status != IncidentStatus.AWAITING_EMAIL_APPROVAL or incident.email_approval.status != "PENDING":
                raise InvalidStateError(
                    f"Proposal is {incident.email_approval.status} and incident is {incident.status.value}; nothing to approve"
                )
            if proposal.blocking_precheck and not proposal.sandbox_dry_run_passed:
                # The remedy's pre-check failed (e.g. the audit table says the run did not complete cleanly, so
                # forcing SUCCESS would let downstream jobs consume broken data). Choose another remedy instead.
                raise InvalidStateError(
                    f"{proposal.title} refused: {proposal.sandbox_dry_run_summary or 'pre-check did not pass.'}"
                )
            channel = "email_link" if token else "dashboard"
            if incident.pending_interrupt == approval_interrupt(proposal.proposal_id):
                # Resume the Workflow at the approval gate; it routes to the executor (D2).
                return await self._resume(incident_id, incident.pending_interrupt, {
                    "decision": "approved", "approver": approver, "proposal_id": proposal.proposal_id, "channel": channel,
                })
            # Incident predates the Workflow: execute directly.
            incident = await self._execute_fix(incident, approver, channel)
            return await self._draft_learning_card(incident)

    async def _execute_fix(self, incident: IncidentRecord, approver: str, channel: str) -> IncidentRecord:
        """Apply the approved proposal according to its executor. Callers have checked the approval."""
        proposal = incident.action_proposal
        project_cfg, remediation = self._remediation(incident.project_id)
        incident.email_approval.status = "APPROVED"
        incident.email_approval.approved_at = utc_now()
        incident.email_approval.approved_by = approver
        incident.status = IncidentStatus.EXECUTING
        incident.current_stage = "06_HITL_FIX_AND_LEARN"
        await self._save(incident)
        await self._audit(
            incident.id, "06_HITL_FIX_AND_LEARN", approver, "pr_approved",
            {"proposal_id": proposal.proposal_id, "channel": channel, "remedy": proposal.remedy},
        )

        executor = proposal.executor or "git_pr_and_change"
        try:
            if executor == "git_pr_and_change":
                pr_res = await self.email_pr.create_git_pr(incident, proposal)
                chg_res = await self.servicenow.create_change_request(
                    incident_number=incident.servicenow_number or incident.id,
                    short_description=proposal.title,
                    description=proposal.diff_summary,
                    incident_sys_id=incident.servicenow_sys_id,
                )
                execution = ExecutionResult(
                    remedy=proposal.remedy,
                    action_summary=(
                        f"Git PR {pr_res['pr_number']}"
                        + (" (simulated: GIT_PR_MODE=mock, no repository changed)" if pr_res.get("simulated") else "")
                        + f" and change {chg_res['number']} created."
                    ),
                    pr_number=pr_res["pr_number"],
                    pr_url=pr_res["pr_url"],
                    servicenow_change_number=chg_res["number"],
                )
                note = f"PR {pr_res['pr_number']} & Change {chg_res['number']} executed (approved by {approver})."
            elif executor == "actions" or executor in LEGACY_ACTION_EXECUTORS:
                _, template = remediation.remedy(proposal.remedy)
                values = self._action_values(incident, proposal, approver)
                res = await self.actions.run(project_cfg, proposal.remedy, template, values)
                execution = ExecutionResult(
                    remedy=proposal.remedy,
                    action_summary=f"{proposal.title}: {res['summary']}",
                    scheduler_action_id=res["action_id"],
                )
                note = f"{proposal.title} ({res['action_id']}), approved by {approver}."
            elif executor == "close_no_action":
                execution = ExecutionResult(
                    remedy=proposal.remedy,
                    action_summary="Closed without change (false alarm / self-recovered).",
                )
                note = f"Closed without change as false alarm / self-recovered (confirmed by {approver})."
            else:
                raise ValueError(f"Unknown remedy executor '{executor}'")
            execution.post_check_passed, execution.post_check_summary = self._post_check(incident, executor, approver)
            if not execution.post_check_passed:
                incident.execution = execution
                raise RuntimeError(execution.post_check_summary)
        except Exception as exc:
            await self._mark_failed(incident, "06_HITL_FIX_AND_LEARN", exc)
            raise RemediationFailedError(incident.last_error) from exc

        incident.execution = execution
        incident.status = IncidentStatus.VERIFIED_RESOLVED
        incident.active_agent = "learning-memory-agent"
        await self._save(incident)

        if incident.servicenow_sys_id:
            _, template = remediation.remedy(proposal.remedy)
            default_code = {"git_pr_and_change": "Resolved by change", "close_no_action": "No resolution provided"}
            await self.servicenow.update_incident_state(
                incident.servicenow_sys_id, state="6", work_note=note,
                close_code=template.close_code or default_code.get(executor, "Solution provided"),
                close_notes=f"{execution.action_summary} {execution.post_check_summary}"[:3900],
            )
        return incident

    @staticmethod
    def _action_values(incident: IncidentRecord, proposal: ActionProposal, approver: str) -> dict[str, Any]:
        """The values fix actions and post-checks may use ({job_id}, :business_date, ...)."""
        return {
            "job_id": incident.job_id, "business_date": incident.business_date, "incident_id": incident.id,
            "project_id": incident.project_id, "service_name": incident.service_name, "approver": approver,
            "proposal_id": proposal.proposal_id if proposal else "",
        }

    def _post_check(self, incident: IncidentRecord, executor: str, approver: str = "") -> tuple[bool, str]:
        """Verify the fix worked, from the project's config: its `verify` checks (project-wide and the remedy's
        own), the audit row (verify_audit_clean) and its data checks. Only a live fix can be verified; otherwise
        the summary says so instead of claiming a pass."""
        proposal = incident.action_proposal
        if executor == "close_no_action":
            return True, "No change was made, so there is nothing to verify."
        runs_actions = executor == "actions" or executor in LEGACY_ACTION_EXECUTORS
        if not (runs_actions and self.actions.live):
            return True, (
                f"Simulated post-check (no live verification): {proposal.post_checks[0]}"
                if proposal and proposal.post_checks
                else "Simulated post-check (no live verification)."
            )
        project_cfg, remediation = self._remediation(incident.project_id)
        _, template = remediation.remedy(proposal.remedy if proposal else None)
        values = {**template.params, **self._action_values(incident, proposal, approver)}
        results = self.actions.verify(self.data, project_cfg, [*remediation.verify, *template.verify], values)
        parts = [f"{name} {'ok' if ok else 'FAILED'}: {detail}" for name, ok, detail in results]
        passed = all(ok for _, ok, _ in results)

        if remediation.verify_audit_clean:
            rows, _ref = self.diagnostics.query_project_audit(project_cfg, incident.job_id, incident.business_date)
            audit_ok = bool(rows) and all(audit_row_is_clean(r) for r in rows)
            if rows:
                row = rows[0]
                parts.append(f"{remediation.audit_table}: "
                             + ", ".join(f"{k}={row.get(k)}" for k in row if k.endswith("status") or k == "error_code"))
            else:
                parts.append(f"no {remediation.audit_table} row for {incident.business_date}")
            passed = passed and audit_ok

        # The project's data-quality checks must pass again too (e.g. no file still loaded twice).
        dq_failed = [
            e.title.removeprefix("Data check FAILED: ")
            for e in self.data.run_data_checks(project_cfg, incident.job_id, incident.business_date)
            if e.title.startswith("Data check FAILED")
        ]
        parts.append(f"data checks failing: {', '.join(dq_failed)}" if dq_failed else "data checks clean")
        passed = passed and not dq_failed
        if passed:
            return True, f"Post-check PASSED (live): {'; '.join(parts)}."
        return False, f"Post-check FAILED (live): {'; '.join(parts)}. The fix did not take effect."

    async def _draft_learning_card(self, incident: IncidentRecord) -> IncidentRecord:
        owner_team = incident.triage.owner_team if incident.triage else "platform-sre"
        card = self.gemini.draft_learning_card(
            incident.id,
            incident.service_name,
            incident.job_id,
            incident.hypotheses,
            incident.evidence,
            proposal=incident.action_proposal,
            owner_team=owner_team,
        )
        self.store.save_learning_card(card)
        incident.learning_card_id = card.card_id
        await self._save(incident)
        await self._audit(incident.id, "06_HITL_FIX_AND_LEARN", "adk-graph", "resolved_and_card_drafted", {"card_id": card.card_id})
        return incident

    async def reject_email_proposal(self, incident_id: str, reason: str = "Needs further investigation", actor: str = "user") -> IncidentRecord:
        async with self._locks[incident_id]:
            incident = self.store.get_incident(incident_id)
            if not incident or not incident.email_approval:
                raise ValueError("Incident or email proposal not found")
            if incident.email_approval.status not in _OPEN_PROPOSAL or incident.status != IncidentStatus.AWAITING_EMAIL_APPROVAL:
                raise InvalidStateError(f"Proposal is {incident.email_approval.status}; only a pending proposal can be rejected")
            reason, _ = self._screen_text(reason, "rejection reason")
            pending = incident.pending_interrupt or ""
            if pending.startswith("approval-"):
                # The approval gate routes the rejection back to the War Room.
                return await self._resume(incident_id, pending, {"decision": "rejected", "reason": reason, "actor": actor})
            await self._apply_reject(incident, reason, actor)
            await self._save(incident)
            return incident

    def publish_learning_card(self, card_id: str, owner: str | None = None) -> LearningCard:
        card = self.store.get_learning_card(card_id)
        if not card:
            raise ValueError(f"Learning card {card_id} not found")
        card.status = "PUBLISHED"
        card.owner = owner or card.owner  # keep the owning team recorded at draft time
        self.store.save_learning_card(card)
        return card
