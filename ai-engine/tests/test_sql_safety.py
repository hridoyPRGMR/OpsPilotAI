import pytest

from opspilot_ai_engine.dialects.postgres.guard import assert_read_only, is_ordered
from opspilot_ai_engine.sql_safety import UnsafeSqlError, normalize_sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM film LIMIT 5",
        "select title from film where last_update > now() limit 5;",
        "WITH t AS (SELECT 1 AS x) SELECT x FROM t LIMIT 1",
        "SELECT created_at, deleted_flag FROM orders LIMIT 5",
    ],
)
def test_allows_read_only(sql: str) -> None:
    assert assert_read_only(sql)


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("", "empty"),
        ("DELETE FROM film", "DELETE"),
        ("EXPLAIN SELECT 1", "SELECT or WITH"),
        ("SELECT 1; DROP TABLE film", "single SQL statement"),
        ("WITH d AS (DELETE FROM film RETURNING *) SELECT * FROM d", "DELETE"),
        ("SELECT pg_sleep(1) FROM film FOR UPDATE", "UPDATE"),
        ("SELECT 1 INTO TEMP x; COPY x TO '/tmp/x'", "single SQL statement"),
    ],
)
def test_blocks_unsafe(sql: str, message: str) -> None:
    with pytest.raises(UnsafeSqlError, match=message):
        assert_read_only(sql)


def test_normalize_collapses_whitespace() -> None:
    assert normalize_sql("```\nSELECT\t1\r\n```") == "SELECT 1"


def test_is_ordered_looks_at_the_outermost_query_only() -> None:
    assert is_ordered('SELECT a FROM t ORDER BY a DESC LIMIT 5')
    assert not is_ordered('SELECT a FROM t')
    assert not is_ordered('SELECT a FROM (SELECT a FROM t ORDER BY a) q')
    assert not is_ordered('DELETE FROM t')
