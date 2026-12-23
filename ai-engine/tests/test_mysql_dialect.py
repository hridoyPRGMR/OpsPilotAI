"""MySQL specifics: text the server reads differently from the parser, MySQL-only clauses and functions, name rules, and (when a
throwaway MySQL is reachable) schema reading, read-only execution and the limits.

The live tests need ``OPSPILOT_TEST_MYSQL_URL`` (a login that can only SELECT) pointing at a database made from
``scripts/e2e/hotel_mysql.sql``; they are skipped otherwise. Never point them at a real database.
"""

import asyncio
import os

import pytest

from opspilot_ai_engine.dialects import create_dialect
from opspilot_ai_engine.dialects.mysql import MySqlDialect, parse_url
from opspilot_ai_engine.dialects.mysql import guard as mysql_guard
from opspilot_ai_engine.dialects.mysql.introspection import enum_members, histogram_values
from opspilot_ai_engine.errors import DatabaseUnavailable, SqlExecutionError
from opspilot_ai_engine.sql_safety import SqlPolicy, UnsafeSqlError

T = {"Users": ("Id", "Name", "Email"), "Bookings": ("Id", "UserId", "Total", "Status")}
P = SqlPolicy(tables=T, schema="hotel", protected=frozenset({"email"}))
dialect = MySqlDialect("mysql://nobody:none@never-used:3306/hotel")


def run(coro):  # noqa: ANN001, ANN201
    return asyncio.run(coro)


# ── text the server and the parser could read differently ─────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 /*!50000 UNION SELECT user FROM mysql.user */",
        "SELECT 1 /*!UNION SELECT 2*/",
        "SELECT 1 /*M!100100 UNION SELECT 2 */",
        "SELECT `Id` FROM `Users` /*!50000 WHERE 1=1 */",
    ],
)
def test_executable_comments_are_refused_because_the_server_runs_what_the_parser_skips(sql: str) -> None:
    with pytest.raises(UnsafeSqlError, match="comments are executed"):
        dialect.enforce(sql, P)
    with pytest.raises(UnsafeSqlError):
        dialect.assert_read_only(sql)


def test_a_double_dash_without_a_space_is_not_a_comment_to_mysql() -> None:
    # MySQL reads 5--1 as 5 - (-1) and goes on to read what a parser took for a comment.
    with pytest.raises(UnsafeSqlError, match="space after --"):
        dialect.enforce("SELECT 5--1 FROM `Users` JOIN mysql.user ON 1=1", P)
    assert dialect.enforce("SELECT `Name` FROM `Users` -- the names\n", P).relations == ("Users",)


def test_a_comment_inside_a_comment_is_refused() -> None:
    with pytest.raises(UnsafeSqlError, match="nested"):
        dialect.enforce("SELECT 1 /* a /* b */ FROM `Users` */", P)
    with pytest.raises(UnsafeSqlError, match="never closed"):
        dialect.enforce("SELECT 1 /* oops", P)


def test_comment_markers_inside_strings_and_names_are_just_text() -> None:
    sql = "SELECT `Name` FROM `Users` WHERE `Name` = '/*! not a comment */ -- or this ' AND `Id` <> '#x'"
    assert dialect.enforce(sql, P).relations == ("Users",)
    assert dialect.enforce("SELECT 1 AS `a--b`, 2 AS `/*!`", P).sql


def test_a_backslash_escape_keeps_a_quote_inside_the_string() -> None:
    # In MySQL \' does not end the string, so this is one SELECT with one odd value, not two statements.
    assert dialect.enforce(r"SELECT `Name` FROM `Users` WHERE `Name` = 'it\'s; DROP TABLE Users; --'", P).relations == ("Users",)
    # ... but '\\' is a complete string: what follows is a real second statement.
    with pytest.raises(UnsafeSqlError):
        dialect.enforce(r"SELECT '\\'; DROP TABLE `Users`; -- '", P)


def test_a_hash_comment_ends_at_the_line_end() -> None:
    assert dialect.enforce("SELECT `Name` # who\nFROM `Users`", P).relations == ("Users",)


