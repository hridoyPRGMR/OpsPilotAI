"""What a file database can say about itself: sizes, keys and indexes read from the file, and query plans from
``EXPLAIN QUERY PLAN``. SQLite keeps no scan or dead-row counters, so those checks are not run and the report says so."""

import re
import sqlite3
from typing import Any

import sqlglot
from sqlglot import exp

from opspilot_ai_engine.analysis import BIG_TABLE_ROWS, Advice, Finding, HealthReport, build_report
from opspilot_ai_engine.dialects.sqlite.introspection import foreign_keys, quote, table_names


def _table_bytes(conn: sqlite3.Connection, name: str) -> int:
    try:  # the dbstat virtual table is not compiled into every SQLite
        return int(conn.execute("SELECT coalesce(sum(pgsize), 0) FROM dbstat WHERE name = ?", (name,)).fetchone()[0])
    except sqlite3.DatabaseError:
        return 0


def facts(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    tables: list[dict[str, Any]] = []
    indexes: list[dict[str, Any]] = []
    unindexed: list[dict[str, Any]] = []
    imported = {
        r[0] for r in conn.execute("SELECT table_name FROM _opspilot_imports")
    } if conn.execute("SELECT 1 FROM sqlite_master WHERE name = '_opspilot_imports'").fetchone() else set()
    for name in table_names(conn):
        rows = conn.execute(f"SELECT count(*) FROM {quote(name)}").fetchone()[0]
        tables.append(
            {"table_name": name, "live_rows": rows, "dead_rows": 0, "seq_scans": 0, "idx_scans": 0,
             "total_bytes": _table_bytes(conn, name)}
        )
        info = conn.execute(f"PRAGMA table_info({quote(name)})").fetchall()
        # A rowid primary key is not listed as an index, and a table made from an uploaded file is identified by its
        # row number: neither should be reported as "no primary key".
        if any(c[5] for c in info) or name in imported:
            indexes.append({"table_name": name, "index_name": "(primary key)", "is_unique": True, "is_primary": True,
                            "scans": 0, "bytes": 0})
        first_columns: set[str] = {c[1].lower() for c in info if c[5] == 1 and sum(1 for x in info if x[5]) == 1}
        for _seq, index_name, unique, origin, _partial in conn.execute(f"PRAGMA index_list({quote(name)})"):
            cols = conn.execute(f"PRAGMA index_info({quote(index_name)})").fetchall()
            if cols:
                first_columns.add(cols[0][2].lower())
            if origin == "pk":
                indexes.append({"table_name": name, "index_name": index_name, "is_unique": True, "is_primary": True,
                                "scans": 0, "bytes": 0})
            else:
                indexes.append({"table_name": name, "index_name": index_name, "is_unique": bool(unique),
                                "is_primary": False, "scans": 0, "bytes": 0})
        for from_column, to_table, _to in foreign_keys(conn, name):
            if from_column.lower() not in first_columns:
                unindexed.append({"table_name": name, "column_name": from_column, "references_table": to_table})
    return tables, indexes, unindexed


def database_health(
    conn: sqlite3.Connection, visible: frozenset[str] | None, advice: Advice, growth: float = 1.0
) -> HealthReport:
    tables, indexes, unindexed = facts(conn)
    return build_report(tables, indexes, unindexed, visible, growth, advice=advice, usage_stats=False)


# ── how one particular query will run ────────────────────────────────────────

_SCAN = re.compile(r"^SCAN (?:TABLE )?(\S+)(?: AS (\S+))?(?: USING (COVERING )?INDEX (\S+))?", re.IGNORECASE)
_SEARCH = re.compile(r"^SEARCH (?:TABLE )?(\S+)(?: AS (\S+))?(?: USING (?:COVERING )?(?:INTEGER PRIMARY KEY|INDEX (\S+)))?", re.IGNORECASE)


def _filter_columns(sql: str, table: str, table_columns: set[str]) -> list[str]:
    """Columns of ``table`` the query compares or joins on: the ones an index would help."""
    try:
        tree = sqlglot.parse_one(sql, read="sqlite")
    except sqlglot.errors.SqlglotError:
        return []
    names: list[str] = []
    for place in (*tree.find_all(exp.Where), *tree.find_all(exp.Join)):
        for column in place.find_all(exp.Column):
            if column.name.lower() in table_columns and column.name not in names:
                names.append(column.name)
    return names


def explain_query(
    conn: sqlite3.Connection, sql: str, visible: frozenset[str] | None, advice: Advice
) -> HealthReport:
    """``sql`` has passed the guard. EXPLAIN QUERY PLAN compiles it and lists the steps; nothing is executed."""
    counts = {n: conn.execute(f"SELECT count(*) FROM {quote(n)}").fetchone()[0] for n in table_names(conn)}
    columns = {n: {c[1].lower() for c in conn.execute(f"PRAGMA table_info({quote(n)})")} for n in counts}
    plan = conn.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
    steps: list[dict[str, Any]] = []
    findings: list[Finding] = []
    indexes: list[str] = []
    scanned: list[str] = []
    for _id, _parent, _unused, detail in plan:
        for pattern, method in ((_SCAN, "SCAN"), (_SEARCH, "SEARCH")):
            match = pattern.match(detail)
            if match is None:
                continue
            table = next((n for n in counts if n.lower() == match.group(1).strip('"').lower()), None)
            if table is None or (visible is not None and table not in visible):
                break
            index = match.group(match.lastindex) if match.lastindex and method == "SEARCH" else None
            if index:
                indexes.append(f'"{index}"')
            steps.append({"step": f"{method} {table}", "method": method, "cost": 0, "estimated_rows": counts[table],
                          "table_rows": counts[table], "table": table})
            if method == "SCAN" and " USING " not in detail.upper():
                scanned.append(table)
            break
    first_scan = scanned[0] if scanned else None
    for table in dict.fromkeys(scanned):
        total = counts[table]
        if total < BIG_TABLE_ROWS:
            continue
        cols = _filter_columns(sql, table, columns[table])
        repeated = scanned.count(table) > 1 or table != first_scan
        findings.append(
            Finding(
                "high" if total >= 100_000 and (cols or repeated) else "medium",
                table,
                f'"{table}" is read in full ({total:,} rows)',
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
            f"none of them reads a big table in full.{using} (SQLite plans carry no row estimates, so this judges the "
            "table sizes, not the number of rows returned. The query was not run again.)"
        )
    return HealthReport(summary, findings, steps)
