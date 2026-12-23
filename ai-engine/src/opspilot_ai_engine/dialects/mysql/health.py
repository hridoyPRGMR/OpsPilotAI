"""What MySQL can say about itself: sizes and indexes from information_schema, and query plans from ``EXPLAIN FORMAT=JSON``
(estimates only: the query is not run). MySQL keeps no per-table scan counters in a form this can rely on without the
performance schema, so those checks are not made and the report says so."""

import json
from typing import Any

import sqlglot
from sqlglot import exp

from opspilot_ai_engine.analysis import BIG_TABLE_ROWS, Advice, Finding, HealthReport, build_report

TABLE_FACTS_SQL = """
SELECT TABLE_NAME AS table_name, COALESCE(TABLE_ROWS, 0) AS live_rows,
       COALESCE(DATA_LENGTH, 0) + COALESCE(INDEX_LENGTH, 0) AS total_bytes
FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'
"""

INDEX_FACTS_SQL = """
SELECT TABLE_NAME AS table_name, INDEX_NAME AS index_name, MIN(NON_UNIQUE) AS non_unique,
       MIN(SEQ_IN_INDEX) AS first_seq,
       GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX SEPARATOR ',') AS columns_list
FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s
GROUP BY TABLE_NAME, INDEX_NAME
"""

FOREIGN_KEYS_SQL = """
SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name, REFERENCED_TABLE_NAME AS references_table
FROM information_schema.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL
"""


def facts(
    table_rows: list[dict[str, Any]], index_rows: list[dict[str, Any]], fk_rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    tables = [
        {"table_name": r["table_name"], "live_rows": int(r["live_rows"]), "dead_rows": 0, "seq_scans": 0,
         "idx_scans": 0, "total_bytes": int(r["total_bytes"])}
        for r in table_rows
    ]
    indexes: list[dict[str, Any]] = []
    first_columns: dict[str, set[str]] = {}
    for r in index_rows:
        primary = r["index_name"] == "PRIMARY"
        indexes.append({"table_name": r["table_name"], "index_name": "(primary key)" if primary else r["index_name"],
                        "is_unique": not int(r["non_unique"]), "is_primary": primary, "scans": 0, "bytes": 0})
        first_columns.setdefault(r["table_name"], set()).add(str(r["columns_list"]).split(",")[0].lower())
    unindexed = [
        {"table_name": r["table_name"], "column_name": r["column_name"], "references_table": r["references_table"]}
        for r in fk_rows
        if r["column_name"].lower() not in first_columns.get(r["table_name"], set())
    ]
    return tables, indexes, unindexed


def database_health(
    table_rows: list[dict[str, Any]], index_rows: list[dict[str, Any]], fk_rows: list[dict[str, Any]],
    visible: frozenset[str] | None, advice: Advice, growth: float = 1.0,
) -> HealthReport:
    tables, indexes, unindexed = facts(table_rows, index_rows, fk_rows)
    return build_report(tables, indexes, unindexed, visible, growth, advice=advice, usage_stats=False)


# ── how one particular query will run ────────────────────────────────────────


def table_aliases(sql: str) -> dict[str, str]:
    """EXPLAIN names a table by its alias in the query: map each alias (or the name itself) to the real table."""
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except sqlglot.errors.SqlglotError:
        return {}
    return {(t.alias or t.name).lower(): t.name for t in tree.find_all(exp.Table) if t.name}


def filter_columns(sql: str, columns_by_table: dict[str, set[str]]) -> dict[str, list[str]]:
    """Per table, the columns the query compares or joins on: the ones an index would help."""
    try:
        tree = sqlglot.parse_one(sql, read="mysql")
    except sqlglot.errors.SqlglotError:
        return {}
    used: list[str] = []
    for place in (*tree.find_all(exp.Where), *tree.find_all(exp.Join)):
        for column in place.find_all(exp.Column):
            if column.name not in used:
                used.append(column.name)
    return {t: [c for c in used if c.lower() in cols] for t, cols in columns_by_table.items()}


def _walk(node: Any, found: list[dict[str, Any]]) -> None:
    """Every ``table`` entry of an EXPLAIN FORMAT=JSON document, wherever it is nested (joins, subqueries, unions)."""
    if isinstance(node, dict):
        table = node.get("table")
        if isinstance(table, dict) and "table_name" in table:
            found.append(table)
        for value in node.values():
            _walk(value, found)
    elif isinstance(node, list):
        for item in node:
            _walk(item, found)


def explain_query(
    plan_json: str, row_counts: dict[str, int], visible: frozenset[str] | None, advice: Advice,
    filter_columns: dict[str, list[str]], aliases: dict[str, str] | None = None,
) -> HealthReport:
    """``plan_json`` is EXPLAIN FORMAT=JSON of a query that has passed the guard."""
    tables: list[dict[str, Any]] = []
    _walk(json.loads(plan_json), tables)
    steps: list[dict[str, Any]] = []
    findings: list[Finding] = []
    indexes: list[str] = []
    scanned: list[str] = []
    for entry in tables:
        name = (aliases or {}).get(str(entry["table_name"]).lower(), entry["table_name"])
        table = next((n for n in row_counts if n.lower() == str(name).lower()), None)
        if table is None or (visible is not None and table not in visible):
            continue  # a derived table or something the caller cannot see: not reported
        method = "SCAN" if entry.get("access_type") == "ALL" else "SEARCH"
        key = entry.get("key")
        if key and method == "SEARCH":
            indexes.append(f"`{key}`")
        estimated = int(entry.get("rows_examined_per_scan") or row_counts[table])
        steps.append({"step": f"{method} {table}", "method": method, "cost": 0, "estimated_rows": estimated,
                      "table_rows": row_counts[table], "table": table})
        if method == "SCAN":
            scanned.append(table)
    first_scan = scanned[0] if scanned else None
    for table in dict.fromkeys(scanned):
        total = row_counts[table]
        if total < BIG_TABLE_ROWS:
            continue
        cols = filter_columns.get(table, [])
        repeated = scanned.count(table) > 1 or table != first_scan
        findings.append(
            Finding(
                "high" if total >= 100_000 and (cols or repeated) else "medium",
                table,
                f"`{table}` is read in full ({total:,} rows)",
                ("It is scanned once for every row of the other side of the join. " if repeated and table != first_scan else "")
                + "No index serves this part of the query, so every row is read each time it runs.",
                advice.create_index(table, cols) if cols else "Index the columns this query filters or joins on.",
            )
        )
    bad = [f for f in findings if f.severity in ("high", "medium")]
    if not steps:
        summary = "The query does not read any table, so there is nothing to optimize."
    elif bad:
        summary = (
            f"This query has {len(bad)} performance problem{'s' if len(bad) != 1 else ''}: it reads whole tables where "
            "an index could find the rows."
        )
    else:
        using = f" Index used: {', '.join(dict.fromkeys(indexes))}." if indexes else ""
        summary = (
            f"This query's plan shows no clear problem: {len(steps)} step{'s' if len(steps) != 1 else ''}, "
            f"none of them reads a big table in full.{using} (Row counts are MySQL's estimates. The query was not run again.)"
        )
    return HealthReport(summary, findings, steps)
