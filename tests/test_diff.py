import sqlite3

import pytest

from planpin import plan as p
from planpin import postgres, sqlite
from planpin.diff import IMPROVEMENT, REGRESSION, UNCLEAR, WARNING, Finding, compare
from planpin.plan import Catalog, IndexDef, Node

from .conftest import recording, without_aliases

TABLES = """
CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT UNIQUE, city TEXT);
CREATE TABLE orders (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT, day TEXT, total REAL);
"""


def change(sql: str, before: str, after: str, new_sql: str = "") -> list[Finding]:
    """Findings when the schema goes from `before` to `after`, on real databases."""
    databases = []
    for script in (before, after):
        connection = sqlite3.connect(":memory:")
        connection.executescript(TABLES + script)
        databases.append(connection)
    old, new = databases
    try:
        was, now = sqlite.explain(old, sql), sqlite.explain(new, new_sql or sql)
        return compare(
            was.plan,
            now.plan,
            "sqlite",
            sqlite.read_catalog(new),
            same_sql=not new_sql,
            old_indexes=was.indexes,
            words=now.words,
        )
    finally:
        old.close()
        new.close()


def titles(findings: list[Finding]) -> list[tuple[str, str]]:
    return [(finding.severity, finding.title) for finding in findings]


def test_dropped_index() -> None:
    (finding,) = change(
        "SELECT * FROM orders o WHERE o.user_id = 1", "CREATE INDEX i ON orders(user_id);", ""
    )
    assert finding == Finding(
        REGRESSION,
        "orders: index i is no longer used; the whole table is read instead",
        (
            "Before: looks up rows of orders through index i (user_id=?).",
            "Now:    reads every row of orders (full table scan).",
            "Index i does not exist in the current schema. If a migration dropped or renamed it by "
            "accident, put it back.",
        ),
    )


def test_index_exists_but_the_query_defeats_it() -> None:
    index = "CREATE INDEX i ON orders(user_id, day);"
    (finding,) = change(
        "SELECT total FROM orders WHERE user_id = 1",
        index,
        index,
        "SELECT total FROM orders WHERE abs(user_id) = 1",
    )
    assert finding.severity == REGRESSION
    assert "Index i still exists and is unchanged (user_id, day)" in finding.details[2]
    assert "query text changed" in finding.details[2]


def test_index_exists_with_other_columns() -> None:
    (finding,) = change(
        "SELECT total FROM orders WHERE user_id = 1",
        "CREATE INDEX i ON orders(user_id);",
        "CREATE INDEX i ON orders(status);",
    )
    assert finding.details[2] == "Index i was redefined: it was (user_id) and is now (status)."


def test_new_sort() -> None:
    findings = change(
        "SELECT * FROM orders WHERE user_id = 1 ORDER BY day",
        "CREATE INDEX i ON orders(user_id, day);",
        "CREATE INDEX i ON orders(user_id);",
    )
    assert titles(findings) == [(REGRESSION, "new temporary B-tree for ORDER BY")]


def test_partial_sort_becomes_full() -> None:
    findings = change(
        "SELECT * FROM orders ORDER BY day, total", "CREATE INDEX i ON orders(day);", ""
    )
    assert (
        REGRESSION,
        "new full temporary B-tree for ORDER BY: an index no longer delivers part of the order",
    ) in titles(findings)


def test_fewer_columns_narrow_the_search() -> None:
    (finding,) = change(
        "SELECT * FROM orders WHERE user_id = 1 AND status = 'x'",
        "CREATE INDEX i ON orders(user_id, status);",
        "CREATE INDEX i ON orders(user_id);",
    )
    assert finding.severity == REGRESSION
    assert finding.title == "orders: index i narrows the search by fewer columns"
    assert finding.details[2] == "No longer used to narrow the search: status."


def test_search_becomes_walk_of_the_whole_index() -> None:
    (finding,) = change(
        "SELECT status FROM orders WHERE user_id = 1",
        "CREATE INDEX i ON orders(user_id, status);",
        "CREATE INDEX i ON orders(status, user_id);",
    )
    assert finding.severity == REGRESSION
    assert "all of index i is read instead" in finding.title
    assert "from end to end" in finding.details[1]


def test_temporary_index() -> None:
    findings = change(
        "SELECT * FROM users u JOIN orders o ON o.total = u.city",
        "CREATE INDEX i ON orders(total);",
        "",
    )
    assert findings[0].severity == REGRESSION
    assert "a temporary index is built on every run instead" in findings[0].title


