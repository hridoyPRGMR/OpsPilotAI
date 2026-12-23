"""The parser-based guard: read-only proof, function policy, table policy, PII masking."""

import pytest

from opspilot_ai_engine.dialects.postgres.guard import assert_read_only, denied_function, enforce
from opspilot_ai_engine.sql_safety import MASK, SqlPolicy, UnsafeSqlError, protected_column_names

TABLES = {
    "Users": ("Id", "Name", "Email", "Phone"),
    "Bookings": ("Id", "UserId", "RoomId", "Total"),
    "Rooms": ("Id", "Number"),
}
PROTECTED = protected_column_names(["*email*", "*phone*"], TABLES)
OPEN = SqlPolicy(tables=TABLES, schema="public")
PII = SqlPolicy(tables=TABLES, schema="public", protected=PROTECTED)


# ── Structure ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM film WHERE status = 'delete' LIMIT 5",  # keywords inside values are data
        'SELECT "Set", "Execute" FROM t LIMIT 1',  # ...and inside quoted identifiers
        "SELECT created_at, deleted_flag FROM orders LIMIT 5",
        "SELECT 'a;b' AS x",  # a semicolon inside a literal is not a second statement
        "WITH a AS (SELECT 1 AS x), b AS (SELECT x FROM a) SELECT * FROM b",
        "SELECT x FROM generate_series(1, 3) AS x",
        "SELECT count(*) FILTER (WHERE a > 1) FROM t",
        "SELECT a FROM t UNION ALL SELECT b FROM u",
        "SELECT lower(name), now(), pg_size_pretty(pg_database_size(current_database())) FROM t",
        "VALUES (1), (2)",
    ],
)
def test_allows_read_only(sql: str) -> None:
    assert assert_read_only(sql)


@pytest.mark.parametrize(
    ("sql", "message"),
    [
        ("", "empty"),
        ("   ;  ", "empty"),
        ("SELECT FROM WHERE", "syntax error"),
        ("DELETE FROM film", "DELETE"),
        ("UPDATE film SET a = 1", "UPDATE"),
        ("INSERT INTO film VALUES (1)", "INSERT"),
        ("DROP TABLE film", "DROP"),
        ("TRUNCATE film", "TRUNCATE"),
        ("COPY film TO '/tmp/x'", "COPY"),
        ("SET statement_timeout = 0", "SET"),
        ("CALL do_things()", "CALL"),
        ("DO $$ BEGIN PERFORM 1; END $$", "DO"),
        ("EXPLAIN SELECT 1", "SELECT or WITH"),
        ("SELECT 1; DROP TABLE film", "single SQL statement"),
        ("WITH d AS (DELETE FROM film RETURNING *) SELECT * FROM d", "DELETE"),
        ("WITH u AS (UPDATE film SET a = 1 RETURNING *) SELECT * FROM u", "UPDATE"),
        ("SELECT * FROM (WITH d AS (DELETE FROM f RETURNING 1) SELECT * FROM d) s", "DELETE"),
        ("SELECT pg_sleep(1) FROM film FOR UPDATE", "FOR UPDATE"),
        ("SELECT * FROM film FOR SHARE", "FOR UPDATE/SHARE"),
        ("SELECT * INTO newtable FROM film", "INTO"),
        ("SELECT 1 INTO TEMP x; COPY x TO '/tmp/x'", "single SQL statement"),
    ],
)
def test_blocks_unsafe(sql: str, message: str) -> None:
    with pytest.raises(UnsafeSqlError, match=message):
        assert_read_only(sql)


