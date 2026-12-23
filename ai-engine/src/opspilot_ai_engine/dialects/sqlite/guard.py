"""SQLite's read-only SQL guard for LLM output.

Two independent readers must agree before a query is allowed:

1. **sqlglot** parses the text into a tree. From the tree we prove it is one plain SELECT, list the tables and functions
   it uses, apply the caller's table and column policy, and rewrite protected (PII) columns to a mask.
2. **SQLite itself** then compiles the final text against an empty in-memory copy of exactly the tables the caller may
   see, with an *authorizer* that refuses everything except reading those tables' columns and calling safe functions.
   A query one parser reads differently from the other is therefore refused, and a query that names a column or
   function that does not exist comes back with SQLite's own message, which the model can use to correct itself.

No data is read by either step. This guard is the engine's first barrier; the gateway validates again and runs the query
on a read-only connection with the same kind of authorizer.
"""

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import replace

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from opspilot_ai_engine.sql_safety import MASK, GuardResult, SqlPolicy, UnsafeSqlError

# ── Function policy ───────────────────────────────────────────────────────────

# Functions that load code, touch files, or can exhaust memory with one call.
DENIED_FUNCTIONS = frozenset(
    {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer", "zeroblob", "randomblob", "sqlite_log"}
)
DENIED_PREFIXES = ("pragma_",)
# Table-valued functions that only read what they are handed.
TABLE_FUNCTIONS = frozenset({"json_each", "json_tree", "generate_series"})


def denied_function(name: str) -> bool:
    lowered = name.lower()
    return lowered in DENIED_FUNCTIONS or lowered.startswith(DENIED_PREFIXES)


# ── Tree helpers ──────────────────────────────────────────────────────────────

_FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Pragma, exp.Attach,
    exp.Detach, exp.Command, exp.Transaction, exp.Commit, exp.Rollback, exp.Set, exp.Use, exp.Analyze,
    exp.TruncateTable, exp.Grant, exp.Revoke,
)
_QUERY_ROOTS = (exp.Select, exp.SetOperation)


def _lower(name: str | None) -> str:
    return (name or "").lower()


def _with_of(node: exp.Expression) -> exp.With | None:
    return node.args.get("with_") or node.args.get("with")


def _children(node: exp.Expression) -> Iterable[exp.Expression]:
    return node.iter_expressions()


def _func_name(node: exp.Func) -> str:
    return node.name if isinstance(node, exp.Anonymous) else node.sql_name()


def _star(node: exp.Expression) -> bool:
    return isinstance(node, exp.Star) or (isinstance(node, exp.Column) and isinstance(node.this, exp.Star))


def _qualifier(node: exp.Expression) -> str | None:
    return node.table or None if isinstance(node, exp.Column) else None


def _describe(node: exp.Expression) -> str:
    return type(node).__name__.upper()


# ── The analyser ──────────────────────────────────────────────────────────────