def test_or_that_collapses_into_one_scan_names_both_indexes() -> None:
    findings = change(
        "SELECT * FROM orders WHERE user_id = 1 OR day = 'x'",
        "CREATE INDEX a ON orders(user_id); CREATE INDEX b ON orders(day);",
        "CREATE INDEX a ON orders(user_id);",
    )
    regressions = [finding.title for finding in findings if finding.severity == REGRESSION]
    assert regressions == [
        "orders: index a is no longer used; the whole table is read instead",
        "orders: index b is no longer used; the whole table is read instead",
    ]


TWO = "SELECT * FROM orders WHERE user_id = 1 AND status = 'x'"
BOTH = "CREATE INDEX i_user ON orders(user_id); CREATE INDEX i_status ON orders(status);"


def test_dropped_index_with_another_to_fall_back_on() -> None:
    used = "i_user" if "i_user" in str(change(TWO, BOTH, "")) else "i_status"
    other = "i_status" if used == "i_user" else "i_user"
    column = "status" if other == "i_status" else "user_id"
    (finding,) = change(TWO, BOTH, f"CREATE INDEX {other} ON orders({column});")
    assert finding.severity == REGRESSION
    assert finding.title == f"orders: index {other} is used instead of index {used}"
    assert f"Index {used} does not exist in the current schema" in finding.details[-1]


def test_dropped_index_with_a_narrower_one_left() -> None:
    (finding,) = change(
        TWO,
        "CREATE INDEX wide ON orders(user_id, status); CREATE INDEX i ON orders(user_id);",
        "CREATE INDEX i ON orders(user_id);",
    )
    assert finding.severity == REGRESSION
    assert "Index wide does not exist" in finding.details[-1]


def test_planner_prefers_an_added_index() -> None:
    before = "CREATE INDEX i_status ON orders(status);"
    after = before + "CREATE UNIQUE INDEX i_user ON orders(user_id);"
    (finding,) = change(TWO, before, after)
    assert finding.severity == UNCLEAR  # user_id can be NULL, so it need not be one row
    assert "Index i_status still exists and is unchanged (status)" in finding.details[-1]


def test_index_redefined_on_another_column() -> None:
    (finding,) = change(
        TWO, "CREATE INDEX i ON orders(user_id);", "CREATE INDEX i ON orders(status);"
    )
    assert finding.severity == REGRESSION
    assert finding.title == "orders: index i is searched by other columns than before"


def test_other_operator_on_the_same_column_only_warns() -> None:
    index = "CREATE INDEX i ON orders(user_id);"
    sql = "SELECT * FROM orders WHERE user_id > 1"
    assert titles(change(sql, index, index, sql.replace(">", "="))) == [
        (WARNING, "orders: index i is searched differently")
    ]


def test_temporary_index_instead_of_a_scan_only_warns() -> None:
    scan, auto = Node(p.FULL_SCAN, "a"), Node(p.AUTO_INDEX, "a", terms=("x=?",))
    (finding,) = compare((scan,), (auto,), "sqlite")
    assert finding.severity == WARNING
    assert "to build a temporary index (x=?), each time the query runs" in finding.details[1]


def test_same_table_twice_is_not_hidden() -> None:
    findings = change(
        "SELECT * FROM orders a WHERE a.total = 1 AND a.day IN "
        "(SELECT b.day FROM orders b WHERE b.user_id = 2)",
        "CREATE INDEX i ON orders(user_id);",
        "",
    )
    assert titles(findings)[0] == (
        REGRESSION,
        "orders: index i is no longer used; the whole table is read instead",
    )


@pytest.mark.parametrize(
    ("sql", "before", "after", "title"),
    [
        (
            "SELECT * FROM orders WHERE user_id = 1",
            "CREATE INDEX old ON orders(user_id);",
            "CREATE INDEX new ON orders(user_id);",
            "orders: index new is used instead of index old",
        ),
        (
            "SELECT status FROM orders WHERE user_id = 1",
            "CREATE INDEX i ON orders(user_id, status);",
            "CREATE INDEX i ON orders(user_id);",
            "orders: index i no longer holds every column the query needs",
        ),
        (
            "SELECT status FROM orders",
            "CREATE INDEX i ON orders(status);",
            "",
            "orders: index i is no longer used; the table is read directly",
        ),
    ],
)
def test_harmless_changes_warn(sql: str, before: str, after: str, title: str) -> None:
    assert titles(change(sql, before, after)) == [(WARNING, title)]


def test_improvement() -> None:
    findings = change(
        "SELECT * FROM orders WHERE user_id = 1 ORDER BY day",
        "",
        "CREATE INDEX i ON orders(user_id, day);",
    )
    assert titles(findings) == [
        (IMPROVEMENT, "orders: rows are now looked up through index i"),
        (IMPROVEMENT, "the temporary B-tree for ORDER BY is no longer needed"),
    ]


