import os
import sqlite3
from abc import ABC, abstractmethod
from typing import Any

from app.config_loader import DatabaseConfig
from app.tools.sql_guardrail import SQLGuardrailValidator


class BaseDBConnector(ABC):
    """Pluggable read-only database connector with enforced SQL guardrails."""

    def __init__(self, db_config: DatabaseConfig, validator: SQLGuardrailValidator, max_rows: int = 20):
        self.db_config = db_config
        self.validator = validator
        self.max_rows = max_rows

    def execute_read_only(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        check = self.validator.validate(sql)
        if not check.allowed:
            raise PermissionError(f"SQL Guardrail Blocked [{self.db_config.id}]: {check.reason}")
        return self._run_query(check.sanitized_sql, params)

    @abstractmethod
    def _run_query(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        ...


class SQLiteReadOnlyConnector(BaseDBConnector):
    def __init__(self, db_config: DatabaseConfig, validator: SQLGuardrailValidator, db_path: str, max_rows: int = 20):
        super().__init__(db_config, validator, max_rows=max_rows)
        self.db_path = db_path

    def _run_query(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(sql, params).fetchmany(self.max_rows)
            return [dict(r) for r in rows]
        finally:
            conn.close()


def resolve_dsn(env_name: str) -> str:
    """A DSN named in project YAML (``dsn_env``): from the process environment, else from backend/.env."""
    if not env_name:
        return ""
    from app.config import settings

    return os.getenv(env_name, "") or str(getattr(settings, env_name.lower(), "") or "")


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


class SqlReadOnlyConnector(BaseDBConnector):
    """Read-only queries on any SQLAlchemy-supported database (see app/connectors/sql_engine.py), after the
    SQL guardrail. The transaction is made read-only where the engine supports it and is always rolled back,
    so even a guardrail bypass could not write. The login itself should be read-only too."""

    def __init__(
        self, db_config: DatabaseConfig, validator: SQLGuardrailValidator, dsn: str, max_rows: int = 20,
        statement_timeout_ms: int = 5000,
    ):
        super().__init__(db_config, validator, max_rows=max_rows)
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms

    def _run_query(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        from sqlalchemy import text

        from app.connectors.sql_engine import apply_session, engine_for, positional_to_text

        statement, binds = positional_to_text(sql, tuple(params or ()))
        with engine_for(self.dsn).connect() as conn:
            trans = conn.begin()
            try:
                apply_session(conn, read_only=True, timeout_ms=self.statement_timeout_ms, schema=self.db_config.db_schema)
                rows = conn.execute(text(statement), binds).mappings().fetchmany(self.max_rows)
                rows = [dict(r) for r in rows]
            finally:
                trans.rollback()  # read-only: never commit
        masked = {c.lower() for c in self.db_config.masked_columns}
        return [
            {k: ("***" if k.lower() in masked and v is not None else _jsonable(v)) for k, v in r.items()}
            for r in rows
        ]


# Older name (Postgres was the first engine supported).
PostgresReadOnlyConnector = SqlReadOnlyConnector


class ExternalDriverStubConnector(BaseDBConnector):
    """
    Adapter placeholder for Snowflake / Oracle / Postgres / BigQuery.
    Enforces the exact same SQLGuardrailValidator before delegating to the driver.
    """

    def _run_query(self, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        dsn = os.getenv(self.db_config.dsn_env, "")
        if not dsn:
            return [
                {
                    "connector_id": self.db_config.id,
                    "driver": self.db_config.driver,
                    "status": "CONFIGURED_STANDBY",
                    "note": f"Set {self.db_config.dsn_env} / Secret Manager '{self.db_config.secret_ref}' for live queries.",
                    "validated_sql": sql,
                }
            ]
        raise NotImplementedError(
            f"Live driver execution for '{self.db_config.driver}' requires installing the driver package."
        )


class DBConnectorFactory:
    @staticmethod
    def create(
        db_config: DatabaseConfig,
        default_sqlite_path: str,
        blocked_keywords: list[str] | None = None,
        max_rows: int = 20,
    ) -> BaseDBConnector:
        validator = SQLGuardrailValidator(
            allowed_tables=db_config.allowed_tables,
            blocked_keywords=blocked_keywords,
        )
        if db_config.driver.lower() == "sqlite":
            resolved_path = os.getenv(db_config.dsn_env, "") or default_sqlite_path
            return SQLiteReadOnlyConnector(db_config, validator, resolved_path, max_rows=max_rows)
        dsn = resolve_dsn(db_config.dsn_env)
        if dsn and "://" in dsn:
            return SqlReadOnlyConnector(db_config, validator, dsn, max_rows=max_rows)
        return ExternalDriverStubConnector(db_config, validator, max_rows=max_rows)
