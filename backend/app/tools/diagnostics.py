import logging
from typing import Any

from app.config_loader import DatabaseConfig, ProjectConfig, RemediationConfig
from app.connectors.db_connector import SQLiteReadOnlyConnector, SqlReadOnlyConnector, resolve_dsn
from app.connectors.sql_engine import guardrail_dialect, is_url
from app.models import EvidenceReference
from app.store.database import IncidentStore
from app.tools.sql_guardrail import SQLGuardrailValidator

logger = logging.getLogger(__name__)


class DiagnosticsTool:
    """Bounded read-only diagnostics for AutoSys logs, deploys, runbooks, and BATCH_RUN_AUDIT."""

    def __init__(self, store: IncidentStore, blocked_keywords: list[str] | None = None, max_rows: int = 20):
        self.store = store
        self.blocked_keywords = blocked_keywords
        self.max_rows = max_rows

    def get_autosys_logs(
        self,
        job_id: str,
        business_date: str,
        project_id: str = "",
        description: str = "",
    ) -> EvidenceReference:
        """What the ticket itself reports. No log platform is connected yet (see the MCP evidence item), so this
        is labelled as the ticket's own text, never presented as real log lines."""
        return EvidenceReference(
            source_id=f"TICKET-{job_id}-{business_date}",
            source_type="log",
            title=f"Reported in the ticket ({job_id}); no log source connected",
            snippet=description or "The ticket has no description.",
            citation_url=f"ticket://{project_id or 'unassigned'}/{job_id}/{business_date}",
            version="reported",
        )

    def get_recent_deploys(self, service_name: str) -> list[EvidenceReference]:
        rows = self.store.get_recent_deploys(service_name)
        return [
            EvidenceReference(
                source_id=r["deploy_id"],
                source_type="deploy",
                title=f"Recent Deployment {r['version']} ({r['service_name']}) [demo knowledge base]",
                snippet=f"Changed files: {r['changed_files']} | Deployed at {r['deployed_at']} by {r['deployed_by']}",
                citation_url=f"ci://deploys/{r['deploy_id']}",
                version=r["version"],
            )
            for r in rows
        ]

    def search_runbooks_and_memory(self, service_name: str, job_id: str) -> list[EvidenceReference]:
        refs: list[EvidenceReference] = []
        for rb in self.store.get_runbooks(service_name):
            refs.append(
                EvidenceReference(
                    source_id=rb["runbook_id"],
                    source_type="runbook",
                    title=f"{rb['title']} ({rb['version']}) [demo knowledge base]",
                    snippet=rb["content"],
                    citation_url=f"sharepoint://runbooks/{rb['runbook_id']}",
                    version=rb["version"],
                )
            )
        for card in self.store.list_learning_cards(status="PUBLISHED"):
            if card.job_id == job_id:  # same job only; cross-job similarity needs a real search (pgvector/RAG)
                refs.append(
                    EvidenceReference(
                        source_id=card.card_id,
                        source_type="learning_card",
                        title=f"Verified Learning Card v{card.version}: {card.symptom_fingerprint}",
                        snippet=f"Root cause: {card.root_cause} | Verified remedy: {card.approved_remedy}",
                        citation_url=f"memory://cards/{card.card_id}/v{card.version}",
                        version=f"v{card.version}",
                    )
                )
        return refs

    @staticmethod
    def _audit_database(project: ProjectConfig | None, audit_table: str) -> DatabaseConfig | None:
        """The application database (any engine) that holds the audit table, if its connection URL is set."""
        if not project:
            return None
        for db in project.databases:
            tables = {t.upper() for t in db.allowed_tables}
            if audit_table.upper() in tables and is_url(resolve_dsn(db.dsn_env)):
                return db
        return None

    def query_project_audit(
        self,
        project: ProjectConfig | None,
        job_id: str,
        business_date: str | None = None,
    ) -> tuple[list[dict[str, Any]], EvidenceReference]:
        """
        Runs the project's configured audit query (config/projects/*.yaml -> remediation.audit_query)
        through SQLGuardrailValidator + a read-only SQLite connection. External warehouses (Snowflake,
        BigQuery, ...) are served from the local demo mirror tables until real drivers are configured.
        """
        remediation = project.remediation if project else RemediationConfig()
        if project:
            allowed_tables = [t for db in project.databases for t in db.allowed_tables]
        else:
            allowed_tables = [remediation.audit_table]
        validator = SQLGuardrailValidator(allowed_tables=allowed_tables, blocked_keywords=self.blocked_keywords)
        audit_db = self._audit_database(project, remediation.audit_table)
        if audit_db is not None:
            dsn = resolve_dsn(audit_db.dsn_env)
            validator = SQLGuardrailValidator(
                allowed_tables=allowed_tables, blocked_keywords=self.blocked_keywords,
                dialect=guardrail_dialect(audit_db.driver, dsn),
            )
            connector = SqlReadOnlyConnector(audit_db, validator, dsn=dsn, max_rows=self.max_rows)
            source = f"{audit_db.driver}://{audit_db.id}"
        else:
            connector = SQLiteReadOnlyConnector(
                DatabaseConfig(id=f"{project.project_id if project else 'default'}_audit_mirror", driver="sqlite"),
                validator,
                db_path=self.store.db_path,
                max_rows=self.max_rows,
            )
            source = "db://readonly"
        values = {"job_id": job_id, "business_date": business_date}
        sql = remediation.audit_query
        params = tuple(values.get(name) for name in remediation.audit_params)

        try:
            rows = connector.execute_read_only(sql, params)
        except PermissionError as exc:
            logger.warning("Audit query blocked by SQL guardrail: %s", exc)
            rows = []
            snippet = f"Audit query blocked by SQL guardrail: {exc}"
        except Exception as exc:  # database unreachable etc.: report it, never pretend the data is fine
            logger.warning("Audit query failed on %s: %s", source, exc)
            rows = []
            snippet = f"Audit query could not run on {source}: {type(exc).__name__}: {exc}"
        else:
            if rows:
                snippet = f"{remediation.audit_table} row: " + ", ".join(f"{k}={v}" for k, v in rows[0].items() if k != "audit_id")
            else:
                snippet = f"No rows found in {remediation.audit_table} for {job_id} ({business_date or 'latest'})."

        ref = EvidenceReference(
            source_id=f"DB-AUDIT-{job_id}-{business_date or 'latest'}",
            source_type="db_audit",
            title=f"Read-Only Query: {remediation.audit_table}",
            snippet=snippet,
            citation_url=f"{source}/{remediation.audit_table}?job_id={job_id}",
            version="live",
        )
        return rows, ref
