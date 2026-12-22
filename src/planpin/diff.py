"""Compare two plans and say what changed in plain language."""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from . import plan as p
from .plan import Catalog, Node, Plan

REGRESSION = "regression"
WARNING = "warning"
IMPROVEMENT = "improvement"


@dataclass(frozen=True)
class Finding:
    severity: str
    title: str
    details: tuple[str, ...] = ()


def _through(node: Node) -> str:
    """Name what a node reads through."""
    if node.kind == p.AUTO_INDEX:
        return "a temporary index"
    if node.index == p.PRIMARY_KEY:
        return "the primary key"
    if node.index.startswith("sqlite_autoindex_"):
        return f"index {node.index} (made by SQLite for a UNIQUE or PRIMARY KEY constraint)"
    return f"index {node.index}" if node.index else "the table"


def describe(node: Node) -> str:
    """One table access as a sentence fragment."""
    terms = f" ({' AND '.join(node.terms)})" if node.terms else ""
    only = ", without reading the table itself" if node.covering else ""
    if node.kind == p.FULL_SCAN:
        return f"reads every row of {node.table} (full table scan)"
    if node.kind == p.INDEX_SCAN:
        return f"walks {_through(node)} on {node.table} from end to end{only}"
    if node.kind == p.AUTO_INDEX:
        return (
            f"reads every row of {node.table} to build a temporary index{terms}, "
            "each time the query runs"
        )
    if node.kind == p.SEARCH:
        if not node.terms and node.detail.startswith("first or last"):
            return f"reads one end of {_through(node)} on {node.table}{only}"
        return f"looks up rows of {node.table} through {_through(node)}{terms}{only}"
    return f"reads {node.table} ({node.kind}{', ' + node.detail if node.detail else ''})"


def _why_not(old: Node, catalog: Catalog, engine: str, same_sql: bool) -> str:
    """Why the old index may no longer be used. Facts first; guesses are worded as guesses."""
    if old.index in (p.PRIMARY_KEY, "ctid"):
        return (
            "Check whether the primary key or the WHERE clause changed."
            if not same_sql
            else "The query text is unchanged, so check whether the primary key changed."
        )
    if old.index not in catalog.index_tables:
        return (
            f"Index {old.index} does not exist in the current schema. If a migration dropped or "
            "renamed it by accident, put it back."
        )
    columns = catalog.index_columns.get(old.index, "")
    text = f"Index {old.index} still exists on {catalog.index_tables[old.index]} ({columns}), but "
    text += "the planner did not choose it. "
    if same_sql:
        text += "The query text is unchanged, so look at the index columns, column types and "
        text += "collations, statistics and seed data."
    else:
        text += "The query text changed too: a function, a type conversion or a different "
        text += "collation on an indexed column commonly prevents index use."
    if engine == "postgres":
        text += " PostgreSQL also prefers a full scan when the table is small."
    return text


def _real_terms(node: Node) -> set[str]:
    return {term for term in node.terms if not term.startswith("ANY(")}  # ANY() is a skip-scan


def _columns(node: Node) -> set[str]:
    return {re.split(r"[=<>]", term, maxsplit=1)[0].strip() for term in _real_terms(node)}


