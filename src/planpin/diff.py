"""Compare two plans and say what changed in plain language.

A change passes only if the plans and index definitions show that no more rows are read than
before. When they show the opposite it is a REGRESSION, and when they do not show it either
way it is UNCLEAR. Both fail.
"""

import re
from collections import Counter
from collections.abc import Mapping, Set
from dataclasses import dataclass, field, replace
from itertools import product

from . import plan as p
from .plan import Catalog, IndexDef, Node, Plan

REGRESSION = "regression"
UNCLEAR = "cannot tell"
WARNING = "warning"
IMPROVEMENT = "improvement"
FAILING = frozenset({REGRESSION, UNCLEAR})

# With one of these a query may stop early, and how early depends on the order of the rows.
_STOPS_EARLY = frozenset({"LIMIT", "FETCH", "EXISTS", "MIN", "MAX"})
_WALKS = (p.FULL_SCAN, p.INDEX_SCAN)


@dataclass(frozen=True)
class Finding:
    severity: str
    title: str
    details: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Context:
    engine: str
    catalog: Catalog
    same_sql: bool
    old_indexes: Mapping[str, IndexDef]
    words: Set[str]  # of the new query

    def before(self, node: Node) -> IndexDef | None:
        return self.old_indexes.get(p.index_key(node))

    def after(self, node: Node) -> IndexDef | None:
        return self.catalog.indexes.get(p.index_key(node))

    @property
    def stops_early(self) -> bool:
        return bool(self.words & _STOPS_EARLY)


def _through(node: Node) -> str:
    """Name what a node reads through."""
    if node.kind == p.AUTO_INDEX:
        return "a temporary index"
    if node.index == p.PRIMARY_KEY:
        return "the primary key"
    if node.index.startswith("sqlite_autoindex_"):
        return f"index {node.index} (made by SQLite for a UNIQUE or PRIMARY KEY constraint)"
    return f"index {node.index}" if node.index else "the table"


def describe(node: Node, index: IndexDef | None = None) -> str:
    """One table access as a sentence fragment."""
    terms = f" ({' AND '.join(node.terms)})" if node.terms else ""
    only = ", without reading the table itself" if node.covering else ""
    if node.kind == p.FULL_SCAN:
        if node.detail == "min/max":
            return f"reads every row of {node.table} for min() or max()"
        return f"reads every row of {node.table} (full table scan)"
    if node.kind == p.INDEX_SCAN:
        part = f", which holds only the rows WHERE {index.where}" if index and index.where else ""
        return f"walks {_through(node)} on {node.table} from end to end{part}{only}"
    if node.kind == p.AUTO_INDEX:
        return (
            f"reads every row of {node.table} to build a temporary index{terms}, "
            "each time the query runs"
        )
    if node.kind == p.SEARCH:
        if node.detail == p.ONE_END:
            return f"reads {_through(node)} on {node.table} from one end to the first hit{only}"
        return f"looks up rows of {node.table} through {_through(node)}{terms}{only}"
    return f"reads {node.table} ({node.kind}{', ' + node.detail if node.detail else ''})"


def _constraints(node: Node, index: IndexDef | None) -> Counter[tuple[str, str]]:
    """What narrows a search, as (column, "=" or "<" or ">"). Expressions get their text."""
    found: Counter[tuple[str, str]] = Counter()
    position = 0
    for term in node.terms:
        column = index.columns[position] if index and position < len(index.columns) else ""
        if term.startswith("ANY("):  # skip-scan: this column does not narrow anything
            position += 1
            continue
        match = re.match(r"(<expr>|.*?)\s*([=<>]+)", term, re.DOTALL)
        name, operator = (match[1], match[2]) if match else (term, "other")
        if name in ("<expr>", "rowid"):
            name = column or f"{name} number {position + 1}"
        if operator == "=":
            position += 1
        found[name, operator if operator in ("=", "other") else operator[0]] += 1
    return found


