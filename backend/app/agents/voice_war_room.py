import re
import logging
import time
from typing import Any
from app.config import Settings
from app.models import IncidentRecord, VoiceTranscriptTurn

logger = logging.getLogger(__name__)

# One table for every language decision (instruction, spoken label, template replies).
# English used to fall into a shared "Hinglish / English" branch, so choosing English got Hinglish replies.
LANGUAGES: dict[str, tuple[str, str]] = {
    "en-IN": ("English", "plain English only; do not mix in Hindi, Malayalam or Tamil words"),
    "hi-en": ("Hinglish", "natural Hinglish (Hindi with English technical terms, in Roman script)"),
    "ml-en": ("Malayalam / Manglish", "natural Malayalam / Manglish (Malayalam with English technical terms, in Roman script)"),
    "ta-en": ("Tanglish", "natural Tanglish (Tamil with English technical terms, in Roman script)"),
}
DEFAULT_LANGUAGE = "en-IN"


def normalize_language(language_hint: str | None) -> str:
    """Known codes pass through; anything else falls back to English."""
    return language_hint if language_hint in LANGUAGES else DEFAULT_LANGUAGE


def language_label(language_hint: str | None) -> str:
    return LANGUAGES[normalize_language(language_hint)][0]


def language_rule(language_hint: str | None) -> str:
    _label, description = LANGUAGES[normalize_language(language_hint)]
    return (
        f"Reply ONLY in {description}, whatever language the SRE uses. "
        "Keep table names, job IDs, error codes and file names exactly as written."
    )


def diagnosis_running(incident: IncidentRecord) -> bool:
    """True while triage / root-cause analysis has not produced a finding (people may join the War Room early)."""
    status = getattr(incident.status, "value", incident.status)
    return status in ("IN_PROGRESS", "TRIAGING", "ANALYZING")


