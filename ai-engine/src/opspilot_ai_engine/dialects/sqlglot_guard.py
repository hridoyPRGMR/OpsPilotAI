"""The part of the SQL guard that every dialect built on the sqlglot parser shares (SQLite, MySQL, SQL Server).

A dialect describes itself with :class:`Rules` (which functions are dangerous, how names are compared, which comments the
server reads differently from the parser) and gets back one guard that proves, from the parse tree and not from keyword
guessing, that a query is:

* exactly one statement, and it is a plain SELECT (no DML or DDL anywhere, including inside CTEs; no ``SELECT INTO``, no
  locking read, no session variable);
* free of dangerous function calls (file access, sleeping, locks, external data sources);
* only reading tables the caller may see, with the caller's hidden columns unused;
* masking protected (personal) columns in every select list and refusing every other use of them.

A dialect may add a *second reader* that does not trust the tree (SQLite compiles the query itself); the gateway's own
lexical validator is a second reader for all of them. No data is read by this module.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from opspilot_ai_engine.sql_safety import MASK, GuardResult, SqlPolicy, UnsafeSqlError

# Statements and clauses that are never a plain read. (Node classes this sqlglot version lacks are skipped.)
_FORBIDDEN_NAMES = (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "Pragma", "Attach", "Detach", "Command",
    "Transaction", "Commit", "Rollback", "Set", "Use", "Analyze", "TruncateTable", "Grant", "Revoke", "Execute",
    "Kill", "Copy", "Declare", "Into", "Lock", "Parameter", "SessionParameter",
)
FORBIDDEN_NODES = tuple(getattr(exp, name) for name in _FORBIDDEN_NAMES if hasattr(exp, name))
_QUERY_ROOTS = (exp.Select, exp.SetOperation)


@dataclass(frozen=True)
class Rules:
    """What differs between databases for a parser-tree guard."""

    read: str  # the sqlglot dialect that reads the text and writes the rewritten query
    default_schema: str | None
    denied_function: Callable[[str], bool]
    # Table-valued functions that only read what they are handed (json_each, generate_series ...). Any other is refused.
    table_functions: frozenset[str] = frozenset()
    # A table name starting with one of these is a function in disguise (SQLite's pragma_x).
    denied_table_prefixes: tuple[str, ...] = ()
    # When set, a function the parser does not know by name is refused unless listed here: an unknown name is
    # either a user-defined function or something this guard has not been written for. None: allow them.
    allowed_unknown_functions: frozenset[str] | None = None
    # Table names are matched exactly (the server may tell "Orders" and "orders" apart) instead of ignoring case.
    exact_table_case: bool = False
    # Run on the raw text before it is parsed: refuse what the server would read differently from the parser.
    precheck: Callable[[str], None] | None = None


def _lower(name: str | None) -> str:
    return (name or "").lower()


def _squash(name: str) -> str:
    """A function name compared without case or underscores (sqlglot spells its OpenJSON class OPEN_J_S_O_N)."""
    return name.lower().replace("_", "")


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


def _plain_count_columns(call: exp.Count) -> list[exp.Column]:
    """The column of ``count(col)`` / ``count(DISTINCT col)``; nothing for any other argument."""
    arg = call.this
    if isinstance(arg, exp.Distinct):
        items = list(arg.expressions)
        arg = items[0] if len(items) == 1 else None
    return [arg] if isinstance(arg, exp.Column) and not isinstance(arg.this, exp.Star) else []


def _plain_count_argument(call: exp.Count) -> bool:
    return bool(_plain_count_columns(call)) or isinstance(call.this, exp.Star)


class Query:
    """One parsed statement: structural checks first, then (optionally) policy enforcement."""

    def __init__(self, root: exp.Expression, rules: Rules) -> None:
        self.root = root
        self.rules = rules
        self.relations: list[exp.Table] = []
        self.cte_refs: set[int] = set()  # ids of Table nodes that name a CTE, not a table
        self.selects: list[exp.Select] = []
        self.rewritten = False
        for node in root.walk():
            if isinstance(node, FORBIDDEN_NODES):
                raise UnsafeSqlError(
                    f"Unsafe SQL blocked: {_describe(node)} is not allowed; only read-only SELECT queries are permitted."
                )
        self._check(root, frozenset())

    def _key(self, name: str | None) -> str:
        return (name or "") if self.rules.exact_table_case else _lower(name)

    # -- structure ---------------------------------------------------------------------

    def _refuse_function(self, name: str) -> UnsafeSqlError:
        return UnsafeSqlError(
            f"Function {name}() is not allowed in generated SQL "
            "(file access, sleeping, locking, extension loading and external data sources are blocked)."
        )

    def _check_function(self, node: exp.Func) -> None:
        name = _func_name(node)
        if self.rules.denied_function(name):
            raise self._refuse_function(name)
        allowed = self.rules.allowed_unknown_functions
        if (
            isinstance(node, exp.Anonymous)
            and allowed is not None
            and name.lower() not in allowed
            and _squash(name) not in {_squash(t) for t in self.rules.table_functions}  # an allowed table-valued function
        ):
            raise UnsafeSqlError(
                f"Function {name}() is not available here. Use a standard function (COUNT, SUM, ROUND, COALESCE, "
                "date and string functions that every database has) or write the logic with CASE."
            )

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
                if self.rules.denied_function(name) or _squash(name) not in {_squash(t) for t in self.rules.table_functions}:
                    raise self._refuse_function(name)
            elif self.rules.denied_table_prefixes and _lower(node.name).startswith(self.rules.denied_table_prefixes):
                raise self._refuse_function(node.name)  # pragma_x without () is the same function in disguise
            elif not node.db and self._key(node.name) in ctes:
                self.cte_refs.add(id(node))
            else:
                self.relations.append(node)
        elif isinstance(node, exp.Func):
            self._check_function(node)
        for child in _children(node):
            self._check(child, ctes)

    def _check_with(self, clause: exp.With, ctes: frozenset[str]) -> frozenset[str]:
        visible = ctes
        recursive = bool(clause.args.get("recursive"))
        for cte in clause.expressions:
            name = self._key(cte.alias)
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
        canonical = {self._key(t): t for t in policy.tables}
        schema = policy.schema or self.rules.default_schema
        found: list[str] = []
        for rel in self.relations:
            if rel.args.get("catalog") or (rel.db and (schema is None or self._key(rel.db) != self._key(schema))):
                raise UnsafeSqlError(
                    f'Schema "{rel.db}" is not available. Use only the tables listed in the schema, '
                    "without a schema or database prefix."
                )
            table = canonical.get(self._key(rel.name))
            if table is None and self.rules.exact_table_case:
                near = next((t for t in policy.tables if t.lower() == rel.name.lower()), None)
                if near:
                    raise UnsafeSqlError(
                        f'Table "{rel.name}" does not exist; the table is named "{near}". '
                        "Copy table and column names exactly as written in the schema."
                    )
            if table is None:
                raise UnsafeSqlError(
                    f'Table "{rel.name}" is not available. Use ONLY the tables listed in the schema.'
                )
            found.append(table)
        for table, hidden in policy.hidden.items():
            if not hidden or table not in found:
                continue
            for node in self._all(exp.Column):
                if _lower(node.name) in hidden:
                    raise UnsafeSqlError(
                        f'Column "{node.name}" is not available. Use only the columns listed in the schema.'
                    )
        return tuple(dict.fromkeys(found))

    # -- protected columns -----------------------------------------------------------------

    def protect(self, policy: SqlPolicy, tables: Mapping[str, tuple[str, ...]]) -> list[str]:
        """Mask protected columns in every select list; refuse any other use of them. Rewrites the tree in place."""
        canonical = {self._key(t): t for t in tables}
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
                table = None if id(item) in self.cte_refs else canonical.get(self._key(item.name))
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
        return {canonical[self._key(t.name)] for t in select.find_all(exp.Table) if self._key(t.name) in canonical}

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
            if isinstance(node, (exp.Select, exp.SetOperation)):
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


class SqlglotGuard:
    """The public face of a parser-tree guard for one database."""

    def __init__(self, rules: Rules) -> None:
        self.rules = rules

    @staticmethod
    def _clean(sql: str) -> str:
        return sql.strip().rstrip(";").strip()

    def parse(self, sql: str) -> Query:
        query = sql.strip()
        if not query:
            raise UnsafeSqlError("SQL query is empty.")
        if self.rules.precheck is not None:
            self.rules.precheck(query)
        try:
            statements = [s for s in sqlglot.parse(query, read=self.rules.read) if s is not None]
        except SqlglotError as exc:
            raise UnsafeSqlError(f"SQL syntax error: {str(exc).splitlines()[0]}") from exc
        if not statements:
            raise UnsafeSqlError("SQL query is empty.")
        if len(statements) > 1:
            raise UnsafeSqlError("Only a single SQL statement is allowed.")
        root = statements[0]
        if not isinstance(root, _QUERY_ROOTS):
            raise UnsafeSqlError(
                f"Unsafe SQL blocked: {_describe(root)} is not allowed; only read-only SELECT queries "
                "are permitted. Query must start with SELECT or WITH."
            )
        return Query(root, self.rules)

    def assert_read_only(self, sql: str) -> str:
        """The query (trailing semicolon removed), or UnsafeSqlError. Structural checks only."""
        cleaned = self._clean(sql)
        self.parse(cleaned)
        return cleaned

    def is_ordered(self, sql: str) -> bool:
        try:
            return bool(self.parse(self._clean(sql)).root.args.get("order"))
        except UnsafeSqlError:
            return False

    def enforce(
        self,
        sql: str,
        policy: SqlPolicy,
        second_reader: Callable[[str, Mapping[str, tuple[str, ...]]], None] | None = None,
    ) -> GuardResult:
        """Every check, then the policy. May return rewritten SQL (masked columns). ``second_reader`` gets the final text
        and the visible tables; it raises UnsafeSqlError when its own reading of the query disagrees."""
        cleaned = self._clean(sql)
        query = self.parse(cleaned)
        relations = query.check_relations(policy)
        masked: list[str] = []
        if policy.tables is not None:
            masked = query.protect(policy, policy.tables)
        final = query.root.sql(dialect=self.rules.read) if query.rewritten else cleaned
        if policy.tables is not None and second_reader is not None:
            second_reader(final, policy.tables)
        return GuardResult(sql=final, relations=relations, masked_columns=tuple(dict.fromkeys(masked)))
