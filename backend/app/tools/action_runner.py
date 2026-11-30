"""
Declarative fix actions: what approving a remedy does, written in the project's YAML instead of code.

A remedy with ``executor: actions`` lists ``actions`` (run in order after approval) and ``verify`` checks
(run afterwards, together with the project's ``remediation.verify``, the audit-row check and data checks):

    force_success:
      executor: actions
      approve_label: "Approve force success"
      actions:
        - name: mark_success
          kind: sql
          database: bankops_pg
          sql: "UPDATE autosys_job_status SET status = 'SUCCESS' WHERE job_name = :job_id"
          expect_rows: 1
        # or, against a real AutoSys:   kind: command   command: [sendevent, -E, CHANGE_STATUS, -s, SUCCESS, -J, "{job_id}"]
        # or, against Airflow's API:    kind: http      url: "{env:AIRFLOW_URL}/api/v1/dags/{job_id}/clearTaskInstances"

Safety:
- SQL runs on the database's limited write login (``write_dsn_env``), with values bound as parameters. All SQL
  steps of one fix share a transaction per database and commit only if every step succeeds.
- HTTP calls go only to hosts listed in ACTIONS_ALLOWED_HOSTS; substituted values are URL-encoded; secrets come
  from {env:NAME}, never from the YAML.
- Commands are argument lists (no shell), only when ACTIONS_ALLOW_COMMANDS=true, and substituted values must be
  plain identifiers (letters, digits, _ . : @ / -), so a job name can't smuggle in options or shell syntax.
- Mode: SCHEDULER_MODE=mock (default) renders and records the steps without running them.

Every fix is recorded in the local action log (``list_actions``) with the rendered steps.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import urllib.parse
import uuid
from typing import Any

from app.config_loader import ActionStep, ProjectConfig, ProposalTemplate, VerifyCheck
from app.connectors.db_connector import resolve_dsn
from app.models import utc_now
from app.store.database import IncidentStore

logger = logging.getLogger(__name__)

_PLACEHOLDER = re.compile(r"\{(env:)?([A-Za-z_][A-Za-z0-9_]*)\}")
_SQL_PARAM = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")
_SAFE_ARG_VALUE = re.compile(r"^[A-Za-z0-9_.:@/-]+$")


class ActionError(RuntimeError):
    """A fix step failed or was refused; nothing after it ran and its SQL was rolled back."""


def env_value(name: str) -> str:
    """A secret/setting for {env:NAME}: the process environment, else backend/.env."""
    value = os.getenv(name)
    if value:
        return value
    from dotenv import dotenv_values

    from app.config import BASE_DIR

    return str(dotenv_values(BASE_DIR / ".env").get(name) or "")


def render(template: str, values: dict[str, Any], quote: bool = False) -> str:
    """Fill {name} / {env:NAME}; with quote=True values (not env secrets) are URL-encoded."""
    def sub(m: re.Match) -> str:
        is_env, name = m.group(1), m.group(2)
        if is_env:
            return env_value(name)
        if name not in values:
            raise ActionError(f"Unknown value {{{name}}}")
        text = str(values[name])
        return urllib.parse.quote(text, safe="") if quote else text

    return _PLACEHOLDER.sub(sub, template)


def _render_json(value: Any, values: dict[str, Any]) -> Any:
    if isinstance(value, str):
        return render(value, values)
    if isinstance(value, dict):
        return {k: _render_json(v, values) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_json(v, values) for v in value]
    return value


def sql_with_named_params(sql: str, values: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """':name' -> psycopg '%(name)s' (Postgres '::type' casts are left alone). Returns the SQL and its params."""
    names = _SQL_PARAM.findall(sql)
    missing = [n for n in names if n not in values]
    if missing:
        raise ActionError(f"Unknown value(s) in SQL: {', '.join(sorted(set(missing)))}")
    return _SQL_PARAM.sub(lambda m: f"%({m.group(1)})s", sql.replace("%", "%%")), {n: values[n] for n in names}


def sql_with_positional_params(sql: str, values: dict[str, Any]) -> tuple[str, tuple[Any, ...]]:
    """':name' -> '?' with the values in order (for the guarded read-only query path)."""
    names = _SQL_PARAM.findall(sql)
    missing = [n for n in names if n not in values]
    if missing:
        raise ActionError(f"Unknown value(s) in SQL: {', '.join(sorted(set(missing)))}")
    return _SQL_PARAM.sub("?", sql), tuple(values[n] for n in names)


class ActionRunner:
    def __init__(self, settings: Any, store: IncidentStore):
        self.settings = settings
        self.store = store
        with self.store._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mock_scheduler_actions (
                    action_id TEXT PRIMARY KEY,
                    scheduler TEXT NOT NULL,
                    action TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    business_date TEXT NOT NULL,
                    command TEXT NOT NULL,
                    incident_id TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    @property
    def mode(self) -> str:
        return (getattr(self.settings, "scheduler_mode", "mock") or "mock").lower()

    @property
    def live(self) -> bool:
        """True when actions really run (SCHEDULER_MODE other than mock)."""
        return self.mode != "mock"

    # ------------------------------------------------------------------ run a fix

    async def run(
        self, project: ProjectConfig | None, remedy: str, template: ProposalTemplate, values: dict[str, Any],
    ) -> dict[str, Any]:
        """Run (or, in mock mode, render) the remedy's steps. Returns the action record with step results."""
        values = {**template.params, **values}
        steps = template.actions
        results: list[dict[str, Any]] = []
        if not steps:
            results.append({"name": remedy, "kind": "record", "rendered": render_safe(template.diff_template, values),
                            "result": "recorded (no actions configured)"})
        elif not self.live:
            for step in steps:
                results.append({"name": step.name or step.kind, "kind": step.kind,
                                "rendered": self._describe(step, values), "result": "not run (SCHEDULER_MODE=mock)"})
        else:
            results = await self._execute(project, steps, values)
        return self._record(remedy, values, results)

    async def _execute(self, project: ProjectConfig | None, steps: list[ActionStep], values: dict[str, Any]) -> list[dict[str, Any]]:
        conns: dict[str, Any] = {}
        results: list[dict[str, Any]] = []
        try:
            for step in steps:
                label = step.name or step.kind
                try:
                    if step.kind == "sql":
                        out = self._run_sql(project, step, values, conns)
                    elif step.kind == "http":
                        out = await self._run_http(step, values)
                    elif step.kind == "command":
                        out = await self._run_command(step, values)
                    else:
                        raise ActionError(f"Unknown action kind '{step.kind}'")
                except ActionError:
                    raise
                except Exception as exc:
                    raise ActionError(f"{label}: {type(exc).__name__}: {str(exc)[:300]}") from exc
                if step.capture:
                    values[step.capture] = out.get("captured")
                results.append({"name": label, "kind": step.kind, "rendered": out["rendered"], "result": out["result"]})
            for conn in conns.values():
                conn.commit()
            return results
        except ActionError as exc:
            for conn in conns.values():
                try:
                    conn.rollback()
                except Exception:
                    pass
            done = "; ".join(f"{r['name']}: {r['result']}" for r in results) or "nothing"
            raise ActionError(f"{exc} (completed before it: {done}; SQL rolled back)") from exc
        finally:
            for conn in conns.values():
                try:
                    conn.close()
                except Exception:
                    pass

    def _run_sql(self, project: ProjectConfig | None, step: ActionStep, values: dict[str, Any], conns: dict[str, Any]) -> dict[str, Any]:
        from sqlalchemy import text

        from app.connectors.sql_engine import apply_session, engine_for, is_url, named_to_text

        db = self._database(project, step.database)
        dsn = resolve_dsn(db.write_dsn_env)
        if not is_url(dsn):
            raise ActionError(f"Database '{db.id}' has no write login URL configured (write_dsn_env: {db.write_dsn_env or 'unset'})")
        if db.id not in conns:
            # One connection and transaction per database for the whole fix: committed together at the end.
            conn = engine_for(dsn, purpose="write").connect()
            conn.begin()
            apply_session(conn, read_only=False, timeout_ms=15000, schema=db.db_schema)
            conns[db.id] = conn
        statement, names = named_to_text(step.sql)
        missing = [n for n in names if n not in values]
        if missing:
            raise ActionError(f"Unknown value(s) in SQL: {', '.join(sorted(set(missing)))}")
        params = {n: values[n] for n in names}
        result = conns[db.id].execute(text(statement), params)
        rowcount = result.rowcount if result.rowcount is not None else -1
        captured = None
        if result.returns_rows:
            row = result.fetchone()
            captured = row[0] if row else None
            rowcount = max(rowcount, 1 if row else 0)
        if step.expect_rows is not None and rowcount < step.expect_rows:
            raise ActionError(f"{step.name or 'sql'}: expected at least {step.expect_rows} row(s), got {rowcount}")
        result = f"{rowcount} row(s)" + (f", returned {captured}" if captured is not None else "")
        return {"rendered": f"[{db.id}] {step.sql.strip()} {params}", "result": result, "captured": captured}

    async def _run_http(self, step: ActionStep, values: dict[str, Any]) -> dict[str, Any]:
        url = render(step.url, values, quote=True)
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        allowed = {h.strip().lower() for h in (getattr(self.settings, "actions_allowed_hosts", "") or "").split(",") if h.strip()}
        if host not in allowed:
            raise ActionError(f"{step.name or 'http'}: host '{host}' is not in ACTIONS_ALLOWED_HOSTS")
        headers = {k: render(v, values) for k, v in step.headers.items()}
        body = _render_json(step.json_body, values) if step.json_body is not None else None

        def call() -> tuple[int, str]:
            import urllib.request

            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(url, data=data, method=step.method.upper(),
                                         headers={"Content-Type": "application/json", **headers})
            try:
                with urllib.request.urlopen(req, timeout=step.timeout_sec) as resp:
                    return resp.status, resp.read(4000).decode("utf-8", "replace")
            except urllib.error.HTTPError as err:
                return err.code, err.read(1000).decode("utf-8", "replace")

        status, text = await asyncio.to_thread(call)
        if status not in step.expect_status:
            raise ActionError(f"{step.name or 'http'}: {step.method.upper()} {host} returned HTTP {status}: {text[:200]}")
        try:
            captured = json.loads(text) if text else None
        except ValueError:
            captured = text
        return {"rendered": f"{step.method.upper()} {self._redact_url(url)}", "result": f"HTTP {status}", "captured": captured}

    async def _run_command(self, step: ActionStep, values: dict[str, Any]) -> dict[str, Any]:
        if not getattr(self.settings, "actions_allow_commands", False):
            raise ActionError(f"{step.name or 'command'}: command actions are disabled (ACTIONS_ALLOW_COMMANDS=false)")
        if not step.command:
            raise ActionError(f"{step.name or 'command'}: empty command")
        argv = [self._safe_arg(arg, values) for arg in step.command]

        def call() -> subprocess.CompletedProcess:
            return subprocess.run(argv, capture_output=True, text=True, timeout=step.timeout_sec, shell=False)

        proc = await asyncio.to_thread(call)
        if proc.returncode != 0:
            raise ActionError(f"{step.name or 'command'}: exit {proc.returncode}: {(proc.stderr or proc.stdout)[:200]}")
        return {"rendered": " ".join(argv), "result": f"exit 0 {proc.stdout.strip()[:120]}".strip(), "captured": proc.stdout.strip()}

    @staticmethod
    def _safe_arg(arg: str, values: dict[str, Any]) -> str:
        def sub(m: re.Match) -> str:
            if m.group(1):
                return env_value(m.group(2))
            name = m.group(2)
            if name not in values:
                raise ActionError(f"Unknown value {{{name}}}")
            text = str(values[name])
            if not _SAFE_ARG_VALUE.match(text) or text.startswith("-"):
                raise ActionError(f"Value for {{{name}}} is not a plain identifier; refusing to pass it to a command")
            return text

        return _PLACEHOLDER.sub(sub, arg)

    @staticmethod
    def _redact_url(url: str) -> str:
        parts = urllib.parse.urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port:
            netloc += f":{parts.port}"
        return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))

    @staticmethod
    def _database(project: ProjectConfig | None, name: str):
        dbs = project.databases if project else []
        if name:
            db = next((d for d in dbs if d.id == name), None)
            if db is None:
                raise ActionError(f"Unknown database '{name}' in the project's databases")
            return db
        db = next((d for d in dbs if d.write_dsn_env), None)
        if db is None:
            raise ActionError("No database with a write login (write_dsn_env) is configured for this project")
        return db

    def _describe(self, step: ActionStep, values: dict[str, Any]) -> str:
        try:
            if step.kind == "sql":
                _, params = sql_with_named_params(step.sql, values)
                return f"[{step.database or 'write login'}] {step.sql.strip()} {params}"
            if step.kind == "http":
                # Values filled in; {env:...} secrets left as placeholders.
                url = _PLACEHOLDER.sub(
                    lambda m: m.group(0) if m.group(1) else urllib.parse.quote(str(values.get(m.group(2), m.group(0))), safe=""),
                    step.url,
                )
                return f"{step.method.upper()} {url}"
            if step.kind == "command":
                return " ".join(step.command)
        except ActionError as exc:
            return f"(cannot render: {exc})"
        return step.kind

    # ------------------------------------------------------------------ verify a fix

    def verify(self, data: Any, project: ProjectConfig | None, checks: list[VerifyCheck], values: dict[str, Any]) -> list[tuple[str, bool, str]]:
        """Run post-checks on the read login (guarded). Returns (name, passed, detail) per check."""
        out = []
        for check in checks:
            try:
                sql, params = sql_with_positional_params(check.sql, values)
                rows, _db = data.run_query(project, sql, params, database=check.database)
            except Exception as exc:
                out.append((check.name, False, f"could not run: {type(exc).__name__}: {str(exc)[:160]}"))
                continue
            expect = check.expect
            if expect == "rows":
                ok, got = bool(rows), f"{len(rows)} row(s)"
            elif expect == "no_rows":
                ok, got = not rows, f"{len(rows)} row(s)"
            else:
                first = next(iter(rows[0].values()), None) if rows else None
                ok, got = str(first) == expect, f"{first}"
            out.append((check.name, ok, f"{got} (expected {expect})"))
        return out

    # ------------------------------------------------------------------ action log

    def _record(self, remedy: str, values: dict[str, Any], results: list[dict[str, Any]]) -> dict[str, Any]:
        action_id = f"ACT-{uuid.uuid4().hex[:8].upper()}"
        command = " ; ".join(f"{r['name']}: {r['rendered']} -> {r['result']}" for r in results)[:4000]
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO mock_scheduler_actions
                (action_id, scheduler, action, job_id, business_date, command, incident_id, approved_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (action_id, self.mode, remedy, str(values.get("job_id", "")), str(values.get("business_date", "")),
                 command, str(values.get("incident_id", "")), str(values.get("approver", "")), utc_now()),
            )
        return {"action_id": action_id, "mode": self.mode, "steps": results,
                "summary": "; ".join(f"{r['name']} ({r['result']})" for r in results)}

    def list_actions(self, incident_id: str) -> list[dict[str, Any]]:
        with self.store._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM mock_scheduler_actions WHERE incident_id = ? ORDER BY created_at", (incident_id,)
            ).fetchall()
            return [dict(r) for r in rows]


def render_safe(template: str, values: dict[str, Any]) -> str:
    try:
        return render(template, values)
    except ActionError:
        return template