class _Query:
    """One parsed statement: structural checks first, then (optionally) policy enforcement."""

    def __init__(self, root: exp.Expression) -> None:
        self.root = root
        self.relations: list[exp.Table] = []
        self.cte_refs: set[int] = set()  # ids of Table nodes that name a CTE, not a table
        self.selects: list[exp.Select] = []
        self.rewritten = False
        for node in root.walk():
            if isinstance(node, _FORBIDDEN_NODES):
                raise UnsafeSqlError(
                    f"Unsafe SQL blocked: {_describe(node)} is not allowed; only read-only SELECT queries are permitted."
                )
        self._check(root, frozenset())

    # -- structure ---------------------------------------------------------------------

    def _check(self, node: exp.Expression, ctes: frozenset[str]) -> None:
        if isinstance(node, (exp.Select, exp.SetOperation)):
            clause = _with_of(node)
            if clause is not None:
                ctes = self._check_with(clause, ctes)
            if isinstance(node, exp.Select):
                self.selects.append(node)
            for child in _children(node):
                if child is not clause:
                    self._check(child, ctes)
            return
        if isinstance(node, exp.Table):
            inner = node.this
            if isinstance(inner, exp.Func):  # a table-valued function, not a table
                name = _func_name(inner)
                if denied_function(name) or name.lower() not in TABLE_FUNCTIONS:
                    raise UnsafeSqlError(f"Function {name}() is not allowed in generated SQL.")
            elif _lower(node.name).startswith(DENIED_PREFIXES):  # pragma_x without () is the same function in disguise
                raise UnsafeSqlError(f"Function {node.name}() is not allowed in generated SQL.")
            elif not node.db and _lower(node.name) in ctes:
                self.cte_refs.add(id(node))
            else:
                self.relations.append(node)
        elif isinstance(node, exp.Func):
            name = _func_name(node)
            if denied_function(name):
                raise UnsafeSqlError(
                    f"Function {name}() is not allowed in generated SQL "
                    "(extension loading, file access and memory-hungry functions are blocked)."
                )
        for child in _children(node):
            self._check(child, ctes)

    def _check_with(self, clause: exp.With, ctes: frozenset[str]) -> frozenset[str]:
        visible = ctes
        recursive = bool(clause.args.get("recursive"))
        for cte in clause.expressions:
            name = _lower(cte.alias)
            # Only a RECURSIVE query may refer to itself; later CTEs see earlier ones.
            self._check(cte.this, visible | {name} if recursive else visible)
            visible = visible | {name}
        return visible

    def _all(self, kind: type[exp.Expression]) -> Iterable[exp.Expression]:
        return self.root.find_all(kind)

    # -- relations -----------------------------------------------------------------------

    def check_relations(self, policy: SqlPolicy) -> tuple[str, ...]:
        """Refuse tables outside the policy; return the canonical names of the base tables read."""
        if policy.tables is None:
            return tuple(dict.fromkeys(r.name for r in self.relations))
        canonical = {t.lower(): t for t in policy.tables}  # SQLite names are case-insensitive
        found: list[str] = []
        for rel in self.relations:
            if rel.db and _lower(rel.db) != _lower(policy.schema or "main"):
                raise UnsafeSqlError(
                    f'Schema "{rel.db}" is not available. Use only the tables listed in the schema, '
                    "without a schema prefix."
                )
            table = canonical.get(_lower(rel.name))
            if table is None:
                raise UnsafeSqlError(
                    f'Table "{rel.name}" is not available. Use ONLY the tables listed in the schema.'
                )
            found.append(table)
        for table, hidden in policy.hidden.items():
            if not hidden or table not in found:
                continue
            for node in self._all(exp.Column):
                name = _lower(node.name)
                if name in hidden:
                    raise UnsafeSqlError(
                        f'Column "{node.name}" is not available. Use only the columns listed in the schema.'
                    )
        return tuple(dict.fromkeys(found))

    # -- protected columns -----------------------------------------------------------------

    def protect(self, policy: SqlPolicy, tables: Mapping[str, tuple[str, ...]]) -> list[str]:
        """Mask protected columns in every select list; refuse any other use of them. Rewrites the tree in place."""
        canonical = {t.lower(): t for t in tables}
        needs = {
            t for t, cols in tables.items() if any(c.lower() in policy.protected for c in cols) or policy.hidden.get(t)
        }
        if not policy.protected and not needs:
            return []

        for select in self.selects:
            self._expand_stars(select, tables, canonical, needs)

        masked: list[str] = []
        for select in self.selects:
            for index, target in enumerate(list(select.expressions)):
                if self._exposes_protected(target, policy.protected):
                    masked.append(self._mask_target(select, index, target))
                    self.rewritten = True

        self._refuse_leftover_references(policy.protected)
        return masked

    def _sources(
        self, select: exp.Select, canonical: Mapping[str, str], needs: set[str]
    ) -> list[tuple[str, str | None]]:
        """(alias, base table or None) for each FROM source; None marks "cannot expand"."""
        out: list[tuple[str, str | None]] = []

        def add(item: exp.Expression) -> None:
            if isinstance(item, exp.Table) and not isinstance(item.this, exp.Func):
                alias = item.alias or item.name
                table = None if id(item) in self.cte_refs else canonical.get(_lower(item.name))
                out.append((alias, table))
            else:
                out.append((getattr(item, "alias", "") or "", None))

        source = select.args.get("from_") or select.args.get("from")
        if source is not None:
            add(source.this)
        for join in select.args.get("joins") or ():
            if join.args.get("method") == "NATURAL" or join.args.get("using"):
                if needs & self._tables_of(select, canonical):
                    raise UnsafeSqlError(
                        "Cannot safely expand * over a NATURAL/USING join when protected columns "
                        "are involved. List the columns you need explicitly."
                    )
            add(join.this)
        return out

    def _tables_of(self, select: exp.Select, canonical: Mapping[str, str]) -> set[str]:
        return {canonical[_lower(t.name)] for t in select.find_all(exp.Table) if _lower(t.name) in canonical}

    def _expand_stars(
        self, select: exp.Select, tables: Mapping[str, tuple[str, ...]], canonical: Mapping[str, str], needs: set[str]
    ) -> None:
        stars = [t for t in select.expressions if _star(t)]
        if not stars:
            return
        sources = self._sources(select, canonical, needs)
        new_targets: list[exp.Expression] = []
        for target in select.expressions:
            if not _star(target):
                new_targets.append(target)
                continue
            qualifier = _qualifier(target)
            chosen = [s for s in sources if qualifier is None or s[0].lower() == qualifier.lower()]
            touches = [s for s in chosen if s[1] in needs]
            if not touches:
                new_targets.append(target)  # star over safe tables / CTEs / subqueries: leave it
                continue
            if any(s[1] is None for s in chosen):
                raise UnsafeSqlError(
                    "Cannot safely expand * next to a subquery or CTE when protected columns are "
                    "involved. List the columns you need explicitly."
                )
            for alias, table in chosen:
                assert table is not None
                for column in tables[table]:
                    new_targets.append(exp.column(column, table=alias, quoted=True))
        if len(new_targets) != len(select.expressions):
            self.rewritten = True
        select.set("expressions", new_targets)

    @staticmethod
    def _exposes_protected(expr: exp.Expression, protected: frozenset[str]) -> bool:
        """True if the expression reads a protected column other than as the plain argument of count(...)."""

        def walk(node: exp.Expression) -> bool:
            if isinstance(node, exp.Select) or isinstance(node, exp.SetOperation):
                return False  # a nested query is masked on its own
            if isinstance(node, exp.Column):
                return _lower(node.name) in protected
            if isinstance(node, exp.Count):
                # count(email) / count(DISTINCT email) reveal how many, not what.
                return not _plain_count_argument(node) and any(walk(c) for c in _children(node))
            return any(walk(c) for c in _children(node))

        return walk(expr)

    @staticmethod
    def _mask_target(select: exp.Select, index: int, target: exp.Expression) -> str:
        inner = target.this if isinstance(target, exp.Alias) else target
        name = target.alias if isinstance(target, exp.Alias) else ""
        if not name:
            if isinstance(inner, exp.Column):
                name = inner.name
            elif isinstance(inner, exp.Func):
                name = _func_name(inner).lower()
        name = name or "masked"
        select.expressions[index] = exp.alias_(exp.Literal.string(MASK), name, quoted=True)
        select.set("expressions", select.expressions)
        return name

    def _refuse_leftover_references(self, protected: frozenset[str]) -> None:
        """After masking, a protected column may only be the plain argument of count(...) or a GROUP BY item."""
        allowed: set[int] = set()
        for select in self.selects:
            group = select.args.get("group")
            for item in (group.expressions if group else ()):
                if isinstance(item, exp.Column):
                    allowed.add(id(item))
        for call in self._all(exp.Count):
            allowed.update(id(c) for c in _plain_count_columns(call))
        for ref in self._all(exp.Column):
            if _lower(ref.name) in protected and id(ref) not in allowed:
                raise UnsafeSqlError(
                    f'Column "{ref.name}" is protected: it cannot be used to filter, join, sort or '
                    "compute values for this user. It can only be selected (it is masked), "
                    "counted or grouped."
                )


