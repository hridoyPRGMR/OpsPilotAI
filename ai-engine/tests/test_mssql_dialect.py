"""SQL Server specifics: what T-SQL lets through that other databases do not, name rules, and (when a throwaway SQL Server is
reachable) schema reading, execution inside a rolled-back transaction, plans, and the limits.

The live tests need ``OPSPILOT_TEST_MSSQL_URL`` (a db_datareader login with SHOWPLAN) and optionally
``OPSPILOT_TEST_MSSQL_NOPLAN_URL`` (a reader without it) pointing at a database made from ``scripts/e2e/hotel_mssql.sql``;
they are skipped otherwise. Never point them at a real database.
"""

import asyncio
import os

import pytest

from opspilot_ai_engine.dialects import create_dialect
from opspilot_ai_engine.dialects.mssql import MsSqlDialect, parse_url
from opspilot_ai_engine.dialects.mssql import guard as mssql_guard
from opspilot_ai_engine.errors import DatabaseUnavailable, SqlExecutionError
from opspilot_ai_engine.sql_safety import SqlPolicy, UnsafeSqlError

T = {"Users": ("Id", "Name", "Email"), "Bookings": ("Id", "UserId", "Total", "Status")}
P = SqlPolicy(tables=T, schema="dbo", protected=frozenset({"email"}))
dialect = MsSqlDialect("mssql://nobody:none@never-used:1433/hotel")


def run(coro):  # noqa: ANN001, ANN201
    return asyncio.run(coro)


