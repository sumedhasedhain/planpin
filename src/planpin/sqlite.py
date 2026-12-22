"""SQLite: load a schema into memory, run EXPLAIN QUERY PLAN, normalise the text.

The wording of EXPLAIN QUERY PLAN changes between releases (see docs/plan-normalisation.md),
so each line is parsed into a Node instead of being compared as text.
"""

import re
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import plan as p
from .errors import PlanpinError
from .plan import Catalog, Explained, Node, Plan
from .sqltext import single_statement, table_names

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
    def __init__(self, sql: str, catalog: Catalog, derived: set[str]) -> None:
        self.sql = sql
        self.catalog = catalog
        self.derived = derived
        self.tables = {table.lower(): table for table in catalog.tables}
        self.names = table_names(sql, catalog.tables)
        self.view_names: dict[str, set[str]] = {}
        for view_sql in catalog.views.values():
            for name, tables in table_names(view_sql, catalog.tables).items():
                self.view_names.setdefault(name, set()).update(tables)

    def resolve(self, printed: str, index: str = "") -> tuple[str, str]:
        """Turn the printed name into (table, alias).

        Up to 3.35 a line said "TABLE orders AS o"; since 3.36 it says only "o".
        """
        old_style = printed.startswith("TABLE ")
        name = printed.removeprefix("TABLE ")
        if old_style and name.lower() not in self.tables and " AS " in name:
            table, alias = name.split(" AS ", 1)
            return self.tables.get(table.lower(), table), alias
        name = name.removeprefix("main.").removeprefix("temp.")
        candidates = self.names.get(name.lower()) or self.view_names.get(name.lower()) or set()
        table = self.catalog.index_tables.get(index, "")
        if not table and len(candidates) == 1:
            table = next(iter(candidates))
        if not table and not candidates:
            table = self.tables.get(name.lower(), "")
        if not table:
            return name, ""
        return table, "" if table.lower() == name.lower() else name

    def reads_rowid_end(self, table: str) -> bool:
        """True for min()/max() of the rowid, which SQLite prints like a scan-everything min()."""
        columns = ["rowid", "_rowid_", "oid"]
        if key := self.catalog.integer_keys.get(table):
            columns.append(re.escape(key))
        pattern = (
            rf"\b(?:min|max)\s*\(\s*(?:[\w\"`\[\]]+\.)?[\"`\[]?(?:{'|'.join(columns)})[\"`\]]?\s*\)"
        )
        return re.search(pattern, self.sql, re.IGNORECASE) is not None

    def is_derived(self, printed: str, enclosing: frozenset[str]) -> bool:
        """True when the printed name is a CTE, view or FROM-subquery, not a stored table."""
        name = printed.removeprefix("TABLE ")
        if _SUBQUERY.fullmatch(name):
            return True
        if printed.startswith("TABLE "):  # up to 3.35, also printed for recursive CTEs
            base = name if name.lower() in self.tables else name.split(" AS ", 1)[0]
            return base.lower() not in self.tables
        name = name.lower()
        if name.startswith(("main.", "temp.", "sqlite_")):
            return False
        used = name in self.names or name in self.view_names
        if name not in self.derived:
            # The alias of a CTE or view: no stored table goes by this name.
            return not used and name not in self.tables
        # "WITH x AS (SELECT * FROM orders AS x)": inside the CTE, x means the table.
        return not (used and name in enclosing)

    def access(self, verb: str, rest: str, enclosing: frozenset[str]) -> Node:
        rest = re.sub(r" EXISTS(?= USING |$)", "", rest).removesuffix(" LEFT-JOIN")
        if " VIRTUAL TABLE INDEX " in rest:
            name, strategy = rest.split(" VIRTUAL TABLE INDEX ", 1)
            table, alias = self.resolve(name)
            number = strategy.split(":", 1)[0]
            return Node(p.VIRTUAL, table, alias, detail=f"strategy {number}")
        match = _USING.fullmatch(rest)
        name = match["name"] if match else rest
        named_index = match is not None and not match["auto"]  # only stored tables have those
        if not named_index and self.is_derived(name, enclosing):
            how = "with automatic index" if match and match["auto"] else ""
            return Node(p.STEP, detail=f"READ SUBQUERY {how}".strip())
        if match is None:
            table, alias = self.resolve(name)
            if verb == "SEARCH":  # min() or max() that no index serves
                if self.reads_rowid_end(table):
                    return Node(p.SEARCH, table, alias, p.PRIMARY_KEY, detail="first or last row")
                return Node(p.FULL_SCAN, table, alias, detail="min/max")
            return Node(p.FULL_SCAN, table, alias)
        index = match["index"] or ""
        table, alias = self.resolve(name, index)
        terms = tuple(match["terms"].split(" AND ")) if match["terms"] else ()
        if match["auto"]:
            return Node(p.AUTO_INDEX, table, alias, terms=terms)
        if match["pk"]:
            return Node(p.SEARCH, table, alias, p.PRIMARY_KEY, terms)
        kind = p.SEARCH if verb == "SEARCH" else p.INDEX_SCAN
        detail = "first or last entry" if kind == p.SEARCH and not terms else ""
        return Node(kind, table, alias, index, terms, bool(match["covering"]), detail)

    def line(self, text: str, enclosing: frozenset[str]) -> Node:
        text = re.sub(r" \(~\d+ rows?\)$", "", text)
        if _CONSTANT.fullmatch(text):
            return Node(p.STEP, detail="CONSTANT ROWS")
        if match := _ACCESS.fullmatch(text):
            return self.access(match["verb"], match["rest"], enclosing)
        if match := _SORT.fullmatch(text):
            return Node(p.PARTIAL_SORT if match["part"] else p.SORT, detail=match["what"])
        if match := re.fullmatch(r"(UNION|EXCEPT|INTERSECT) USING TEMP B-TREE", text):
            return Node(p.SORT, detail=match[1])
        if match := _NAMED_STEP.fullmatch(text):
            return Node(p.STEP, detail=match[1])
        if match := _PLAIN_STEP.fullmatch(text):
            return Node(p.STEP, detail=match["step"])
        if match := _BLOOM.fullmatch(text):
            derived = self.is_derived(match["name"], enclosing)
            on = "SUBQUERY" if derived else self.resolve(match["name"])[0]
            return Node(p.STEP, detail=f"BLOOM FILTER ON {on}")
        if match := re.fullmatch(r"RIGHT-JOIN (.+)", text):
            return Node(p.STEP, detail=f"RIGHT-JOIN {self.resolve(match[1])[0]}")
        if match := _FOR_IN.fullmatch(text):
            index = match["index"] or p.PRIMARY_KEY
            table = match["table"] or self.catalog.index_tables.get(index, "")
            return Node(p.SEARCH, table, "", index, detail="for IN")
        return Node(p.UNKNOWN, detail=text)