def _plain_count_columns(call: exp.Count) -> list[exp.Column]:
    """The column of ``count(col)`` / ``count(DISTINCT col)``; nothing for any other argument."""
    arg = call.this
    if isinstance(arg, exp.Distinct):
        items = list(arg.expressions)
        arg = items[0] if len(items) == 1 else None
    return [arg] if isinstance(arg, exp.Column) and not isinstance(arg.this, exp.Star) else []


def _plain_count_argument(call: exp.Count) -> bool:
    return bool(_plain_count_columns(call)) or isinstance(call.this, exp.Star)


# ── SQLite as the second reader ───────────────────────────────────────────────

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def authorizer_for(tables: Mapping[str, Iterable[str]] | None):  # noqa: ANN201
    """An sqlite3 authorizer that allows reading the given tables' columns and calling safe functions, nothing else."""
    columns = None if tables is None else {t.lower(): {c.lower() for c in cols} for t, cols in tables.items()}

    def authorize(action: int, arg1: str | None, arg2: str | None, _db: str | None, _source: str | None) -> int:
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if denied_function(arg2 or "") else sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if columns is None:
                return sqlite3.SQLITE_OK
            allowed = columns.get(_lower(arg1))
            # An empty column name is how SQLite reports count(*) reading a table's rows.
            if allowed is not None and (not arg2 or _lower(arg2) in allowed):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _compile_check(sql: str, tables: Mapping[str, tuple[str, ...]]) -> None:
    """Let SQLite itself read the final text against an empty schema of what the caller may see."""
    conn = sqlite3.connect(":memory:")
    try:
        for table, columns in tables.items():
            conn.execute(f"CREATE TABLE {_quote(table)} ({', '.join(_quote(c) for c in columns) or 'x'})")
        if hasattr(conn, "setconfig"):  # Python 3.12+: a double-quoted name that is not a column is an error, not a string
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DML, False)
            conn.setconfig(sqlite3.SQLITE_DBCONFIG_DQS_DDL, False)
        conn.set_authorizer(authorizer_for(tables))
        try:
            conn.execute("EXPLAIN " + sql)  # compiles; reads no data
        except sqlite3.DatabaseError as exc:
            message = str(exc)
            if "not authorized" in message or "prohibited" in message:
                raise UnsafeSqlError(
                    "Unsafe SQL blocked: SQLite refused this query (it reads something the caller may not read, "
                    "or does something other than reading)."
                ) from exc
            raise UnsafeSqlError(f"SQL error: {message}") from exc
    finally:
        conn.close()