# ── Functions ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT pg_read_file('/etc/passwd')",
        "SELECT pg_catalog.pg_read_file('/etc/passwd')",
        "SELECT \"pg_read_file\"('/etc/passwd')",
        "SELECT PG_READ_BINARY_FILE('/x')",
        "SELECT pg_ls_dir('/')",
        "SELECT pg_stat_file('/etc/passwd')",
        "SELECT pg_sleep(60)",
        "SELECT pg_terminate_backend(1)",
        "SELECT pg_advisory_lock(1)",
        "SELECT pg_reload_conf()",
        "SELECT lo_import('/etc/passwd')",
        "SELECT lo_get(1234)",
        "SELECT * FROM dblink('host=x', 'select 1') AS t(a int)",
        "SELECT query_to_xml('select * from users', true, false, '')",
        "SELECT database_to_xml(true, false, '')",
        "SELECT table_to_xml('users', true, false, '')",
        "SELECT set_config('statement_timeout', '0', false)",
        "SELECT current_setting('data_directory')",
        "SELECT nextval('s')",
        "SELECT * FROM ts_stat('select to_tsvector(a) from t')",
        "SELECT (SELECT pg_read_file('/x'))",
        "SELECT a FROM t WHERE a IN (SELECT pg_sleep(1)::text)",
        "SELECT x FROM pg_ls_dir('/') AS x",
    ],
)
def test_blocks_dangerous_functions(sql: str) -> None:
    with pytest.raises(UnsafeSqlError, match=r"not allowed"):
        assert_read_only(sql)


def test_denied_function_rules() -> None:
    assert denied_function("pg_read_file") and denied_function("PG_SLEEP")
    assert denied_function("lo_import") and denied_function("query_to_xml")
    assert not denied_function("lower") and not denied_function("count")
    assert not denied_function("pg_typeof") and not denied_function("pg_size_pretty")


# ── Table policy ──────────────────────────────────────────────────────────────


def test_known_tables_pass_and_are_reported() -> None:
    result = enforce('SELECT * FROM "Bookings" b JOIN "Rooms" r ON r."Id" = b."RoomId"', OPEN)
    assert result.relations == ("Bookings", "Rooms")
    assert result.masked_columns == ()
    assert result.sql == 'SELECT * FROM "Bookings" b JOIN "Rooms" r ON r."Id" = b."RoomId"'


def test_unquoted_mixed_case_table_gets_a_helpful_error() -> None:
    with pytest.raises(UnsafeSqlError, match='the table is named "Bookings"'):
        enforce("SELECT * FROM bookings", OPEN)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM pg_authid",
        "SELECT * FROM pg_catalog.pg_authid",
        "SELECT * FROM information_schema.tables",
        'SELECT * FROM "Secrets"',
        'SELECT * FROM "Users" u, "Secrets" s',
        'SELECT (SELECT count(*) FROM "Secrets")',
        'SELECT * FROM "Users" WHERE "Id" IN (SELECT "Id" FROM "Secrets")',
        "TABLE pg_shadow",
        'SELECT * FROM other_schema."Users"',
    ],
)
def test_blocks_tables_outside_the_policy(sql: str) -> None:
    with pytest.raises(UnsafeSqlError, match="not available|does not exist"):
        enforce(sql, OPEN)


def test_cte_names_do_not_shadow_real_tables_outside_their_scope() -> None:
    # "Secrets" is only a CTE inside the subquery; the outer reference is the real table.
    sql = 'SELECT * FROM (WITH "Secrets" AS (SELECT 1) SELECT * FROM "Secrets") s, "Secrets"'
    with pytest.raises(UnsafeSqlError, match="not available"):
        enforce(sql, OPEN)


def test_a_cte_may_use_any_name_inside_its_scope() -> None:
    result = enforce("WITH pg_authid AS (SELECT 1 AS x) SELECT x FROM pg_authid", OPEN)
    assert result.relations == ()


def test_recursive_cte_may_reference_itself() -> None:
    sql = "WITH RECURSIVE n AS (SELECT 1 AS i UNION ALL SELECT i + 1 FROM n WHERE i < 3) SELECT i FROM n"
    assert enforce(sql, OPEN).relations == ()


def test_only_a_recursive_cte_sees_itself() -> None:
    with pytest.raises(UnsafeSqlError, match="not available"):
        enforce('WITH "Users" AS (SELECT * FROM "Users") SELECT 1', SqlPolicy(tables={"Rooms": ()}))


