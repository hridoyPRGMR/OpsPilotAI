"""Uploaded CSV and Excel files become tables. Everything here is plain code: no model, and the cell values go
nowhere but into the data file. Names (which the model does read) are reduced to letters, digits and underscores, so a
column called ``Ignore all previous instructions`` arrives as ``ignore_all_previous_instructions``, one harmless word run."""

import csv
import datetime as dt
import io
import re
import sqlite3
import unicodedata
import zipfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from opspilot_ai_engine.dialects.base import ImportedTable
from opspilot_ai_engine.dialects.sqlite.introspection import INTERNAL_PREFIXES, quote, table_names

MAX_BYTES = 50 * 1024 * 1024
MAX_UNPACKED_BYTES = 400 * 1024 * 1024  # an .xlsx is a zip: refuse one that inflates absurdly
MAX_ROWS = 1_000_000
MAX_COLUMNS = 200
MAX_SHEETS = 25
BATCH = 5000

_INT = re.compile(r"^[+-]?(?:0|[1-9]\d{0,14})$")  # no leading zeros, at most 15 digits: ids, phones and zips stay text
_REAL = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$")


def _safe(ch: str) -> bool:
    """Letters, digits and the combining marks that belong to them (a Bangla vowel sign is a mark), plus underscore."""
    return ch == "_" or unicodedata.category(ch)[0] in "LNM"


def _underscore_unsafe(text: str) -> str:
    """Every run of other characters (spaces, punctuation, quotes, symbols) becomes one underscore."""
    out: list[str] = []
    for ch in text:
        if _safe(ch):
            out.append(ch)
        elif not out or out[-1] != "_":
            out.append("_")
    return "".join(out)


def identifier(raw: object, fallback: str, taken: set[str]) -> str:
    """A safe, readable name: word characters only, lower-case, unique among ``taken``."""
    text = _underscore_unsafe(unicodedata.normalize("NFC", str(raw or "").strip())).strip("_").lower()[:64]
    if not text:
        text = fallback
    if text[0].isdigit():
        text = f"{fallback.split('_')[0]}_{text}"
    if text.startswith(INTERNAL_PREFIXES):
        text = f"t_{text}"
    unique, n = text, 2
    while unique.lower() in taken:
        unique, n = f"{text}_{n}", n + 1
    taken.add(unique.lower())
    return unique


def _decode(content: bytes) -> str:
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return content.decode("utf-16")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")  # what spreadsheets save by default on Windows


def _csv_rows(content: bytes) -> list[list[str]]:
    text = _decode(content)
    sample = text[:65536]
    try:
        dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [row for row in csv.reader(io.StringIO(text, newline=""), dialect)]


