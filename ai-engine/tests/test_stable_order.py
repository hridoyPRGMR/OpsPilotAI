import pytest

from opspilot_ai_engine.dialects.stable_order import stable_order

RANK = 'SELECT r."Name", count(*) AS n FROM "Rooms" r GROUP BY r."Id", r."Name" ORDER BY n DESC'


@pytest.mark.parametrize("page", [" LIMIT 50", " LIMIT 50 OFFSET 50;", " OFFSET 50 LIMIT 50", " OFFSET 50 ROWS FETCH NEXT 50 ROWS ONLY"])
def test_a_page_of_a_grouped_ranking_ends_its_order_with_the_group_keys(page: str) -> None:
    assert stable_order(RANK + page, "postgres") == RANK + ', r."Id", r."Name"' + page


@pytest.mark.parametrize(
    "sql",
    [
        RANK + " FETCH FIRST 1 ROWS WITH TIES",  # a second key would cut the tied rows to one
        RANK,  # not paged
        'SELECT "Name" FROM "Rooms" ORDER BY "Price" LIMIT 5',  # no key known to be unique
        "SELECT a, count(*) FROM t GROUP BY a LIMIT 5",
        "not sql at all LIMIT 5",
    ],
)
def test_anything_else_is_left_alone(sql: str) -> None:
    assert stable_order(sql, "postgres") == sql


def test_a_top_n_written_with_ties_becomes_exactly_n_but_the_single_leader_keeps_its_ties() -> None:
    assert stable_order(RANK + " FETCH FIRST 50 ROWS WITH TIES", "postgres") == RANK + ', r."Id", r."Name" FETCH FIRST 50 ROWS ONLY'
    plain = 'SELECT "Name" FROM "Rooms" ORDER BY "Price" FETCH FIRST 5 ROWS WITH TIES'
    assert stable_order(plain, "postgres") == plain


def test_keys_already_in_the_order_are_not_repeated() -> None:
    sql = "SELECT a, count(*) AS n FROM t GROUP BY a ORDER BY a LIMIT 5"
    assert stable_order(sql, "postgres") == sql