# ── things T-SQL lets a query do that are not a read ──────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM [Users] DELETE FROM [Bookings]",  # T-SQL needs no separator between statements
        "SELECT * FROM [Users] DROP TABLE [Bookings]",
        "SELECT 1 SELECT 2",
        "SELECT 1 EXEC xp_cmdshell 'dir'",
        "EXEC xp_cmdshell 'dir'",
        "EXECUTE sp_who",
        "SELECT * INTO #copy FROM [Users]",
        "SELECT * INTO [Copy] FROM [Users]",
        "DECLARE @x INT = 1; SELECT @x",
        "SELECT @@version",
        "SELECT @@SERVERNAME",
        "WAITFOR DELAY '00:00:30'",
        "BEGIN TRAN",
        "USE master",
        "SELECT 1; EXEC sp_configure 'show advanced options', 1",
        "MERGE [Users] AS t USING [Users] AS s ON 1 = 0 WHEN NOT MATCHED THEN INSERT (Id) VALUES (1);",
        "BULK INSERT [Users] FROM 'c:\\x.csv'",
        "BACKUP DATABASE hotel TO DISK = 'c:\\x.bak'",
        "SELECT 1 GO DROP TABLE [Users]",
    ],
)
def test_anything_that_is_not_one_plain_read_is_refused(sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        dialect.enforce(sql, P)
    with pytest.raises(UnsafeSqlError):
        dialect.assert_read_only(sql)


@pytest.mark.parametrize(
    "call",
    [
        "OPENROWSET('SQLNCLI', 'Server=x;', 'select 1')", "OPENQUERY(srv, 'select 1')", "OPENDATASOURCE('a', 'b')",
        "SUSER_SNAME()", "SUSER_NAME()", "SYSTEM_USER", "SESSION_USER", "CURRENT_USER", "USER_NAME()", "ORIGINAL_LOGIN()",
        "HOST_NAME()", "APP_NAME()", "DB_NAME()", "SERVERPROPERTY('ProductVersion')", "IS_SRVROLEMEMBER('sysadmin')",
        "IS_MEMBER('db_owner')", "HAS_PERMS_BY_NAME(NULL, NULL, 'CONTROL')", "SCOPE_IDENTITY()", "OBJECT_NAME(1)",
        "sys.fn_get_audit_file('c:\\x', DEFAULT, DEFAULT)", "fn_trace_gettable('c:\\t.trc', 1)", "sys.fn_my_permissions(NULL, 'DATABASE')",
        "xp_cmdshell('dir')", "sp_who()", "dbo.some_udf(1)",
    ],
)
def test_functions_that_read_files_other_servers_or_the_session_are_refused(call: str) -> None:
    for sql in (
        f"SELECT {call}",
        f"SELECT [Name] FROM [Users] WHERE {call} IS NULL",
        f"SELECT (SELECT {call}) AS x FROM [Users]",
        f"WITH c AS (SELECT {call} AS x) SELECT x FROM c",
    ):
        with pytest.raises(UnsafeSqlError):
            dialect.enforce(sql, P)


def test_data_sources_in_the_from_clause_are_refused() -> None:
    for sql in (
        "SELECT * FROM OPENROWSET('SQLNCLI', 'Server=x;', 'select 1') AS r",
        "SELECT * FROM OPENQUERY(srv, 'select 1')",
        "SELECT * FROM OPENDATASOURCE('a', 'b').db.dbo.t",
        "SELECT * FROM [Users] u, OPENROWSET(BULK 'c:\\x.csv', SINGLE_CLOB) AS b",
        "SELECT * FROM sys.fn_get_audit_file('c:\\*', DEFAULT, DEFAULT)",
    ):
        with pytest.raises(UnsafeSqlError):
            dialect.enforce(sql, P)


def test_a_function_the_parser_does_not_know_is_refused_unless_it_is_a_known_harmless_one() -> None:
    with pytest.raises(UnsafeSqlError, match="not available here"):
        dialect.enforce("SELECT some_clr_function([Name]) FROM [Users]", P)
    assert dialect.enforce("SELECT CHOOSE(1, 'a', 'b'), ISJSON('{}'), PARSENAME('a.b', 1), PATINDEX('%a%', [Name]) FROM [Users]", P).sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT TOP (5) [Name] FROM [Users] ORDER BY [Name]",
        "SELECT TOP 1 WITH TIES [Status] FROM [Bookings] ORDER BY [Total] DESC",
        "SELECT [Id] FROM [Bookings] ORDER BY [Total] OFFSET 0 ROWS FETCH NEXT 5 ROWS ONLY",
        "SELECT FORMAT([Total], 'N2'), DATEPART(month, GETDATE()), ISNULL([Status], 'n/a'), IIF([Total] > 10, 'big', 'small') FROM [Bookings]",
        "SELECT DATEDIFF(day, GETDATE(), DATEADD(day, -30, CAST(GETDATE() AS date))), EOMONTH(GETDATE()) FROM [Bookings]",
        "SELECT STRING_AGG([Name], ', ') FROM [Users]",
        "SELECT value FROM STRING_SPLIT('a,b', ',')",
        "SELECT j.[key] FROM OPENJSON('{\"a\": 1}') AS j",
        "SELECT u.[Name], x.n FROM [Users] u CROSS APPLY (SELECT COUNT(*) AS n FROM [Bookings] b WHERE b.[UserId] = u.[Id]) x",
        "SELECT * FROM [Users] WITH (NOLOCK) OPTION (MAXDOP 1)",
        "SELECT [Status], SUM([Total]) OVER (PARTITION BY [Status]) FROM [Bookings]",
        "SELECT [Name] FROM [Users] FOR JSON AUTO",
        "SELECT 'a' + 'b', 5 % 2, N'unicode', 0x41 FROM [Users]",
        "SELECT * FROM [dbo].[Users] WHERE [Name] = 'it''s; DROP TABLE x'",
        "SELECT * FROM [Bookings] PIVOT (SUM([Total]) FOR [Status] IN ([Paid], [Cancelled])) p",
    ],
)
def test_ordinary_t_sql_queries_pass(sql: str) -> None:
    assert dialect.enforce(sql, P).sql


# ── comments and quoting ──────────────────────────────────────────────────────


def test_a_comment_inside_a_comment_is_refused_because_t_sql_nests_them() -> None:
    with pytest.raises(UnsafeSqlError, match="comments inside comments"):
        dialect.enforce("SELECT 1 /* a /* b */ c */", P)
    with pytest.raises(UnsafeSqlError, match="never closed"):
        dialect.enforce("SELECT 1 /* oops", P)


def test_comment_markers_inside_strings_and_names_are_just_text() -> None:
    sql = "SELECT [Name] FROM [Users] WHERE [Name] = '/* not a comment */ -- or this' AND [Id] <> N'[x]'"
    assert dialect.enforce(sql, P).relations == ("Users",)
    assert dialect.enforce("SELECT 1 AS [a--b], 2 AS [/* c]", P).sql
    assert dialect.enforce("SELECT [Name] FROM [Users] -- the names\n", P).relations == ("Users",)


