"""What the engine may show and explain: table/column visibility plus curated notes.

* ``ALLOWED_TABLES`` / ``HIDDEN_COLUMNS``: everything else is never introspected, embedded,
  retrieved, shown to the model, or accepted in generated SQL.
* A *schema notes* JSON file adds business meaning the database does not carry (table and
  column descriptions, a glossary of terms). It is the cheapest accuracy gain available.
* ``PII_COLUMNS`` patterns are resolved per request by the SQL guard (see sql_safety).

Notes file format (all keys optional)::

    {
      "tables": {
        "Bookings": {
          "description": "One row per reservation. Cancelled ones have Status = 'Cancelled'.",
          "columns": {"Total": "Gross amount in USD, before refunds."},
          "hidden_columns": ["InternalNote"]
        }
      },
      "glossary": {"revenue": "Sum of Bookings.Total where Status = 'Paid'."}
    }
"""

import fnmatch
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from opspilot_ai_engine.contracts import Relationship, TableInfo

log = logging.getLogger(__name__)

# Columns whose values are personal or secret. Matched case-insensitively against column names
# (glob patterns; "table.column" limits a pattern to one table).
DEFAULT_PII_COLUMNS = (
    "*email*,*phone*,*mobile*,*password*,*passwd*,*secret*,*ssn*,*national_id*,*nationalid*,"
    "*passport*,*card_number*,*cardnumber*,*credit_card*,*creditcard*,*cvv*,*iban*,"
    "*api_key*,*apikey*,*token*"
)


# Columns that hold secrets (password hashes, tokens, keys, card data). Unlike personal data, which a privileged client
# may see, these are hidden from everyone: never shown to the model, refused in SQL, absent from every result.
DEFAULT_SECRET_COLUMNS = (
    "*password*,*passwd*,*secret*,*token*,*api_key*,*apikey*,*cvv*,*card_number*,*cardnumber*,*credit_card*,*creditcard*"
)


def split_csv(value: str | None) -> list[str]:
    return [part.strip() for part in (value or "").split(",") if part.strip()]


@dataclass(frozen=True)
class SchemaNotes:
    tables: Mapping[str, str] = field(default_factory=dict)
    columns: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    hidden_columns: Mapping[str, frozenset[str]] = field(default_factory=dict)
    glossary: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | None) -> "SchemaNotes":
        if not path:
            return cls()
        file = Path(path)
        if not file.is_file():
            raise ValueError(f"SCHEMA_NOTES_FILE not found: {path}")
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"SCHEMA_NOTES_FILE is not valid JSON: {exc}") from exc
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: Mapping) -> "SchemaNotes":
        tables: dict[str, str] = {}
        columns: dict[str, dict[str, str]] = {}
        hidden: dict[str, frozenset[str]] = {}
        for table, spec in (raw.get("tables") or {}).items():
            if spec.get("description"):
                tables[table] = str(spec["description"]).strip()
            if spec.get("columns"):
                columns[table] = {c: str(d).strip() for c, d in spec["columns"].items()}
            if spec.get("hidden_columns"):
                hidden[table] = frozenset(str(c).lower() for c in spec["hidden_columns"])
        glossary = {str(k): str(v).strip() for k, v in (raw.get("glossary") or {}).items()}
        return cls(tables, columns, hidden, glossary)

    def glossary_text(self) -> str:
        return "\n".join(f"- {term}: {meaning}" for term, meaning in self.glossary.items())


@dataclass(frozen=True)
class SchemaVisibility:
    """Applies the allowlist, hidden columns and notes to a freshly introspected schema."""

    allowed_tables: frozenset[str] | None = None
    hidden: Mapping[str, frozenset[str]] = field(default_factory=dict)
    notes: SchemaNotes = field(default_factory=SchemaNotes)
    # Glob patterns of secret columns (see DEFAULT_SECRET_COLUMNS); resolved against the real columns by apply().
    secrets: tuple[str, ...] = ()
    resolved_secrets: dict[str, frozenset[str]] = field(default_factory=dict, compare=False)

    @classmethod
    def build(
        cls,
        allowed_tables: Iterable[str],
        hidden_columns: Iterable[str],
        notes: SchemaNotes,
        secret_columns: Iterable[str] = (),
    ) -> "SchemaVisibility":
        allowed = frozenset(allowed_tables)
        hidden: dict[str, set[str]] = {t: set(c) for t, c in notes.hidden_columns.items()}
        for entry in hidden_columns:
            table, dot, column = entry.rpartition(".")
            if not dot or not table or not column:
                raise ValueError(f"HIDDEN_COLUMNS entries must look like Table.Column: '{entry}'")
            hidden.setdefault(table, set()).add(column.lower())
        return cls(allowed or None, {t: frozenset(c) for t, c in hidden.items()}, notes, tuple(secret_columns))

    def apply(
        self, tables: list[TableInfo], relationships: list[Relationship]
    ) -> tuple[list[TableInfo], list[Relationship]]:
        known = {t.table_name for t in tables}
        if self.allowed_tables is not None:
            missing = sorted(self.allowed_tables - known)
            if missing:
                log.warning("ALLOWED_TABLES lists tables that do not exist: %s", ", ".join(missing))

        visible: list[TableInfo] = []
        for table in tables:
            if self.allowed_tables is not None and table.table_name not in self.allowed_tables:
                continue
            secret = frozenset(
                c.name.lower()
                for c in table.columns
                if any(fnmatch.fnmatchcase(c.name.lower(), p.lower()) for p in self.secrets)
            )
            if secret:
                self.resolved_secrets[table.table_name] = secret
            hidden = self.hidden.get(table.table_name, frozenset()) | secret
            column_notes = self.notes.columns.get(table.table_name, {})
            columns = [
                col.model_copy(update={"description": column_notes.get(col.name, col.description)})
                for col in table.columns
                if col.name.lower() not in hidden
            ]
            description = self.notes.tables.get(table.table_name, table.description)
            visible.append(
                table.model_copy(update={"columns": columns, "description": description})
            )

        names = {t.table_name: {c.name for c in t.columns} for t in visible}
        kept = [
            r
            for r in relationships
            if r.from_column in names.get(r.from_table, ())
            and r.to_column in names.get(r.to_table, ())
        ]
        return visible, kept

    def hidden_for(self, tables: Iterable[str]) -> dict[str, frozenset[str]]:
        out: dict[str, frozenset[str]] = {}
        for t in tables:
            merged = self.hidden.get(t, frozenset()) | self.resolved_secrets.get(t, frozenset())
            if merged:
                out[t] = merged
        return out
