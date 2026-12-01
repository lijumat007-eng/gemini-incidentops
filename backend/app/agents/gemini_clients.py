import asyncio
import json
import logging
import re
import uuid
from typing import Any

from pydantic import BaseModel, Field

from app.config import Settings
from app.agents.offline_rules import demo_classify, demo_rca
from app.models import ActionProposal, EvidenceReference, LearningCard, RCAHypothesis, TriageResult, utc_now

logger = logging.getLogger(__name__)

AGENT_APP_NAME = "incidentops-agents"
AGENT_USER_ID = "incidentops"

CLASSIFY_INSTRUCTION = (
    "You classify production incidents for an SRE team. Reply with JSON only, matching the schema. "
    "incident_family must be exactly one of the names listed under 'Incident families' in the prompt "
    "(each with what it means); use other_unknown when none fits. "
    "severity is P1, P2 or P3. confidence is between 0.0 and 1.0. Set is_in_scope=false and a low confidence "
    "when the report is not an operational incident for this project."
)
RCA_INSTRUCTION = (
    "You perform incident root-cause analysis. Use ONLY the evidence given. Reply with JSON only, matching the "
    "schema: a list of ranked hypotheses, each citing evidence IDs in evidence_for / evidence_against, with "
    "confidence between 0.0 and 1.0 and any unresolved_questions."
)


REMEDY_INSTRUCTION = (
    "You choose how to resolve a production incident. Pick exactly ONE remedy name from the Remedies list. "
    "Prefer a no-code remedy (force_success, rerun_job, close_no_action) only when the evidence shows an "
    "environmental or transient cause and no code/config defect. Choose force_success only when the evidence "
    "shows the job's work actually completed (e.g. the audit row is OK with no error code). Choose "
    "close_no_action only for a false alarm or a job that already recovered. Otherwise choose the code fix. "
    "Reply with JSON only, matching the schema: remedy, rationale (one sentence), confidence 0.0-1.0."
)

_PROMPT_KEYS = (
    "Profile", "Project", "Job/Resource", "Title", "Description", "Reported Severity", "Incident families",
    "Default service", "Owner team", "Evidence",
    "Top hypothesis", "Audit rows", "Remedies", "Default remedy", "Data sources",
)

# Shared rules (offline stand-in and fallback): spotting environmental failures, completed work, false alarms.
ENVIRONMENTAL_RE = re.compile(
    r"\b(environment(al)?|network|connection reset|dns|host (down|unreachable|restart(ed)?|reboot(ed)?)|"
    r"(agent|server|node|worker) (down|restart(ed)?|reboot(ed)?|crash(ed)?)|disk (full|space)|file ?system|nfs|"
    r"storage|maintenance window|transient|power (cut|outage)|infra(structure)? (glitch|issue|outage))\b",
    re.IGNORECASE,
)
# Evidence or a diagnosis that says an upstream file was loaded more than once.
DUPLICATE_LOAD_RE = re.compile(
    r"duplicate_file_loads|file loaded twice|loaded more than once|duplicate (upstream )?(file )?load", re.IGNORECASE
)

# Audit error codes / details that mean the run was cut off by the environment, not by a defect.
_TRANSIENT_ERROR_RE = re.compile(
    r"TIMEOUT|TIMED OUT|NET_|NETWORK|CONN(ECTION)?[_ ]?(RESET|REFUSED|LOST)|RESET BY PEER|UNAVAILABLE|DISK|IO_?ERR",
    re.IGNORECASE,
)

COMPLETED_WORK_RE = re.compile(
    r"\b(force[ -]?success|mark(ed)? (it |the job )?success|(output|data|load|rows?) (was |were )?"
    r"(complete|completed|verified|written|loaded)|completed successfully|work (had )?completed)\b",
    re.IGNORECASE,
)
FALSE_ALARM_RE = re.compile(
    r"\b(false (alarm|positive)|spurious|no impact|already (succeeded|recovered|completed)|"
    r"retry (succeeded|passed)|self[- ]?recovered|test alert)\b",
    re.IGNORECASE,
)
_CLEAN_STATUSES = {"OK", "SUCCESS", "SUCCEEDED", "COMPLETED", "DONE"}


def audit_row_is_clean(row: dict[str, Any]) -> bool:
    """A run completed cleanly: no error code and an OK/SUCCESS-like status column."""
    if row.get("error_code"):
        return False
    statuses = [str(v).upper() for k, v in row.items() if k.endswith("status") and v is not None]
    return bool(statuses) and all(s in _CLEAN_STATUSES for s in statuses)