def normalise(rows: Sequence[Sequence[Any]], sql: str, catalog: Catalog) -> Plan:
    """Build the comparable plan from the (id, parent, unused, detail) rows."""
    derived = {view.lower() for view in catalog.views}
    for row in rows:
        if match := _NAMED_STEP.fullmatch(str(row[3])):
            derived.add(match[2].lower())
    normaliser = _Normaliser(sql, catalog, derived)
    known = {row[0] for row in rows}
    by_parent: dict[Any, list[Sequence[Any]]] = {}
    for row in rows:
        by_parent.setdefault(row[1] if row[1] in known else None, []).append(row)

    def build(parent: Any, enclosing: frozenset[str]) -> Plan:
        nodes = []
        for row in by_parent.pop(parent, []):
            text = str(row[3])
            named = _NAMED_STEP.fullmatch(text)
            inside = enclosing | {named[2].lower()} if named else enclosing
            node = normaliser.line(text, enclosing)
            nodes.append(replace(node, children=build(row[0], inside)))
        return tuple(nodes)

    return build(None, frozenset())


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def read_catalog(connection: sqlite3.Connection) -> Catalog:
    cursor = connection.cursor()
    cursor.row_factory = None
    tables: set[str] = set()
    views: dict[str, str] = {}
    index_tables: dict[str, str] = {}
    index_columns: dict[str, str] = {}
    integer_keys: dict[str, str] = {}
    schemas = [row[1] for row in cursor.execute("PRAGMA database_list").fetchall()]
    for schema in schemas:
        master = "sqlite_temp_master" if schema == "temp" else f"{_quote(schema)}.sqlite_master"
        rows = cursor.execute(f"SELECT type, name, tbl_name, sql FROM {master}").fetchall()
        for kind, name, table, sql in rows:
            if kind == "table":
                tables.add(name)
                try:
                    columns = cursor.execute(
                        f"PRAGMA {_quote(schema)}.table_info({_quote(name)})"
                    ).fetchall()
                except sqlite3.Error:  # virtual table whose module is not loaded
                    continue
                keys = [column for column in columns if column[5]]
                if len(keys) == 1 and str(keys[0][2]).upper() == "INTEGER":
                    integer_keys[name] = keys[0][1]
            elif kind == "view":
                views[name] = sql or ""
            elif kind == "index":
                index_tables[name] = table
                info = cursor.execute(
                    f"PRAGMA {_quote(schema)}.index_info({_quote(name)})"
                ).fetchall()
                index_columns[name] = ", ".join(row[2] or "<expression>" for row in info)
    return Catalog(frozenset(tables), index_tables, index_columns, integer_keys, views)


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
    plan = normalise(rows, statement, catalog or read_catalog(connection))
    return Explained("sqlite", sqlite3.sqlite_version, plan)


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