def _missing(old: Counter[tuple[str, str]], new: Counter[tuple[str, str]]) -> list[str]:
    """Columns that narrowed the search before and do not (or less strictly) now."""
    return sorted(
        {
            column
            for (column, operator), count in old.items()
            if new[column, operator] < count
            and not (operator in ("<", ">") and new[column, "="])  # = is at least as strict
        }
    )


def _one_row(node: Node, index: IndexDef | None) -> bool:
    """True when each lookup can find one row at most."""
    if node.index == "ctid":
        return bool(node.terms)
    if not index or not index.single or not node.terms or "ANY (" in "".join(node.terms):
        return False
    constraints = _constraints(node, index)
    return all(constraints[column, "="] for column in index.columns)


def _why_not(old: Node, context: _Context) -> str:
    """Why the old index may no longer be used. Facts first; guesses are worded as guesses."""
    name = _through(old)
    name = name[0].upper() + name[1:]
    before, after = context.before(old), context.after(old)
    if after is None:
        if old.index == p.PRIMARY_KEY:
            return f"Table {old.table} no longer has a primary key that can be searched like this."
        if old.index == "ctid":
            return "The query no longer looks rows up by ctid."
        return (
            f"Index {old.index} does not exist in the current schema. If a migration dropped or "
            "renamed it by accident, put it back."
        )
    if after.table.lower() != old.table.lower():
        return f"{name} belongs to table {after.table} now."
    if old.index == p.PRIMARY_KEY and before and before.definition != after.definition:
        was, now = before.definition, after.definition
        return f"The rows of {old.table} were stored by {was} and are now stored by {now}."
    if before is None:
        return f"{name} exists as {after.definition}; its earlier definition is not known."
    if (before.table, before.definition) != (after.table, after.definition):
        return f"{name} was redefined: it was {before.definition} and is now {after.definition}."
    text = f"{name} still exists and is unchanged {after.definition}, but the planner did not "
    text += "choose it. "
    if context.same_sql:
        text += "The query text is unchanged as well, so look at other indexes, column types, "
        text += "statistics and seed data."
    else:
        text += "The query text changed: a function, a type conversion or a different collation "
        text += "on an indexed column commonly prevents index use."
    if context.engine == "postgres":
        text += " PostgreSQL also prefers a full scan when the table is small."
    return text


def _same_rows(old: Node, new: Node, context: _Context) -> bool:
    """False if the old index held a selection of the rows and the new one may hold more."""
    before, after = context.before(old), context.after(new)
    if old.kind == p.AUTO_INDEX or old.index in (p.PRIMARY_KEY, "ctid") or not old.index:
        return True
    if before is None:
        return after is None and old.index == new.index
    return not before.where or bool(after and after.where == before.where)


def _extends(old: Node, new: Node, context: _Context) -> bool:
    """True when the new index delivers rows in the same order as the old one."""
    before, after = context.before(old), context.after(new)
    if not before or not after:
        return False
    return after.columns[: len(before.columns)] == before.columns


def _renamed(old: Node, new: Node, context: _Context) -> bool:
    """True when columns that no longer exist were replaced one by one in the same index."""
    before, after = context.before(old), context.after(new)
    if not before or not after or old.index != new.index or old.table != new.table:
        return False
    present = context.catalog.columns.get(new.table, frozenset())
    old_shape = [operator for _, operator in _constraints(old, before).elements()]
    new_shape = [operator for _, operator in _constraints(new, after).elements()]
    changed = [
        pair for pair in zip(before.columns, after.columns, strict=False) if len({*pair}) > 1
    ]
    return (
        bool(changed)
        and len(before.columns) == len(after.columns)
        and old_shape == new_shape
        and bool(before.where) == bool(after.where)
        and all(was not in present and now in present for was, now in changed)
    )