def test_unique_constraint_index_is_explained() -> None:
    (finding,) = change(
        "SELECT * FROM users WHERE email = 'a'",
        "",
        "",
        "SELECT * FROM users WHERE lower(email) = 'a'",
    )
    assert "made by SQLite for a UNIQUE or PRIMARY KEY constraint" in finding.title


def test_primary_key_no_longer_used() -> None:
    (finding,) = change(
        "SELECT * FROM users WHERE id = 1", "", "", "SELECT * FROM users WHERE id + 0 = 1"
    )
    assert finding.title.startswith("users: the primary key is no longer used")


def test_alias_change_alone_is_not_a_change() -> None:
    index = "CREATE INDEX i ON orders(user_id);"
    old, new = (f"SELECT * FROM orders {a} WHERE {a}.user_id = 1" for a in ("o", "x"))
    assert change(old, index, index, new) == []


def search(table: str, index: str) -> Node:
    return Node(p.SEARCH, table, "", index, ("a=?",))


def test_join_order() -> None:
    a, b = search("a", "ia"), search("b", "ib")
    (finding,) = compare((a, b), (b, a), "sqlite")
    assert finding.severity == UNCLEAR
    assert finding.details[:2] == ("Before: a, b.", "Now:    b, a.")
    assert compare((a, b), (a,), "sqlite")[0].severity == WARNING  # one loop fewer


def test_new_table_scan_without_counterpart() -> None:
    a = search("a", "ia")
    (finding,) = compare((a,), (a, Node(p.FULL_SCAN, "b")), "sqlite")
    assert (finding.severity, finding.title) == (REGRESSION, "b: new full table scan")


def test_planpin_cannot_tell_what_correlated_and_unknown_steps_cost() -> None:
    step = Node(p.STEP, detail="CORRELATED SCALAR SUBQUERY")
    (finding,) = compare((), (step, Node(p.UNKNOWN, detail="NEW THING")), "sqlite")
    assert finding.severity == UNCLEAR
    assert "please report" in " ".join(finding.details)
    assert "once for every outer row" in " ".join(finding.details)


def test_every_difference_is_reported() -> None:
    """compare() is empty only for equal plans, whatever pair of recorded plans it is given."""
    for engine, name in (("sqlite", "sqlite-3.54.1"), ("postgres", "postgres-19.0")):
        raw = recording(name)["plans"].values()
        plans = [
            sqlite.normalise(item, "", Catalog())
            if engine == "sqlite"
            else postgres.normalise(item)
            for item in raw
        ]
        for old in plans:
            for new in plans:
                same = without_aliases(old) == without_aliases(new)
                assert bool(compare(old, new, engine)) != same


def test_postgres_wording() -> None:
    plans = recording("postgres-19.0")["plans"]
    old, new = postgres.normalise(plans["index_search"]), postgres.normalise(plans["init_plan"])
    index = IndexDef("users", "btree (id)", ("id",), single=True)
    index_catalog = Catalog(indexes={"users_pkey": index})
    findings = compare(old, new[:1], "postgres", index_catalog, old_indexes=index_catalog.indexes)
    assert findings[0].severity == REGRESSION
    assert "PostgreSQL also prefers a full scan when the table is small" in findings[0].details[2]


def test_postgres_sort_feeding_a_merge_join_belongs_to_the_join() -> None:
    scan = Node(p.INDEX_SCAN, "a", "", "ia")
    sort = Node(p.SORT, detail="a.id", children=(scan,))
    old = (Node(p.JOIN, detail="Hash Join (Inner)", children=(scan,)),)
    new = (Node(p.JOIN, detail="Merge Join (Inner)", children=(sort,)),)
    assert titles(compare(old, new, "postgres")) == [
        (UNCLEAR, "the join method changed"),
        (WARNING, "new sort by a.id, which feeds a merge join"),
    ]
    assert compare((scan,), (sort,), "postgres")[0].title == "new sort by a.id"


def test_partial_sort_of_unknown_size() -> None:
    """Older SQLite prints "RIGHT PART OF ORDER BY" however many columns are left."""
    plan = (Node(p.INDEX_SCAN, "t", "", "i"), Node(p.PARTIAL_SORT, detail="ORDER BY"))
    wide, narrow = (IndexDef("t", f"({', '.join(c)})", c) for c in (("a", "b"), ("a",)))
    old_indexes = {"i": wide}
    same, changed = Catalog(indexes={"i": wide}), Catalog(indexes={"i": narrow})
    assert compare(plan, plan, "sqlite", same, old_indexes=old_indexes) == []
    findings = compare(plan, plan, "sqlite", changed, old_indexes=old_indexes)
    assert (UNCLEAR, "an index may deliver less of the sort order than before") in titles(findings)
