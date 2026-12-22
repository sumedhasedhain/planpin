"""The engine-independent plan that gets compared and stored."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from .errors import PlanpinError

# Ways of reading a table
FULL_SCAN = "full-scan"  # every row of the table
INDEX_SCAN = "index-scan"  # every entry of an index
SEARCH = "search"  # only the matching part of an index or primary key
AUTO_INDEX = "auto-index"  # SQLite builds a throwaway index while the query runs
VIRTUAL = "virtual"  # virtual table or table-valued function
ACCESS = frozenset({FULL_SCAN, INDEX_SCAN, SEARCH, AUTO_INDEX, VIRTUAL})
# Sorting
SORT = "sort"
PARTIAL_SORT = "partial-sort"  # an index already delivers part of the order; the number of
# columns left to sort is in Node.terms where the database tells it
# Everything else
JOIN = "join"
STEP = "step"
UNKNOWN = "unknown"  # a line this version of planpin does not recognise
KINDS = ACCESS | {SORT, PARTIAL_SORT, JOIN, STEP, UNKNOWN}

PRIMARY_KEY = "PRIMARY KEY"  # stands in for an index name on rowid and WITHOUT ROWID lookups
ONE_END = "first or last entry"  # min() and max() that stop at the first hit
MAX_DEPTH = 200


@dataclass(frozen=True)
class Node:
    kind: str
    table: str = ""
    alias: str = ""
    index: str = ""
    terms: tuple[str, ...] = ()
    covering: bool = False
    detail: str = ""
    children: tuple["Node", ...] = ()

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind}
        for key in ("table", "alias", "index", "detail"):
            if value := getattr(self, key):
                out[key] = value
        if self.terms:
            out["terms"] = list(self.terms)
        if self.covering:
            out["covering"] = True
        if self.children:
            out["children"] = [child.to_dict() for child in self.children]
        return out

    def label(self) -> str:
        """One compact line, as printed by `planpin show`."""
        parts = [self.kind]
        if self.table:
            parts.append(self.table + (f" as {self.alias}" if self.alias else ""))
        if self.index:
            parts.append(f"via {self.index}")
        if self.terms:
            parts.append(f"({' AND '.join(self.terms)})")
        if self.covering:
            parts.append("[index only]")
        if self.detail:
            parts.append(self.detail if self.kind in (STEP, JOIN) else f"[{self.detail}]")
        return " ".join(parts[1:] if self.kind in (STEP, JOIN) else parts)


Plan = tuple[Node, ...]


def node_from_dict(data: Any, depth: int = 0) -> Node:
    if not isinstance(data, dict) or data.get("kind") not in KINDS or depth > MAX_DEPTH:
        raise PlanpinError("it contains a plan step planpin does not understand")
    text = {key: data.get(key, "") for key in ("table", "alias", "index", "detail")}
    terms, children = data.get("terms", []), data.get("children", [])
    if (
        not all(isinstance(value, str) for value in text.values())
        or not isinstance(terms, list)
        or not all(isinstance(term, str) for term in terms)
        or not isinstance(children, list)
    ):
        raise PlanpinError("it contains a malformed plan step")
    return Node(
        kind=data["kind"],
        terms=tuple(terms),
        covering=data.get("covering") is True,
        children=tuple(node_from_dict(child, depth + 1) for child in children),
        **text,
    )


def walk(plan: Plan, parent: Node | None = None) -> Iterator[tuple[Node, Node | None]]:
    """Every node with its parent, in plan order."""
    for node in plan:
        yield node, parent
        yield from walk(node.children, node)


def render(plan: Plan, indent: int = 0) -> list[str]:
    lines = []
    for node in plan:
        lines.append("  " * indent + node.label())
        lines.extend(render(node.children, indent + 1))
    return lines


@dataclass(frozen=True)
class IndexDef:
    """An index as the database defines it. A primary key is described the same way."""

    table: str
    definition: str  # everything that matters, as text: "(customer, day DESC) WHERE ..."
    columns: tuple[str, ...]  # column names or expressions, in order
    where: str = ""  # only rows that satisfy this are in the index
    single: bool = False  # equality on all columns can match one row at most

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"table": self.table, "definition": self.definition}
        out["columns"] = list(self.columns)
        if self.where:
            out["where"] = self.where
        if self.single:
            out["single"] = True
        return out


def index_from_dict(data: Any) -> IndexDef:
    if not isinstance(data, dict):
        raise PlanpinError("it contains a malformed index")
    texts = [data.get("table"), data.get("definition"), data.get("where", "")]
    columns = data.get("columns")
    if (
        not all(isinstance(text, str) for text in texts)
        or not isinstance(columns, list)
        or not all(isinstance(column, str) for column in columns)
    ):
        raise PlanpinError("it contains a malformed index")
    table, definition, where = map(str, texts)
    return IndexDef(table, definition, tuple(columns), where, data.get("single") is True)


def index_key(node: Node) -> str:
    """The name under which Catalog.indexes describes what a node reads through."""
    return f"{node.table} {PRIMARY_KEY}" if node.index == PRIMARY_KEY else node.index


@dataclass(frozen=True)
class Catalog:
    """What currently exists in the database, for naming tables and explaining changes."""

    columns: dict[str, frozenset[str]] = field(default_factory=dict)  # table -> column names
    indexes: dict[str, IndexDef] = field(default_factory=dict)
    views: dict[str, str] = field(default_factory=dict)  # view name -> SQL (SQLite)
    roots: dict[tuple[int, int], str] = field(default_factory=dict)  # SQLite root page -> table
    triggers: frozenset[str] = frozenset()  # tables whose changes start triggers
    referenced: frozenset[str] = frozenset()  # tables that foreign keys point to, if unchecked


@dataclass(frozen=True)
class Explained:
    engine: str
    engine_version: str
    plan: Plan
    indexes: dict[str, IndexDef] = field(default_factory=dict)  # those the plan uses
    words: frozenset[str] = frozenset()  # of the statement and the views in it
    notes: tuple[str, ...] = ()  # work that EXPLAIN does not show


def used_indexes(plan: Plan, catalog: Catalog) -> dict[str, IndexDef]:
    keys = {index_key(node) for node, _ in walk(plan) if node.index}
    return {key: catalog.indexes[key] for key in sorted(keys) if key in catalog.indexes}
