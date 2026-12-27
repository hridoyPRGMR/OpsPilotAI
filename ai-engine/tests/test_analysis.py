"""Database health findings: every rule, over plain catalog rows (no database needed)."""

from opspilot_ai_engine.analysis import build_report
from opspilot_ai_engine.dialects.postgres import PostgresDialect
from opspilot_ai_engine.dialects.postgres.plan import analyze_plan

ADVICE = PostgresDialect.advice


def table(name, live=50_000, dead=0, seq=0, idx=0, size=50 << 20):
    return {"table_name": name, "live_rows": live, "dead_rows": dead, "seq_scans": seq, "idx_scans": idx, "total_bytes": size}


def index(table_name, name, *, primary=False, unique=False, scans=10, size=1 << 10):
    return {"table_name": table_name, "index_name": name, "is_primary": primary, "is_unique": unique, "scans": scans, "bytes": size}


PK = [index("Bookings", "bookings_pkey", primary=True), index("Users", "users_pkey", primary=True)]


def titles(report):
    return [f.title for f in report.findings]


def test_a_foreign_key_without_an_index_on_a_big_table_is_high() -> None:
    fk = [{"table_name": "Bookings", "column_name": "UserId", "references_table": "Users"}]
    report = build_report([table("Bookings"), table("Users", live=10)], PK, fk, None, advice=ADVICE)
    finding = report.findings[0]
    assert finding.severity == "high" and finding.table == "Bookings"
    assert finding.suggestion == 'CREATE INDEX ON "Bookings" ("UserId");'
    assert "50,000 rows" in finding.detail


def test_the_same_gap_on_a_tiny_table_is_only_low() -> None:
    fk = [{"table_name": "Bookings", "column_name": "UserId", "references_table": "Users"}]
    report = build_report([table("Bookings", live=40), table("Users", live=10)], PK, fk, None, advice=ADVICE)
    assert report.findings[0].severity == "low"


def test_mostly_full_scans_dead_rows_and_unused_indexes_are_reported() -> None:
    tables = [table("Bookings", live=80_000, dead=30_000, seq=5_000, idx=10), table("Users", live=5)]
    indexes = [*PK, index("Bookings", "ix_old", scans=0, size=5 << 20)]
    report = build_report(tables, indexes, [], None, advice=ADVICE)
    got = titles(report)
    assert any("mostly read by full scans" in t for t in got)
    assert any("dead rows" in t for t in got)
    assert any('"ix_old" was never used' in t for t in got)


def test_a_healthy_database_says_so() -> None:
    report = build_report([table("Bookings", live=100, seq=1, idx=500), table("Users", live=10, seq=1, idx=50)], PK, [], None, advice=ADVICE)
    assert "no problems in" in report.summary and "is this search optimized" in report.summary
    assert report.findings == []


def test_a_table_without_a_primary_key_is_flagged() -> None:
    report = build_report([table("Log", live=10, seq=1, idx=1)], [], [], None, advice=ADVICE)
    assert any("no primary key" in t for t in titles(report))


def test_only_the_callers_tables_are_reported() -> None:
    fk = [{"table_name": "Bookings", "column_name": "UserId", "references_table": "Users"}]
    report = build_report([table("Bookings"), table("Users", live=10)], PK, fk, frozenset({"Users"}), advice=ADVICE)
    assert all(f.table != "Bookings" for f in report.findings)
    assert [r["table"] for r in report.tables] == ["Users"]


def test_empty_statistics_are_called_out_instead_of_pretending_all_is_well() -> None:
    report = build_report([table("Bookings", live=100), table("Users", live=10)], PK, [], None, advice=ADVICE)
    assert any(f.severity == "info" and "statistics are empty" in f.title for f in report.findings)


def test_tables_are_sorted_largest_first_for_the_chart() -> None:
    report = build_report([table("A", size=1 << 20), table("B", size=9 << 20)], [*PK], [], None, advice=ADVICE)
    assert [r["table"] for r in report.tables] == ["B", "A"]
    assert report.tables[0]["size_mb"] == 9.0