def _change(old: Node, new: Node, why: Callable[[Node], str], gone: bool) -> Finding:
    """Judge one table access that turned into another. `gone`: the old index was dropped."""
    table = new.table or old.table
    before_after = (f"Before: {describe(old)}.", f"Now:    {describe(new)}.")

    if old.kind == p.SEARCH and new.kind in (p.FULL_SCAN, p.INDEX_SCAN, p.AUTO_INDEX):
        what = {
            p.FULL_SCAN: "the whole table is read instead",
            p.INDEX_SCAN: f"all of index {new.index} is read instead",
            p.AUTO_INDEX: "a temporary index is built on every run instead",
        }[new.kind]
        if old.index == new.index:
            title = f"{table}: {_through(old)} is no longer searched; {what}"
        else:
            title = f"{table}: {_through(old)} is no longer used; {what}"
        return Finding(REGRESSION, title, (*before_after, why(old)))

    if old.kind == p.SEARCH and new.kind == p.SEARCH:
        lost = _real_terms(old) - _real_terms(new)
        if lost and _real_terms(new) < _real_terms(old):
            title = f"{table}: {_through(new)} narrows the search by fewer columns"
            detail = f"No longer used to narrow the search: {', '.join(sorted(lost))}."
            reason = (why(old),) if old.index != new.index else ()
            return Finding(REGRESSION, title, (*before_after, detail, *reason))
        if old.index != new.index:
            title = f"{table}: {_through(new)} is used instead of {_through(old)}"
            if not lost:
                note = "Same columns." if old.terms == new.terms else "No column was lost."
                return Finding(WARNING, title, (*before_after, note, why(old)))
            # With the old index still there, the planner preferred the new one. With it gone,
            # the planner had to make do with what was left.
            return Finding(REGRESSION if gone else WARNING, title, (*before_after, why(old)))
        if _columns(old) - _columns(new):
            title = f"{table}: {_through(new)} is searched by other columns than before"
            return Finding(REGRESSION, title, before_after)
        if old.covering and not new.covering:
            title = f"{table}: {_through(new)} no longer holds every column the query needs"
            note = "Each match now also needs a read of the table."
            return Finding(WARNING, title, (*before_after, note))
        if new.covering and not old.covering:
            title = f"{table}: {_through(new)} now answers the query without reading the table"
            return Finding(IMPROVEMENT, title, before_after)
        if _real_terms(new) > _real_terms(old):
            title = f"{table}: {_through(new)} narrows the search by more columns"
            return Finding(IMPROVEMENT, title, before_after)
        return Finding(WARNING, f"{table}: {_through(new)} is searched differently", before_after)

    if new.kind == p.SEARCH and old.kind in (p.FULL_SCAN, p.INDEX_SCAN, p.AUTO_INDEX):
        title = f"{table}: rows are now looked up through {_through(new)}"
        return Finding(IMPROVEMENT, title, before_after)

    if {old.kind, new.kind} <= {p.FULL_SCAN, p.INDEX_SCAN} and old.kind != new.kind:
        if old.kind == p.INDEX_SCAN:
            title = f"{table}: {_through(old)} is no longer used; the table is read directly"
            note = "Both plans read every row."
            return Finding(WARNING, title, (*before_after, note, why(old)))
        title = f"{table}: the table is now read by walking {_through(new)}"
        return Finding(WARNING, title, (*before_after, "Both plans read every row."))

    return Finding(WARNING, f"{table}: the table is read differently", before_after)


def _pair_accesses(old: Plan, new: Plan) -> tuple[list[tuple[Node, Node]], list[Node], list[Node]]:
    """Match table accesses. The same table can appear several times, so this is a multiset."""
    before = [node for node, _ in p.walk(old) if node.kind in p.ACCESS]
    after = [node for node, _ in p.walk(new) if node.kind in p.ACCESS]

    def key(node: Node) -> tuple[object, ...]:
        return (node.kind, node.table.lower(), node.index, node.terms, node.covering, node.detail)

    for same_alias in (True, False):
        for node in list(before):
            match = next(
                (
                    other
                    for other in after
                    if key(other) == key(node) and (other.alias == node.alias or not same_alias)
                ),
                None,
            )
            if match:
                before.remove(node)
                after.remove(match)
    pairs = []
    for same_alias in (True, False):
        for node in list(before):
            match = next(
                (
                    other
                    for other in after
                    if other.table.lower() == node.table.lower()
                    and (other.alias == node.alias or not same_alias)
                ),
                None,
            )
            if match:
                pairs.append((node, match))
                before.remove(node)
                after.remove(match)
    # Several lookups can collapse into one scan (an OR over two indexes, for example).
    for node in list(before):
        scan = next(
            (
                other
                for _, other in pairs
                if other.table.lower() == node.table.lower() and other.kind != p.SEARCH
            ),
            None,
        )
        if scan and node.kind == p.SEARCH:
            pairs.append((node, scan))
            before.remove(node)
    return pairs, before, after


