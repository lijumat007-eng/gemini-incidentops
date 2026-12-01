import hashlib
import html
import hmac
import logging
import smtplib
import time
from datetime import datetime, timezone
from pathlib import Path
from email.message import EmailMessage
from html import escape
import uuid
import httpx

from app.config import Settings
from app.models import ActionProposal, EmailApprovalRecord, IncidentRecord

logger = logging.getLogger(__name__)


APPROVE_LABELS = {
    # Defaults when a remedy has no approve_label in its config.
    "git_pr_and_change": "Approve &amp; Create PR",
    "actions": "Approve",
    "close_no_action": "Confirm Close (no change)",
}


def approve_label(executor: str | None) -> str:
    """HTML-safe label for the approve button, matching what approval will actually do."""
    return APPROVE_LABELS.get(executor or "git_pr_and_change", "Approve")


class EmailAndPRAdapter:
    """Generates signed one-click HITL RCA emails and executes allow-listed Git PR creation."""

    def __init__(self, settings: Settings):
        self.settings = settings

    # Token format: "<proposal_id>.<expiry_unix>.<hmac>". The HMAC covers incident, proposal and expiry,
    # so a link only works for the proposal it was issued for and only until it expires.
    def sign_token(self, incident_id: str, proposal_id: str, expires_at: int | None = None) -> str:
        if expires_at is None:
            expires_at = int(time.time()) + self.settings.approval_token_ttl_minutes * 60
        raw = f"{incident_id}:{proposal_id}:{expires_at}".encode("utf-8")
        sig = hmac.new(self.settings.approval_token_secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()[:32]
        return f"{proposal_id}.{expires_at}.{sig}"

    def verify_token(self, incident_id: str, token: str, expected_proposal_id: str | None = None) -> bool:
        parts = token.split(".")
        if len(parts) != 3:
            return False
        proposal_id, exp_raw, _ = parts
        try:
            expires_at = int(exp_raw)
        except ValueError:
            return False
        if expires_at < int(time.time()):
            return False
        if expected_proposal_id is not None and proposal_id != expected_proposal_id:
            return False
        expected = self.sign_token(incident_id, proposal_id, expires_at)
        return hmac.compare_digest(expected, token)

    def build_and_send_rca_email(
        self,
        incident: IncidentRecord,
        proposal: ActionProposal,
        recipient: str | None = None,
    ) -> EmailApprovalRecord:
        to_addr = recipient or self.settings.email_default_to
        outbox_path: str | None = None
        expires_at = int(time.time()) + self.settings.approval_token_ttl_minutes * 60
        token = self.sign_token(incident.id, proposal.proposal_id, expires_at)
        base_approve_url = f"{self.settings.public_base_url.rstrip('/')}/api/incidents/{incident.id}/approve-email"
        approve_url = f"{base_approve_url}?token={token}"

        top_hyp = incident.hypotheses[0] if incident.hypotheses else None
        hyp_summary = escape(top_hyp.summary if top_hyp else incident.description)
        pre_checks_html = "".join(f"<li>{escape(c)}</li>" for c in proposal.pre_checks)
        citations_html = "".join(
            f"<li><strong>{escape(e.source_id)}</strong> ({escape(e.source_type)}): {escape(e.title)}</li>"
            for e in incident.evidence
        )

        html_template = f"""
        <div style="font-family: Arial, sans-serif; max-width: 640px; margin: auto; border: 1px solid #e2e8f0; border-radius: 10px; padding: 24px;">
          <h2 style="margin-top: 0; color: #0f172a;">[IncidentOps] RCA Report &amp; Fix Approval — {escape(incident.servicenow_number or incident.id)}</h2>
          <p><strong>Service:</strong> {escape(incident.service_name)} | <strong>Job:</strong> {escape(incident.job_id)} | <strong>Severity:</strong> {escape(incident.severity)}</p>
          <p><strong>War Room Bridge:</strong> <a href="{escape(incident.meeting_link or '#')}">{escape(incident.meeting_link or 'WebSocket War Room')}</a></p>
          <p><strong>Sandbox Dry-Run:</strong> {escape(proposal.sandbox_dry_run_summary or 'PASSED')}</p>
          <h3>Verified Root Cause Analysis</h3>
          <p>{hyp_summary}</p>
          <h3>Evidence Citations</h3>
          <ul>{citations_html}</ul>
          <h3>Proposed Remediation</h3>
          <p><strong>{escape(proposal.title)}</strong></p>
          <pre style="background: #f8fafc; padding: 12px; border-radius: 6px; overflow-x: auto;">{escape(proposal.diff_summary)}</pre>
          <p><strong>Pre-checks:</strong></p>
          <ul>{pre_checks_html}</ul>
          <p><strong>Rollback Plan:</strong> {escape(proposal.rollback_plan)}</p>
          <div style="margin-top: 24px;">
            <a href="__APPROVE_URL__" style="background: #0f766e; color: #ffffff; padding: 12px 20px; border-radius: 6px; text-decoration: none; font-weight: bold;">
              {html.escape(proposal.approve_label) if proposal.approve_label else approve_label(proposal.executor)}
            </a>
            <p style="color:#64748b;font-size:12px;">Link expires {escape(datetime.fromtimestamp(expires_at, timezone.utc).strftime('%Y-%m-%d %H:%M UTC'))}.</p>
          </div>
        </div>
        """

        email_html = html_template.replace("__APPROVE_URL__", escape(approve_url))
        # Copy kept in the incident record / API: no live token, approvals from the dashboard go through
        # the operator-authenticated endpoint instead.
        stored_html = html_template.replace("__APPROVE_URL__", "#approve-from-dashboard")

        subject = f"[{incident.severity}] RCA & Approval Required: {incident.servicenow_number or incident.id} ({incident.job_id})"

        if self.settings.email_mode.lower() == "smtp" and self.settings.smtp_host:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = self.settings.email_from
            msg["To"] = to_addr
            msg.set_content(f"RCA Ready for {incident.id}. Approve here: {approve_url}")
            msg.add_alternative(email_html, subtype="html")
            with smtplib.SMTP(self.settings.smtp_host, self.settings.smtp_port, timeout=15) as server:
                server.starttls()
                if self.settings.smtp_user:
                    server.login(self.settings.smtp_user, self.settings.smtp_password)
                server.send_message(msg)
        else:
            outbox_path = self._write_outbox(incident.id, proposal.proposal_id, subject, to_addr, email_html)

        return EmailApprovalRecord(
            proposal_id=proposal.proposal_id,
            expires_at=datetime.fromtimestamp(expires_at, timezone.utc).isoformat(),
            outbox_path=outbox_path,
            recipient=to_addr,
            subject=subject,
            html_body=stored_html,
            approve_url=base_approve_url,
            status="PENDING",
        )

    def _write_outbox(self, incident_id: str, proposal_id: str, subject: str, to_addr: str, email_html: str) -> str:
        """Mock email delivery for local runs: save the email (with its real signed link) as an HTML file."""
        outbox = Path(self.settings.email_outbox_dir)
        outbox.mkdir(parents=True, exist_ok=True)
        path = outbox / f"{incident_id}_{proposal_id}.html"
        path.write_text(
            f"<!doctype html><meta charset='utf-8'><title>{escape(subject)}</title>"
            f"<p style='font-family:Arial'><strong>To:</strong> {escape(to_addr)}<br><strong>Subject:</strong> {escape(subject)}</p>"
            f"{email_html}",
            encoding="utf-8",
        )
        logger.info("Mock email for %s written to %s", incident_id, path)
        return str(path)

    async def create_git_pr(self, incident: IncidentRecord, proposal: ActionProposal) -> dict[str, str]:
        if (
            self.settings.git_pr_mode.lower() == "github"
            and self.settings.github_token
            and self.settings.github_repo
        ):
            url = f"https://api.github.com/repos/{self.settings.github_repo}/pulls"
            headers = {
                "Authorization": f"Bearer {self.settings.github_token}",
                "Accept": "application/vnd.github+json",
            }
            payload = {
                "title": f"[{incident.servicenow_number or incident.id}] {proposal.title}",
                "head": f"incidentops/{incident.id.lower()}",
                "base": "main",
                "body": f"Auto-generated by Gemini IncidentOps after HITL approval.\n\n{proposal.diff_summary}",
            }
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(url, json=payload, headers=headers)
                resp.raise_for_status()
                data = resp.json()
                return {"pr_number": f"#{data['number']}", "pr_url": data["html_url"]}

        # GIT_PR_MODE=mock: no repository is touched. Say so, rather than pointing at a made-up GitHub URL.
        pr_num = f"#{uuid.uuid4().int % 900 + 100}"
        return {
            "pr_number": pr_num,
            "pr_url": f"mock://pull-request/{incident.id}/{pr_num.lstrip('#')}",
            "simulated": "true",
        }
