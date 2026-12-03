from pydantic import BaseModel, Field

from app.config_loader import ContextBudgets, ProjectConfig
from app.models import EvidenceReference, TriageResult


class ScopedInvestigationContext(BaseModel):
    """Minimal, budgeted context passed to the RCA sub-agent to prevent context overflow."""

    project_id: str
    issue_type: str
    service_name: str
    allowed_tables: list[str] = Field(default_factory=list)
    schema_glossary: dict[str, str] = Field(default_factory=dict)
    scoped_evidence: list[EvidenceReference] = Field(default_factory=list)
    dropped_evidence_count: int = 0
    total_chars: int = 0
    budget_chars: int = 12000


class ContextScoper:
    """
    Uses Classify output (project_id, issue_type, service_name) to slice ONLY relevant
    schemas, runbooks, and bounded logs before invoking the RCA sub-agent.
    """

    def __init__(self, budgets: ContextBudgets):
        self.budgets = budgets

    def build_scoped_context(
        self,
        project: ProjectConfig,
        triage: TriageResult,
        raw_evidence: list[EvidenceReference],
    ) -> ScopedInvestigationContext:
        allowed_tables: list[str] = []
        schema_glossary: dict[str, str] = {}
        for db in project.databases:
            allowed_tables.extend(db.allowed_tables)
            schema_glossary.update(db.schema_glossary)

        scoped: list[EvidenceReference] = []
        dropped = 0
        rag_count = 0
        total_chars = 0

        for ev in raw_evidence:
            snippet = ev.snippet
            if ev.source_type == "log" and len(snippet) > self.budgets.max_log_chars:
                snippet = snippet[: self.budgets.max_log_chars] + "\n...[truncated by ContextScoper]"

            if ev.source_type in {"runbook", "learning_card", "datastore_rag"}:
                if rag_count >= self.budgets.max_rag_chunks:
                    dropped += 1
                    continue
                rag_count += 1

            if total_chars + len(snippet) > self.budgets.max_total_prompt_chars:
                dropped += 1
                continue

            clipped = ev.model_copy(update={"snippet": snippet})
            scoped.append(clipped)
            total_chars += len(snippet)

        return ScopedInvestigationContext(
            project_id=project.project_id,
            issue_type=triage.incident_family,
            service_name=triage.affected_service,
            allowed_tables=allowed_tables,
            schema_glossary=schema_glossary,
            scoped_evidence=scoped,
            dropped_evidence_count=dropped,
            total_chars=total_chars,
            budget_chars=self.budgets.max_total_prompt_chars,
        )
