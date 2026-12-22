"""SQLite: load a schema into memory, run EXPLAIN QUERY PLAN, normalise the text.

The wording of EXPLAIN QUERY PLAN changes between releases (see docs/plan-normalisation.md),
so each line is parsed into a Node instead of being compared as text.
"""

import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import plan as p
from .errors import PlanpinError
from .plan import Catalog, Explained, IndexDef, Node, Plan
from .sqltext import DERIVED, plan_names, single_statement, tokenize, unquote, words

MINIMUM = (3, 24, 0)  # first release whose output is a tree

_ACCESS = re.compile(r"(?P<verb>SCAN|SEARCH) (?P<rest>.+)", re.DOTALL)
# The last " USING " wins, because names may contain spaces.
_USING = re.compile(
    r"(?P<name>.*) USING (?:"
    r"(?P<auto>AUTOMATIC (?:PARTIAL )?COVERING INDEX)"
    r"|(?P<pk>(?:INTEGER )?PRIMARY KEY)"
    r"|(?P<covering>COVERING )?INDEX (?P<index>.+?)"
    r")(?: \((?P<terms>[^()]*(?:\([^()]*\)[^()]*)*)\))?",
    re.DOTALL,
)
_SUBQUERY = re.compile(r"SUBQUERY \d+(?: AS .*)?|\((?:subquery|join)-\d+\)", re.DOTALL)
_NAMED_STEP = re.compile(r"(CO-ROUTINE|MATERIALIZE) (.+)", re.DOTALL)
_CONSTANT = re.compile(r"SCAN (?:\d+ )?CONSTANT ROWS?|SCAN \d+-ROW VALUES CLAUSE")
_SORT = re.compile(
    r"USE TEMP B-TREE FOR (?P<part>RIGHT PART OF |LAST TERM OF |LAST \d+ TERMS OF )?(?P<what>.+)"
)
_PLAIN_STEP = re.compile(
    r"(?P<step>MULTI-INDEX OR|INDEX|COMPOUND QUERY|LEFT-MOST SUBQUERY|UNION ALL|SETUP"
    r"|RECURSIVE STEP|MERGE \([A-Z ]+\)|LEFT|RIGHT|CREATE BLOOM FILTER"
    r"|(?:REUSE )?(?:CORRELATED )?(?:LIST |SCALAR )?SUBQUERY)(?: \d+)?"
)
_BLOOM = re.compile(r"BLOOM FILTER ON (?P<name>.+) \(.*\)", re.DOTALL)
_FOR_IN = re.compile(
    r"USING (?:INDEX (?P<index>.+)|ROWID SEARCH ON TABLE (?P<table>.+)) FOR IN-OPERATOR"
)