def _change(old: Node, new: Node, context: _Context) -> Finding | None:
    """Judge one table access that turned into another. None when nothing changed."""
    table = new.table or old.table
    before, after = context.before(old), context.after(new)
    details = (
        f"Before: {describe(old, before)}.",
        f"Now:    {describe(new, after)}.",
    )
    narrowed = before is not None and bool(before.where)
    same_place = (old.kind, old.index, old.detail) == (new.kind, new.index, new.detail)

    if p.VIRTUAL in (old.kind, new.kind):
        if same_place:
            return None
        title = f"{table}: the virtual table is read with another strategy"
        note = "Only the module behind the table knows what its strategies mean."
        return Finding(UNCLEAR, title, (*details, note))

    if new.kind == p.SEARCH and old.kind == p.SEARCH:
        return _search_change(old, new, context, details)

    if old.kind == p.SEARCH:  # and now everything is read
        what = {
            p.FULL_SCAN: "the whole table is read instead",
            p.INDEX_SCAN: f"all of index {new.index} is read instead",
            p.AUTO_INDEX: "a temporary index is built on every run instead",
        }[new.kind]
        verb = "searched" if old.index == new.index else "used"
        title = f"{table}: {_through(old)} is no longer {verb}; {what}"
        return Finding(REGRESSION, title, (*details, _why_not(old, context)))

    if old.kind == p.AUTO_INDEX:
        if new.kind in _WALKS:
            title = f"{table}: the temporary index is gone, and all rows are read directly"
            note = "Inside a join that happens once for every outer row."
            return Finding(REGRESSION, title, (*details, note))
        missing = _missing(_constraints(old, None), _constraints(new, after))
        if new.kind == p.AUTO_INDEX and not missing:
            return None
        if missing and not _one_row(new, after):
            title = f"{table}: {_through(new)} does not narrow the search by {', '.join(missing)}"
            return Finding(UNCLEAR, title, details)

    if new.kind == p.SEARCH:
        if narrowed and not _same_rows(old, new, context) and not _one_row(new, after):
            title = f"{table}: {_through(new)} is searched instead of walking {_through(old)}"
            note = "Planpin cannot see which of the two reads fewer rows."
            return Finding(UNCLEAR, title, (*details, note, _why_not(old, context)))
        title = f"{table}: rows are now looked up through {_through(new)}"
        return Finding(IMPROVEMENT, title, details)

    # From here on, both plans go through everything they are pointed at.
    if old.kind == p.INDEX_SCAN and not _same_rows(old, new, context):
        title = f"{table}: {_through(old)} no longer limits what is read"
        if before is None:
            return Finding(UNCLEAR, title, (*details, _why_not(old, context)))
        note = f"Only the rows WHERE {before.where} were read before."
        return Finding(REGRESSION, title, (*details, note, _why_not(old, context)))
    if same_place and (before == after or _extends(old, new, context)):
        return None
    if new.kind == p.AUTO_INDEX:
        title = f"{table}: a temporary index is now built on every run"
        return Finding(WARNING, title, (*details, "Every row was read before, too."))
    if old.kind == p.FULL_SCAN and new.kind == p.FULL_SCAN:  # min/max or not
        return Finding(WARNING, f"{table}: the table is read for another purpose", details)
    if new.kind == p.FULL_SCAN:
        title = f"{table}: {_through(old)} is no longer used; the table is read directly"
    elif old.kind == p.FULL_SCAN:
        title = f"{table}: the table is now read by walking {_through(new)}"
    elif old.index == new.index:
        title = f"{table}: {_through(new)} now has other columns"
    else:
        title = f"{table}: {_through(new)} is walked instead of {_through(old)}"
    reason = (_why_not(old, context),) if old.index and old.index != new.index else ()
    if context.stops_early and not _extends(old, new, context):
        note = "The query may stop early, and how early depends on the order of the rows."
        return Finding(UNCLEAR, title, (*details, note, *reason))
    note = "Neither plan narrows down the rows it reads."
    return Finding(WARNING, title, (*details, note, *reason))