def test_a_backslash_is_not_an_escape_in_t_sql() -> None:
    # In T-SQL '\' is a complete string: what follows is code, here a second statement.
    with pytest.raises(UnsafeSqlError):
        dialect.enforce("SELECT '\\'; DROP TABLE [Users]; -- '", P)
    assert dialect.enforce(r"SELECT [Name] FROM [Users] WHERE [Name] = 'C:\temp\'", P).relations == ("Users",)


# ── names ─────────────────────────────────────────────────────────────────────


def test_only_this_database_and_schema_may_be_named() -> None:
    assert dialect.enforce("SELECT [Name] FROM dbo.[Users]", P).relations == ("Users",)
    assert dialect.enforce("SELECT [Name] FROM [dbo].[Users]", P).relations == ("Users",)
    for sql in (
        "SELECT * FROM hotel.dbo.[Users]",
        "SELECT * FROM master.sys.sql_logins",
        "SELECT * FROM srv.hotel.dbo.[Users]",
        "SELECT * FROM sys.objects",
        "SELECT * FROM sys.dm_exec_sessions",
        "SELECT * FROM INFORMATION_SCHEMA.TABLES",
        "SELECT * FROM sysobjects",
        "SELECT * FROM other.[Users]",
        "SELECT * FROM [Users] u JOIN sys.sql_logins l ON 1 = 1",
    ):
        with pytest.raises(UnsafeSqlError):
            dialect.enforce(sql, P)


def test_table_names_are_matched_exactly_and_a_wrong_case_gets_a_hint() -> None:
    with pytest.raises(UnsafeSqlError, match='named "Users"'):
        dialect.enforce("SELECT * FROM users", P)
    assert dialect.enforce("SELECT NAME FROM [Users]", P).relations == ("Users",)  # columns ignore case


def test_protected_columns_are_masked_with_brackets_in_the_rewritten_query() -> None:
    result = dialect.enforce("SELECT [Name], [Email] FROM [Users]", P)
    assert result.masked_columns == ("Email",)
    assert "'***' AS [Email]" in result.sql
    star = dialect.enforce("SELECT * FROM [Users]", P)
    assert star.masked_columns == ("Email",) and "[Users].[Id]" in star.sql
    top = dialect.enforce("SELECT TOP (3) [Email] FROM [Users] ORDER BY [Name]", P)
    assert "TOP 3" in top.sql.upper().replace("(", "").replace(")", "") and "***" in top.sql


def test_quoting_uses_brackets_only_when_needed() -> None:
    assert dialect.quote_ident("orders") == "orders"
    assert dialect.quote_ident("Orders") == "[Orders]"
    assert dialect.quote_ident("order") == "[order]"
    assert dialect.quote_ident("a b]c") == "[a b]]c]"


# ── configuration ─────────────────────────────────────────────────────────────


def test_the_url_is_read_into_connect_arguments_and_secrets_stay_out_of_errors() -> None:
    args = parse_url("mssql://reader:p%40ss%3Aw@db.example.com:1434/hotel")
    assert (args["server"], args["port"], args["user"], args["password"], args["database"]) == (
        "db.example.com", "1434", "reader", "p@ss:w", "hotel",
    )
    assert parse_url("sqlserver://u:p@h/d")["port"] == "1433"
    with pytest.raises(ValueError) as error:
        parse_url("postgresql://u:secret@h/d")
    assert "secret" not in str(error.value)


def test_create_dialect_knows_the_names_people_use() -> None:
    for name in ("sqlserver", "mssql", "SQL_Server"):
        assert create_dialect(name, "mssql://u:p@h/d").name == "sqlserver"
    assert dialect.default_schema == "dbo"


def test_failures_are_described_by_kind_without_the_host_or_user() -> None:
    class Err(Exception):
        pass

    login = Err(18456, b"Login failed for user 'sa'.DB-Lib error message 20018")
    assert "user name or password" in dialect.describe_failure(login)
    assert "sa" not in dialect.describe_failure(login).split()
    assert "does not exist" in dialect.describe_failure(Err(4060, b"Cannot open database \"x\" requested by the login."))
    assert "Nothing is listening" in dialect.describe_failure(Err(20009, b"Unable to connect: Adaptive Server is unavailable"))


def test_the_guard_module_alone_needs_no_connection() -> None:
    assert mssql_guard.is_ordered("SELECT a FROM t ORDER BY a")
    assert mssql_guard.assert_read_only("SELECT 1;") == "SELECT 1"


# ── a live SQL Server (skipped unless a throwaway one is given) ───────────────

