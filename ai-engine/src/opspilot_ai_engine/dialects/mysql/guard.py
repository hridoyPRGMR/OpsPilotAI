"""MySQL's read-only SQL guard for LLM output: the shared sqlglot guard with MySQL's rules.

What is specific to MySQL, and why:

* **Comments the parser does not see.** ``/*! ... */`` (and MariaDB's ``/*M! ... */``) is an *executable* comment: the server
  runs what is inside, a parser reads it as a comment. ``SELECT 1 /*!UNION SELECT ... FROM mysql.user*/`` would pass a table
  check and read the user table. ``--x`` (no space) is not a comment to MySQL but is to most parsers. Such text is refused
  before it is parsed, so that the parser and the server read every byte the same way.
* **Functions.** File access (``LOAD_FILE``), sleeping and CPU burners (``SLEEP``, ``BENCHMARK``), locks, replication waits,
  and the session's own state (``USER()``, ``CONNECTION_ID()``) are refused. A function the parser does not know by name is
  refused unless it is a known harmless one, because it is either a user-defined function or something nobody has reviewed.
* **Clauses.** ``INTO OUTFILE`` / ``INTO @var``, ``FOR UPDATE`` / ``LOCK IN SHARE MODE`` and ``@var`` / ``@@var`` are refused
  by the shared guard.
* **Names.** Table names are matched exactly (a Linux server tells ``Orders`` and ``orders`` apart); column names ignore case.

The gateway validates again with its own lexer and runs the query in a ``START TRANSACTION READ ONLY`` under a time limit, as
a login that can only SELECT.
"""

from opspilot_ai_engine.dialects.sqlglot_guard import Rules, SqlglotGuard
from opspilot_ai_engine.sql_safety import GuardResult, SqlPolicy, UnsafeSqlError

DENIED_FUNCTIONS = frozenset(
    {
        "load_file", "sleep", "benchmark", "get_lock", "release_lock", "release_all_locks", "is_free_lock",
        "is_used_lock", "master_pos_wait", "source_pos_wait", "wait_for_executed_gtid_set",
        "wait_until_sql_thread_after_gtids", "connection_id", "found_rows", "last_insert_id", "row_count",
        "user", "current_user", "session_user", "system_user", "name_const",
    }
)
DENIED_PREFIXES = ("sys_", "ps_")

# Functions sqlglot does not give a type of its own (so they arrive "unknown") that only compute on their arguments.
SAFE_UNKNOWN_FUNCTIONS = frozenset(
    """adddate addtime bin bin_to_uuid conv crc32 export_set field from_days get_format inet_aton inet_ntoa is_ipv4
    json_array json_arrayagg json_contains json_length json_search json_unquote json_valid make_set makedate microsecond
    now oct octet_length ord period_add period_diff quote sec_to_time st_astext strcmp subdate subtime sysdate
    time_format time_to_sec timediff to_seconds unix_timestamp uuid_short uuid_to_bin values weekday weight_string
    yearweek""".split()
)


def denied_function(name: str) -> bool:
    lowered = name.lower()
    return lowered in DENIED_FUNCTIONS or lowered.startswith(DENIED_PREFIXES)


def _skip_quoted(text: str, start: int, quote: str, backslash: bool) -> int:
    """Index just past the closing quote of the literal or identifier that starts at ``start``."""
    i = start + 1
    while i < len(text):
        c = text[i]
        if backslash and c == "\\":
            i += 2
            continue
        if c == quote:
            if text[i + 1 : i + 2] == quote:  # a doubled quote is an escaped one
                i += 2
                continue
            return i + 1
        i += 1
    return len(text)


def precheck(sql: str) -> None:
    """Refuse text that MySQL would read differently from the parser (see the module note)."""
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c in "'\"":
            i = _skip_quoted(sql, i, c, backslash=True)
        elif c == "`":
            i = _skip_quoted(sql, i, "`", backslash=False)
        elif c == "#":
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif sql.startswith("--", i):
            after = sql[i + 2 : i + 3]
            if after and not (after.isspace() or ord(after) < 32):
                raise UnsafeSqlError(
                    "Unsafe SQL blocked: write a space after -- to start a comment (MySQL reads --x as two minus signs)."
                )
            end = sql.find("\n", i)
            i = n if end < 0 else end + 1
        elif sql.startswith("/*", i):
            if sql.startswith(("/*!", "/*M!"), i):
                raise UnsafeSqlError(
                    "Unsafe SQL blocked: /*! ... */ comments are executed by MySQL; remove them."
                )
            end = sql.find("*/", i + 2)
            if end < 0:
                raise UnsafeSqlError("SQL syntax error: a /* comment is never closed.")
            if "/*" in sql[i + 2 : end]:
                raise UnsafeSqlError("Unsafe SQL blocked: nested /* comments are read differently by MySQL.")
            i = end + 2
        else:
            i += 1


_GUARD = SqlglotGuard(
    Rules(
        read="mysql",
        default_schema=None,  # a database name is only known from the connection: the policy carries it
        denied_function=denied_function,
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
