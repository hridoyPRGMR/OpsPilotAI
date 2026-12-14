"""Read-only SQL guard for LLM output.

This is the engine's first line of defence so unsafe drafts are rejected (and retried)
before they leave the service. The .NET backend validates again and executes inside a
READ ONLY transaction, so this check is never the only barrier.
"""

import re

_FENCE = re.compile(r"^```(?:sql)?\s*|\s*```$", flags=re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")
_FORBIDDEN = re.compile(
    r"\b(INSERT|INTO|UPDATE|DELETE|MERGE|UPSERT|DROP|ALTER|TRUNCATE|CREATE|GRANT|REVOKE|"
    r"COPY|VACUUM|ANALYZE|REINDEX|CLUSTER|LOCK|CALL|DO|EXEC|EXECUTE|PREPARE|"
    r"LISTEN|NOTIFY|SET|RESET|SECURITY|REFRESH)\b",
    flags=re.IGNORECASE,
)


class UnsafeSqlError(ValueError):
    pass


def normalize_sql(raw: str) -> str:
    """Strip markdown fences, collapse all whitespace (incl. \\r and \\n) to single spaces."""
    without_fences = _FENCE.sub("", raw.strip())
    return _WHITESPACE.sub(" ", without_fences).strip()


def assert_read_only(sql: str) -> str:
    """Return the query (trailing semicolon removed) or raise UnsafeSqlError."""
    query = sql.strip().rstrip(";").strip()
    if not query:
        raise UnsafeSqlError("SQL query is empty.")
    if ";" in query:
        raise UnsafeSqlError("Only a single SQL statement is allowed.")
    if match := _FORBIDDEN.search(query):
        raise UnsafeSqlError(
            f"Unsafe SQL blocked: keyword '{match.group(1).upper()}' is not allowed; "
            "only read-only SELECT queries are permitted."
        )
    if not query.upper().startswith(("SELECT", "WITH")):
        raise UnsafeSqlError("Query must start with SELECT or WITH.")
    return query