def seq(rel, filt, rows):
    return {"Node Type": "Seq Scan", "Relation Name": rel, "Filter": filt, "Plan Rows": rows, "Total Cost": 4200.0}


def test_a_filter_that_reads_the_whole_big_table_gets_an_index_suggestion() -> None:
    plan = {"Node Type": "Nested Loop", "Total Cost": 5000.0, "Plans": [
        {"Node Type": "Index Scan", "Relation Name": "Users", "Index Name": "users_pkey", "Plan Rows": 5, "Total Cost": 8.0},
        seq("Bookings", '("RoomId" = \'a\'::uuid)', 12)]}
    report = analyze_plan(plan, {"Bookings": 400_000, "Users": 30_000}, None, ADVICE.create_index)
    top = report.findings[0]
    assert top.severity == "high" and top.table == "Bookings"
    assert top.suggestion == 'CREATE INDEX ON "Bookings" ("RoomId");'
    assert "performance problem" in report.summary


def test_an_indexed_plan_is_called_efficient_and_says_it_is_an_estimate() -> None:
    plan = {"Node Type": "Index Scan", "Relation Name": "Users", "Index Name": "users_pkey", "Plan Rows": 1, "Total Cost": 8.3}
    report = analyze_plan(plan, {"Users": 400_000}, None, ADVICE.create_index)
    assert report.findings == []
    assert "no clear problem" in report.summary and '"users_pkey"' in report.summary and "not run again" in report.summary


def test_a_repeated_full_scan_inside_a_nested_loop_is_high() -> None:
    plan = {"Node Type": "Nested Loop", "Total Cost": 9e6, "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "Rooms", "Plan Rows": 500, "Total Cost": 10.0},
        seq("Bookings", None, 100)]}
    report = analyze_plan(plan, {"Bookings": 200_000, "Rooms": 500}, None, ADVICE.create_index)
    assert any(f.severity == "high" and "again for every row" in f.title for f in report.findings)


def test_a_growth_question_projects_sizes_and_says_it_is_a_projection() -> None:
    tables = [
        {"table_name": "Bookings", "live_rows": 400_000, "dead_rows": 0, "seq_scans": 5, "idx_scans": 900, "total_bytes": 120_000_000},
        {"table_name": "Rooms", "live_rows": 15_000, "dead_rows": 0, "seq_scans": 0, "idx_scans": 10, "total_bytes": 3_300_000},
    ]
    report = build_report(tables, [{"table_name": t["table_name"], "index_name": "pk", "is_primary": True, "is_unique": True, "scans": 5, "bytes": 1} for t in tables], [], None, growth=10, advice=ADVICE)
    assert "At 10x the data, Bookings would grow" in report.summary and "1 table would pass 1 GB (Bookings)" in report.summary
    assert "projection" in report.summary and "not a load test" in report.summary
    assert report.tables[0]["rows_at_10x"] == 4_000_000 and report.tables[0]["size_mb_at_10x"] > 1000


def test_a_column_wrapped_in_a_function_gets_no_plain_index_advice() -> None:
    from opspilot_ai_engine.dialects.postgres.plan import _split_filter

    for text in (
        """(EXTRACT(year FROM "CheckIn") = '2025'::numeric)""",
        """(date_trunc('month'::text, "CheckIn") = '2025-12-01 00:00:00'::timestamp without time zone)""",
        """(("CheckIn")::date = '2025-12-01'::date)""",
        """(lower(("CheckIn")::text) = 'x'::text)""",
    ):
        assert _split_filter(text) == ([], "CheckIn"), text
    assert _split_filter("""((EXTRACT(year FROM "CheckIn") = '2025'::numeric) AND ("UserId" = 5))""") == (
        ["UserId"],
        "CheckIn",
    )
    assert _split_filter("""(("Name")::text = 'x'::text)""") == (["Name"], "")  # a text cast still uses the index
