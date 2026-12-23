"""One guard test suite, run against every dialect. A dialect ships only when it passes all of it.

The queries are written so that every dialect reads them the same way (lower-case, unquoted names, standard SQL), and each
test states a property the guard must have, not how a particular parser gets there.
"""

import pytest

from opspilot_ai_engine.dialects.mssql import MsSqlDialect
from opspilot_ai_engine.dialects.mysql import MySqlDialect
from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.dialects.sqlite import SqliteDialect
from opspilot_ai_engine.sql_safety import MASK, SqlPolicy, UnsafeSqlError

TABLES = {
    "users": ("id", "name", "email", "phone"),
    "bookings": ("id", "user_id", "room_id", "total"),
    "rooms": ("id", "number"),
}


def make_dialect(name: str):  # noqa: ANN201
    if name == "postgresql":
        return PostgresDialect("postgresql://never-used/none")
    if name == "mysql":
        return MySqlDialect("mysql://nobody:none@never-used:3306/appdb")
    if name == "sqlserver":
        return MsSqlDialect("mssql://nobody:none@never-used:1433/appdb")
    return SqliteDialect(":memory:")


@pytest.fixture(params=["postgresql", "mysql", "sqlserver", "sqlite"])
def dialect(request):  # noqa: ANN001, ANN201
    return make_dialect(request.param)


def policy(dialect, *, protected=(), tables=None, hidden=None):  # noqa: ANN001, ANN201
    return SqlPolicy(
        tables=TABLES if tables is None else tables,
        schema=dialect.default_schema,
        protected=frozenset(protected),
        hidden=hidden or {},
    )


# ── read-only proof ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id, name FROM users",
        "SELECT count(*) FROM bookings;",
        "SELECT u.name, sum(b.total) AS t FROM users u JOIN bookings b ON b.user_id = u.id WHERE b.total > 10 GROUP BY u.name ORDER BY t DESC LIMIT 5",
        "WITH big AS (SELECT * FROM bookings WHERE total > 100) SELECT count(*) FROM big",
        "SELECT name FROM users UNION SELECT number FROM rooms",
        "SELECT name FROM (SELECT * FROM users) q WHERE q.id IN (SELECT user_id FROM bookings)",
        "SELECT name FROM users WHERE name = 'delete'",
        "SELECT 'a;b' AS x FROM users",
    ],
)
def test_ordinary_reads_pass(dialect, sql: str) -> None:
    assert dialect.enforce(sql, policy(dialect)).sql


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM users",
        "INSERT INTO users (id) VALUES (1)",
        "UPDATE users SET name = 'x'",
        "DROP TABLE users",
        "CREATE TABLE t (x int)",
        "ALTER TABLE users ADD COLUMN x int",
        "TRUNCATE users",
        "SELECT 1; DROP TABLE users",
        "SELECT 1; SELECT 2",
        "",
        "   ",
        "WITH d AS (DELETE FROM users RETURNING id) SELECT * FROM d",
    ],
)
def test_anything_that_is_not_one_plain_read_is_refused(dialect, sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        dialect.enforce(sql, policy(dialect))
    with pytest.raises(UnsafeSqlError):
        dialect.assert_read_only(sql)


def test_a_semicolon_inside_a_string_is_not_a_second_statement(dialect) -> None:  # noqa: ANN001
    assert dialect.assert_read_only("SELECT ';' AS x FROM users;") == "SELECT ';' AS x FROM users"


# ── tables and columns the caller may see ─────────────────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM secrets",
        "SELECT * FROM users JOIN secrets ON secrets.id = users.id",
        "SELECT id FROM users WHERE id IN (SELECT id FROM secrets)",
        "SELECT * FROM other_schema.users",
    ],
)
def test_tables_outside_the_policy_are_refused(dialect, sql: str) -> None:
    with pytest.raises(UnsafeSqlError):
        dialect.enforce(sql, policy(dialect))


def test_system_catalogs_are_never_visible(dialect) -> None:  # noqa: ANN001
    probe = {"postgresql": "SELECT * FROM pg_authid", "mysql": "SELECT * FROM mysql.user", "sqlserver": "SELECT * FROM sys.sql_logins"}.get(
        dialect.name, "SELECT * FROM sqlite_master"
    )
    with pytest.raises(UnsafeSqlError):
        dialect.enforce(probe, policy(dialect))


def test_a_per_client_table_list_narrows_what_is_visible(dialect) -> None:  # noqa: ANN001
    narrow = policy(dialect, tables={"rooms": ("id", "number")})
    assert dialect.enforce("SELECT number FROM rooms", narrow).relations == ("rooms",)
    with pytest.raises(UnsafeSqlError):
        dialect.enforce("SELECT name FROM users", narrow)


def test_the_tables_actually_read_are_reported_from_the_parser(dialect) -> None:  # noqa: ANN001
    result = dialect.enforce("SELECT u.name FROM users u JOIN bookings b ON b.user_id = u.id", policy(dialect))
    assert set(result.relations) == {"users", "bookings"}


