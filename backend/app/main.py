import asyncio
from contextlib import asynccontextmanager
import base64
import hmac
import logging
import uuid
from html import escape
from pathlib import Path
from typing import Any
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel

from app.agents.gemini_clients import GeminiAgentSuite
from app.agents.war_room_hub import WarRoomHub
from app.agents.voice_war_room import VoiceWarRoomBridge, narrate_event
from app.config import settings
from app.config_loader import ProjectConfig, ProjectRegistry
from app.models import IncidentRecord, InvalidStateError, RemediationFailedError
from app.tools.alert_mapping import AlertMappingError, AlertSourceConfig, get_path, load_alert_sources, map_alert
from app.tools.servicenow_poller import ServiceNowPoller
from app.tools.metrics import resolution_metrics
from app.adk.showcase import seed_showcase_if_empty
from app.adk.state_store import IncidentStateStore
from app.store.database import IncidentStore
from app.tools.data_access import demo_business_date
from app.tools.diagnostics import DiagnosticsTool
from app.tools.email_and_pr import EmailAndPRAdapter, approve_label
from app.tools.servicenow_adapter import ServiceNowAdapter, format_servicenow_error
from app.workflow.incident_graph import IncidentWorkflowGraph, _parse_sn_timestamp

logger = logging.getLogger("incidentops")


def _secret_matches(provided: str | None, expected: str) -> bool:
    return bool(provided) and hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def public_incident(inc: IncidentRecord) -> dict[str, Any]:
    """
    Serialize an incident for API/WebSocket clients. Approval tokens are never stored on the record, so they
    cannot leak here; the local outbox path is reduced to a bare file name.
    """
    data = inc.model_dump(mode="json")
    approval = data.get("email_approval")
    if approval and approval.get("outbox_path"):
        approval["outbox_path"] = Path(approval["outbox_path"]).name
    return data