LIVE_URL = os.environ.get("OPSPILOT_TEST_MSSQL_URL")
NOPLAN_URL = os.environ.get("OPSPILOT_TEST_MSSQL_NOPLAN_URL")
live = pytest.mark.skipif(not LIVE_URL, reason="set OPSPILOT_TEST_MSSQL_URL to a throwaway SQL Server made from scripts/e2e/hotel_mssql.sql")


@live
def test_live_schema_is_read_with_keys_descriptions_and_relationships() -> None:
    async def scenario() -> None:
        live_dialect = MsSqlDialect(LIVE_URL)
        await live_dialect.ping()
        tables = {t.table_name: t for t in await live_dialect.tables("dbo")}
        assert {"Users", "Rooms", "Bookings"} <= set(tables)
        bookings = tables["Bookings"]
        assert bookings.description == "One row per reservation."
        columns = {c.name: c for c in bookings.columns}
        assert columns["Id"].is_primary_key and columns["UserId"].is_foreign_key
        assert columns["Total"].description == "Gross amount in USD before refunds."
        assert columns["Total"].data_type == "decimal" and not columns["Total"].is_nullable
        relations = {(r.from_table, r.from_column, r.to_table) for r in await live_dialect.relationships("dbo")}
        assert ("Bookings", "UserId", "Users") in relations
        hints = {(t, c): v for t, c, v, _ in await live_dialect.value_statistics("dbo", 10)}
        assert set(hints[("Bookings", "Status")]) == {"Paid", "Cancelled"}

    run(scenario())


@live
def test_live_queries_run_in_a_rolled_back_transaction_within_limits() -> None:
    async def scenario() -> None:
        live_dialect = MsSqlDialect(LIVE_URL)
        rows, truncated = await live_dialect.run_read_only("SELECT [Status], COUNT(*) FROM [Bookings] GROUP BY [Status]", timeout_seconds=5, max_rows=10)
        assert dict(rows) == {"Paid": 4, "Cancelled": 2} and not truncated
        rows, truncated = await live_dialect.run_read_only("SELECT [Id] FROM [Bookings]", timeout_seconds=5, max_rows=2)
        assert len(rows) == 2 and truncated
        with pytest.raises(SqlExecutionError, match="Invalid column name"):
            await live_dialect.run_read_only("SELECT [Nope] FROM [Bookings]", timeout_seconds=5, max_rows=2)
        with pytest.raises(UnsafeSqlError):
            await live_dialect.run_read_only("DELETE FROM [Bookings]", timeout_seconds=5, max_rows=2)
        joined = ", ".join(f"[Bookings] b{i}" for i in range(12))
        slow = f"SELECT COUNT(*) FROM {joined} WHERE HASHBYTES('SHA2_512', CONCAT(b0.[Id], b1.[Id], b2.[Id], b3.[Id], b4.[Id], b11.[Id])) = 0x00"
        with pytest.raises(SqlExecutionError):
            await live_dialect.run_read_only(slow, timeout_seconds=1, max_rows=1)
        again, _ = await live_dialect.run_read_only("SELECT COUNT(*) FROM [Users]", timeout_seconds=5, max_rows=2)
        assert again == [(3,)]

    run(scenario())


@live
def test_live_health_and_plan_report_without_running_the_query() -> None:
    async def scenario() -> None:
        live_dialect = MsSqlDialect(LIVE_URL)
        assert (await live_dialect.health("dbo", None)).summary
        plan = await live_dialect.explain("dbo", "SELECT * FROM [Bookings] WHERE [Total] > 100", None)
        assert plan.tables and plan.tables[0]["table"] == "Bookings"

    run(scenario())


@pytest.mark.skipif(not NOPLAN_URL, reason="set OPSPILOT_TEST_MSSQL_NOPLAN_URL to a reader without SHOWPLAN")
def test_live_a_login_without_showplan_gets_a_plain_explanation_not_an_error() -> None:
    async def scenario() -> None:
        report = await MsSqlDialect(NOPLAN_URL).explain("dbo", "SELECT * FROM [Bookings]", None)
        assert "SHOWPLAN" in report.summary

    run(scenario())


def test_an_unreachable_server_is_a_calm_database_unavailable() -> None:
    async def scenario() -> None:
        down = MsSqlDialect("mssql://u:p@127.0.0.1:1/none")
        with pytest.raises(DatabaseUnavailable) as error:
            await down.ping(timeout=3)
        assert error.value.reason

    run(scenario())