class RoutingChoice(BaseModel):
    """output_schema of the routing agent: which configured project owns an incident nobody claimed."""

    project_id: str = ""
    rationale: str = ""
    confidence: float = 0.0


ROUTING_INSTRUCTION = (
    "You route production incidents to the team/project that owns them. Pick exactly one project_id from the "
    "Projects list in the prompt, or an empty project_id if none plausibly owns it. Reply with JSON only, "
    "matching the schema: project_id, rationale (one sentence), confidence 0.0-1.0."
)


class RemedyChoice(BaseModel):
    """output_schema of the remedy agent."""

    remedy: str
    rationale: str = ""
    confidence: float = 0.0


def remedy_prompt(
    project_id: str, job_id: str, description: str, top_hypothesis: str,
    audit_rows: list[dict[str, Any]] | None, remedies: dict[str, str], default_remedy: str,
) -> str:
    rows = "; ".join(", ".join(f"{k}={v}" for k, v in r.items() if k != "audit_id") for r in (audit_rows or [])[:3])
    catalog = "\n".join(f"- {name}: {desc or name}" for name, desc in remedies.items())
    return (
        f"Project: {project_id}\nJob/Resource: {job_id}\nDescription: {description}\n"
        f"Top hypothesis: {top_hypothesis}\nAudit rows: {rows or 'not queried'}\n"
        f"Default remedy: {default_remedy}\nRemedies:\n{catalog}"
    )


def classify_prompt(
    profile: str, project_id: str, job_id: str, title: str, description: str,
    severity: str, default_service: str, owner_team: str, families: list[Any] | None = None,
) -> str:
    fams = "\n".join(f"- {f.name}: {f.description}" for f in (families or []))
    return (
        f"Profile: {profile}\n"
        f"Project: {project_id}\nJob/Resource: {job_id}\nTitle: {title}\n"
        f"Description: {description}\nReported Severity: {severity}\n"
        f"Default service: {default_service}\nOwner team: {owner_team}"
        + (f"\nIncident families:\n{fams}" if fams else "")
    )


def rca_prompt(
    project_id: str, job_id: str, description: str, evidence: list[EvidenceReference], data_sources: str = "",
    audit_rows: list[dict[str, Any]] | None = None,
) -> str:
    ev_text = "\n".join(f"- [{e.source_id}] {e.title}: {e.snippet}" for e in evidence)
    return (
        f"Project: {project_id}\nJob/Resource: {job_id}\nDescription: {description}\nEvidence:\n{ev_text}"
        + (f"\nAudit rows: {json.dumps(audit_rows[:5], default=str)}" if audit_rows else "")
        + (f"\nData sources:\n{data_sources}" if data_sources else "")
    )


def parse_prompt_fields(text: str) -> dict[str, str]:
    """Read back the "Key: value" lines of classify_prompt / rca_prompt (multi-line values supported)."""
    fields: dict[str, list[str]] = {}
    current = None
    for line in (text or "").splitlines():
        key = next((k for k in _PROMPT_KEYS if line.startswith(f"{k}:")), None)
        if key:
            current = key
            fields[key] = [line[len(key) + 1:].strip()]
        elif current:
            fields[current].append(line)
    return {k: "\n".join(v).strip() for k, v in fields.items()}


def last_user_text(llm_request: Any) -> str:
    for content in reversed(getattr(llm_request, "contents", None) or []):
        if getattr(content, "role", None) == "user":
            texts = [p.text for p in (content.parts or []) if getattr(p, "text", None)]
            if texts:
                return "\n".join(texts)
    return ""


class RCAResult(BaseModel):
    """output_schema wrapper: ADK agents return one object, so the hypothesis list is a field."""

    hypotheses: list[RCAHypothesis] = Field(default_factory=list)


