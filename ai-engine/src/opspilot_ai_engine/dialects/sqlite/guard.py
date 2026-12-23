"""SQLite's read-only SQL guard for LLM output.

Two independent readers must agree before a query is allowed:

1. **sqlglot** parses the text into a tree. From the tree we prove it is one plain SELECT, list the tables and functions
   it uses, apply the caller's table and column policy, and rewrite protected (PII) columns to a mask.
2. **SQLite itself** then compiles the final text against an empty in-memory copy of exactly the tables the caller may
   see, with an *authorizer* that refuses everything except reading those tables' columns and calling safe functions.
   A query one parser reads differently from the other is therefore refused, and a query that names a column or
   function that does not exist comes back with SQLite's own message, which the model can use to correct itself.

No data is read by either step. This guard is the engine's first barrier; the gateway validates again and runs the query
on a read-only connection with the same kind of authorizer.
"""

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import replace

from opspilot_ai_engine.dialects.sqlglot_guard import Rules, SqlglotGuard
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy, UnsafeSqlError

# ── Function policy ───────────────────────────────────────────────────────────

# Functions that load code, touch files, or can exhaust memory with one call.
DENIED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "zeroblob", "randomblob", "sqlite_log"}
)
DENIED_PREFIXES = ("pragma_",)
# Table-valued functions that only read what they are handed.
TABLE_FUNCTIONS = frozenset({"json_each", "json_tree", "generate_series"})


def denied_function(name: str) -> bool:
    lowered = name.lower()
    return lowered in DENIED_FUNCTIONS or lowered.startswith(DENIED_PREFIXES)


# ── SQLite as the second reader ───────────────────────────────────────────────

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}


def _lower(name: str | None) -> str:
    return (name or "").lower()


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def authorizer_for(tables: Mapping[str, Iterable[str]] | None):  # noqa: ANN201
    """An sqlite3 authorizer that allows reading the given tables' columns and calling safe functions, nothing else."""
    columns = None if tables is None else {t.lower(): {c.lower() for c in cols} for t, cols in tables.items()}

    def authorize(action: int, arg1: str | None, arg2: str | None, _db: str | None, _source: str | None) -> int:
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if denied_function(arg2 or "") else sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if columns is None:
                return sqlite3.SQLITE_OK
            allowed = columns.get(_lower(arg1))
            # An empty column name is how SQLite reports count(*) reading a table's rows.
            if allowed is not None and (not arg2 or _lower(arg2) in allowed):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _compile_check(sql: str, tables: Mapping[str, tuple[str, ...]]) -> None:
    """Let SQLite itself read the final text against an empty schema of what the caller may see."""
    conn = sqlite3.connect(":memory:")
    try:
        for table, columns in tables.items():
            conn.execute(f"CREATE TABLE {_quote(table)} ({', '.join(_quote(c) for c in columns) or 'x'})")
        if hasattr(conn, "setconfig"):  # Python 3.12+: a double-quoted name that is not a column is an error, not a string
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DDL, False)
        conn.set_authorizer(authorizer_for(tables))
        try:
            conn.execute("EXPLAIN " + sql)  # compiles; reads no data
        except sqlite3.DatabaseError as exc:
            message = str(exc)
            if "not authorized" in message or "prohibited" in message:
                raise UnsafeSqlError(
                    "Unsafe SQL blocked: SQLite refused this query (it reads something the caller may not read, "
                    "or does something other than reading)."
                ) from exc
            raise UnsafeSqlError(f"SQL error: {message}") from exc
    finally:
        conn.close()


# ── Public API ────────────────────────────────────────────────────────────────

_GUARD = SqlglotGuard(
    Rules(
        read="sqlite",
        default_schema="main",
        denied_function=denied_function,
        table_functions=TABLE_FUNCTIONS,
        denied_table_prefixes=DENIED_PREFIXES,
    )
)


def assert_read_only(sql: str) -> str:
    """Return the query (trailing semicolon removed) or raise UnsafeSqlError. Structural checks only."""
    return _GUARD.assert_read_only(sql)


def is_ordered(sql: str) -> bool:
    return _GUARD.is_ordered(sql)


def enforce(sql: str, policy: SqlPolicy) -> GuardResult:
    """Run every check and apply the policy. May return rewritten SQL (masked columns)."""
    policy = replace(policy, schema="main" if policy.schema is not None else None)
    return _GUARD.enforce(sql, policy, second_reader=_compile_check)