def _sort_findings(old: Plan, new: Plan, engine: str) -> list[Finding]:
    what = "temporary B-tree" if engine == "sqlite" else "sort"
    before = Counter(
        (n.kind, n.detail) for n, _ in p.walk(old) if n.kind in (p.SORT, p.PARTIAL_SORT)
    )
    under_merge = {
        (n.kind, n.detail)
        for n, parent in p.walk(new)
        if parent and parent.kind == p.JOIN and parent.detail.startswith("Merge")
    }
    after = Counter(
        (n.kind, n.detail) for n, _ in p.walk(new) if n.kind in (p.SORT, p.PARTIAL_SORT)
    )
    gone, added = before - after, after - before
    findings = []
    for kind, detail in sorted(added.elements()):
        name = f"for {detail}" if engine == "sqlite" else f"by {detail}"
        other = (p.PARTIAL_SORT if kind == p.SORT else p.SORT, detail)
        if gone[other]:
            gone[other] -= 1
            if kind == p.SORT:
                title = f"new full {what} {name}: an index no longer delivers part of the order"
                findings.append(Finding(REGRESSION, title))
            else:
                title = f"the {what} {name} got smaller: an index now delivers part of the order"
                findings.append(Finding(IMPROVEMENT, title))
        elif (kind, detail) in under_merge:
            title = f"new sort {name} to feed a merge join"
            findings.append(Finding(WARNING, title))
        elif engine == "postgres" and +gone:
            kind_gone, detail_gone = min((+gone).elements())
            gone[kind_gone, detail_gone] -= 1
            title = f"the sort is now by {detail} instead of {detail_gone}"
            findings.append(Finding(WARNING, title))
        else:
            part = "partial " if kind == p.PARTIAL_SORT else ""
            title = f"new {part}{what} {name}"
            note = "Rows are now collected and sorted at run time; before, no such step was needed."
            findings.append(Finding(REGRESSION, title, (note,)))
    for _, detail in sorted((+gone).elements()):
        name = f"for {detail}" if engine == "sqlite" else f"by {detail}"
        findings.append(Finding(IMPROVEMENT, f"the {what} {name} is no longer needed"))
    return findings


def _step_findings(old: Plan, new: Plan) -> list[Finding]:
    kinds = (p.STEP, p.JOIN, p.UNKNOWN)
    before = Counter((n.kind, n.detail) for n, _ in p.walk(old) if n.kind in kinds)
    after = Counter((n.kind, n.detail) for n, _ in p.walk(new) if n.kind in kinds)
    gone, added = before - after, after - before
    if not gone and not added:
        return []
    details = []
    if added:
        details.append("Added: " + ", ".join(detail for _, detail in added.elements()) + ".")
    if gone:
        details.append("Gone: " + ", ".join(detail for _, detail in gone.elements()) + ".")
    if any(kind == p.UNKNOWN for kind, _ in [*added, *gone]):
        details.append("planpin does not recognise some of these steps; please report them.")
    if any(kind == p.JOIN for kind, _ in added):
        return [Finding(WARNING, "the join method changed", tuple(details))]
    if any(detail.startswith("CORRELATED") or detail == "SubPlan" for _, detail in added):
        details.append("A correlated subquery can run once for every outer row.")
    return [Finding(WARNING, "other steps of the plan changed", tuple(details))]


def compare(
    old: Plan, new: Plan, engine: str, catalog: Catalog | None = None, same_sql: bool = True
) -> list[Finding]:
    """Every difference between two plans, worst first. Empty when only aliases differ."""
    if p.without_aliases(old) == p.without_aliases(new):
        return []
    current = catalog or Catalog()
    pairs, gone, added = _pair_accesses(old, new)
    findings = [
        _change(
            before,
            after,
            lambda node: _why_not(node, current, engine, same_sql),
            before.index not in (*current.index_tables, p.PRIMARY_KEY, "ctid"),
        )
        for before, after in pairs
    ]
    for node in added:
        titles = {
            p.FULL_SCAN: f"{node.table}: new full table scan",
            p.INDEX_SCAN: f"{node.table}: new scan of the whole of {_through(node)}",
            p.AUTO_INDEX: f"{node.table}: a temporary index is now built on every run",
        }
        severity = REGRESSION if node.kind in titles else WARNING
        title = titles.get(node.kind, f"{node.table}: the table is now read in one more place")
        findings.append(Finding(severity, title, (f"Now:    {describe(node)}.",)))
    for node in gone:
        title = f"{node.table}: the table is read in one place fewer"
        findings.append(Finding(WARNING, title, (f"Before: {describe(node)}.",)))
    findings += _sort_findings(old, new, engine)
    findings += _step_findings(old, new)
    if not findings:
        orders = [
            [node.alias or node.table for node, _ in p.walk(plan) if node.kind in p.ACCESS]
            for plan in (old, new)
        ]
        if orders[0] != orders[1]:
            detail = f"Before: {', '.join(orders[0])}. Now: {', '.join(orders[1])}."
            findings.append(Finding(WARNING, "the tables are read in a different order", (detail,)))
        else:
            findings.append(Finding(WARNING, "the same steps are arranged differently"))
    order = {REGRESSION: 0, WARNING: 1, IMPROVEMENT: 2}
    return sorted(findings, key=lambda finding: order[finding.severity])