class GeminiAgentSuite:
    """
    Triage (classify) and RCA as Google ADK ``LlmAgent``s run through ``Runner`` (ADK migration Phase 2).

    - live / adc: ADK ``Gemini`` model pinned to ``GCP_LOCATION`` via ``client_kwargs``.
    - mock: ``ScriptedLlm`` returns the rule-based answer, so the ADK path runs offline with the same output.
    - Any agent failure falls back to the rule-based answer (logged), exactly as before.
    Each call is its own ADK session in the shared session service, so runs leave a trace of events.
    """

    def __init__(self, settings: Settings, session_service: Any = None):
        self.settings = settings
        self.session_service = session_service
        # Set by the workflow: project_id -> text describing the project's databases, for the RCA prompt.
        self.data_sources_for: Any = None
        self._client = None
        mode = settings.gemini_mode.lower()
        if mode in {"live", "adc"}:
            try:
                from google import genai
                if mode == "adc" or not settings.gemini_api_key:
                    self._client = genai.Client(
                        vertexai=True,
                        project=settings.gcp_project_id,
                        location=settings.gcp_location,
                    )
                else:
                    self._client = genai.Client(api_key=settings.gemini_api_key)
            except Exception:
                logger.exception("Could not create Gemini client (mode=%s); falling back to mock responses", mode)
                self._client = None

    async def classify_incident(
        self,
        job_id: str,
        title: str,
        description: str,
        severity: str,
        project_id: str = "",
        default_service: str = "",
        owner_team: str = "",
        families: list[Any] | None = None,
    ) -> TriageResult:
        """Decision 1 profile: closed-set routing + confidence scoring, over the project's configured families."""
        rule = self._fallback_classify(job_id, title, description, severity, project_id, default_service, owner_team)
        prompt = classify_prompt(
            self.settings.decisions_api_profile, project_id, job_id, title, description, severity, default_service,
            owner_team, families=families,
        )
        triage = await self._run_agent(self.build_classify_agent(), prompt, TriageResult, label=job_id)
        if triage is None:
            return rule
        triage.confidence = min(max(float(triage.confidence), 0.0), 1.0)
        allowed = {f.name for f in (families or [])}
        if allowed and triage.incident_family not in allowed:
            logger.warning("Triage chose unknown family %r for %s; using other_unknown", triage.incident_family, job_id)
            triage.incident_family = "other_unknown"
        if triage.severity not in {"P1", "P2", "P3"}:
            triage.severity = severity if severity in {"P1", "P2", "P3"} else "P1"
        return triage

    @staticmethod
    def _fallback_classify(
        job_id: str, title: str, description: str, severity: str,
        project_id: str, default_service: str, owner_team: str,
    ) -> TriageResult:
        """When the classify agent is unavailable: never guess a confident route. Low confidence sends the
        incident to a person (human triage), whatever the project."""
        environmental = bool(ENVIRONMENTAL_RE.search(f"{title} {description}"))
        return TriageResult(
            incident_family="environmental_transient" if environmental else "other_unknown",
            affected_service=default_service,
            owner_team=owner_team,
            severity=severity if severity in {"P1", "P2", "P3"} else "P1",
            confidence=0.5,
            is_in_scope=True,
            routed_subagent="human-triage",
            rationale=f"Automatic triage was unavailable for '{job_id}' ({project_id}); sent to a person.",
        )

    async def synthesize_rca(
        self,
        job_id: str,
        description: str,
        evidence: list[EvidenceReference],
        audit_rows: list[dict[str, Any]] | None = None,
        project_id: str = "",
    ) -> list[RCAHypothesis]:
        """Root-cause analysis by the RCA agent (Gemini), from the evidence, the audit rows and the project's
        data sources. There are no canned answers on this path: if the agent is unavailable, a generic fallback
        built only from the data is returned (and it says so)."""
        sources = self.data_sources_for(project_id) if self.data_sources_for else ""
        prompt = rca_prompt(project_id, job_id, description, evidence, data_sources=sources, audit_rows=audit_rows)
        result = await self._run_agent(self.build_rca_agent(), prompt, RCAResult, label=job_id)
        hyps = result.hypotheses if result else []
        for h in hyps:
            h.confidence = min(max(float(h.confidence), 0.0), 1.0)
        if hyps:
            return sorted(hyps, key=lambda h: h.confidence, reverse=True)
        if result is not None:
            logger.warning("RCA agent returned no hypotheses for %s; using the generic fallback", job_id)
        return self._fallback_rca(job_id, description, evidence, audit_rows)

    @staticmethod
    def _fallback_rca(
        job_id: str, description: str, evidence: list[EvidenceReference], audit_rows: list[dict[str, Any]] | None,
    ) -> list[RCAHypothesis]:
        """Hypotheses read straight from the data, for any project, when the RCA agent can't answer.
        Confidence stays low so nothing goes straight to approval on this basis."""
        note = "Automatic RCA was unavailable; confirm the cause in the War Room."
        hyps: list[RCAHypothesis] = []
        for row in [r for r in (audit_rows or []) if not audit_row_is_clean(r)][:1]:
            status = ", ".join(f"{k}={v}" for k, v in row.items() if k.endswith("status") or k == "error_code")
            hyps.append(RCAHypothesis(
                id="HYP-AUDIT-01",
                title=f"The audit data shows {job_id} did not complete cleanly ({status})",
                summary=f"{row.get('detail') or 'See the audit row.'} {note}",
                confidence=0.6,
                evidence_for=[f"DB-AUDIT-{job_id}: {status}"],
                unresolved_questions=["What caused this audit status?"],
            ))
        for n, ev in enumerate(e for e in evidence if e.source_type == "data_check" and "FAILED" in e.title):
            hyps.append(RCAHypothesis(
                id=f"HYP-DATA-{n + 1:02d}",
                title=ev.title,
                summary=f"{ev.snippet[:300]} {note}",
                confidence=0.55,
                evidence_for=[f"{ev.source_id}: {ev.snippet[:160]}"],
            ))
        if ENVIRONMENTAL_RE.search(description or ""):
            hyps.append(RCAHypothesis(
                id="HYP-ENV-01",
                title=f"Environmental failure of {job_id}",
                summary=f"The report points at the environment: {description[:200]} {note}",
                confidence=0.5,
                evidence_for=[f"REPORT-{job_id}: {description[:140]}"],
                unresolved_questions=["Did the job's work complete before the failure (audit table)?"],
            ))
        if not hyps:
            hyps.append(RCAHypothesis(
                id="HYP-UNKNOWN-01",
                title=f"Cause of the {job_id} failure not determined automatically",
                summary=f"Reported: {description[:200]} {note}",
                confidence=0.3,
                unresolved_questions=["Which evidence explains the failure?"],
            ))
        return sorted(hyps, key=lambda h: h.confidence, reverse=True)

    # ------------------------------------------------------------------ ADK agent runner

    @property
    def _live(self) -> bool:
        return self.settings.gemini_mode.lower() in {"live", "adc"}

    def _build_model(self, model_name: str, mock_responder: Any) -> Any:
        if not self._live:
            from app.adk.mock_llm import ScriptedLlm

            return ScriptedLlm(responder=mock_responder)
        from google.adk.models import Gemini

        if self.settings.gemini_mode.lower() == "adc" or not self.settings.gemini_api_key:
            client_kwargs = {
                "enterprise": True,
                "project": self.settings.gcp_project_id,
                "location": self.settings.gcp_location,  # text models: global; Live uses its own region
            }
        else:
            client_kwargs = {"api_key": self.settings.gemini_api_key}
        return Gemini(model=model_name, client_kwargs=client_kwargs)

    def _make_agent(self, name: str, model_name: str, instruction: str, schema: type[BaseModel], mock_responder: Any, temperature: float) -> Any:
        from google.adk.agents import LlmAgent
        from google.genai import types

        return LlmAgent(
            name=name,
            model=self._build_model(model_name, mock_responder),
            instruction=instruction,
            output_schema=schema,
            output_key=name.removesuffix("_agent"),
            # Only the scoped prompt is sent, never earlier conversation: fewer input tokens (design D4).
            include_contents="none",
            generate_content_config=types.GenerateContentConfig(temperature=temperature),
        )

    def build_classify_agent(self) -> Any:
        """The triage agent (also the root agent of eval/agents/triage)."""
        return self._make_agent(
            "classify_agent", self.settings.gemini_hydrogen_model, CLASSIFY_INSTRUCTION, TriageResult, self._mock_classify, 0.1
        )

    async def suggest_project(self, job_id: str, title: str, description: str, projects: list[Any]) -> RoutingChoice:
        """Suggest the project for an unclaimed incident. A suggestion only: a person approves it."""
        lines = "\n".join(
            f"- {p.project_id}: {p.display_name}; team {p.owner_team}; jobs {', '.join(p.job_patterns) or '-'}; "
            f"services {', '.join(p.service_catalog) or '-'}" for p in projects
        )
        prompt = f"Job/Resource: {job_id}\nTitle: {title}\nDescription: {description}\nProjects:\n{lines}"
        agent = self._make_agent("routing_agent", self.settings.gemini_hydrogen_model, ROUTING_INSTRUCTION,
                                 RoutingChoice, lambda _req: RoutingChoice().model_dump_json(), 0.0)
        choice = await self._run_agent(agent, prompt, RoutingChoice, label=job_id)
        known = {p.project_id for p in projects}
        if choice is None or choice.project_id not in known:
            return RoutingChoice()
        choice.confidence = min(max(float(choice.confidence), 0.0), 1.0)
        return choice

    def build_remedy_agent(self) -> Any:
        """Chooses one remedy from the project's catalog. A pick-one question: the planned gemini-decision-1
        (design D6) can take this over directly."""
        return self._make_agent(
            "remedy_agent", self.settings.gemini_hydrogen_model, REMEDY_INSTRUCTION, RemedyChoice, self._mock_remedy, 0.0
        )

    async def recommend_remedy(
        self,
        job_id: str,
        description: str,
        top_hypothesis: str,
        audit_rows: list[dict[str, Any]] | None,
        project_id: str,
        remedies: dict[str, str],
        default_remedy: str,
    ) -> RemedyChoice:
        """Pick a remedy from the project's catalog (name -> description). Unknown answers fall back to rules."""
        rule = self._rule_remedy(description, top_hypothesis, audit_rows, remedies, default_remedy)
        if len(remedies) <= 1:
            return rule
        prompt = remedy_prompt(project_id, job_id, description, top_hypothesis, audit_rows, remedies, default_remedy)
        choice = await self._run_agent(self.build_remedy_agent(), prompt, RemedyChoice, label=job_id)
        if choice is None or choice.remedy not in remedies:
            if choice is not None:
                logger.warning("remedy_agent chose unknown remedy %r for %s; using rules", choice.remedy, job_id)
            return rule
        choice.confidence = min(max(float(choice.confidence), 0.0), 1.0)
        return choice

    @staticmethod
    def _rule_remedy(
        description: str, top_hypothesis: str, audit_rows: list[dict[str, Any]] | None,
        remedies: dict[str, str], default_remedy: str,
    ) -> RemedyChoice:
        text = f"{description} {top_hypothesis}"
        rows = audit_rows or []
        audit_bad = any(not audit_row_is_clean(r) for r in rows)
        audit_ok = bool(rows) and not audit_bad
        if DUPLICATE_LOAD_RE.search(text) and "reverse_duplicate_load" in remedies:
            return RemedyChoice(remedy="reverse_duplicate_load", confidence=0.85,
                                rationale="An upstream file was loaded twice; reverse the later copy and re-run.")
        if FALSE_ALARM_RE.search(text) and "close_no_action" in remedies:
            return RemedyChoice(remedy="close_no_action", confidence=0.85,
                                rationale="The report describes a false alarm or a job that already recovered.")
        if ENVIRONMENTAL_RE.search(text) and not audit_bad:
            if (COMPLETED_WORK_RE.search(text) or audit_ok) and "force_success" in remedies:
                return RemedyChoice(remedy="force_success", confidence=0.85,
                                    rationale="Environmental failure after the job's work completed; mark it SUCCESS.")
            if "rerun_job" in remedies:
                return RemedyChoice(remedy="rerun_job", confidence=0.8,
                                    rationale="Environmental failure before the work completed; re-run once recovered.")
        audit_transient = audit_bad and all(
            _TRANSIENT_ERROR_RE.search(f"{r.get('error_code') or ''} {r.get('detail') or ''}")
            for r in rows if not audit_row_is_clean(r)
        )
        if ENVIRONMENTAL_RE.search(text) and audit_transient and "rerun_job" in remedies:
            # The audit confirms the run did not finish because of a transient error (e.g. a network reset
            # mid-batch): re-run, never force SUCCESS. A defect in the audit (e.g. a missing mapping) is not this.
            return RemedyChoice(remedy="rerun_job", confidence=0.75,
                                rationale="Environmental failure and the audit shows the run did not finish; re-run it.")
        fallback = default_remedy if default_remedy in remedies else next(iter(remedies), "code_fix_pr")
        return RemedyChoice(remedy=fallback, confidence=0.6,
                            rationale="No environmental or false-alarm signal; treat it as a defect to fix.")

    def _mock_remedy(self, llm_request: Any) -> str:
        f = parse_prompt_fields(last_user_text(llm_request))
        names = {}
        for line in f.get("Remedies", "").splitlines():
            line = line.strip()
            if line.startswith("- ") and ":" in line:
                name, desc = line[2:].split(":", 1)
                names[name.strip()] = desc.strip()
        rows_text = f.get("Audit rows", "")
        rows = [] if rows_text in ("", "not queried") else [
            dict(kv.split("=", 1) for kv in part.split(", ") if "=" in kv) for part in rows_text.split("; ")
        ]
        rows = [{k: (None if v == "None" else v) for k, v in r.items()} for r in rows]
        return self._rule_remedy(
            f.get("Description", ""), f.get("Top hypothesis", ""), rows, names, f.get("Default remedy", "code_fix_pr")
        ).model_dump_json()

    def build_rca_agent(self) -> Any:
        return self._make_agent(
            "rca_agent", self.settings.gemini_argon_model, RCA_INSTRUCTION, RCAResult, self._mock_rca, 0.2
        )

    def _mock_classify(self, llm_request: Any) -> str:
        """Offline model reply: the rule-based triage of whatever incident the prompt describes."""
        f = parse_prompt_fields(last_user_text(llm_request))
        return demo_classify(
            f.get("Job/Resource", ""), f.get("Title", ""), f.get("Description", ""), f.get("Reported Severity", "P1"),
            f.get("Project", ""), f.get("Default service", ""), f.get("Owner team", ""),
        ).model_dump_json()

    def _mock_rca(self, llm_request: Any) -> str:
        f = parse_prompt_fields(last_user_text(llm_request))
        try:
            audit_rows = json.loads(f.get("Audit rows") or "[]")
        except ValueError:
            audit_rows = []
        hyps = demo_rca(
            f.get("Job/Resource", ""), f.get("Description", ""), f.get("Project", ""),
            evidence=f.get("Evidence", ""), audit_rows=audit_rows,
        )
        return RCAResult(hypotheses=hyps).model_dump_json()

    async def _run_agent(self, agent: Any, prompt: str, schema: type[BaseModel], label: str) -> Any:
        """Run one single-turn LlmAgent through ADK Runner and parse its structured output.

        Returns None on any failure; callers then use the rule-based answer."""
        try:
            from google.adk.runners import Runner
            from google.adk.sessions import InMemorySessionService
            from google.genai import types

            sessions = self.session_service or InMemorySessionService()
            runner = Runner(app_name=AGENT_APP_NAME, agent=agent, session_service=sessions)
            session_id = f"{agent.name}-{uuid.uuid4().hex[:12]}"
            await sessions.create_session(app_name=AGENT_APP_NAME, user_id=AGENT_USER_ID, session_id=session_id)

            async def collect() -> str:
                text = ""
                async for event in runner.run_async(
                    user_id=AGENT_USER_ID,
                    session_id=session_id,
                    new_message=types.Content(role="user", parts=[types.Part(text=prompt)]),
                ):
                    if event.is_final_response() and event.content and event.content.parts:
                        text = "".join(p.text or "" for p in event.content.parts)
                return text

            # A stuck model call must not block the incident forever: give up and use the safe fallback.
            text = await asyncio.wait_for(collect(), timeout=float(self.settings.gemini_call_timeout_sec))
            return schema.model_validate_json(text) if text.strip() else None
        except asyncio.TimeoutError:
            logger.warning("%s timed out after %ss for %s; using the fallback", agent.name,
                           self.settings.gemini_call_timeout_sec, label)
            return None
        except Exception:
            logger.exception("%s failed for %s; using rule-based fallback", agent.name, label)
            return None

    def draft_learning_card(
        self,
        incident_id: str,
        service_name: str,
        job_id: str,
        hypotheses: list[RCAHypothesis],
        evidence: list[EvidenceReference],
        proposal: ActionProposal | None = None,
        owner_team: str = "batch-platform-sre",
    ) -> LearningCard:
        top = hypotheses[0] if hypotheses else None
        return LearningCard(
            card_id=f"LC-{incident_id}",
            version=1,
            symptom_fingerprint=top.title if top else f"{job_id} incident resolution",
            service_name=service_name,
            job_id=job_id,
            root_cause=top.summary if top else "Root cause verified by operator.",
            approved_remedy=proposal.title if proposal else "Applied approved remediation PR and post-check.",
            preconditions=list(proposal.pre_checks) if proposal else [],
            evidence_sources=[e.source_id for e in evidence],
            status="DRAFT",
            owner=owner_team,
            created_at=utc_now(),
        )
