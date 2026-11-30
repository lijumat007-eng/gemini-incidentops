from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.tokens import TokenType


DEFAULT_BLOCKED_KEYWORDS = {
    "DROP", "ALTER", "CREATE", "TRUNCATE", "INSERT", "UPDATE",
    "DELETE", "MERGE", "GRANT", "REVOKE", "EXEC", "CALL", "ATTACH", "PRAGMA", "COPY",
}

# Functions that can read/write files, load code, or otherwise escape a read-only SELECT.
BLOCKED_FUNCTIONS = {
    "LOAD_EXTENSION", "READFILE", "WRITEFILE", "EDIT", "FTS3_TOKENIZER",
    "PG_READ_FILE", "PG_READ_BINARY_FILE", "PG_LS_DIR", "LO_IMPORT", "LO_EXPORT",
    "DBMS_PIPE", "UTL_HTTP", "UTL_FILE", "SYSTEM$",
}

# Root expression types that represent a pure read query.
_READ_ROOTS = (exp.Select, exp.Union, exp.Intersect, exp.Except, exp.Subquery)

# Any of these anywhere in the tree means the statement can mutate state.
_WRITE_NODES = tuple(
    getattr(exp, name)
    for name in (
        "Insert", "Update", "Delete", "Drop", "Create", "Alter", "Merge",
        "Command", "TruncateTable", "Grant", "Pragma", "Copy", "Set", "Use",
    )
    if hasattr(exp, name)
)

_STRING_TOKENS = {
    t for t in (getattr(TokenType, n, None) for n in ("STRING", "NATIONAL_STRING", "RAW_STRING", "BYTE_STRING", "HEREDOC_STRING"))
    if t is not None
}


@dataclass
class SQLValidationResult:
    allowed: bool
    reason: str
    sanitized_sql: str


class SQLGuardrailValidator:
    """
    Parser-based read-only SQL guardrail.

    Parses the statement with sqlglot and allows it only when it is a single read query,
    contains no write/DDL nodes or dangerous functions, and every referenced physical table
    (FROM, JOIN, comma joins, subqueries, quoted names) is in the project's allow-list.
    Blocked keywords are matched against SQL tokens only, never inside string literals.
    """

    def __init__(
        self,
        allowed_tables: list[str] | None = None,
        blocked_keywords: list[str] | None = None,
        dialect: str | None = "sqlite",
        allowed_schemas: list[str] | None = None,
    ):
        self.allowed_tables = {t.upper() for t in (allowed_tables or [])}
        # When set, a schema-qualified table (schema.table) must name one of these schemas.
        self.allowed_schemas = {s.upper() for s in (allowed_schemas or [])}
        self.blocked_keywords = {k.upper() for k in (blocked_keywords or DEFAULT_BLOCKED_KEYWORDS)}
        self.dialect = dialect

    def validate(self, sql: str) -> SQLValidationResult:
        if not sql or not sql.strip():
            return SQLValidationResult(False, "Empty SQL statement.", "")

        # 1. Keyword scan over real tokens (comments and string literals are not tokens we check).
        try:
            tokens = sqlglot.tokenize(sql, read=self.dialect)
        except TokenError as exc:
            return SQLValidationResult(False, f"Invalid SQL syntax: {exc}", "")
        for tok in tokens:
            if tok.token_type in _STRING_TOKENS:
                continue
            if tok.text.upper() in self.blocked_keywords:
                return SQLValidationResult(False, f"Blocked DDL/DML keyword detected: {tok.text.upper()}", "")

        # 2. Parse: exactly one statement, and it must be a read query.
        try:
            statements = [s for s in sqlglot.parse(sql, read=self.dialect) if s is not None]
        except ParseError as exc:
            return SQLValidationResult(False, f"Invalid SQL syntax: {exc.errors[0]['description'] if exc.errors else exc}", "")
        if not statements:
            return SQLValidationResult(False, "Empty SQL statement.", "")
        if len(statements) > 1:
            return SQLValidationResult(False, "Multi-statement SQL is blocked by guardrail.", "")

        tree = statements[0]
        if not isinstance(tree, _READ_ROOTS):
            return SQLValidationResult(False, f"Only SELECT queries are permitted (got {tree.key.upper()}).", "")

        for node in tree.walk():
            if _WRITE_NODES and isinstance(node, _WRITE_NODES):
                return SQLValidationResult(False, f"Write/DDL operation detected: {node.key.upper()}", "")
            if isinstance(node, exp.Func):
                fname = (node.sql_name() if not isinstance(node, exp.Anonymous) else str(node.this)).upper()
                if fname in BLOCKED_FUNCTIONS:
                    return SQLValidationResult(False, f"Blocked function: {fname}", "")

        # 3. Table allow-list (CTE names are local aliases, not physical tables).
        if self.allowed_tables:
            cte_names = {cte.alias_or_name.upper() for cte in tree.find_all(exp.CTE)}
            for table in tree.find_all(exp.Table):
                name = table.name.upper()
                if not name:
                    return SQLValidationResult(False, f"Table-valued functions are not permitted: {table.sql()}", "")
                if name in cte_names:
                    continue
                schema = (table.db or "").upper()
                if self.allowed_schemas and schema and schema not in self.allowed_schemas:
                    return SQLValidationResult(
                        False, f"Schema '{table.db}' is not allowed (allowed: {sorted(self.allowed_schemas)})", ""
                    )
                if table.catalog:
                    return SQLValidationResult(False, f"Cross-database references are not permitted: {table.sql()}", "")
                if name not in self.allowed_tables:
                    return SQLValidationResult(
                        False,
                        f"Table '{table.sql()}' is not in project allowed_tables: {sorted(self.allowed_tables)}",
                        "",
                    )

        return SQLValidationResult(True, "OK", sql.strip().rstrip(";").strip())