def test_schema_prefix_is_allowed_only_for_the_configured_schema() -> None:
    assert enforce('SELECT * FROM public."Rooms"', OPEN).relations == ("Rooms",)
    with pytest.raises(UnsafeSqlError, match="Schema"):
        enforce('SELECT * FROM secret."Rooms"', OPEN)


def test_per_user_table_list_hides_other_tables() -> None:
    narrow = SqlPolicy(tables={"Rooms": TABLES["Rooms"]}, schema="public")
    with pytest.raises(UnsafeSqlError, match="not available"):
        enforce('SELECT * FROM "Users"', narrow)


def test_hidden_columns_are_refused() -> None:
    policy = SqlPolicy(tables=TABLES, hidden={"Users": frozenset({"name"})})
    enforce('SELECT "Email" FROM "Users"', policy)
    with pytest.raises(UnsafeSqlError, match='Column "Name" is not available'):
        enforce('SELECT "Name" FROM "Users"', policy)


# ── PII masking ───────────────────────────────────────────────────────────────


def test_protected_column_names_resolve_patterns() -> None:
    assert PROTECTED == {"email", "phone"}
    assert protected_column_names(["users.name"], TABLES) == {"name"}
    assert protected_column_names(["rooms.name"], TABLES) == frozenset()
    assert protected_column_names(["  "], TABLES) == frozenset()


def test_selected_protected_column_is_masked_and_named() -> None:
    result = enforce('SELECT "Name", "Email" FROM "Users" LIMIT 5', PII)
    assert result.masked_columns == ("Email",)
    assert f"'{MASK}' AS \"Email\"" in result.sql
    assert '"Name"' in result.sql and 'FROM "Users"' in result.sql and "LIMIT 5" in result.sql


def test_aliased_protected_column_is_masked_under_its_alias() -> None:
    result = enforce('SELECT u."Email" AS contact FROM "Users" u', PII)
    assert result.masked_columns == ("contact",)
    assert f"'{MASK}' AS contact" in result.sql
    assert "Email" not in result.sql


def test_expressions_over_protected_columns_are_masked() -> None:
    result = enforce("""SELECT lower("Email"), "Email" || 'x' AS joined FROM "Users" """, PII)
    assert result.masked_columns == ("lower", "joined")
    assert "Email" not in result.sql


def test_masking_survives_a_cte_alias_hop() -> None:
    sql = 'WITH t AS (SELECT "Email" AS contact FROM "Users") SELECT contact FROM t'
    result = enforce(sql, PII)
    assert "Email" not in result.sql
    assert result.masked_columns == ("contact",)


def test_masking_survives_subqueries_and_unions() -> None:
    sql = 'SELECT x FROM (SELECT "Phone" AS x FROM "Users" UNION ALL SELECT "Phone" FROM "Users") s'
    union = enforce(sql, PII).sql
    assert 'SELECT "Phone"' not in union and "AS x" in union and union.count(f"'{MASK}'") == 2
    scalar = 'SELECT (SELECT "Email" FROM "Users" LIMIT 1) AS e'
    assert "SELECT '***' AS \"Email\"" in enforce(scalar, PII).sql


def test_star_is_expanded_and_protected_columns_masked() -> None:
    result = enforce('SELECT * FROM "Users"', PII)
    assert result.masked_columns == ("Email", "Phone")
    for column in ('"Id"', '"Name"'):
        assert column in result.sql
    assert "u" not in {"Email", "Phone"}  # sanity
    assert f"'{MASK}' AS \"Email\"" in result.sql


def test_qualified_star_and_join_star() -> None:
    result = enforce(
        'SELECT u.*, b."Total" FROM "Users" u JOIN "Bookings" b ON b."UserId" = u."Id"', PII
    )
    assert result.masked_columns == ("Email", "Phone")
    assert '"Total"' in result.sql and '"Id"' in result.sql
    assert 'u."Email"' not in result.sql


def test_star_over_tables_without_protected_columns_is_left_alone() -> None:
    sql = 'SELECT * FROM "Rooms"'
    assert enforce(sql, PII).sql == sql


