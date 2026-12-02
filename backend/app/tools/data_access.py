"""
The target application's databases, as configured in its project YAML (``databases``, ``data_checks``).

This is the one place that knows how IncidentOps reaches a project's data:
- ``describe``: what the agents are told (each database, its tables and their columns);
- ``status``: whether each connection works (for the Projects page), never revealing a DSN;
- ``run_query``: a read-only query from an agent, through the SQL guardrail (one SELECT, allowed tables and
  schema only, masked columns refused), on the read-only login, READ ONLY transaction, row limit and timeout;
- ``run_data_checks``: the project's automatic data-quality checks, as evidence for the RCA;
- ``write_dsn``: the limited-write login, for approved fixes only.

Databases without a configured connection fall back to the local SQLite mirror (offline demo, tests).
"""
import fnmatch
import logging
from typing import Any

import sqlglot
from sqlglot import exp

from app.config_loader import DatabaseConfig, DataCheckConfig, ProjectConfig
from app.connectors.db_connector import SQLiteReadOnlyConnector, SqlReadOnlyConnector, resolve_dsn
from app.connectors.sql_engine import guardrail_dialect, is_url, ping
from app.models import EvidenceReference
from app.tools.sql_guardrail import SQLGuardrailValidator

logger = logging.getLogger(__name__)

MAX_AGENT_ROWS = 20
DESCRIBE_BUDGET_CHARS = 2500


def _is_live(db: DatabaseConfig) -> bool:
    """The application's own database, reachable by URL (any engine). A sqlite entry without a URL is the
    local offline mirror inside IncidentOps, not the application's database."""
    return is_url(resolve_dsn(db.dsn_env))


def demo_business_date(project: ProjectConfig | None) -> str:
    """Business date for a built-in Demo incident: today when the project has a live database (its scenarios
    break today's data), else the date of the sample audit rows seeded in IncidentOps's offline mirror."""
    from datetime import date

    from app.store.database import SAMPLE_BUSINESS_DATE

    if project and any(_is_live(db) for db in project.databases):
        return date.today().isoformat()
    return SAMPLE_BUSINESS_DATE


def _dialect(db: DatabaseConfig) -> str:
    return guardrail_dialect(db.driver, resolve_dsn(db.dsn_env)) if _is_live(db) else "sqlite"