def _search_change(
    old: Node, new: Node, context: _Context, details: tuple[str, ...]
) -> Finding | None:
    table = new.table or old.table
    before, after = context.before(old), context.after(new)
    was, now = _constraints(old, before), _constraints(new, after)
    missing = _missing(was, now)
    instead = f"{table}: {_through(new)} is used instead of {_through(old)}"
    reason = (_why_not(old, context),) if old.index != new.index or before != after else ()

    if old.detail == p.ONE_END and new.detail != p.ONE_END:
        title = f"{table}: {_through(old)} is no longer read from one end only"
        return Finding(REGRESSION, title, (*details, *reason))
    if _one_row(new, after) and "IN" not in context.words:
        pass  # nothing can be narrower
    elif missing:
        if _renamed(old, new, context):
            title = f"{table}: {_through(new)} is searched by a renamed column"
            assert before and after  # noqa: S101 - _renamed() needs both
            note = f"It was {before.definition} and is now {after.definition}. The old column no "
            note += "longer exists, so planpin takes this as a rename."
            return Finding(WARNING, title, (*details, note))
        lost = f"No longer used to narrow the search: {', '.join(missing)}."
        fewer = not now - was
        if fewer:
            title = f"{table}: {_through(new)} narrows the search by fewer columns"
        elif old.index == new.index:
            title = f"{table}: {_through(new)} is searched by other columns than before"
        else:
            title = instead
        available = before is not None and context.after(old) == before
        severity = UNCLEAR if available and not fewer and old.index != new.index else REGRESSION
        return Finding(severity, title, (*details, lost, *reason))
    elif not _same_rows(old, new, context):
        title = f"{table}: {_through(new)} may hold more rows than {_through(old)} did"
        if old.index == new.index:
            title = f"{table}: {_through(new)} may hold more rows than before"
        only = f"Only rows WHERE {before.where} were in it before." if before else ""
        return Finding(UNCLEAR, title, (*details, *filter(None, (only,)), *reason))
    elif context.stops_early and not _extends(old, new, context):
        if (old.index, old.terms, old.detail) == (new.index, new.terms, new.detail) and (
            before == after
        ):
            return None
        note = "The query may stop early, and how early depends on the order of the rows."
        title = instead if old.index != new.index else f"{table}: {_through(new)} has other columns"
        return Finding(UNCLEAR, title, (*details, note, *reason))

    if old.index != new.index:
        note = "Every column that narrowed the search before still does."
        if missing:
            note = "Each lookup finds one row at most."
        return Finding(WARNING, instead, (*details, note, *reason))
    if old.covering and not new.covering:
        title = f"{table}: {_through(new)} no longer holds every column the query needs"
        note = "Each match now also needs a read of the table."
        return Finding(WARNING, title, (*details, note))
    if new.covering and not old.covering:
        title = f"{table}: {_through(new)} now answers the query without reading the table"
        return Finding(IMPROVEMENT, title, details)
    if now - was and not was - now:
        title = f"{table}: {_through(new)} narrows the search by more columns"
        return Finding(IMPROVEMENT, title, details)
    if now != was:
        return Finding(WARNING, f"{table}: {_through(new)} is searched differently", details)
    if old.terms != new.terms and [t for t in old.terms if "ANY(" in t] != [
        t for t in new.terms if "ANY(" in t
    ]:
        title = f"{table}: {_through(new)} skips over other columns to search"
        return Finding(UNCLEAR, title, details)
    return None


def _pair_accesses(old: Plan, new: Plan) -> tuple[list[tuple[Node, Node]], list[Node], list[Node]]:
    """Match table accesses. The same table can appear several times, so this is a multiset."""
    before = [node for node, _ in p.walk(old) if node.kind in p.ACCESS]
    after = [node for node, _ in p.walk(new) if node.kind in p.ACCESS]
    pairs: list[tuple[Node, Node]] = []

    def identical(a: Node, b: Node) -> bool:
        return (a.kind, a.table.lower(), a.index, a.terms, a.covering, a.detail) == (
            b.kind,
            b.table.lower(),
            b.index,
            b.terms,
            b.covering,
            b.detail,
        )

    def same_table(a: Node, b: Node) -> bool:
        return a.table.lower() == b.table.lower()

    def unresolved(a: Node, b: Node) -> bool:
        """One of the two is known only by its alias."""
        return b.table.lower() == a.alias.lower() or a.table.lower() == b.alias.lower()

    for alike, same_alias in product((identical, same_table, unresolved), (True, False)):
        for node in list(before):
            for other in after:
                if alike(node, other) and (node.alias == other.alias or not same_alias):
                    pairs.append((node, other))
                    before.remove(node)
                    after.remove(other)
                    break
    # Several lookups can collapse into one scan (an OR over two indexes, for example).
    for node in list(before):
        for _, other in pairs:
            if node.kind == p.SEARCH != other.kind and same_table(node, other):
                pairs.append((node, other))
                before.remove(node)
                break
    return pairs, before, after


