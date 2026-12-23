"""SQL Server's read-only SQL guard for LLM output: the shared sqlglot guard with T-SQL's rules.

What is specific to T-SQL, and why:

* **Statements need no separator.** ``SELECT * FROM t DELETE FROM u`` is two statements to SQL Server. The parser refuses what it
  cannot read as one query, the gateway's lexer refuses the keywords anywhere, and the login cannot write: three
  independent reasons for it not to run.
* **Data from elsewhere.** ``OPENROWSET`` / ``OPENQUERY`` / ``OPENDATASOURCE`` read files and other servers, and ``sys.fn_*``
  functions read audit and trace files; they, ``xp_*`` / ``sp_*`` procedures and the session's own identity (``SUSER_SNAME``,
  ``HOST_NAME``) are refused. A function the parser does not know by name is refused unless it is a known harmless one.
* **Clauses.** ``SELECT ... INTO`` (it creates a table), ``EXEC``, ``DECLARE`` / ``@variables`` and ``WAITFOR`` are refused by the
  shared guard or the parser.
* **Names.** One database, one schema (``dbo`` unless DB_SCHEMA says otherwise): ``db.dbo.t`` and linked-server names are refused,
  the system catalog (``sys.``, ``INFORMATION_SCHEMA``) is never visible. Table names are matched exactly.
* **Comments nest** in T-SQL. A comment inside a comment is refused, so there is only one way to read where code resumes.

SQL Server has no READ ONLY transaction. What it has instead: the query always runs inside a transaction that is rolled back
(so even a write that slipped through is undone), and the login is meant to be a plain ``db_datareader``. The setup page shows
the statements to create one and the privilege check reports a login that can do more.
"""

from opspilot_ai_engine.dialects.sqlglot_guard import Rules, SqlglotGuard
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy, UnsafeSqlError

DENIED_FUNCTIONS = frozenset(
    {
        "openrowset", "opendatasource", "openquery", "openxml", "suser_sname", "suser_name", "suser_sid", "system_user",
        "session_user", "current_user", "user_name", "user_id", "original_login", "host_name", "host_id", "app_name",
        "db_name", "connectionproperty", "serverproperty", "permissions", "has_perms_by_name", "is_member",
        "is_srvrolemember", "scope_identity", "ident_current", "context_info", "cursor_status", "error_message",
        "trigger_nestlevel", "xact_state", "rowcount_big", "object_name", "newsequentialid",
    }
)
DENIED_PREFIXES = ("xp_", "sp_", "fn_", "dm_", "sys_")
TABLE_FUNCTIONS = frozenset({"openjson", "string_split", "generate_series"})

# Functions sqlglot does not give a type of its own that only compute on their arguments.
SAFE_UNKNOWN_FUNCTIONS = frozenset(
    """binary_checksum checksum choose col_length datalength date_bucket datetime2fromparts difference getutcdate hashbytes
    isdate isjson isnumeric json_array json_path_exists nchar parse parsename patindex quotename smalldatetimefromparts
    stdevp str string_escape switchoffset sysutcdatetime time_bucket todatetimeoffset try_parse var varp""".split()
)


def denied_function(name: str) -> bool:
    lowered = name.lower()
    return lowered in DENIED_FUNCTIONS or lowered.startswith(DENIED_PREFIXES)


def _skip_quoted(text: str, start: int, close: str) -> int:
    """Index just past the closing quote (a doubled closing quote is an escaped one; T-SQL has no backslash escapes)."""
    i = start + 1
    while i < len(text):
        if text[i] == close:
            if text[i + 1 : i + 2] == close:
                i += 2
                continue
            return i + 1
        i += 1
    return len(text)


def precheck(sql: str) -> None:
    """Refuse a comment inside a comment: SQL Server nests them, and "where does the code resume" must have one answer."""
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            i = _skip_quoted(sql, i, "'")
        elif c == '"':
            i = _skip_quoted(sql, i, '"')
        elif c == "[":
            i = _skip_quoted(sql, i, "]")
        elif sql.startswith("--", i):
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            if end < 0:
                raise UnsafeSqlError("SQL syntax error: a /* comment is never closed.")
            if "/*" in sql[i + 2 : end]:
                raise UnsafeSqlError("Unsafe SQL blocked: comments inside comments are not allowed.")
            i = end + 2
        else:
            i += 1


_GUARD = SqlglotGuard(
    Rules(
        read="tsql",
        default_schema="dbo",
        denied_function=denied_function,
        table_functions=TABLE_FUNCTIONS,
        allowed_unknown_functions=SAFE_UNKNOWN_FUNCTIONS,
        exact_table_case=True,
        precheck=precheck,
    )
)


def assert_read_only(sql: str) -> str:
    return _GUARD.assert_read_only(sql)


def is_ordered(sql: str) -> bool:
    return _GUARD.is_ordered(sql)


def enforce(sql: str, policy: SqlPolicy) -> GuardResult:
    return _GUARD.enforce(sql, policy)