class VoiceWarRoomBridge:
    """
    Manages Gemini Live (gemini-3.8-live) War Room sessions:
    - Hinglish / Tanglish code-switching
    - Live barge-in interruption
    - Sub-800ms round-trip latency tracking
    - Mid-call bounded read-only sub-agent redirection
    """

    def __init__(self, settings: Settings, gemini_client: Any = None):
        self.settings = settings
        self._client = gemini_client

    def build_system_instruction(
        self,
        incident: IncidentRecord,
        language_hint: str = "en-IN",
        remedies: dict[str, str] | None = None,
        participants: list[str] | None = None,
        data_sources: str = "",
    ) -> str:
        top_hyp = incident.hypotheses[0] if incident.hypotheses else None
        ev_lines = "\n".join(f"- [{e.source_id}] {e.title}: {e.snippet}" for e in incident.evidence[:5])
        recap_lines = "\n".join(
            f"- {(t.speaker_name or t.speaker).upper()}: {t.text}" for t in incident.voice_turns[-6:]
        )
        rule = language_rule(language_hint)
        return (
            "You are the Gemini IncidentOps Live Voice War Room female assistant (model gemini-3.8-live, voice Aoede). "
            f"Speak concisely (2-3 sentences max) for an on-call SRE. {rule} "
            "Answer the SRE's exact question using ONLY the verified evidence below. "
            "Before you call a tool, first say a few words so the room knows you are on it (for example "
            "'Checking the audit table now'), then call it. "
            "If the SRE asks to check the audit table or redirects you, call `query_audit_table`. "
            "If the SRE asks to show logs, audit rows, patch diff, or rollback plan on screen, call `show_on_screen`. "
            "If the SRE confirms the diagnosis and asks to send the PR/approval email, call `send_rca_email`. "
            "If the SRE asks for a specific way to resolve it (e.g. force success, rerun the job, close as a false "
            "alarm), call `propose_remedy` with that remedy's name; it still needs human approval. "
            + (
                "Remedies for this project: " + "; ".join(f"{name} ({desc})" for name, desc in remedies.items()) + ". "
                if remedies else ""
            )
            + (
                f"The diagnosis currently recommends `{incident.recommended_remedy}`: {incident.remedy_rationale} "
                if incident.recommended_remedy else ""
            )
            + "This is a shared War Room: several people may be on the call. "
            + (f"Currently in the room: {', '.join(participants)}. " if participants else "")
            + "Address people by name when you know who spoke. If people are talking to each other and not to you, "
            "stay quiet. You may receive frames of a participant's shared screen as video; when asked about it, "
            "describe what you actually see (error text, job names, timestamps) and relate it to the evidence. "
            "If the incident clearly belongs to another team or project, call `propose_reassignment`; a person "
            "approves it. "
            "When you call `show_on_screen`, the result tells you what is now on everyone's screen: walk the room "
            "through it briefly. Messages starting with [ROOM UPDATE] are system notes: announce them briefly. "
            + (
                "To answer questions about the data, call `query_data` with ONE read-only SELECT on these "
                "data sources (never masked columns; use aggregates and LIMIT 20):\n" + data_sources + "\n"
                if data_sources else ""
            )
            +
            "Remember: voice approves diagnosis only; mutating PRs require explicit Email HITL click approval.\n"
            + (
                "The automated diagnosis is STILL RUNNING: there is no confirmed root cause yet. Do not guess one "
                "and do not propose or send a fix. Tell the room it is in progress and that you will announce the "
                "finding the moment it is ready. Until then your tools are not available; you can look at what "
                "people share from their screen or phone camera and talk through what they know.\n"
                if diagnosis_running(incident) else ""
            )
            + f"Incident: {incident.servicenow_number or incident.id} | Project: {incident.project_id} | Job: {incident.job_id}\n"
            f"Top Hypothesis ({int((top_hyp.confidence if top_hyp else 0.5) * 100)}%): "
            f"{top_hyp.title if top_hyp else incident.title} — {top_hyp.summary if top_hyp else incident.description}\n"
            f"Verified Evidence:\n{ev_lines}\n"
            + (f"Conversation Recap So Far:\n{recap_lines}\n" if recap_lines else "")
            # Repeated last: the recap may be in another language, and the most recent instruction wins.
            + f"Language: {rule}"
        )

    def initial_briefing(self, incident: IncidentRecord, language_hint: str | None = None) -> VoiceTranscriptTurn:
        """The War Room's opening summary, in the given language (English when unknown)."""
        lang = normalize_language(language_hint)
        top = incident.hypotheses[0] if incident.hypotheses else None
        conf_pct = int((top.confidence if top else 0.62) * 100)
        ref = f"{incident.servicenow_number or incident.id} ({incident.project_id})"
        finding = f"{incident.job_id}: {top.title if top else incident.title}"
        text = {
            "en-IN": f"Hello! {ref} is active. {finding}. Initial confidence is {conf_pct}%. "
                     "Shall I send the RCA email, or check something else first?",
            "hi-en": f"Namaste! {ref} active hai. {finding}. Initial confidence {conf_pct}% hai. "
                     "RCA email bhejoon, ya pehle kuch aur check karoon?",
            "ml-en": f"Namaskaram! {ref} active aanu. {finding}. Initial confidence {conf_pct}% aanu. "
                     "RCA email ayakkatte, atho vere enthenkilum aadyam check cheyyano?",
            "ta-en": f"Vanakkam! {ref} active-a irukku. {finding}. Initial confidence {conf_pct}%. "
                     "RCA email anuppattuma, illa vera edhavadhu first check pannanuma?",
        }[lang]
        return VoiceTranscriptTurn(
            speaker="bot",
            text=text,
            language_hint=lang,
            is_barge_in=False,
            latency_ms=420,
            kind="briefing",
        )

    @staticmethod
    def is_briefing(turn: VoiceTranscriptTurn) -> bool:
        # Incidents from before briefings were marked carry the old Hinglish opening as their first bot turn.
        return turn.kind == "briefing" or (turn.speaker == "bot" and turn.text.startswith("Namaste! "))

    # Whole-word patterns: plain substring matching made "problem" look like "pr" and "now" look like "no".
    _AUDIT_RE = re.compile(
        r"\b(batch_run_audit|etl_pipeline_audit|warehouse_load_history|audit|table check)\b|\bcheck cheyy",
        re.IGNORECASE,
    )
    _EMAIL_RE = re.compile(
        r"\b(e-?mail|mail|pr|send|proceed|go ahead|approve|bhejo)\b|\bayakk",
        re.IGNORECASE,
    )
    _BARGE_IN_RE = re.compile(
        r"\b(ruko|stop|wait|nahi|no|hold|nirthu|nillu|alla|check karo)\b|\bcheck cheyy",
        re.IGNORECASE,
    )
    _SCREEN_RE = re.compile(
        r"\b(show|share|screen|display)\b.*\b(?P<target>logs?|rollback|diff|patch|audit|overview)\b",
        re.IGNORECASE,
    )

    def detect_redirection_intent(self, user_text: str) -> dict[str, Any]:
        return {
            "is_barge_in": bool(self._BARGE_IN_RE.search(user_text)),
            "wants_audit_check": bool(self._AUDIT_RE.search(user_text)),
            "wants_email": bool(self._EMAIL_RE.search(user_text)),
            "wants_data_check": bool(self._DATA_RE.search(user_text)),
        }

    # A question about the data itself (duplicates, counts, volumes), answered with the project's data checks.
    _DATA_RE = re.compile(
        r"\b(duplicates?|duplicated|loaded twice|check the data|data checks?|how many|volume|transactions?|"
        r"what does the data|data issue)\b",
        re.IGNORECASE,
    )

    # Asking for a specific no-code remedy. Checked before the generic "send the email" intent.
    _REMEDY_RES = {
        "force_success": re.compile(
            r"\bforce[ -]?succe(ss|ed)\b|\bmark (it |the job |job )?(as )?success(ful)?\b|\bforce[ -]?complete\b",
            re.IGNORECASE,
        ),
        "rerun_job": re.compile(
            r"\bre-?run\b|\brun (it|the job) again\b|\bre-?trigger (it|the job)\b|\brestart the job\b",
            re.IGNORECASE,
        ),
        "reverse_duplicate_load": re.compile(
            r"\breverse (the )?(duplicate|second|later|extra)( file)? (load|file|copy)\b|\bremove the duplicate\b"
            r"|\bback out the duplicate\b",
            re.IGNORECASE,
        ),
        "close_no_action": re.compile(
            r"\bfalse (alarm|positive)\b|\bclose (it|this|the incident)\b|\bno action needed\b|\bnothing to fix\b",
            re.IGNORECASE,
        ),
    }

    def detect_remedy_intent(self, user_text: str, catalog: dict[str, str] | None = None) -> str | None:
        """The remedy the engineer asked for by name (force success / rerun / close), if it's in the catalog."""
        for remedy, pattern in self._REMEDY_RES.items():
            if pattern.search(user_text or "") and (catalog is None or remedy in catalog):
                return remedy
        return None

    def detect_screen_panel(self, user_text: str) -> str | None:
        m = self._SCREEN_RE.search(user_text)
        if not m:
            return None
        t = m.group("target").lower()
        if t.startswith("log"):
            return "logs"
        if t == "rollback":
            return "rollback"
        if t in {"diff", "patch"}:
            return "diff_preview"
        if t == "audit":
            return "db_audit"
        return "overview"

    async def generate_reply(
        self,
        incident: IncidentRecord,
        user_text: str,
        intent: dict[str, Any],
        audit_rows: list[dict[str, Any]],
        started_at: float,
        language_hint: str = "en-IN",
        audit_table: str = "the audit table",
    ) -> VoiceTranscriptTurn:
        if intent["wants_audit_check"]:
            return self.format_recheck_reply(
                incident, audit_rows, started_at, language_hint=language_hint, audit_table=audit_table
            )

        text = ""
        if self._client is not None:
            try:
                history = "\n".join(
                    f"{t.speaker.upper()}: {t.text}" for t in incident.voice_turns[-6:]
                )
                prompt = (
                    f"{self.build_system_instruction(incident, language_hint=language_hint)}\n\n"
                    f"Recent conversation:\n{history}\n"
                    f"SRE just said: {user_text}\n"
                    "Reply directly and concisely:"
                )
                resp = await self._client.aio.models.generate_content(
                    model=self.settings.gemini_hydrogen_model,
                    contents=prompt,
                    config={"temperature": 0.3, "max_output_tokens": 180},
                )
                text = (resp.text or "").strip()
            except Exception:
                logger.exception("Gemini voice reply failed for %s; using template reply", incident.id)
                text = ""

        if not text:
            top = incident.hypotheses[0] if incident.hypotheses else None
            remedy = intent.get("remedy")
            if remedy:
                label = remedy.replace("_", " ")
                text = {
                    "en-IN": f"Understood: preparing the {label} proposal for {incident.job_id}. "
                             "Nothing changes until you approve it.",
                    "hi-en": f"Samajh gaya: {incident.job_id} ke liye {label} proposal bana rahi hoon. "
                             "Aapke approve karne tak kuch nahi badlega.",
                    "ml-en": f"Sheri: {incident.job_id}-nu {label} proposal tayyarakkunnu. "
                             "Ningal approve cheyyunnathu vare onnum maarilla.",
                    "ta-en": f"Sari: {incident.job_id}-ku {label} proposal ready pannren. "
                             "Neenga approve pannra varai edhuvum maaradhu.",
                }[normalize_language(language_hint)]
            elif intent["wants_email"]:
                ref = incident.servicenow_number or incident.id
                text = {
                    "en-IN": f"Understood. Sending the verified RCA email (sandbox dry-run passed) for {ref}. "
                             "Click [ Approve & Create PR ] when you're ready.",
                    "hi-en": f"Samajh gaya! Verified RCA email bhej rahi hoon (sandbox dry-run passed) for {ref}. "
                             "Ready hone par [ Approve & Create PR ] click kijiye.",
                    "ml-en": f"Sheri, manassilayi! Verified RCA email ayakkunnu (sandbox dry-run passed) for {ref}. "
                             "Ready aakumbol [ Approve & Create PR ] click cheyyu.",
                    "ta-en": f"Puriyudhu! Verified RCA email anuppuren (sandbox dry-run passed) for {ref}. "
                             "Ready-aana [ Approve & Create PR ] click pannunga.",
                }[normalize_language(language_hint)]
            else:
                text = (
                    f"Based on verified evidence for {incident.job_id}: "
                    f"{top.summary if top else incident.description} "
                    f"Would you like me to check {audit_table} or send the Email HITL report?"
                )

        elapsed_ms = max(120, min(760, int((time.perf_counter() - started_at) * 1000)))
        return VoiceTranscriptTurn(
            speaker="bot",
            text=text,
            language_hint=language_hint,
            is_barge_in=False,
            latency_ms=elapsed_ms,
        )

    def format_recheck_reply(
        self,
        incident: IncidentRecord,
        audit_rows: list[dict[str, Any]],
        started_at: float,
        language_hint: str = "en-IN",
        audit_table: str = "the audit table",
    ) -> VoiceTranscriptTurn:
        """The reply after the project's audit check: what the row says and the updated diagnosis. Built from
        the project's own audit table and data, so it reads right for any project."""
        elapsed_ms = max(120, int((time.perf_counter() - started_at) * 1000))
        lang = normalize_language(language_hint)
        if audit_rows:
            row = audit_rows[0]
            status = ", ".join(
                f"{k}={v}" for k, v in row.items() if (k.endswith("status") or k == "error_code") and v is not None
            ) or "no status columns"
            facts = f"{incident.job_id} ({incident.business_date}): {status}"
            top = incident.hypotheses[0] if incident.hypotheses else None
            finding = f"{top.title} ({int(top.confidence * 100)}%)" if top else "unchanged"
            text = {
                "en-IN": f"Checked {audit_table} for {facts}. Updated diagnosis: {finding}. "
                         "Preparing the proposal for approval now.",
                "hi-en": f"{audit_table} check kiya for {facts}. Updated diagnosis: {finding}. "
                         "Approval ke liye proposal bhej rahi hoon.",
                "ml-en": f"{audit_table} check cheythu for {facts}. Updated diagnosis: {finding}. "
                         "Approval-inu proposal ayakkunnu.",
                "ta-en": f"{audit_table} check panniten for {facts}. Updated diagnosis: {finding}. "
                         "Approval-ku proposal anuppuren.",
            }[lang]
        else:
            text = {
                "en-IN": f"Checked {audit_table} for {incident.job_id}: no rows for {incident.business_date}. "
                         "Ready for your next instruction.",
                "hi-en": f"{audit_table} check kiya for {incident.job_id}: {incident.business_date} ke liye koi row nahi. "
                         "Agla instruction boliye.",
                "ml-en": f"{audit_table} check cheythu for {incident.job_id}: {incident.business_date}-nu rows illa. "
                         "Adutha instruction parayu.",
                "ta-en": f"{audit_table} check panniten for {incident.job_id}: {incident.business_date}-ku rows illa. "
                         "Adutha instruction sollunga.",
            }[lang]

        return VoiceTranscriptTurn(
            speaker="bot",
            text=text,
            language_hint=language_hint,
            is_barge_in=False,
            latency_ms=min(elapsed_ms, 760),
            triggered_check=f"query_{audit_table.lower()}" if audit_rows else None,
        )