# ── clauses and variables that are not a plain read ───────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM `Users` INTO OUTFILE '/tmp/x'",
        "SELECT * FROM `Users` INTO DUMPFILE '/tmp/x'",
        "SELECT `Id` INTO @v FROM `Users`",
        "SELECT * FROM `Users` FOR UPDATE",
        "SELECT * FROM `Users` LOCK IN SHARE MODE",
        "SELECT @@version",
        "SELECT @@global.secure_file_priv",
        "SELECT @x := 1",
        "HANDLER `Users` OPEN",
        "SELECT * FROM `Users` PROCEDURE ANALYSE()",
        "SET @a = 1",
        "SHOW TABLES",
        "CALL anything()",
        "LOAD DATA INFILE '/x' INTO TABLE `Users`",
    ],
)
def test_clauses_that_write_lock_or_leak_are_refused(sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        dialect.enforce(sql, P)
    with pytest.raises(UnsafeSqlError):
        dialect.assert_read_only(sql)


@pytest.mark.parametrize(
    "call",
    [
        "load_file('/etc/passwd')", "LOAD_FILE(0x2f6574632f706173737764)", "sleep(30)", "benchmark(100000000, md5('a'))",
        "get_lock('a', 10)", "release_lock('a')", "release_all_locks()", "is_free_lock('a')", "master_pos_wait('f', 1)",
        "wait_for_executed_gtid_set('x')", "user()", "current_user()", "session_user()", "system_user()",
        "connection_id()", "found_rows()", "last_insert_id()", "row_count()", "sys_exec('id')", "sys_eval('id')",
        "name_const('a', 1)",
    ],
)
def test_dangerous_functions_are_refused_anywhere_in_the_query(call: str) -> None:
    for sql in (
        f"SELECT {call}",
        f"SELECT `Name` FROM `Users` WHERE {call} IS NULL",
        f"SELECT `Name` FROM `Users` ORDER BY {call}",
        f"SELECT (SELECT {call}) AS x FROM `Users`",
        f"WITH c AS (SELECT {call} AS x) SELECT x FROM c",
    ):
        with pytest.raises(UnsafeSqlError, match="not allowed|not available"):
            dialect.enforce(sql, P)


def test_a_function_the_parser_does_not_know_is_refused_unless_it_is_a_known_harmless_one() -> None:
    with pytest.raises(UnsafeSqlError, match="not available here"):
        dialect.enforce("SELECT some_udf(`Name`) FROM `Users`", P)
    assert dialect.enforce("SELECT NOW(), TIME_TO_SEC(NOW()), UNIX_TIMESTAMP(), JSON_LENGTH('[1]') FROM `Users`", P).sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT DATE_FORMAT(`CheckIn`, '%Y-%m') AS m, SUM(`Total`) FROM `Bookings` GROUP BY m",
        "SELECT `Status`, COUNT(*) AS n, ROUND(AVG(`Total`), 2) FROM `Bookings` GROUP BY `Status` ORDER BY n DESC LIMIT 5",
        "SELECT `Name`, IFNULL(`Email`, '-') FROM `Users` LIMIT 5, 10",
        "SELECT GROUP_CONCAT(`Name` SEPARATOR ', ') FROM `Users`",
        "SELECT DATEDIFF(CURDATE(), `CheckIn`), TIMESTAMPDIFF(DAY, `CheckIn`, NOW()) FROM `Bookings`",
        "SELECT `Total` DIV 2, `Total` / 2, `Total` % 3 FROM `Bookings` WHERE `Status` REGEXP '^P'",
        "SELECT `Id` FROM `Bookings` WHERE `Total` > (SELECT AVG(`Total`) FROM `Bookings`)",
        "SELECT `Status`, RANK() OVER (ORDER BY `Total` DESC) FROM `Bookings`",
        "SELECT u.`Name` FROM `Users` u STRAIGHT_JOIN `Bookings` b ON b.`UserId` = u.`Id`",
    ],
)
def test_ordinary_mysql_queries_pass(sql: str) -> None:
    assert dialect.enforce(sql, P).sql


# ── names ─────────────────────────────────────────────────────────────────────


def test_table_names_are_matched_exactly_and_a_wrong_case_gets_a_hint() -> None:
    with pytest.raises(UnsafeSqlError, match='named "Users"'):
        dialect.enforce("SELECT * FROM users", P)
    assert dialect.enforce("SELECT NAME FROM `Users`", P).relations == ("Users",)  # columns ignore case


def test_a_hidden_table_that_differs_only_in_case_is_not_reachable() -> None:
    narrow = SqlPolicy(tables={"orders": ("id",)}, schema="hotel")
    for sql in ("SELECT * FROM Orders", "SELECT * FROM ORDERS", "SELECT * FROM `Orders`"):
        with pytest.raises(UnsafeSqlError):
            dialect.enforce(sql, narrow)