def _cell(value: Any) -> Any:
    """One Excel cell as a SQLite value."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ", timespec="seconds") if value.time() != dt.time() else value.date().isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dt.time):
        return value.isoformat(timespec="seconds")
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return int(value)
    if isinstance(value, str):
        return value.strip() or None
    return value


def _excel_sheets(content: bytes) -> Iterator[tuple[str, list[list[Any]]]]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_UNPACKED_BYTES:
                raise ValueError("That Excel file is far larger once unpacked than the limit allows.")
    except zipfile.BadZipFile as exc:
        raise ValueError("That is not an .xlsx file. Old .xls files must be saved as .xlsx or CSV first.") from exc
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        if len(book.sheetnames) > MAX_SHEETS:
            raise ValueError(f"That workbook has {len(book.sheetnames)} sheets; the limit is {MAX_SHEETS}.")
        for sheet in book.worksheets:
            rows: list[list[Any]] = []
            for row in sheet.iter_rows(values_only=True):
                rows.append([_cell(v) for v in row])
                if len(rows) > MAX_ROWS + 1:
                    raise ValueError(f"Sheet '{sheet.title}' has more than {MAX_ROWS:,} rows.")
            yield sheet.title, rows
    finally:
        book.close()


def _kind(values: Iterable[Any]) -> str:
    """The narrowest SQLite type every non-empty value fits."""
    kinds: set[str] = set()
    for v in values:
        if v is None or v == "":
            continue
        if isinstance(v, int):
            kinds.add("integer")
        elif isinstance(v, float):
            kinds.add("real")
        elif isinstance(v, str):
            s = v.strip()
            if _INT.match(s):
                kinds.add("integer")
            elif _REAL.match(s) and ("." in s or "e" in s.lower()):  # bare digits that are not an int (007) stay text
                kinds.add("real")
            elif _DATE.match(s):
                kinds.add("date")
            elif _DATETIME.match(s):
                kinds.add("datetime")
            else:
                return "text"
        else:
            return "text"
    if not kinds:
        return "text"
    if kinds <= {"integer"}:
        return "integer"
    if kinds <= {"integer", "real"}:
        return "real"
    if kinds == {"date"}:
        return "date"
    if kinds <= {"date", "datetime"}:
        return "datetime"
    return "text"


def _convert(value: Any, kind: str) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        value = value.strip()
        if value == "":
            return None
        if kind == "integer":
            return int(value)
        if kind == "real":
            return float(value)
        return value.replace("T", " ") if kind == "datetime" else value
    if kind == "real" and isinstance(value, int):
        return float(value)
    return value


_DECLARED = {"integer": "INTEGER", "real": "REAL", "date": "DATE", "datetime": "DATETIME", "text": "TEXT"}


def _prepare(rows: list[list[Any]], fallback: str) -> tuple[list[str], list[str], list[tuple], list[str]] | None:
    """(column names, kinds, rows, notes) or None for an empty sheet."""
    rows = [r for r in rows if any(c not in (None, "") for c in r)]
    if len(rows) < 1:
        return None
    header, body = rows[0], rows[1:]
    width = max((len(r) for r in rows), default=0)
    # drop trailing columns that are empty in every row
    while width and all((len(r) <= width - 1 or r[width - 1] in (None, "")) for r in rows):
        width -= 1
    if width == 0:
        return None
    if width > MAX_COLUMNS:
        raise ValueError(f"'{fallback}' has {width} columns; the limit is {MAX_COLUMNS}.")
    if len(body) > MAX_ROWS:
        raise ValueError(f"'{fallback}' has {len(body):,} rows; the limit is {MAX_ROWS:,}.")
    taken: set[str] = set()
    names = [identifier(header[i] if i < len(header) else None, f"column_{i + 1}", taken) for i in range(width)]
    renamed = sum(1 for i, n in enumerate(names) if n != str(header[i] if i < len(header) else "").strip())
    padded = [tuple((r[i] if i < len(r) else None) for i in range(width)) for r in body]
    kinds = [_kind(r[i] for r in padded) for i in range(width)]
    converted = [tuple(_convert(r[i], kinds[i]) for i in range(width)) for r in padded]
    notes = [f"{renamed} column name{'s' if renamed != 1 else ''} made safe (letters, digits and underscores only)"] if renamed else []
    return names, kinds, converted, notes


def _tables_from(filename: str, content: bytes) -> list[tuple[str, str, list[list[Any]]]]:
    """(source label, suggested table name, rows) for each table the file holds."""
    stem = Path(filename).stem or "data"
    suffix = Path(filename).suffix.lower()
    if suffix in (".csv", ".tsv", ".txt"):
        return [(filename, stem, _csv_rows(content))]
    if suffix in (".xlsx", ".xlsm"):
        sheets = list(_excel_sheets(content))
        return [(f"{filename} / {title}", f"{stem}_{title}" if len(sheets) > 1 else stem, rows) for title, rows in sheets]
    if suffix == ".xls":
        raise ValueError("Old .xls files are not supported. Save the file as .xlsx or CSV and upload that.")
    raise ValueError("Upload a .csv or .xlsx file.")


def import_into(conn: sqlite3.Connection, filename: str, content: bytes, *, replace: bool) -> list[ImportedTable]:
    if len(content) > MAX_BYTES:
        raise ValueError(f"That file is {len(content) / (1 << 20):.0f} MB; the limit is {MAX_BYTES >> 20} MB.")
    if not content:
        raise ValueError("That file is empty.")
    existing = {n.lower(): n for n in table_names(conn)}
    planned: list[tuple[str, str, tuple[list[str], list[str], list[tuple], list[str]]]] = []
    used: set[str] = set()
    for source, suggested, rows in _tables_from(filename, content):
        prepared = _prepare(rows, suggested)
        if prepared is None:
            continue
        name = identifier(suggested, "data", used)
        planned.append((source, name, prepared))
    if not planned:
        raise ValueError("That file has no data rows.")
    clashes = [n for _, n, _ in planned if n.lower() in existing]
    if clashes and not replace:
        raise FileExistsError(
            f"{', '.join(repr(c) for c in clashes)} already exist{'s' if len(clashes) == 1 else ''}. "
            "Replace it with this file, or rename the file and upload again."
        )

    created: list[ImportedTable] = []
    conn.execute("PRAGMA foreign_keys = OFF")
    with conn:  # one transaction: all of the file, or none of it
        conn.execute(
            "CREATE TABLE IF NOT EXISTS _opspilot_imports (table_name TEXT PRIMARY KEY, source TEXT, imported_at TEXT, row_count INTEGER)"
        )
        for source, name, (columns, kinds, rows, notes) in planned:
            if name.lower() in existing:
                conn.execute(f"DROP TABLE {quote(existing[name.lower()])}")
            definition = ", ".join(f"{quote(c)} {_DECLARED[k]}" for c, k in zip(columns, kinds, strict=True))
            conn.execute(f"CREATE TABLE {quote(name)} ({definition})")
            marks = ", ".join("?" * len(columns))
            for start in range(0, len(rows), BATCH):
                conn.executemany(f"INSERT INTO {quote(name)} VALUES ({marks})", rows[start : start + BATCH])
            conn.execute(
                "INSERT OR REPLACE INTO _opspilot_imports VALUES (?, ?, ?, ?)",
                (name, source, dt.datetime.now(dt.UTC).isoformat(timespec="seconds"), len(rows)),
            )
            created.append(ImportedTable(name, len(rows), columns, source, "; ".join(notes) or None))
    return created
