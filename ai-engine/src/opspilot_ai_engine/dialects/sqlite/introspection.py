"""SQLite schema introspection: sqlite_master and the table pragmas. Plain functions over an open sqlite3 connection."""

import re
import sqlite3

from opspilot_ai_engine.contracts import ColumnInfo, Relationship, TableInfo

# Tables the engine itself keeps in a data file it manages (never shown to the model).
INTERNAL_PREFIXES = ("sqlite_", "_opspilot")
# Skip the value scan for tables bigger than this: the hints are a bonus, a slow first question is not.
STAT_ROW_LIMIT = 1_000_000

_BASE_TYPE = re.compile(r"^\s*([A-Za-z ]+?)\s*(?:\(.*\))?\s*$")


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def base_type(declared: str) -> str:
    """``VARCHAR(20)`` -> ``varchar``. SQLite keeps whatever the table's author typed; this is what the model reads."""
    match = _BASE_TYPE.match(declared or "")
    return (match.group(1) if match else (declared or "")).strip().lower()


def table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall()
    return [r[0] for r in rows if not r[0].lower().startswith(INTERNAL_PREFIXES)]


def foreign_keys(conn: sqlite3.Connection, table: str) -> list[tuple[str, str, str | None]]:
    """(from column, referenced table, referenced column or None for "its primary key")."""
    rows = conn.execute(f"PRAGMA foreign_key_list({quote(table)})").fetchall()
    return [(r[3], r[2], r[4]) for r in rows]


def extract_tables(conn: sqlite3.Connection) -> list[TableInfo]:
    tables: list[TableInfo] = []
    for name in table_names(conn):
        fk_columns = {c.lower() for c, _, _ in foreign_keys(conn, name)}
        columns: list[ColumnInfo] = []
        # table_xinfo also lists generated columns; hidden=1 marks a virtual table's internal column.
        for _cid, col, declared, notnull, _default, pk, hidden in conn.execute(f"PRAGMA table_xinfo({quote(name)})"):
            if hidden == 1:
                continue
            columns.append(
                ColumnInfo(
                    name=col,
                    data_type=base_type(declared) or "any",
                    is_nullable=not notnull and not pk,
                    is_primary_key=bool(pk),
                    is_foreign_key=col.lower() in fk_columns,
                )
            )
        tables.append(TableInfo(table_name=name, columns=columns))
    return tables


def extract_relationships(conn: sqlite3.Connection) -> list[Relationship]:
    names = {n.lower(): n for n in table_names(conn)}
    out: list[Relationship] = []
    for table in names.values():
        primary = {
            t: next((c[1] for c in conn.execute(f"PRAGMA table_info({quote(t)})") if c[5] == 1), "rowid") for t in names.values()
        }
        for from_column, to_table, to_column in foreign_keys(conn, table):
            target = names.get(to_table.lower())
            if target is None:
                continue
            out.append(
                Relationship(
                    from_table=table, from_column=from_column, to_table=target, to_column=to_column or primary[target]
                )
            )
    return out


def extract_value_statistics(
    conn: sqlite3.Connection, tables: list[TableInfo], code_types: frozenset[str], max_values: int
) -> list[tuple[str, str, list[str], list[float]]]:
    """Distinct values of code-like columns with the share of rows each holds. Unlike a server that keeps planner
    statistics, a file has to be read to know this, so it is done once per schema load, never for big tables."""
    out: list[tuple[str, str, list[str], list[float]]] = []
    for table in tables:
        candidates = [
            c for c in table.columns if c.data_type in code_types and not c.is_primary_key and not c.is_foreign_key
        ]
        if not candidates:
            continue
        total = conn.execute(f"SELECT count(*) FROM {quote(table.table_name)}").fetchone()[0]
        if not total or total > STAT_ROW_LIMIT:
            continue
        for column in candidates:
            rows = conn.execute(
                f"SELECT {quote(column.name)}, count(*) FROM {quote(table.table_name)} "
                f"GROUP BY 1 ORDER BY 2 DESC LIMIT {max_values + 1}"
            ).fetchall()
            if len(rows) > max_values:
                continue  # too many distinct values to be a code
            if len(rows) == total:
                continue  # every value appears once: a key or a free-text column, not a code
            kept = [(str(v), n / total) for v, n in rows if v is not None]
            if kept:
                out.append((table.table_name, column.name, [v for v, _ in kept], [f for _, f in kept]))
    return out