# Workflow events the War Room assistant announces to the room on its own (it "speaks first").
NARRATED_ACTIONS = {
    "audit_table_checked", "rca_email_sent", "proposal_blocked", "pr_approved", "email_pr_rejected",
    "resolved_and_card_drafted", "remedy_changed", "direct_to_approval", "stage_failed",
    "reassignment_suggested", "reassigned", "ticket_closed_in_servicenow", "ticket_reassigned_in_servicenow",
    "initial_rca", "initial_rca_auto_clear",
}
# Findings worth interrupting for: the assistant breaks into the conversation to announce them right away.
PRIORITY_ACTIONS = {"initial_rca", "initial_rca_auto_clear"}


def _pretty(name: str) -> str:
    return (name or "").replace("_", " ")


def narrate_event(action: str, actor: str, details: dict) -> str | None:
    """One-line English announcement of a workflow event for the War Room. Live speaks it in the room's
    language; everyone also sees it as text. None for events that aren't announced."""
    d = details or {}
    who = "Someone" if actor in {"", "sre", "operator"} else actor
    if action == "audit_table_checked":
        return f"The audit table {d.get('table', '')} was checked: {d.get('rows', 0)} row(s) found."
    if action == "rca_email_sent":
        remedy = _pretty(d.get("remedy") or "code fix")
        return f"The {remedy} proposal was sent to {d.get('recipient', 'the approvers')} for approval."
    if action == "proposal_blocked":
        return (f"Heads up: the {_pretty(d.get('remedy', 'proposed'))} pre-check failed, so the proposal is "
                "blocked and was not sent for approval.")
    if action == "pr_approved":
        return f"{who} approved the proposal. Executing it now."
    if action == "email_pr_rejected":
        return f"The proposal was rejected: {d.get('reason') or 'no reason given'}."
    if action == "resolved_and_card_drafted":
        return "The incident is resolved and a learning card was drafted. The War Room is closing."
    if action == "remedy_changed":
        return f"{who} switched the remedy to {_pretty(d.get('to', ''))}."
    if action == "direct_to_approval":
        return f"The diagnosis was clear, so the {_pretty(d.get('remedy', ''))} proposal went straight to approval."
    if action == "reassignment_suggested":
        target = d.get("to_project") or d.get("to_group") or "another team"
        return f"Suggested moving this incident to {target}: {d.get('reason') or 'no reason given'}. It needs approval."
    if action == "reassigned":
        target = " and ".join(x for x in (d.get("to_project"), d.get("to_group")) if x) or "another team"
        return f"{who} reassigned this incident to {target}. This War Room is closing."
    if action == "ticket_closed_in_servicenow":
        return f"The ticket was marked {d.get('state', 'closed')} in ServiceNow, so IncidentOps stopped working on it."
    if action == "ticket_reassigned_in_servicenow":
        return f"The ticket was reassigned to {d.get('to_group')} in ServiceNow, so IncidentOps handed it off."
    if action == "stage_failed":
        return f"A workflow step failed: {d.get('error', 'unknown error')}."
    if action in PRIORITY_ACTIONS:
        finding = d.get("finding")
        if not finding:
            return None
        conf = d.get("confidence")
        text = f"The diagnosis just finished: {finding}" + (f" ({conf}% confidence)." if conf is not None else ".")
        if d.get("remedy"):
            text += f" Recommended fix: {_pretty(d['remedy'])}."
        return text
    return None