class ProjectDataAccess:
    def __init__(self, sqlite_path: str, blocked_keywords: list[str] | None = None):
        self.sqlite_path = sqlite_path
        self.blocked_keywords = blocked_keywords

    # ------------------------------------------------------------------ connections

    @staticmethod
    def connected(db: DatabaseConfig) -> bool:
        """A live connection URL is configured, or it is the local SQLite mirror (always available)."""
        return _is_live(db) or db.driver.lower() == "sqlite"

    @staticmethod
    def write_dsn(project: ProjectConfig | None) -> str:
        """The limited-write login of the project's database, for approved fixes."""
        for db in (project.databases if project else []):
            if db.write_dsn_env and resolve_dsn(db.write_dsn_env):
                return resolve_dsn(db.write_dsn_env)
        return ""

    def status(self, project: ProjectConfig) -> list[dict[str, Any]]:
        """Per database: is a connection configured, and does it answer. Never returns the DSN."""
        out = []
        for db in project.databases:
            entry = {
                "id": db.id, "driver": db.driver, "description": db.description, "tables": db.allowed_tables,
                "read_login": db.dsn_env, "write_login": db.write_dsn_env or None, "configured": False,
                "reachable": None, "detail": "",
            }
            if _is_live(db):
                entry["configured"] = True
                try:
                    ping(resolve_dsn(db.dsn_env))
                    entry.update(reachable=True, detail="Connected (read-only login)")
                except Exception as exc:
                    entry.update(reachable=False, detail=f"{type(exc).__name__}: {str(exc)[:160]}")
            elif db.driver.lower() == "sqlite":
                entry.update(configured=True, reachable=True, detail="Local SQLite mirror")
            else:
                entry["detail"] = f"Not connected: set {db.dsn_env or 'a DSN'} in backend/.env"
            out.append(entry)
        return out

    def _live_first(self, project: ProjectConfig) -> list[DatabaseConfig]:
        """The databases agents work with: the live application databases when connected, otherwise the
        offline SQLite mirror."""
        live = [db for db in project.databases if _is_live(db)]
        return live or [db for db in project.databases if db.driver.lower() == "sqlite"]

    # ------------------------------------------------------------------ what agents are told

    def describe(self, project: ProjectConfig | None) -> str:
        """The project's data sources for agent prompts: databases, tables, columns, masked columns."""
        if not project or not project.databases:
            return ""
        lines = []
        for db in self._live_first(project):
            head = (f"- {db.id} ({db.driver}, SQL dialect {_dialect(db)}"
                    f"{', schema ' + db.db_schema if db.db_schema else ''}, read-only)")
            lines.append(head + (f": {db.description}" if db.description else ""))
            for table in db.allowed_tables:
                cols = db.schema_glossary.get(table, "")
                lines.append(f"    {table}" + (f"({cols})" if cols else ""))
            if db.masked_columns:
                lines.append(f"    masked, never query: {', '.join(db.masked_columns)}")
        text = "\n".join(lines)
        return text[:DESCRIBE_BUDGET_CHARS] + ("\n    ...[truncated]" if len(text) > DESCRIBE_BUDGET_CHARS else "")

    # ------------------------------------------------------------------ queries

    def _connector(self, db: DatabaseConfig, max_rows: int = MAX_AGENT_ROWS):
        if _is_live(db):
            validator = SQLGuardrailValidator(
                allowed_tables=db.allowed_tables, blocked_keywords=self.blocked_keywords, dialect=_dialect(db),
                allowed_schemas=[db.db_schema] if db.db_schema else None,
            )
            return SqlReadOnlyConnector(db, validator, dsn=resolve_dsn(db.dsn_env), max_rows=max_rows)
        validator = SQLGuardrailValidator(allowed_tables=db.allowed_tables, blocked_keywords=self.blocked_keywords)
        return SQLiteReadOnlyConnector(db, validator, db_path=self.sqlite_path, max_rows=max_rows)

    @staticmethod
    def _tables_in(sql: str, dialect: str) -> set[str]:
        try:
            tree = sqlglot.parse_one(sql, read=dialect)
        except Exception:
            return set()
        ctes = {c.alias_or_name.upper() for c in tree.find_all(exp.CTE)}
        return {t.name.upper() for t in tree.find_all(exp.Table) if t.name and t.name.upper() not in ctes}

    @staticmethod
    def _columns_in(sql: str, dialect: str) -> set[str]:
        try:
            tree = sqlglot.parse_one(sql, read=dialect)
        except Exception:
            return set()
        return {c.name.lower() for c in tree.find_all(exp.Column) if c.name}

    def pick_database(self, project: ProjectConfig, sql: str, preferred: str = "") -> DatabaseConfig:
        """The connected database whose allowed tables cover every table the SQL uses."""
        candidates = self._live_first(project)
        if preferred:
            candidates = [db for db in candidates if db.id == preferred] or candidates
        for db in candidates:
            tables = self._tables_in(sql, _dialect(db))
            if tables and tables <= {t.upper() for t in db.allowed_tables}:
                return db
        raise PermissionError(
            "The query uses tables outside this project's databases. Allowed: "
            + "; ".join(f"{db.id}: {', '.join(db.allowed_tables)}" for db in candidates)
        )

    def run_query(
        self, project: ProjectConfig, sql: str, params: tuple[Any, ...] = (), database: str = "",
        max_rows: int = MAX_AGENT_ROWS,
    ) -> tuple[list[dict[str, Any]], DatabaseConfig]:
        """Run a read-only query against the project's data. Raises PermissionError if the guardrail refuses it."""
        db = self.pick_database(project, sql, preferred=database)
        dialect = _dialect(db)
        masked = {c.lower() for c in db.masked_columns} & self._columns_in(sql, dialect)
        if masked:
            raise PermissionError(f"Column(s) {', '.join(sorted(masked))} are masked and cannot be queried.")
        return self._connector(db, max_rows=max_rows).execute_read_only(sql, params), db

    # ------------------------------------------------------------------ automatic data-quality checks

    @staticmethod
    def checks_for(project: ProjectConfig | None, job_id: str) -> list[DataCheckConfig]:
        return [
            c for c in (project.data_checks if project else [])
            if not c.jobs or any(fnmatch.fnmatch(job_id, pattern) for pattern in c.jobs)
        ]

    def check_results(self, project: ProjectConfig | None, job_id: str, business_date: str) -> list[dict[str, Any]]:
        """Run the project's checks for this job: [{check, rows, db, error}]. Checks need a live database."""
        if not project:
            return []
        values = {"job_id": job_id, "business_date": business_date}
        results = []
        live = [db for db in project.databases if _is_live(db)]
        for check in self.checks_for(project, job_id):
            if not live or (check.database and check.database not in {db.id for db in live}):
                continue  # its database isn't connected (offline demo, tests): nothing to check against
            try:
                db = self.pick_database(project, check.sql, preferred=check.database)
                if not _is_live(db):
                    continue  # data checks target the live application database, not the offline mirror
                params = tuple(values.get(p) for p in check.params)
                rows, db = self.run_query(project, check.sql, params, database=db.id)
                results.append({"check": check, "rows": rows, "db": db, "error": None})
            except Exception as exc:
                logger.warning("Data check %s could not run: %s", check.name, exc)
                results.append({"check": check, "rows": [], "db": None, "error": f"{type(exc).__name__}"})
        return results

    def run_context_queries(self, project: ProjectConfig | None, job_id: str, business_date: str) -> list[EvidenceReference]:
        """The project's context_queries for this job, as evidence (rows or "no rows"). Live databases only."""
        if not project:
            return []
        values = {"job_id": job_id, "business_date": business_date}
        live = {db.id for db in project.databases if _is_live(db)}
        out: list[EvidenceReference] = []
        for q in self.checks_for_list(project.context_queries, job_id):
            if not live or (q.database and q.database not in live):
                continue
            try:
                rows, db = self.run_query(project, q.sql, tuple(values.get(p) for p in q.params), database=q.database)
            except Exception as exc:
                logger.warning("Context query %s could not run: %s", q.name, exc)
                continue
            shown = "; ".join(", ".join(f"{k}={v}" for k, v in r.items()) for r in rows[:5]) or "no rows"
            out.append(EvidenceReference(
                source_id=f"DB-{q.name}-{job_id}",
                source_type="db_query",
                title=f"Live data: {q.name} ({db.id})",
                snippet=f"{q.description} {shown}",
                citation_url=f"{db.driver}://{db.id}/{q.name}?job_id={job_id}",
                version="live",
            ))
        return out

    @staticmethod
    def checks_for_list(items: list[DataCheckConfig], job_id: str) -> list[DataCheckConfig]:
        return [c for c in items if not c.jobs or any(fnmatch.fnmatch(job_id, p) for p in c.jobs)]

    def run_data_checks(self, project: ProjectConfig | None, job_id: str, business_date: str) -> list[EvidenceReference]:
        """Each failing check becomes one evidence item; passing ones are summarised in a single item."""
        failed: list[EvidenceReference] = []
        passed: list[str] = []
        errors: list[str] = []
        for result in self.check_results(project, job_id, business_date):
            check, rows, db = result["check"], result["rows"], result["db"]
            if result["error"]:
                errors.append(f"{check.name} ({result['error']})")
                continue
            if not rows:
                passed.append(check.name)
                continue
            shown = "; ".join(", ".join(f"{k}={v}" for k, v in r.items()) for r in rows[:5])
            failed.append(EvidenceReference(
                source_id=f"DQ-{check.name}-{business_date}",
                source_type="data_check",
                title=f"Data check FAILED: {check.name}",
                snippet=f"{check.description} {len(rows)} finding(s): {shown}",
                citation_url=f"postgres://{db.id}/checks/{check.name}?business_date={business_date}",
                version="live",
            ))
        if passed or errors:
            failed.append(EvidenceReference(
                source_id=f"DQ-summary-{business_date}",
                source_type="data_check",
                title="Data checks passed" if not errors else "Data checks (some could not run)",
                snippet=("Passed: " + ", ".join(passed) if passed else "None passed")
                + (f". Could not run: {', '.join(errors)}" if errors else "."),
                citation_url=f"postgres://checks/summary?business_date={business_date}",
                version="live",
            ))
        return failed