class _Normaliser:
    def __init__(
        self, sql: str, catalog: Catalog, materialised: set[str], one_end: Set[str]
    ) -> None:
        self.catalog = catalog
        self.tables = {table.lower(): table for table in catalog.columns}
        self.names = plan_names(sql, catalog.columns, catalog.views)
        for name in materialised:
            self.names.setdefault(name, set()).add(DERIVED)
        self.one_end = one_end

    def resolve(self, printed: str, index: str = "") -> tuple[str, str]:
        """Turn the printed name into (table, alias).

        Up to 3.35 a line said "TABLE orders AS o"; since 3.36 it says only "o". A name that
        could mean several things is returned as it is, never as a guess.
        """
        old_style = printed.startswith("TABLE ")
        name = printed.removeprefix("TABLE ")
        if old_style and name.lower() not in self.tables and " AS " in name:
            table, alias = name.split(" AS ", 1)
            return self.tables.get(table.lower(), table), alias
        name = name.removeprefix("main.").removeprefix("temp.")
        meanings = self.names.get(name.lower()) or {self.tables.get(name.lower(), "")}
        table = self.catalog.indexes[index].table if index in self.catalog.indexes else ""
        if not table and len(meanings) == 1:
            table = next(iter(meanings))
        if not table:
            return name, ""
        return table, "" if table.lower() == name.lower() else name

    def is_derived(self, printed: str) -> bool:
        """True when the name certainly is a CTE, view or FROM-subquery, not a stored table.

        A wrong True would hide a table scan, so anything unclear is False.
        """
        name = printed.removeprefix("TABLE ")
        if _SUBQUERY.fullmatch(name):
            return True
        if printed.startswith("TABLE "):  # up to 3.35, also printed for recursive CTEs
            base = name if name.lower() in self.tables else name.split(" AS ", 1)[0]
            return base.lower() not in self.tables
        # "WITH x AS (SELECT * FROM orders AS x)" gives x two meanings, so it stays a table.
        return self.names.get(name.lower()) == {DERIVED}

    def access(self, verb: str, rest: str) -> Node:
        rest = re.sub(r" EXISTS(?= USING |$)", "", rest).removesuffix(" LEFT-JOIN")
        if " VIRTUAL TABLE INDEX " in rest:
            name, strategy = rest.split(" VIRTUAL TABLE INDEX ", 1)
            table, alias = self.resolve(name)
            return Node(p.VIRTUAL, table, alias, detail=f"strategy {strategy}")
        match = _USING.fullmatch(rest)
        name = match["name"] if match else rest
        named_index = match is not None and not match["auto"]  # only stored tables have those
        if not named_index and self.is_derived(name):
            how = "with automatic index" if match and match["auto"] else ""
            return Node(p.STEP, detail=f"READ SUBQUERY {how}".strip())
        if match is None:
            table, alias = self.resolve(name)
            if verb == "SEARCH" and table in self.one_end:
                return Node(p.SEARCH, table, alias, p.PRIMARY_KEY, detail=p.ONE_END)
            return Node(p.FULL_SCAN, table, alias, detail="min/max" if verb == "SEARCH" else "")
        index = match["index"] or ""
        table, alias = self.resolve(name, index)
        terms = tuple(match["terms"].split(" AND ")) if match["terms"] else ()
        if match["auto"]:
            return Node(p.AUTO_INDEX, table, alias, terms=terms)
        if match["pk"]:
            return Node(p.SEARCH, table, alias, p.PRIMARY_KEY, terms)
        kind = p.SEARCH if verb == "SEARCH" else p.INDEX_SCAN
        detail = p.ONE_END if kind == p.SEARCH and not terms else ""
        return Node(kind, table, alias, index, terms, bool(match["covering"]), detail)

    def line(self, text: str) -> Node:
        text = re.sub(r" \(~\d+ rows?\)$", "", text)
        if _CONSTANT.fullmatch(text):
            return Node(p.STEP, detail="CONSTANT ROWS")
        if match := _ACCESS.fullmatch(text):
            return self.access(match["verb"], match["rest"])
        if match := _SORT.fullmatch(text):
            if not match["part"]:
                return Node(p.SORT, detail=match["what"])
            # "RIGHT PART OF", used up to 3.45 at least, does not say how many columns are left.
            number = "1" if "TERM OF" in match["part"] else re.sub(r"\D", "", match["part"])
            left = (f"last {number}",) if number else ()
            return Node(p.PARTIAL_SORT, terms=left, detail=match["what"])
        if match := re.fullmatch(r"(UNION|EXCEPT|INTERSECT) USING TEMP B-TREE", text):
            return Node(p.SORT, detail=match[1])
        if match := _NAMED_STEP.fullmatch(text):
            return Node(p.STEP, detail=match[1])
        if match := _PLAIN_STEP.fullmatch(text):
            return Node(p.STEP, detail=match["step"])
        if match := _BLOOM.fullmatch(text):
            derived = self.is_derived(match["name"])
            on = "SUBQUERY" if derived else self.resolve(match["name"])[0]
            return Node(p.STEP, detail=f"BLOOM FILTER ON {on}")
        if match := re.fullmatch(r"RIGHT-JOIN (.+)", text):
            return Node(p.STEP, detail=f"RIGHT-JOIN {self.resolve(match[1])[0]}")
        if match := _FOR_IN.fullmatch(text):
            index = match["index"] or p.PRIMARY_KEY
            table = match["table"] or self.resolve("", index)[0]
            return Node(p.SEARCH, table, "", index, detail="for IN")
        return Node(p.UNKNOWN, detail=text)


def normalise(
    rows: Sequence[Sequence[Any]], sql: str, catalog: Catalog, one_end: Set[str] = frozenset()
) -> Plan:
    """Build the comparable plan from the (id, parent, unused, detail) rows.

    `one_end` names the tables that _read_from_one_end() found.
    """
    derived = set()
    for row in rows:
        if match := _NAMED_STEP.fullmatch(str(row[3])):
            derived.add(match[2].lower())
    normaliser = _Normaliser(sql, catalog, derived, one_end)
    known = {row[0] for row in rows}
    by_parent: dict[Any, list[Sequence[Any]]] = {}
    for row in rows:
        by_parent.setdefault(row[1] if row[1] in known else None, []).append(row)

    def build(parent: Any) -> Plan:
        return tuple(
            replace(normaliser.line(str(row[3])), children=build(row[0]))
            for row in by_parent.pop(parent, [])
        )

    return build(None)


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _index_parts(sql: str) -> tuple[list[str], str]:
    """Split CREATE INDEX into its column texts and its WHERE condition."""
    tokens = tokenize(sql, "sqlite")
    start = next(i for i, token in enumerate(tokens) if token.text == "(" and token.kind == "op")
    depth, columns, current = 0, [], tokens[start].start + 1
    for i in range(start, len(tokens)):
        token = tokens[i]
        depth += (token.text == "(") - (token.text == ")")
        if depth == 0 or (depth == 1 and token.text == ","):
            columns.append(" ".join(sql[current : token.start].split()))
            current = token.start + 1
        if depth == 0:
            rest = tokens[i + 1 :]
            where = sql[rest[0].start + len("WHERE") :] if rest else ""
            return columns, " ".join(where.split()).rstrip("; ")
    raise PlanpinError(f"planpin cannot read this index definition: {sql[:200]}")