@dataclass
class _Block:
    """Tables read one inside the other, outermost first. `repeated`: once per outer row."""

    repeated: bool
    reads: list[str] = field(default_factory=list)


def _blocks(plan: Plan) -> list[_Block]:
    """How often each table access runs depends on this nesting, not on the access itself."""
    blocks = [_Block(False)]

    def visit(node: Node, block: _Block) -> None:
        name = (node.table or node.detail).lower()
        repeated = node.detail.startswith("CORRELATED") or node.detail == "SubPlan"
        if node.kind in p.ACCESS:
            block.reads.append(name)
        elif node.detail.startswith("READ "):
            block.reads.append("a subquery")
        elif node.detail in ("MULTI-INDEX OR", "BitmapOr", "BitmapAnd") or (
            node.detail.startswith("Bitmap Heap Scan")
        ):
            first = next((n for n, _ in p.walk(node.children) if n.kind in p.ACCESS), None)
            block.reads.append(first.table.lower() if first else name)
            return
        elif node.kind == p.JOIN:
            block.reads.append(node.detail)
        starts_block = repeated or node.detail in _BLOCK_STEPS or node.detail.startswith("MERGE (")
        if starts_block or (node.kind == p.SORT and node.detail in _COMPOUND):
            block = _Block(repeated or block.repeated)
            blocks.append(block)
        for child in node.children:
            visit(child, block)

    for node in plan:
        visit(node, blocks[0])
    return [block for block in blocks if block.reads]


_COMPOUND = {"UNION", "EXCEPT", "INTERSECT"}
_BLOCK_STEPS = {
    "CO-ROUTINE",
    "CTE",
    "InitPlan",
    "LEFT",
    "LEFT-MOST SUBQUERY",
    "LIST SUBQUERY",
    "MATERIALIZE",
    "RECURSIVE STEP",
    "RIGHT",
    "SCALAR SUBQUERY",
    "SETUP",
    "SUBQUERY",
    "UNION ALL",
}


def _nesting_finding(old: Plan, new: Plan) -> list[Finding]:
    """Fail when tables are nested in a way that was not there before.

    Leaving loops out is fine, so every new block must be part of an old one.
    """
    available = _blocks(old)
    extra = []
    for block in _blocks(new):
        for candidate in available:
            rest = iter(candidate.reads)
            if (candidate.repeated or not block.repeated) and all(r in rest for r in block.reads):
                available.remove(candidate)
                break
        else:
            extra.append(block)
    if not extra:
        return []

    def text(blocks: list[_Block]) -> str:
        return "; ".join(
            ", ".join(block.reads) + (" (once for every outer row)" if block.repeated else "")
            for block in blocks
        )

    return [
        Finding(
            UNCLEAR,
            "the tables are combined in a different way or order",
            (
                f"Before: {text(_blocks(old)) or 'none'}.",
                f"Now:    {text(_blocks(new))}.",
                "How often each table is read has changed, and a plan does not say how often.",
            ),
        )
    ]


def _sorts(plan: Plan) -> Counter[tuple[str, str]]:
    return Counter(
        (n.kind, n.detail) for n, _ in p.walk(plan) if n.kind in (p.SORT, p.PARTIAL_SORT)
    )


def _left_to_sort(plan: Plan) -> list[int]:
    """How many columns partial sorts still have to sort, where the database says so."""
    return sorted(
        int(node.terms[0].split()[-1])
        for node, _ in p.walk(plan)
        if node.kind == p.PARTIAL_SORT and node.terms
    )