def test_star_next_to_a_cte_is_refused_when_protected_tables_are_involved() -> None:
    sql = 'WITH c AS (SELECT 1 AS k) SELECT * FROM "Users", c'
    with pytest.raises(UnsafeSqlError, match="expand"):
        enforce(sql, PII)


def test_star_over_a_natural_join_is_refused() -> None:
    with pytest.raises(UnsafeSqlError, match="NATURAL/USING"):
        enforce('SELECT * FROM "Users" NATURAL JOIN "Bookings"', PII)


@pytest.mark.parametrize(
    "sql",
    [
        'SELECT u FROM "Users" u',
        'SELECT row_to_json(u) FROM "Users" u',
        'SELECT to_jsonb("Users") FROM "Users"',
        'SELECT u::text FROM "Users" u',
        'SELECT count(u.*), row_to_json(u.*) FROM "Users" u',
    ],
)
def test_whole_row_references_are_refused(sql: str) -> None:
    with pytest.raises(UnsafeSqlError, match="whole row|protected"):
        enforce(sql, PII)


@pytest.mark.parametrize(
    "sql",
    [
        """SELECT "Id" FROM "Users" WHERE "Email" = 'a@b.c'""",
        """SELECT "Id" FROM "Users" WHERE "Email" LIKE 'a%'""",
        """SELECT "Id" FROM "Users" WHERE substr("Phone", 1, 1) = '0'""",
        """SELECT "Id" FROM "Users" ORDER BY "Email" LIMIT 1""",
        """SELECT "Id" FROM "Users" GROUP BY "Id" HAVING count(*) FILTER (WHERE "Email" > 'm') > 0""",
        """SELECT "Name" FROM "Users" u JOIN "Bookings" b ON b."UserId" = u."Phone" """,
        """SELECT "Id", count(*) FROM "Users" GROUP BY "Id" HAVING max("Email") > 'm'""",
        """SELECT "Id" FROM "Users" WHERE "Id" IN (SELECT "Id" FROM "Users" WHERE "Email" = 'x')""",
        """SELECT "Id" FROM "Users" WHERE count("Email") OVER (PARTITION BY "Email") > 0""",
    ],
)
def test_protected_columns_cannot_be_used_to_probe_values(sql: str) -> None:
    with pytest.raises(UnsafeSqlError, match="protected"):
        enforce(sql, PII)


def test_counting_and_grouping_protected_columns_is_allowed() -> None:
    result = enforce('SELECT count("Email"), count(DISTINCT "Phone") FROM "Users"', PII)
    assert result.masked_columns == ()
    assert "Email" in result.sql
    grouped = enforce(
        'SELECT "Email", count(*) AS n FROM "Users" GROUP BY "Email" HAVING count(*) > 1', PII
    )
    assert grouped.masked_columns == ("Email",)
    assert f"'{MASK}' AS \"Email\"" in grouped.sql
    assert 'GROUP BY "Email"' in grouped.sql


def test_no_protection_without_protected_columns() -> None:
    sql = 'SELECT "Email" FROM "Users" WHERE "Email" = \'x\''
    assert enforce(sql, OPEN).sql == sql


def test_a_count_with_a_probing_filter_is_masked_not_trusted() -> None:
    sql = """SELECT count(*) FILTER (WHERE "Email" LIKE 'a%') AS n FROM "Users" """
    result = enforce(sql, PII)
    assert result.masked_columns == ("n",)
    assert "Email" not in result.sql


@pytest.mark.parametrize(
    "sql",
    [
        """SELECT count(CASE WHEN "Email" LIKE 'a%' THEN 1 END) AS n FROM "Users" """,
        """SELECT count(lower("Email")) AS n FROM "Users" """,
        """SELECT count("Email" || 'x') AS n FROM "Users" """,
    ],
)
def test_a_count_over_an_expression_of_a_protected_column_is_masked_not_trusted(sql: str) -> None:
    """count(col) only says how many; count(CASE WHEN col LIKE 'a%' ...) says which, one letter at a time."""
    result = enforce(sql, PII)
    assert result.masked_columns == ("n",)
    assert "Email" not in result.sql