def _read_indexes(cursor: sqlite3.Cursor, schema: str, table: str) -> dict[str, IndexDef]:
    """The indexes of one table, and its primary key as "<table> PRIMARY KEY"."""

    def pragma(name: str, argument: str) -> list[Any]:
        return cursor.execute(f"PRAGMA {_quote(schema)}.{name}({_quote(argument)})").fetchall()

    master = "sqlite_temp_master" if schema == "temp" else f"{_quote(schema)}.sqlite_master"
    sources = dict(cursor.execute(f"SELECT name, sql FROM {master} WHERE type = 'index'"))
    info = pragma("table_info", table)
    required = {row[1] for row in info if row[3]}
    keys = [row[1] for row in sorted(info, key=lambda row: row[5]) if row[5]]
    found = {}
    own_key_index = False
    for _, name, unique, origin, partial in pragma("index_list", table):
        rows = [row for row in pragma("index_xinfo", name) if row[5]]
        texts, where = _index_parts(sources[name]) if sources.get(name) else ([], "")
        columns, shown = [], []
        for i, (_, _, column, descending, collation, _) in enumerate(rows):
            columns.append(column if column is not None else texts[i])
            extra = "" if collation in ("BINARY", None) else f" COLLATE {collation}"
            shown.append(columns[-1] + extra + (" DESC" if descending else ""))
        single = bool(unique) and not partial and all(row[2] in required for row in rows)
        text = f"({', '.join(shown)})" + (f" WHERE {where}" if where else "")
        found[name] = IndexDef(table, text, tuple(columns), where, single)
        own_key_index = own_key_index or origin == "pk"
    try:
        cursor.execute(f"EXPLAIN SELECT rowid FROM {_quote(schema)}.{_quote(table)}")
        key = keys[0] if len(keys) == 1 and not own_key_index else "rowid"
        columns = [key]
    except sqlite3.Error:  # WITHOUT ROWID
        columns = keys
    text = f"({', '.join(columns)})"
    found[f"{table} {p.PRIMARY_KEY}"] = IndexDef(table, text, tuple(columns), "", True)
    return found


def read_catalog(connection: sqlite3.Connection) -> Catalog:
    cursor = connection.cursor()
    cursor.row_factory = None
    catalog = Catalog()
    triggers: set[str] = set()
    referenced: set[str] = set()
    unchecked = not cursor.execute("PRAGMA foreign_keys").fetchone()[0]
    for number, schema, _ in cursor.execute("PRAGMA database_list").fetchall():
        master = "sqlite_temp_master" if schema == "temp" else f"{_quote(schema)}.sqlite_master"
        query = f"SELECT type, name, tbl_name, rootpage, sql FROM {master}"
        for kind, name, table, root, sql in cursor.execute(query).fetchall():
            if kind == "trigger":
                triggers.add(table)
            elif kind == "view":
                catalog.views[name] = sql or ""
            elif kind == "table":
                catalog.columns[name] = frozenset()
                if not root:  # virtual tables have no pages, and perhaps no loaded module
                    continue
                catalog.roots[number, root] = name
                info = cursor.execute(f"PRAGMA {_quote(schema)}.table_xinfo({_quote(name)})")
                catalog.columns[name] = frozenset(row[1] for row in info)
                catalog.indexes.update(_read_indexes(cursor, schema, name))
                keys = cursor.execute(f"PRAGMA {_quote(schema)}.foreign_key_list({_quote(name)})")
                if unchecked:
                    referenced.update(row[2] for row in keys.fetchall())
    return replace(catalog, triggers=frozenset(triggers), referenced=frozenset(referenced))