def test_only_the_connected_database_may_be_named() -> None:
    assert dialect.enforce("SELECT `Name` FROM hotel.`Users`", P).relations == ("Users",)
    for sql in (
        "SELECT * FROM mysql.user",
        "SELECT * FROM information_schema.tables",
        "SELECT * FROM performance_schema.users",
        "SELECT * FROM sys.host_summary",
        "SELECT * FROM other.`Users`",
        "SELECT * FROM `hotel`.`Users` JOIN mysql.db ON 1 = 1",
    ):
        with pytest.raises(UnsafeSqlError):
            dialect.enforce(sql, P)


def test_the_default_schema_is_the_database_in_the_url() -> None:
    assert dialect.default_schema == "hotel"
    assert MySqlDialect("mysql://u:p@h/other_db").default_schema == "other_db"


def test_protected_columns_are_masked_with_backticks_in_the_rewritten_query() -> None:
    result = dialect.enforce("SELECT `Name`, `Email` FROM `Users`", P)
    assert result.masked_columns == ("Email",)
    assert "'***' AS `Email`" in result.sql
    star = dialect.enforce("SELECT * FROM `Users`", P)
    assert star.masked_columns == ("Email",) and "`Users`.`Id`" in star.sql


def test_quoting_uses_backticks_only_when_needed() -> None:
    assert dialect.quote_ident("orders") == "orders"
    assert dialect.quote_ident("Orders") == "`Orders`"
    assert dialect.quote_ident("order") == "`order`"
    assert dialect.quote_ident("a b`c") == "`a b``c`"


# ── configuration ─────────────────────────────────────────────────────────────


def test_the_url_is_read_into_connection_arguments_and_secrets_stay_out_of_errors() -> None:
    args = parse_url("mysql://reader:p%40ss%3Aw@db.example.com:3307/hotel?ssl=true")
    assert (args["host"], args["port"], args["user"], args["password"], args["db"]) == (
        "db.example.com", 3307, "reader", "p@ss:w", "hotel",
    )
    assert args["ssl"] is not None
    assert parse_url("mysql+aiomysql://u:p@h/d")["port"] == 3306
    with pytest.raises(ValueError) as error:
        parse_url("postgresql://u:secret@h/d")
    assert "secret" not in str(error.value)


def test_create_dialect_knows_mysql_and_mariadb() -> None:
    assert create_dialect("mysql", "mysql://u:p@h/d").name == "mysql"
    assert create_dialect("MariaDB", "mysql://u:p@h/d").name == "mysql"


def test_failures_are_described_by_kind_without_the_host_or_user() -> None:
    class Err(Exception):
        pass

    assert "user name or password" in dialect.describe_failure(Err(1045, "Access denied for user 'x'@'10.0.0.5'"))
    assert "does not exist" in dialect.describe_failure(Err(1049, "Unknown database 'nope'"))
    assert "Nothing is listening" in dialect.describe_failure(Err(2003, "Can't connect to MySQL server on 'h'"))
    assert "10.0.0.5" not in dialect.describe_failure(Err(1045, "Access denied for user 'x'@'10.0.0.5'"))


def test_enum_members_and_histograms_give_value_hints_without_reading_rows() -> None:
    assert enum_members("enum('Paid','Can''t','x,y')") == ["Paid", "Can't", "x,y"]
    assert enum_members("varchar(20)") == []
    values, shares = histogram_values('{"histogram-type": "singleton", "buckets": [["Paid", 0.7], ["Cancelled", 1.0]]}', 10)
    assert values == ["Paid", "Cancelled"] and shares == pytest.approx([0.7, 0.3])
    assert histogram_values('{"histogram-type": "equi-height", "buckets": []}', 10) is None


def test_the_guard_module_alone_needs_no_connection() -> None:
    assert mysql_guard.is_ordered("SELECT a FROM t ORDER BY a")
    assert mysql_guard.assert_read_only("SELECT 1;") == "SELECT 1"


# ── a live MySQL (skipped unless a throwaway one is given) ────────────────────

LIVE_URL = os.environ.get("OPSPILOT_TEST_MYSQL_URL")
live = pytest.mark.skipif(not LIVE_URL, reason="set OPSPILOT_TEST_MYSQL_URL to a throwaway MySQL made from scripts/e2e/hotel_mysql.sql")


