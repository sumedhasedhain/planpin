"""The engine-independent plan that gets compared and stored."""

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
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
PARTIAL_SORT = "partial-sort"  # an index already delivers part of the order
# Everything else
JOIN = "join"
STEP = "step"
UNKNOWN = "unknown"  # a line this version of planpin does not recognise
KINDS = ACCESS | {SORT, PARTIAL_SORT, JOIN, STEP, UNKNOWN}

PRIMARY_KEY = "PRIMARY KEY"  # stands in for an index name on rowid and WITHOUT ROWID lookups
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


def without_aliases(plan: Plan) -> Plan:
    return tuple(replace(n, alias="", children=without_aliases(n.children)) for n in plan)


def render(plan: Plan, indent: int = 0) -> list[str]:
    lines = []
    for node in plan:
        lines.append("  " * indent + node.label())
        lines.extend(render(node.children, indent + 1))
    return lines


@dataclass(frozen=True)
class Catalog:
    """What currently exists in the database, for naming tables and explaining changes."""

    tables: frozenset[str] = frozenset()
    index_tables: dict[str, str] = field(default_factory=dict)
    index_columns: dict[str, str] = field(default_factory=dict)
    integer_keys: dict[str, str] = field(default_factory=dict)  # SQLite rowid alias per table
    views: dict[str, str] = field(default_factory=dict)  # view name -> SQL


@dataclass(frozen=True)
class Explained:
    engine: str
    engine_version: str
    plan: Plan