def _sort_findings(old: Plan, new: Plan, context: _Context) -> list[Finding]:
    sqlite = context.engine == "sqlite"
    what = "temporary B-tree" if sqlite else "sort"
    gone, added = _sorts(old) - _sorts(new), _sorts(new) - _sorts(old)
    findings = []

    # One table that was walked from end to end and is now searched: sorting what is found
    # costs no more than the walk, unless the walk could stop early.
    reads = [[n for n, _ in p.walk(plan) if n.kind in p.ACCESS] for plan in (old, new)]
    cheaper = (
        [len(nodes) for nodes in reads] == [1, 1]
        and reads[0][0].kind in _WALKS
        and reads[1][0].kind == p.SEARCH
        and _same_rows(reads[0][0], reads[1][0], context)
        and not context.stops_early
    )
    under_merge = {
        (n.kind, n.detail)
        for n, parent in p.walk(new)
        if parent and parent.kind == p.JOIN and parent.detail.startswith("Merge")
    }
    for kind, detail in sorted(added.elements()):
        name = f"for {detail}" if sqlite else f"by {detail}"
        other = (p.PARTIAL_SORT if kind == p.SORT else p.SORT, detail)
        if gone[other]:
            gone[other] -= 1
            if kind == p.SORT:
                title = f"new full {what} {name}: an index no longer delivers part of the order"
                findings.append(Finding(REGRESSION, title))
            else:
                title = f"the {what} {name} got smaller: an index now delivers part of the order"
                findings.append(Finding(IMPROVEMENT, title))
        elif not sqlite and any(k == kind for k, _ in +gone):
            replaced = min(key for key in +gone if key[0] == kind)
            gone[replaced] -= 1
            title = f"the sort is now by {detail} instead of {replaced[1]}"
            findings.append(Finding(WARNING, title))
        elif (kind, detail) in under_merge:
            title = f"new {what} {name}, which feeds a merge join"
            findings.append(Finding(WARNING, title))
        elif cheaper:
            title = f"new {what} {name}, but only of the rows that are found"
            note = "Before, the order came from walking everything from end to end."
            findings.append(Finding(WARNING, title, (note,)))
        else:
            part = "partial " if kind == p.PARTIAL_SORT else ""
            title = f"new {part}{what} {name}"
            note = "Rows are now collected and sorted at run time; before, no such step was needed."
            findings.append(Finding(REGRESSION, title, (note,)))
    for _, detail in sorted((+gone).elements()):
        name = f"for {detail}" if sqlite else f"by {detail}"
        findings.append(Finding(IMPROVEMENT, f"the {what} {name} is no longer needed"))

    partial = [
        sum(n for (kind, _), n in _sorts(x).items() if kind == p.PARTIAL_SORT) for x in (old, new)
    ]
    left_before, left_after = _left_to_sort(old), _left_to_sort(new)
    unknown = partial[0] == partial[1] and partial != [len(left_before), len(left_after)]
    if unknown and (
        not context.same_sql or context.old_indexes != p.used_indexes(new, context.catalog)
    ):
        title = "an index may deliver less of the sort order than before"
        note = "This version of SQLite does not say how many columns are left to sort."
        findings.append(Finding(UNCLEAR, title, (note,)))
    if len(left_before) == len(left_after) and left_before != left_after:
        more = any(b > a for a, b in zip(left_before, left_after, strict=True))
        title = f"an index delivers {'less' if more else 'more'} of the sort order than before"
        counts = [", ".join(map(str, left)) for left in (left_before, left_after)]
        note = f"Columns left to sort: before {counts[0]}, now {counts[1]}."
        findings.append(Finding(REGRESSION if more else IMPROVEMENT, title, (note,)))
    return findings