# ── Public API ────────────────────────────────────────────────────────────────


def _parse(sql: str) -> _Query:
    query = sql.strip()
    if not query:
        raise UnsafeSqlError("SQL query is empty.")
    try:
        statements = [s for s in sqlglot.parse(query, read="sqlite") if s is not None]
    except SqlglotError as exc:
        raise UnsafeSqlError(f"SQL syntax error: {str(exc).splitlines()[0]}") from exc
    if not statements:
        raise UnsafeSqlError("SQL query is empty.")
    if len(statements) > 1:
        raise UnsafeSqlError("Only a single SQL statement is allowed.")
    root = statements[0]
    if not isinstance(root, _QUERY_ROOTS):
        kind = _describe(root)
        raise UnsafeSqlError(
            f"Unsafe SQL blocked: {kind} is not allowed; only read-only SELECT queries "
            "are permitted. Query must start with SELECT or WITH."
        )
    return _Query(root)


def _clean(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


def assert_read_only(sql: str) -> str:
    """Return the query (trailing semicolon removed) or raise UnsafeSqlError. Structural checks only."""
    cleaned = _clean(sql)
    _parse(cleaned)
    return cleaned


def is_ordered(sql: str) -> bool:
    try:
        return bool(_parse(_clean(sql)).root.args.get("order"))
    except UnsafeSqlError:
        return False


def enforce(sql: str, policy: SqlPolicy) -> GuardResult:
    """Run every check and apply the policy. May return rewritten SQL (masked columns)."""
    policy = replace(policy, schema="main" if policy.schema is not None else None)
    cleaned = _clean(sql)
    query = _parse(cleaned)
    relations = query.check_relations(policy)
    masked: list[str] = []
    if policy.tables is not None:
        masked = query.protect(policy, policy.tables)
    final = query.root.sql(dialect="sqlite") if query.rewritten else cleaned
    if policy.tables is not None:
        _compile_check(final, policy.tables)
    return GuardResult(sql=final, relations=relations, masked_columns=tuple(dict.fromkeys(masked)))