def create_app(custom_db_path: str | None = None, config_dir: str | Path | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    insecure = settings.insecure_defaults()
    if insecure:
        if settings.app_env.lower() not in {"local", "dev", "test"}:
            raise RuntimeError(
                f"APP_ENV={settings.app_env} but these security settings are unset or on dev defaults: {insecure}"
            )
        logger.warning("Running with development security defaults (%s). Fine for local use only.", ", ".join(insecure))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if poller.enabled and sn_source and sn_source.poll.history_query:
            try:
                await poller.sync_history()
            except Exception as exc:
                logger.warning("Initial ServiceNow history sync failed (will retry in background): %s", exc)
        if settings.should_seed_showcase:
            await seed_showcase_if_empty(state_store, store, registry, settings)
        # Background ServiceNow polling (PDI mode only; see config/alert_sources.yaml).
        app.state.servicenow_poller.start_background()
        yield
        await app.state.servicenow_poller.stop()

    app = FastAPI(title="Gemini IncidentOps — Voice-First War Room", version="0.2.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Operator-Key", "X-Webhook-Secret"],
    )

    store = IncidentStore(custom_db_path or settings.db_path)
    registry = ProjectRegistry(config_dir)
    servicenow = ServiceNowAdapter(settings, store)
    diagnostics = DiagnosticsTool(
        store,
        blocked_keywords=registry.global_policies.sql_guardrail.blocked_keywords,
        max_rows=registry.global_policies.context_budgets.max_db_rows,
    )
    email_pr = EmailAndPRAdapter(settings)
    # ADK sessions (incidentops_sessions.db next to the app DB) are the single source of truth for incident
    # state; the incidents and audit_events tables are projections written only by IncidentStateStore.
    # Classify/RCA agent runs and War Room voice sessions use the same session service (ADK migration Phase 2).
    state_store = IncidentStateStore(store)
    gemini = GeminiAgentSuite(settings, session_service=state_store.sessions)
    voice_bridge = VoiceWarRoomBridge(settings, gemini_client=gemini._client)
    graph = IncidentWorkflowGraph(
        settings, store, servicenow, diagnostics, email_pr, gemini, voice_bridge, registry=registry, state=state_store
    )

    app.state.store = store
    app.state.graph = graph
    app.state.state_store = state_store
    app.state.registry = registry

    # ------------------------------------------------------------------ auth & error mapping

    async def require_operator(x_operator_key: str | None = Header(default=None)) -> str:
        """Privileged-action guard. With OPERATOR_API_KEY unset (local dev) every caller is the local operator."""
        if not settings.operator_api_key:
            return "local-operator"
        if not _secret_matches(x_operator_key, settings.operator_api_key):
            raise HTTPException(status_code=401, detail="Missing or invalid X-Operator-Key")
        return "operator"

    def require_webhook_secret(x_webhook_secret: str | None = Header(default=None)) -> None:
        # The header is mandatory: previously a missing header skipped the check entirely.
        if not _secret_matches(x_webhook_secret, settings.webhook_secret):
            raise HTTPException(status_code=401, detail="Missing or invalid X-Webhook-Secret")

    async def run_action(coro):
        """Await a workflow call and map its exceptions to HTTP status codes."""
        try:
            result = await coro
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except InvalidStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except httpx.HTTPError as exc:
            req_url = str(getattr(getattr(exc, "request", None), "url", "") or "")
            sn_base = (settings.servicenow_instance_url or "").rstrip("/")
            if sn_base and sn_base in req_url:
                raise HTTPException(status_code=503, detail=format_servicenow_error(exc))
            raise
        except Exception as exc:
            # The Workflow wraps node errors; a failed fix (incident already marked FAILED) is a clean 502.
            cause: BaseException | None = exc
            while cause is not None and not isinstance(cause, RemediationFailedError):
                cause = cause.__cause__ or cause.__context__
            if cause is None:
                raise
            raise HTTPException(status_code=502, detail=str(cause))
        return public_incident(result) if isinstance(result, IncidentRecord) else result

    # ------------------------------------------------------------------ request models

    class VoiceTurnRequest(BaseModel):
        speaker: str = "sre"
        text: str
        language_hint: str = "en-IN"
        latency_ms: int = 580

    class CustomIncidentRequest(BaseModel):
        project_id: str | None = None
        job_id: str = "AUTOSYS_EOD_SETTLEMENT"
        business_date: str | None = None  # empty: today (sample-data date when offline)
        service_name: str = "settlement-batch-service"
        severity: str = "P1"
        title: str
        description: str
        skip_voice: bool = False

    class RejectEmailRequest(BaseModel):
        reason: str = "Needs further investigation"

    class DashboardApproveRequest(BaseModel):
        approver: str = "oncall-sre"

    class RemedyRequest(BaseModel):
        remedy: str
        reason: str = ""

    # ------------------------------------------------------------------ projects & health

    def _servicenow_status() -> dict[str, Any]:
        sn_err = (poller.last_error or servicenow.last_error) or None
        fallback = bool(servicenow.is_pdi and sn_err)
        state = "mock_fallback" if fallback else ("live" if servicenow.is_pdi else "mock")
        return {
            "servicenow_mode": settings.servicenow_mode,
            "servicenow_live": servicenow.is_pdi,  # Demo incidents attempt real ServiceNow tickets, with mock fallback
            "servicenow_status": state,
            "servicenow_error": sn_err,
            "servicenow_fallback_mock": fallback,
            "servicenow_instance_url": settings.servicenow_instance_url if servicenow.is_pdi else None,
        }

    @app.get("/api/projects")
    async def list_projects():
        return {
            "global_policies": registry.global_policies.model_dump(),
            "projects": [p.model_dump() for p in registry.list_projects()],
            "operator_key_required": bool(settings.operator_api_key),
            **_servicenow_status(),
        }

    @app.get("/api/projects/{project_id}/datasources")
    async def project_datasources(project_id: str):
        """Each configured database of the project: connected? reachable? (connection strings are never returned)."""
        project = registry.get_project(project_id)
        if project is None:
            raise HTTPException(status_code=404, detail=f"Unknown project {project_id}")
        return {
            "project_id": project_id,
            "databases": await asyncio.to_thread(graph.data.status, project),
            "data_checks": [{"name": c.name, "description": c.description, "jobs": c.jobs} for c in project.data_checks],
        }

    @app.post("/api/projects")
    async def upsert_project(cfg: ProjectConfig, _operator: str = Depends(require_operator)):
        # Projects saved over HTTP may not newly enable stdio MCP servers: their `command` runs as a local
        # process. Enable those only by editing the YAML on disk.
        existing = registry.get_project(cfg.project_id)
        existing_cmds = {(m.name, m.command) for m in existing.enabled_stdio_mcp_servers()} if existing else set()
        new_cmds = [m for m in cfg.enabled_stdio_mcp_servers() if (m.name, m.command) not in existing_cmds]
        if new_cmds:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Enabling stdio MCP servers via the API is not allowed ({[m.name for m in new_cmds]}); "
                    "edit the project YAML on disk instead."
                ),
            )
        try:
            saved = registry.save_project(cfg)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return saved.model_dump()

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        sn = _servicenow_status()
        return {
            "status": "ok",
            "servicenow_mode": sn["servicenow_mode"],
            "servicenow_status": sn["servicenow_status"],
            "servicenow_error": sn["servicenow_error"],
            "servicenow_fallback_mock": sn["servicenow_fallback_mock"],
            "gemini_mode": settings.gemini_mode,
            "email_mode": settings.email_mode,
            "live_model": settings.gemini_live_model,
            "argon_model": settings.gemini_argon_model,
            "hydrogen_model": settings.gemini_hydrogen_model,
        }

    # ------------------------------------------------------------------ intake

    # Alert sources are configuration (config/alert_sources.yaml): each maps its payload to an incident.
    alert_sources = load_alert_sources(registry.config_dir)

    async def start_from_alert(source: str, payload: dict[str, Any]):
        cfg = alert_sources.get(source)
        if cfg is None:
            raise HTTPException(status_code=404, detail=f"Unknown alert source '{source}' (see config/alert_sources.yaml)")
        try:
            alert = map_alert(source, cfg, payload)
        except AlertMappingError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        project = registry.resolve_project(
            alert.job_id, alert.service_name, alert.project_id, text=f"{alert.title} {alert.description}"
        )
        service = alert.service_name or (project.service_catalog[0] if project and project.service_catalog else alert.job_id)
        link = cfg.links_servicenow and alert.external_id and alert.external_number
        created_raw = get_path(payload, "sys_created_on")
        return await graph.start_incident(
            idempotency_key=alert.idempotency_key,
            job_id=alert.job_id,
            business_date=alert.business_date,
            service_name=service,
            title=alert.title,
            description=alert.description,
            severity=alert.severity,
            existing_sn_number=alert.external_number if link else None,
            existing_sn_sys_id=alert.external_id if link else None,
            existing_sn_state=alert.external_state or None,
            preferred_project_id=project.project_id if project else None,
            source_system=source,
            created_at=_parse_sn_timestamp(created_raw) if created_raw else None,
        )

    @app.post("/webhooks/{source}", dependencies=[Depends(require_webhook_secret)])
    async def alert_webhook(source: str, payload: dict[str, Any] = Body(...)):
        """Any configured alert source: AutoSys, ServiceNow, Alertmanager, ... (config/alert_sources.yaml)."""
        return await run_action(start_from_alert(source, payload))

    sn_source = alert_sources.get("servicenow")
    owner_group = (sn_source.owner_group if sn_source else "") or ""
    poller = ServiceNowPoller(
        servicenow, sn_source or AlertSourceConfig(), lambda source, record: start_from_alert(source, record),
        sync=lambda: graph.sync_from_servicenow(owner_group),
        import_finished=lambda source, record: graph.import_finished_servicenow_ticket(
            source, record, sn_source or AlertSourceConfig()
        ),
    )

    # IncidentOps -> ServiceNow: milestone work notes on the linked ticket, so people there can follow along.
    journal_actions = {
        "initial_rca", "initial_rca_auto_clear", "direct_to_approval", "rca_email_sent", "proposal_blocked",
        "email_pr_rejected", "escalated_to_human", "reassignment_suggested", "stage_failed",
    }

    def _journal(incident_id: str, stage: str, actor: str, action: str, details: dict[str, Any]) -> None:
        if action not in journal_actions:
            return
        inc = store.get_incident(incident_id)
        if not inc or not inc.servicenow_sys_id:
            return
        if action in ("initial_rca", "initial_rca_auto_clear") and inc.hypotheses:
            top = inc.hypotheses[0]
            text = (f"IncidentOps diagnosis ({int(top.confidence * 100)}%): {top.title}. "
                    f"Suggested remedy: {inc.recommended_remedy or 'to be decided'}.")
        elif action == "escalated_to_human":
            text = "IncidentOps: not confident enough to act; a person needs to take this incident."
        else:
            text = "IncidentOps: " + (narrate_event(action, actor, details) or action)
        asyncio.get_running_loop().create_task(_post_note(inc.servicenow_sys_id, text))

    async def _post_note(sys_id: str, text: str) -> None:
        try:
            await servicenow.add_work_note(sys_id, text[:3900])
        except Exception as exc:
            logger.warning("Could not add a ServiceNow work note: %s", exc)

    graph.add_audit_listener(_journal)

    class ReassignRequest(BaseModel):
        project_id: str | None = None
        assignment_group: str = ""
        reason: str = ""
        approver: str = ""

    class ReassignDecision(BaseModel):
        approve: bool
        approver: str = ""

    @app.post("/api/incidents/{incident_id}/reassign")
    async def reassign_incident(incident_id: str, req: ReassignRequest, operator: str = Depends(require_operator)):
        """A person moves the incident to another project and/or ServiceNow assignment group."""
        approver = (req.approver or operator or "operator").strip()[:80]
        return await run_action(graph.reassign(
            incident_id, (req.project_id or None), req.assignment_group.strip(), req.reason, approver,
        ))

    @app.post("/api/incidents/{incident_id}/reassignment/decision")
    async def decide_reassignment(incident_id: str, req: ReassignDecision, operator: str = Depends(require_operator)):
        """Approve or reject an agent's suggested reassignment."""
        approver = (req.approver or operator or "operator").strip()[:80]
        return await run_action(graph.decide_reassignment(incident_id, req.approve, approver))
    app.state.servicenow_poller = poller

    @app.post("/api/servicenow/poll")
    async def servicenow_poll_now(
        history: bool = Query(default=False), _operator: str = Depends(require_operator)
    ):
        """Pick up new ServiceNow tickets now (or full group history with ?history=true), instead of waiting."""
        if not servicenow.is_pdi:
            raise HTTPException(status_code=409, detail="SERVICENOW_MODE is not 'pdi' (or the instance URL / user is not set)")
        if sn_source is None or not sn_source.poll.query:
            raise HTTPException(status_code=409, detail="No servicenow.poll.query in config/alert_sources.yaml")
        try:
            picked = await poller.sync_history() if (history or not poller._history_synced) else await poller.poll_once()
            return {"picked_up": picked, "synced": await graph.sync_from_servicenow(owner_group)}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=format_servicenow_error(exc))

    @app.post("/api/demo/trigger")
    async def trigger_demo_incident(
        skip_voice: bool = Query(default=False),
        project_id: str | None = Query(default=None),
    ):
        proj = registry.get_project(project_id) if project_id else None
        service = proj.service_catalog[0] if (proj and proj.service_catalog) else "settlement-batch-service"
        is_snow = project_id == "analytics-snowflake"
        job = "AIRFLOW_DW_DAILY" if is_snow else "AUTOSYS_EOD_SETTLEMENT"
        title = (
            (f"P2 Alert: {job} warehouse queue saturation" if skip_voice else f"P1 Alert: {job} blocked on PROD_ANALYTICS_WH")
            if is_snow
            else (
                f"P2 Alert: {job} missing mapping (Auto-Triage)"
                if skip_voice
                else f"P1 Batch Fail: {job} exited 127 after v2.14.0"
            )
        )
        description = (
            f"DAG {job} delayed >400s on Snowflake warehouse PROD_ANALYTICS_WH during concurrent BI load."
            if is_snow
            else f"Job {job} failed post-deploy v2.14.0; logs show 30s upstream wait warning."
        )
        return await run_action(graph.start_incident(
            idempotency_key=f"demo-{uuid.uuid4().hex[:8]}",
            job_id=job,
            business_date=demo_business_date(proj or registry.get_project("analytics-snowflake" if is_snow else "settlement-batch")),
            service_name=service,
            title=title,
            description=description,
            severity="P2" if skip_voice else "P1",
            skip_voice_if_clear=skip_voice,
            preferred_project_id=project_id,
            source_system="demo",
        ))

    @app.post("/api/incidents/custom")
    async def create_custom_incident(req: CustomIncidentRequest):
        return await run_action(graph.start_incident(
            idempotency_key=f"custom-{uuid.uuid4().hex[:8]}",
            job_id=req.job_id,
            business_date=req.business_date or demo_business_date(
                registry.get_project(req.project_id or "") or registry.resolve_project(req.job_id, req.service_name)),
            service_name=req.service_name,
            title=req.title,
            description=req.description,
            severity=req.severity,
            skip_voice_if_clear=req.skip_voice,
            preferred_project_id=req.project_id,
            source_system="manual",
        ))

    # ------------------------------------------------------------------ incidents

    @app.post("/api/incidents/{incident_id}/open-war-room")
    async def open_war_room(incident_id: str):
        return await run_action(graph.open_war_room(incident_id))

    @app.get("/api/incidents")
    async def list_incidents():
        return [public_incident(i) for i in store.list_incidents()]

    @app.get("/api/metrics/resolution")
    async def get_resolution_metrics(project_id: str | None = None):
        """Median time to resolution: incidents IncidentOps resolved vs. tickets resolved manually in ServiceNow."""
        return resolution_metrics(store.list_incidents(), project_id=project_id or None)

    @app.get("/api/incidents/{incident_id}")
    async def get_incident(incident_id: str):
        inc = store.get_incident(incident_id)
        if not inc:
            raise HTTPException(status_code=404, detail="Incident not found")
        return public_incident(inc)

    @app.get("/api/incidents/{incident_id}/audit")
    async def get_audit(incident_id: str):
        return store.list_audit_events(incident_id)

    @app.post("/api/incidents/{incident_id}/voice-turn")
    async def post_voice_turn(incident_id: str, req: VoiceTurnRequest):
        async def _turn():
            inc, reply = await graph.process_voice_turn(
                incident_id=incident_id,
                speaker=req.speaker,
                text=req.text,
                language_hint=req.language_hint,
                latency_ms=req.latency_ms,
            )
            return {"incident": public_incident(inc), "bot_reply": reply.model_dump()}

        return await run_action(_turn())

    # ------------------------------------------------------------------ approval (HITL gate)

    @app.get("/api/incidents/{incident_id}/approve-email", response_class=HTMLResponse)
    async def approve_email_confirm_page(incident_id: str, token: str = Query(...)):
        """
        The email link only shows a confirmation page; the change runs on the POST. Mail scanners and
        link previews issue GETs, so a GET must never approve a production change.
        """
        inc = store.get_incident(incident_id)
        if not inc or not inc.action_proposal:
            raise HTTPException(status_code=404, detail="Incident or approval proposal not found")
        if not graph.email_pr.verify_token(incident_id, token, expected_proposal_id=inc.action_proposal.proposal_id):
            raise HTTPException(status_code=403, detail="Invalid, expired, or superseded approval token")
        prop = inc.action_proposal
        return (
            "<html><body style='font-family:Arial,sans-serif;padding:40px;background:#f8fafc;'>"
            "<div style='max-width:640px;margin:auto;background:#fff;padding:28px;border-radius:12px;border:1px solid #cbd5e1;'>"
            f"<h2 style='margin-top:0;'>Confirm approval — {escape(inc.servicenow_number or inc.id)}</h2>"
            f"<p><strong>{escape(prop.title)}</strong> on <code>{escape(prop.target_env)}</code></p>"
            f"<pre style='background:#f1f5f9;padding:12px;border-radius:6px;overflow-x:auto;'>{escape(prop.diff_summary)}</pre>"
            f"<p>Dry-run: {escape(prop.sandbox_dry_run_summary)}</p>"
            f"<form method='post' action='/api/incidents/{escape(incident_id)}/approve-email?token={escape(token)}&amp;format=html'>"
            "<button type='submit' style='background:#0f766e;color:#fff;border:0;padding:12px 20px;border-radius:6px;font-weight:bold;cursor:pointer;'>"
            f"{approve_label(prop.executor)}</button></form>"
            "</div></body></html>"
        )

    @app.post("/api/incidents/{incident_id}/approve-email")
    async def approve_email_post(incident_id: str, token: str = Query(...), format: str = Query(default="json")):
        result = await run_action(graph.approve_via_email(incident_id, token))
        if format != "html":
            return result
        execution = result.get("execution") or {}
        return HTMLResponse(
            "<html><body style='font-family:Arial,sans-serif;padding:40px;background:#f8fafc;'>"
            "<div style='max-width:560px;margin:auto;background:#fff;padding:28px;border-radius:12px;border:1px solid #cbd5e1;'>"
            "<h2 style='color:#0f766e;margin-top:0;'>Approved &amp; Executed</h2>"
            f"<p>Incident <strong>{escape(result.get('servicenow_number') or result['id'])}</strong> is now "
            f"<strong>{escape(result['status'])}</strong>.</p>"
            f"<p>Git PR: <strong>{escape(str(execution.get('pr_number', 'N/A')))}</strong> | "
            f"ServiceNow Change: <strong>{escape(str(execution.get('servicenow_change_number', 'N/A')))}</strong></p>"
            f"<p>Draft Learning Card: <strong>{escape(str(result.get('learning_card_id')))}</strong></p>"
            "<a href='/' style='display:inline-block;margin-top:16px;color:#0284c7;'>Return to IncidentOps Dashboard</a>"
            "</div></body></html>"
        )

    @app.post("/api/incidents/{incident_id}/approve")
    async def approve_from_dashboard(
        incident_id: str, req: DashboardApproveRequest, operator: str = Depends(require_operator)
    ):
        return await run_action(graph.approve_from_dashboard(incident_id, f"{req.approver} ({operator})"))

    @app.get("/api/incidents/{incident_id}/remedies")
    async def list_remedies(incident_id: str):
        """The project's remedy catalog for this incident, with the diagnosis's recommendation."""
        inc = store.get_incident(incident_id)
        if not inc:
            raise HTTPException(status_code=404, detail="Incident not found")
        _, remediation = graph._remediation(inc.project_id)
        return {
            "recommended": inc.recommended_remedy,
            "rationale": inc.remedy_rationale,
            "current": inc.action_proposal.remedy if inc.action_proposal else None,
            "remedies": [
                {"name": name, "description": t.description, "executor": t.executor, "approve_label": approve_label(t.executor).replace("&amp;", "&")}
                for name, t in remediation.remedy_catalog().items()
            ],
        }

    @app.post("/api/incidents/{incident_id}/remedy")
    async def change_remedy(incident_id: str, req: RemedyRequest, operator: str = Depends(require_operator)):
        """Propose a different remedy (e.g. force success after an environmental failure). Still needs approval."""
        return await run_action(graph.change_remedy(incident_id, req.remedy, actor=operator, reason=req.reason))

    @app.post("/api/incidents/{incident_id}/reject-email")
    async def reject_email_post(
        incident_id: str, req: RejectEmailRequest, operator: str = Depends(require_operator)
    ):
        return await run_action(graph.reject_email_proposal(incident_id, req.reason, actor=operator))

    @app.get("/api/outbox/{incident_id}", response_class=HTMLResponse)
    async def view_outbox_email(incident_id: str, _operator: str = Depends(require_operator)):
        """Local mock-email viewer: the latest RCA email for an incident, with its real signed approve link."""
        inc = store.get_incident(incident_id)
        if not inc or not inc.email_approval or not inc.email_approval.outbox_path:
            raise HTTPException(status_code=404, detail="No outbox email for this incident (EMAIL_MODE may be smtp)")
        outbox_dir = Path(settings.email_outbox_dir).resolve()
        path = Path(inc.email_approval.outbox_path).resolve()
        if path.parent != outbox_dir or not path.exists():
            raise HTTPException(status_code=404, detail="Outbox email not found")
        return path.read_text(encoding="utf-8")

    # ------------------------------------------------------------------ learning cards

    @app.get("/api/learning-cards")
    async def list_learning_cards():
        return store.list_learning_cards()

    @app.post("/api/learning-cards/{card_id}/publish")
    async def publish_learning_card(card_id: str, _operator: str = Depends(require_operator)):
        try:
            return graph.publish_learning_card(card_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    # ------------------------------------------------------------------ voice war room websocket

    hub = WarRoomHub(
        settings=settings,
        graph=graph,
        store=store,
        voice_bridge=voice_bridge,
        public_incident=public_incident,
        session_service=state_store.sessions,
    )
    app.state.war_room_hub = hub

    @app.websocket("/ws/voice/{incident_id}")
    async def voice_war_room_ws(
        websocket: WebSocket,
        incident_id: str,
        lang: str = Query(default="en-IN"),
        name: str = Query(default=""),
    ):
        """Join the incident's shared War Room (one Gemini Live session per incident, many participants)."""
        await websocket.accept()
        if not store.get_incident(incident_id):
            await websocket.send_json({"type": "error", "message": f"Incident {incident_id} not found"})
            await websocket.close()
            return

        room, me = await hub.join(incident_id, name, lang, websocket.send_json)
        try:
            while True:
                msg = await websocket.receive_json()
                msg_type = msg.get("type")

                if msg_type == "ping":
                    await websocket.send_json({"type": "pong", "client_ts": msg.get("client_ts")})
                elif msg_type == "set_mode":
                    lang_hint = msg.get("language_hint")
                    await room.set_mode(me, bool(msg.get("text_only", False)), str(lang_hint) if lang_hint else None)
                elif msg_type == "audio_in":
                    raw_b64 = msg.get("data", "")
                    if raw_b64:
                        await room.audio_in(me, base64.b64decode(raw_b64))
                elif msg_type == "activity_end":
                    await room.activity_end(me)
                elif msg_type == "barge_in":
                    # The assistant is one shared speaker: stopping it stops it for everyone.
                    await room.broadcast({"type": "tts_cancelled", "reason": "user_barge_in", "by": me.name})
                elif msg_type == "screen_share_start":
                    await room.start_screen_share(me, str(msg.get("kind", "screen")))
                elif msg_type == "screen_share_stop":
                    await room.stop_screen_share(me)
                elif msg_type == "video_frame":
                    await room.video_frame(me, str(msg.get("data", "")))
                elif msg_type == "voice_text":
                    text = str(msg.get("text", "")).strip()
                    if not text:
                        continue
                    try:
                        await room.voice_text(
                            me, text, msg.get("language_hint"), int(msg.get("latency_ms", 540))
                        )
                    except (PermissionError, InvalidStateError, ValueError) as exc:
                        await websocket.send_json({"type": "error", "message": str(exc)})
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("War Room WebSocket for %s failed", incident_id)
            try:
                await websocket.send_json({"type": "error", "message": "The War Room connection hit an error; please reopen it."})
            except Exception:
                pass
        finally:
            await hub.leave(room, me)

    frontend_dir = Path(__file__).resolve().parent.parent.parent / "frontend"
    if frontend_dir.exists():
        app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")

    return app


app = create_app()