def _read_from_one_end(program: Sequence[Sequence[Any]], catalog: Catalog) -> frozenset[str]:
    """Tables that min() or max() reads from one end and leaves at the first hit.

    EXPLAIN QUERY PLAN prints "SEARCH t" for that and for a min() that reads every row. The
    bytecode tells them apart: the early exit is a Goto right before the Next or Prev.
    """
    cursors: dict[int, str] = {}
    exits: dict[str, list[bool]] = {}
    for i, (address, opcode, p1, p2, p3, *_) in enumerate(program):
        if opcode == "OpenRead":
            cursors[p1] = catalog.roots.get((p3, p2), "")
        elif opcode in ("Next", "Prev") and cursors.get(p1):
            before = program[i - 1]
            leaves = before[1] == "Goto" and before[3] > address
            exits.setdefault(cursors[p1], []).append(leaves)
    return frozenset(table for table, leaves in exits.items() if all(leaves))


def _blind_spots(statement: str, catalog: Catalog) -> tuple[str, ...]:
    """Say which work EXPLAIN QUERY PLAN leaves out for this statement."""
    tokens = tokenize(statement, "sqlite")
    known = {name.lower(): name for name in (*catalog.columns, *catalog.views)}
    changed = set()
    for i, token in enumerate(tokens):
        verb = token.text.upper()
        # INSERT ... INTO t, DELETE FROM t, UPDATE [OR x] t, but not ON CONFLICT DO UPDATE SET
        if token.kind != "word" or verb not in ("INTO", "DELETE", "UPDATE"):
            continue
        target = i + 1
        while target < len(tokens) and tokens[target].text.upper() in ("FROM", "OR"):
            target += 2 if tokens[target].text.upper() == "OR" else 1
        if target + 2 < len(tokens) and tokens[target + 1].text == ".":
            target += 2
        if target < len(tokens):
            changed.add(unquote(tokens[target]).lower())
    tables = {known[name] for name in changed if name in known}
    notes = [
        f"{table} has triggers. SQLite does not show the queries inside them, so planpin "
        "cannot tell whether they changed."
        for table in sorted(tables & catalog.triggers)
    ]
    if words(statement, "sqlite") & {"DELETE", "UPDATE", "REPLACE"}:
        lower = {name.lower() for name in catalog.referenced}
        notes += [
            f"Foreign keys refer to {table}, but this connection does not enforce them. If your "
            "application does, put PRAGMA foreign_keys = ON in the schema, or the lookups they "
            "cause stay invisible."
            for table in sorted(tables)
            if table.lower() in lower
        ]
    return tuple(notes)


def _views_in(statement: str, catalog: Catalog) -> list[str]:
    """Views that the statement mentions, directly or through other views."""
    known = {name.lower(): name for name in catalog.views}
    found: list[str] = []
    queue = [statement]
    while queue:
        for token in tokenize(queue.pop(), "sqlite"):
            view = known.get(unquote(token).lower())
            if view and view not in found:
                found.append(view)
                queue.append(catalog.views[view])
    return found


def explain(
    connection: sqlite3.Connection,
    sql: str,
    params: Mapping[str, Any] | Sequence[Any] = (),
    catalog: Catalog | None = None,
) -> Explained:
    """EXPLAIN QUERY PLAN one statement. The statement itself is not executed."""
    if sqlite3.sqlite_version_info < MINIMUM:
        raise PlanpinError(
            f"SQLite {sqlite3.sqlite_version} is too old; planpin needs 3.24 or newer."
        )
    statement = single_statement(sql, "sqlite")
    cursor = connection.cursor()
    cursor.row_factory = None
    rows = cursor.execute("EXPLAIN QUERY PLAN " + statement, params).fetchall()
    known = catalog or read_catalog(connection)
    one_end: frozenset[str] = frozenset()
    if any(str(row[3]).startswith("SEARCH ") and " USING " not in str(row[3]) for row in rows):
        program = cursor.execute("EXPLAIN " + statement, params).fetchall()
        one_end = _read_from_one_end(program, known)
    plan = normalise(rows, statement, known, one_end)
    all_words = words(statement, "sqlite").union(
        *(words(known.views[view], "sqlite") for view in _views_in(statement, known))
    )
    return Explained(
        engine="sqlite",
        engine_version=sqlite3.sqlite_version,
        plan=plan,
        indexes=p.used_indexes(plan, known),
        words=all_words,
        notes=_blind_spots(statement, known),
    )


def _deny_other_files(action: int, *_: object) -> int:
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def session(scripts: Sequence[tuple[Path, str]], analyze: bool) -> Iterator[sqlite3.Connection]:
    """An in-memory database with the schema and seed applied. Nothing touches the disk."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.set_authorizer(_deny_other_files)
        for path, text in scripts:
            try:
                connection.executescript(text)
            except sqlite3.Error as error:
                hint = ""
                if "not authorized" in str(error):
                    hint = " (ATTACH, DETACH and VACUUM are not allowed here)"
                raise PlanpinError(f"{path}: SQLite rejected the script: {error}{hint}") from error
        if analyze:
            connection.execute("ANALYZE")
        yield connection
    finally:
        connection.close()