@live
def test_live_schema_is_read_with_keys_comments_and_relationships() -> None:
    async def scenario() -> None:
        live_dialect = MySqlDialect(LIVE_URL)
        try:
            await live_dialect.ping()
            tables = {t.table_name: t for t in await live_dialect.tables(live_dialect.default_schema)}
            assert {"Users", "Rooms", "Bookings"} <= set(tables)
            bookings = tables["Bookings"]
            assert bookings.description == "One row per reservation."
            columns = {c.name: c for c in bookings.columns}
            assert columns["Id"].is_primary_key and columns["UserId"].is_foreign_key
            assert columns["Total"].description == "Gross amount in USD before refunds."
            relations = {(r.from_table, r.from_column, r.to_table) for r in await live_dialect.relationships(live_dialect.default_schema)}
            assert ("Bookings", "UserId", "Users") in relations
            hints = {(t, c): v for t, c, v, _ in await live_dialect.value_statistics(live_dialect.default_schema, 10)}
            assert set(hints[("Bookings", "Status")]) == {"Paid", "Cancelled"}
        finally:
            await live_dialect.close()

    run(scenario())


@live
def test_live_queries_run_read_only_and_within_limits() -> None:
    async def scenario() -> None:
        live_dialect = MySqlDialect(LIVE_URL)
        try:
            rows, truncated = await live_dialect.run_read_only("SELECT `Status`, COUNT(*) FROM `Bookings` GROUP BY `Status`", timeout_seconds=5, max_rows=10)
            assert dict(rows) == {"Paid": 4, "Cancelled": 2} and not truncated
            rows, truncated = await live_dialect.run_read_only("SELECT `Id` FROM `Bookings`", timeout_seconds=5, max_rows=2)
            assert len(rows) == 2 and truncated
            with pytest.raises(SqlExecutionError, match="Unknown column"):
                await live_dialect.run_read_only("SELECT `Nope` FROM `Bookings`", timeout_seconds=5, max_rows=2)
            with pytest.raises(UnsafeSqlError):
                await live_dialect.run_read_only("DELETE FROM `Bookings`", timeout_seconds=5, max_rows=2)
            # (a plain cross join is counted without being walked; hashing every combination really is slow)
            joined = ", ".join(f"`Bookings` b{i}" for i in range(12))
            slow = f"SELECT COUNT(*) FROM {joined} WHERE MD5(CONCAT(b0.`Id`, b1.`Id`, b2.`Id`, b3.`Id`, b4.`Id`, b11.`Id`)) LIKE 'zz%'"
            with pytest.raises(SqlExecutionError, match="execution time exceeded"):
                await live_dialect.run_read_only(slow, timeout_seconds=1, max_rows=1)
            # the session survives a failure and is still read-only
            again, _ = await live_dialect.run_read_only("SELECT COUNT(*) FROM `Users`", timeout_seconds=5, max_rows=2)
            assert again == [(3,)]
        finally:
            await live_dialect.close()

    run(scenario())


@live
def test_live_health_and_explain_report_without_running_the_query() -> None:
    async def scenario() -> None:
        live_dialect = MySqlDialect(LIVE_URL)
        schema = live_dialect.default_schema
        try:
            report = await live_dialect.health(schema, None)
            assert report.summary
            plan = await live_dialect.explain(schema, "SELECT * FROM `Bookings` WHERE `Total` > 100", None)
            assert plan.tables and plan.tables[0]["table"] == "Bookings"
            # EXPLAIN names a table by its alias; the report must still say which table it is
            aliased = await live_dialect.explain(
                schema, "SELECT b.`Id`, u.`Name` FROM `Bookings` b JOIN `Users` u ON u.`Id` = b.`UserId`", None
            )
            assert {t["table"] for t in aliased.tables} == {"Bookings", "Users"}
        finally:
            await live_dialect.close()

    run(scenario())


def test_an_unreachable_server_is_a_calm_database_unavailable() -> None:
    async def scenario() -> None:
        down = MySqlDialect("mysql://u:p@127.0.0.1:1/none")
        with pytest.raises(DatabaseUnavailable) as error:
            await down.ping(timeout=3)
        assert "Nothing is listening" in error.value.reason or "did not answer" in error.value.reason
        await down.close()

    run(scenario())