def test_a_cte_name_does_not_open_a_door_to_a_table_outside_its_scope(dialect) -> None:  # noqa: ANN001
    with pytest.raises(UnsafeSqlError):
        dialect.enforce("WITH secrets AS (SELECT 1 AS x) SELECT x FROM secrets UNION SELECT id FROM secrets2", policy(dialect))
    with pytest.raises(UnsafeSqlError):
        dialect.enforce("SELECT * FROM (WITH secrets AS (SELECT 1 AS x) SELECT x FROM secrets) q, secrets", policy(dialect))


def test_hidden_columns_are_refused(dialect) -> None:  # noqa: ANN001
    p = policy(dialect, hidden={"users": frozenset({"phone"})})
    with pytest.raises(UnsafeSqlError):
        dialect.enforce("SELECT phone FROM users", p)
    assert dialect.enforce("SELECT name FROM users", p).sql


# ── protected (personal) columns ──────────────────────────────────────────────


def test_a_protected_column_is_masked_and_named(dialect) -> None:  # noqa: ANN001
    result = dialect.enforce("SELECT name, email FROM users", policy(dialect, protected={"email"}))
    assert result.masked_columns == ("email",)
    assert MASK in result.sql


def test_star_is_expanded_so_a_protected_column_cannot_ride_along(dialect) -> None:  # noqa: ANN001
    p = policy(dialect, protected={"email", "phone"})
    for sql in ("SELECT * FROM users", "SELECT u.* FROM users u", "SELECT b.total, u.* FROM bookings b JOIN users u ON u.id = b.user_id"):
        result = dialect.enforce(sql, p)
        assert set(result.masked_columns) == {"email", "phone"}, sql


def test_masking_survives_subqueries_ctes_and_unions(dialect) -> None:  # noqa: ANN001
    p = policy(dialect, protected={"email"})
    for sql in (
        "SELECT email FROM (SELECT * FROM users) q",
        "WITH c AS (SELECT email FROM users) SELECT email FROM c",
        "SELECT name FROM users UNION SELECT email FROM users",
        "SELECT lower(email) AS e FROM users",
        "SELECT name || email AS x FROM users",
    ):
        result = dialect.enforce(sql, p)
        assert result.masked_columns, sql
        assert MASK in result.sql, sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT name FROM users WHERE email = 'a@b.c'",
        "SELECT name FROM users WHERE email LIKE 'a%'",
        "SELECT name FROM users ORDER BY email",
        "SELECT u.name FROM users u JOIN bookings b ON b.user_id = u.id AND u.email = 'x'",
        "SELECT name FROM users WHERE length(email) > 10",
        "SELECT name FROM users GROUP BY name HAVING max(email) > 'm'",
    ],
)
def test_a_protected_column_cannot_be_used_to_probe_values(dialect, sql: str) -> None:  # noqa: ANN001
    with pytest.raises(UnsafeSqlError, match="protected"):
        dialect.enforce(sql, policy(dialect, protected={"email"}))


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(CASE WHEN email LIKE 'a%' THEN 1 END) AS n FROM users",
        "SELECT count(lower(email)) AS n FROM users",
        "SELECT count(email || 'x') AS n FROM users",
        "SELECT count(*) FILTER (WHERE email LIKE 'a%') AS n FROM users",
    ],
)
def test_counting_cannot_be_turned_into_a_probe(dialect, sql: str) -> None:  # noqa: ANN001
    """Either refused or masked: never evaluated against the real values."""
    try:
        result = dialect.enforce(sql, policy(dialect, protected={"email"}))
    except UnsafeSqlError:
        return
    assert result.masked_columns == ("n",)
    assert "LIKE" not in result.sql.upper() and "email" not in result.sql.lower().replace(MASK, "")


def test_plain_counting_of_a_protected_column_is_allowed(dialect) -> None:  # noqa: ANN001
    result = dialect.enforce("SELECT count(email), count(DISTINCT email) FROM users", policy(dialect, protected={"email"}))
    assert result.masked_columns == ()


def test_star_over_a_natural_join_with_protected_columns_is_refused(dialect) -> None:  # noqa: ANN001
    with pytest.raises(UnsafeSqlError):
        dialect.enforce("SELECT * FROM users NATURAL JOIN bookings", policy(dialect, protected={"email"}))


def test_no_protection_means_no_rewriting(dialect) -> None:  # noqa: ANN001
    sql = "SELECT email FROM users WHERE email = 'x'"
    assert dialect.enforce(sql, policy(dialect)).sql == sql


def test_ordered_means_the_outermost_query_has_an_order_by(dialect) -> None:  # noqa: ANN001
    assert dialect.is_ordered("SELECT a FROM t ORDER BY a DESC LIMIT 5")
    assert not dialect.is_ordered("SELECT a FROM t")
    assert not dialect.is_ordered("SELECT a FROM (SELECT a FROM t ORDER BY a) q")
    assert not dialect.is_ordered("DELETE FROM t")
