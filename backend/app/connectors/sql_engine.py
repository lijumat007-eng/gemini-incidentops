"""
One database layer for every project database: SQLAlchemy engines from the connection URL in the project's
``dsn_env`` / ``write_dsn_env``.

Supported out of the box: PostgreSQL (psycopg) and SQLite. Others need only their driver package:

    driver in YAML        URL scheme                    pip package
    postgres              postgresql+psycopg://         (installed)
    sqlite                sqlite:///path.db             (built in)
    mysql / mariadb       mysql+pymysql://              pymysql
    mssql / sqlserver     mssql+pyodbc://               pyodbc (+ ODBC driver)
    oracle                oracle+oracledb://            oracledb
    snowflake             snowflake://                  snowflake-sqlalchemy
    bigquery              bigquery://                   sqlalchemy-bigquery

``postgres://`` / ``postgresql://`` and ``mysql://`` URLs are mapped to the drivers above automatically.

Safety per session (read-only queries):
- every query runs in a transaction that is always rolled back, never committed;
- PostgreSQL: SET TRANSACTION READ ONLY, statement_timeout, search_path = the database's db_schema;
- MySQL / MariaDB: SET TRANSACTION READ ONLY, max_execution_time;
- SQLite: PRAGMA query_only;
- other engines: rely on the read-only login (as everywhere) plus the SQL guardrail.
"""
import re
import threading
from typing import Any

_URL_SCHEMES = {
    "postgres": "postgresql+psycopg",
    "postgresql": "postgresql+psycopg",
    "mysql": "mysql+pymysql",
    "mariadb": "mysql+pymysql",
}
# sqlglot dialect for the SQL guardrail, by SQLAlchemy dialect name (and YAML driver names).
SQLGLOT_DIALECTS = {
    "postgresql": "postgres", "postgres": "postgres", "mysql": "mysql", "mariadb": "mysql", "mssql": "tsql",
    "sqlserver": "tsql", "oracle": "oracle", "snowflake": "snowflake", "bigquery": "bigquery", "sqlite": "sqlite",
}
_PING = {"oracle": "SELECT 1 FROM DUAL"}

_engines: dict[str, Any] = {}
_lock = threading.Lock()


def sqlalchemy_url(dsn: str) -> str:
    """Accept plain postgres:// or mysql:// URLs and pick the installed driver."""
    scheme, sep, rest = dsn.partition("://")
    if sep and "+" not in scheme and scheme.lower() in _URL_SCHEMES:
        return f"{_URL_SCHEMES[scheme.lower()]}://{rest}"
    return dsn


def is_url(dsn: str) -> bool:
    return "://" in (dsn or "")


def engine_for(dsn: str, purpose: str = "read") -> Any:
    """A cached SQLAlchemy engine for this URL and purpose. Reads and writes get separate pools: some
    session settings outlive a transaction (SQLite's PRAGMA query_only, MySQL session timeouts), so a pooled
    read-only connection must never be handed to a fix."""
    from sqlalchemy import create_engine

    url = sqlalchemy_url(dsn)
    key = f"{purpose}|{url}"
    with _lock:
        engine = _engines.get(key)
        if engine is None:
            kwargs: dict[str, Any] = {"pool_pre_ping": True}
            if url.startswith("postgresql"):
                kwargs["connect_args"] = {"connect_timeout": 5}
            engine = create_engine(url, **kwargs)
            _engines[key] = engine
        return engine


def guardrail_dialect(driver: str, dsn: str = "") -> str:
    if dsn and is_url(dsn):
        scheme = sqlalchemy_url(dsn).split("://", 1)[0].split("+", 1)[0].lower()
        return SQLGLOT_DIALECTS.get(scheme, SQLGLOT_DIALECTS.get(driver.lower(), "sqlite"))
    return SQLGLOT_DIALECTS.get(driver.lower(), "sqlite")


def _quote_ident(engine: Any, name: str) -> str:
    return engine.dialect.identifier_preparer.quote(name)


def apply_session(conn: Any, *, read_only: bool, timeout_ms: int, schema: str = "") -> None:
    """Per-transaction safety settings for the connected dialect."""
    from sqlalchemy import text

    dialect = conn.engine.dialect.name
    if dialect == "postgresql":
        if read_only:
            conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text(f"SET LOCAL statement_timeout = {int(timeout_ms)}"))
        if schema:
            conn.execute(text(f"SET LOCAL search_path = {_quote_ident(conn.engine, schema)}"))
    elif dialect == "mysql":
        if read_only:
            conn.execute(text("SET TRANSACTION READ ONLY"))
        conn.execute(text(f"SET SESSION max_execution_time = {int(timeout_ms)}"))
    elif dialect == "sqlite" and read_only:
        conn.execute(text("PRAGMA query_only = ON"))


def _escape_colons(sql: str) -> str:
    return sql.replace(":", r"\:")


def positional_to_text(sql: str, params: tuple[Any, ...]) -> tuple[str, dict[str, Any]]:
    """'?' placeholders (outside quotes) -> SQLAlchemy ':p0'. Every other ':' is escaped, so text such as
    '10:30' or a Postgres '::type' cast is sent as written."""
    out, binds, n, quote = [], {}, 0, ""
    for ch in sql:
        if quote:
            out.append(r"\:" if ch == ":" else ch)
            if ch == quote:
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "?":
            if n >= len(params):
                raise ValueError("More '?' placeholders than values")
            out.append(f":p{n}")
            binds[f"p{n}"] = params[n]
            n += 1
        else:
            out.append(r"\:" if ch == ":" else ch)
    if n != len(params):
        raise ValueError(f"{len(params)} value(s) given for {n} placeholder(s)")
    return "".join(out), binds


_NAMED = re.compile(r"(?<![:\w]):([A-Za-z_][A-Za-z0-9_]*)")


def named_to_text(sql: str) -> tuple[str, list[str]]:
    """YAML ':name' values -> SQLAlchemy binds; every other ':' escaped (so 'x::text' casts still work)."""
    names: list[str] = []

    def keep(m: re.Match) -> str:
        names.append(m.group(1))
        return f"\x00{m.group(1)}\x00"

    tmp = _escape_colons(_NAMED.sub(keep, sql))
    return re.sub(r"\x00(\w+)\x00", lambda m: f":{m.group(1)}", tmp), names


def ping(dsn: str) -> None:
    from sqlalchemy import text

    engine = engine_for(dsn)
    with engine.connect() as conn:
        conn.execute(text(_PING.get(engine.dialect.name, "SELECT 1")))