# Steps that may appear or disappear without more rows being read. What they contain, and how
# it is nested, is judged separately.
_NEUTRAL = re.compile(
    r"BLOOM FILTER ON .*|CREATE BLOOM FILTER|CO-ROUTINE|MATERIALIZE|MULTI-INDEX OR|INDEX"
    r"|COMPOUND QUERY|LEFT-MOST SUBQUERY|UNION ALL|MERGE \(.*\)|LEFT|RIGHT|CONSTANT ROWS|SETUP"
    r"|(REUSE )?(LIST |SCALAR )?SUBQUERY|READ .*"
    # PostgreSQL
    r"|Hash|Limit|Result|Unique|Append|Merge Append|Gather|Gather Merge|WindowAgg|SetOp.*|Group"
    r"|(Partial |Finalize )?Aggregate .*|Bitmap(Or|And| Heap Scan).*|InitPlan|CTE"
)
_NEUTRAL_IF_ADDED = re.compile(r"Memoize|Materialize|READ SUBQUERY with automatic index")
_NEUTRAL_IF_GONE = re.compile(r"CORRELATED .*|SubPlan|RIGHT-JOIN .*|RECURSIVE STEP|ProjectSet")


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

    def neutral(kind: str, detail: str, extra: re.Pattern[str]) -> bool:
        automatic = detail == "READ SUBQUERY with automatic index" and extra is _NEUTRAL_IF_GONE
        known = _NEUTRAL.fullmatch(detail) or extra.fullmatch(detail)
        return kind == p.STEP and bool(known) and not automatic

    harmless = all(neutral(*key, _NEUTRAL_IF_ADDED) for key in added) and all(
        neutral(*key, _NEUTRAL_IF_GONE) for key in gone
    )
    if any(kind == p.UNKNOWN for kind, _ in [*added, *gone]):
        details.append("planpin does not recognise some of these steps; please report them.")
    if any(detail.startswith("CORRELATED") or detail == "SubPlan" for _, detail in added):
        details.append("A correlated subquery can run once for every outer row.")
    title = "other steps of the plan changed"
    if any(kind == p.JOIN for kind, _ in added):
        title = "the join method changed"
    return [Finding(WARNING if harmless else UNCLEAR, title, tuple(details))]


def compare(
    old: Plan,
    new: Plan,
    engine: str,
    catalog: Catalog | None = None,
    *,
    same_sql: bool = True,
    old_indexes: Mapping[str, IndexDef] | None = None,
    words: Set[str] = frozenset(),
) -> list[Finding]:
    """Every difference between two plans, worst first. Empty when only names differ.

    `old_indexes` are the definitions recorded with the old plan, `words` the words of the
    new query.
    """
    context = _Context(engine, catalog or Catalog(), same_sql, old_indexes or {}, words)
    pairs, gone, added = _pair_accesses(old, new)
    pairs = [
        # The new plan may only have the alias left, which the old one explains.
        (a, replace(b, table=a.table) if b.table.lower() == a.alias.lower() else b)
        for a, b in pairs
    ]
    findings = [found for before, after in pairs if (found := _change(before, after, context))]
    for node in added:
        titles = {
            p.FULL_SCAN: f"{node.table}: new full table scan",
            p.INDEX_SCAN: f"{node.table}: new scan of the whole of {_through(node)}",
            p.AUTO_INDEX: f"{node.table}: a temporary index is now built on every run",
        }
        severity = REGRESSION if node.kind in titles else UNCLEAR
        title = titles.get(node.kind, f"{node.table}: the table is now read in one more place")
        text = f"Now:    {describe(node, context.after(node))}."
        findings.append(Finding(severity, title, (text,)))
    for node in gone:
        title = f"{node.table}: the table is read in one place fewer"
        text = f"Before: {describe(node, context.before(node))}."
        findings.append(Finding(WARNING, title, (text,)))
    findings += _sort_findings(old, new, context)
    findings += _step_findings(old, new)
    if not any(finding.severity in FAILING for finding in findings):
        findings += _nesting_finding(old, new)
    order = {REGRESSION: 0, UNCLEAR: 1, WARNING: 2, IMPROVEMENT: 3}
    return sorted(findings, key=lambda finding: order[finding.severity])
