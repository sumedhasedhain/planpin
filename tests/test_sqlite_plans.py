"""Normalisation, checked against plans recorded from real SQLite versions."""

import sqlite3
from dataclasses import replace
from typing import Any

import pytest

from planpin import plan as p
from planpin import sqlite
from planpin.errors import PlanpinError
from planpin.plan import Catalog, Node, Plan, render

from .conftest import CORPUS, recording, without_aliases

OLDEST = "3.28.0"
VERSIONS = ["3.28.0", "3.35.0", "3.39.3", "3.45.2", "3.54.1"]
QUERIES: dict[str, str] = CORPUS["sqlite"]["queries"]

# Everything else in the corpus must normalise to the same plan on every version. These are
# different decisions (or steps older versions did not print), not different wording.
REAL_DIFFERENCES = {
    "materialized": "3.45 runs the first subquery as a co-routine",
    "auto_index": "3.45 adds a Bloom filter",
    "count_distinct": "3.28 and 3.35 do not print the B-tree of count(DISTINCT)",
    "aliased_cte": "3.35 joins with an automatic index, 3.45 adds a Bloom filter",
    "cte_named_like_a_table": "as aliased_cte",
    "union": "3.54 merges two sorted inputs instead of using a temporary B-tree",
}


def recorded(version: str, name: str, catalog: Catalog) -> Plan:
    rows = recording(f"sqlite-{version}")["plans"][name]
    return sqlite.normalise(rows, QUERIES[name], catalog)


def without_sort_counts(plan: Plan) -> Plan:
    """Older versions do not say how many columns a partial sort still has to sort."""
    return tuple(
        replace(
            node,
            terms=() if node.kind == p.PARTIAL_SORT else node.terms,
            children=without_sort_counts(node.children),
        )
        for node in plan
    )


@pytest.mark.parametrize("name", QUERIES)
def test_versions_agree(name: str, catalog: Catalog) -> None:
    plans = {version: recorded(version, name, catalog) for version in VERSIONS}
    plans = {version: without_sort_counts(plan) for version, plan in plans.items()}
    differing = [v for v in VERSIONS if without_aliases(plans[v]) != without_aliases(plans[OLDEST])]
    assert bool(differing) == (name in REAL_DIFFERENCES), differing


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("name", ["aliased_cte", "aliased_view", "cte_named_like_a_table"])
def test_alias_of_a_subquery_is_not_a_table(version: str, name: str, catalog: Catalog) -> None:
    lines = render(recorded(version, name, catalog))
    assert [line for line in lines if "scan" in line] == ["  full-scan orders"]
    assert sum(line.startswith("READ SUBQUERY") for line in lines) == 2


@pytest.mark.parametrize("version", VERSIONS)
def test_every_line_is_recognised(version: str, catalog: Catalog) -> None:
    for name in QUERIES:
        nodes = [node for node, _ in p.walk(recorded(version, name, catalog))]
        assert nodes, name
        assert not [node.detail for node in nodes if node.kind == p.UNKNOWN], name


def test_running_sqlite_is_recognised(corpus_db: sqlite3.Connection) -> None:
    for name, sql in QUERIES.items():
        plan = sqlite.explain(corpus_db, sql).plan
        assert not [n.detail for n, _ in p.walk(plan) if n.kind == p.UNKNOWN], name


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("full_scan", ["full-scan orders"]),
        ("two_term_search", ["search orders via idx_orders_user (user_id=? AND status=?)"]),
        ("covering_search", ["search orders via idx_orders_user (user_id=?) [index only]"]),
        ("rowid_lookup", ["search users via PRIMARY KEY (rowid=?)"]),
        ("quoted_names", ["search line items via idx line order (order_id=?)"]),
        ("max_without_index", ["full-scan orders [min/max]"]),
        (
            "min_with_index",
            ["search orders via idx_orders_created [index only] [first or last entry]"],
        ),
        ("partial_sort", ["index-scan orders via idx_orders_created", "partial-sort [ORDER BY]"]),
        (
            "self_join",
            [
                "search orders as a via PRIMARY KEY (rowid=?)",
                "search orders as b via idx_orders_user (user_id=?)",
            ],
        ),
        (
            "aliased_view",
            [
                "MATERIALIZE",
                "  full-scan orders",
                "  sort [ORDER BY]",
                "READ SUBQUERY",
                "READ SUBQUERY",
            ],
        ),
        (
            "coroutine",
            [
                "CO-ROUTINE",
                "  index-scan orders via idx_orders_user",
                "READ SUBQUERY",
                "sort [GROUP BY]",
            ],
        ),
    ],
)
def test_known_plans(version: str, name: str, expected: list[str], catalog: Catalog) -> None:
    assert render(without_sort_counts(recorded(version, name, catalog))) == expected


def explain(connection: sqlite3.Connection, sql: str) -> list[str]:
    return render(sqlite.explain(connection, sql).plan)


def test_alias_without_index_names_the_table(corpus_db: sqlite3.Connection) -> None:
    assert explain(corpus_db, "SELECT * FROM orders o WHERE total = 1") == ["full-scan orders as o"]
    assert explain(corpus_db, "SELECT * FROM orders AS [x y] WHERE total = 1") == [
        "full-scan orders as x y"
    ]


def test_cte_that_shadows_a_table_does_not_hide_its_scan(corpus_db: sqlite3.Connection) -> None:
    for source, line in (("main.orders", "orders"), ("orders x", "x")):
        name = "x" if source == "orders x" else "orders"
        sql = (
            f"WITH {name} AS MATERIALIZED (SELECT * FROM {source} WHERE total = 1) "
            f"SELECT * FROM {name} a, {name} b"
        )
        assert f"  full-scan {line}" in explain(corpus_db, sql)


def test_view_is_seen_through(corpus_db: sqlite3.Connection) -> None:
    corpus_db.execute("CREATE VIEW big AS SELECT oo.* FROM orders oo WHERE oo.total > 5")
    assert explain(corpus_db, "SELECT * FROM big") == ["full-scan orders as oo"]


def test_max_of_the_rowid_is_not_a_scan(corpus_db: sqlite3.Connection) -> None:
    for sql in ("SELECT max(id) FROM users", 'SELECT min(u."id") FROM users u'):
        (line,) = explain(corpus_db, sql)
        assert "via PRIMARY KEY [first or last entry]" in line


def test_virtual_table(corpus_db: sqlite3.Connection) -> None:
    (line,) = explain(corpus_db, "SELECT * FROM json_each('[1]')")
    assert line.startswith("virtual json_each [strategy ")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Formats taken from the SQLite source (wherecode.c, expr.c, select.c).
        ("SEARCH orders EXISTS USING INDEX idx_orders_user (user_id=?)",
         Node(p.SEARCH, "orders", "", "idx_orders_user", ("user_id=?",))),
        ("SCAN orders EXISTS", Node(p.FULL_SCAN, "orders")),
        ("SEARCH orders USING INDEX idx_orders_user (ANY(user_id) AND status=?)",
         Node(p.SEARCH, "orders", "", "idx_orders_user", ("ANY(user_id)", "status=?"))),
        ("SEARCH orders USING AUTOMATIC PARTIAL COVERING INDEX (total=?)",
         Node(p.AUTO_INDEX, "orders", terms=("total=?",))),
        ("USING ROWID SEARCH ON TABLE users FOR IN-OPERATOR",
         Node(p.SEARCH, "users", "", p.PRIMARY_KEY, detail="for IN")),
        ("USING INDEX idx_orders_user FOR IN-OPERATOR",
         Node(p.SEARCH, "orders", "", "idx_orders_user", detail="for IN")),
        ("REUSE LIST SUBQUERY 4", Node(p.STEP, detail="REUSE LIST SUBQUERY")),
        ("RIGHT-JOIN orders", Node(p.STEP, detail="RIGHT-JOIN orders")),
        ("SOMETHING FROM THE FUTURE 9", Node(p.UNKNOWN, detail="SOMETHING FROM THE FUTURE 9")),
    ],
)  # fmt: skip
def test_rare_lines(text: str, expected: Node, catalog: Catalog) -> None:
    assert sqlite.normalise([(2, 0, 0, text)], "SELECT 1", catalog) == (expected,)


def test_statement_is_not_executed(corpus_db: sqlite3.Connection) -> None:
    corpus_db.execute("INSERT INTO orders (total) VALUES (1)")
    sqlite.explain(corpus_db, "DELETE FROM orders")
    assert corpus_db.execute("SELECT count(*) FROM orders").fetchone() == (1,)


def test_row_factory_of_the_caller_is_left_alone(corpus_db: sqlite3.Connection) -> None:
    corpus_db.row_factory = sqlite3.Row
    assert explain(corpus_db, QUERIES["full_scan"]) == ["full-scan orders"]
    assert corpus_db.row_factory is sqlite3.Row


def test_old_sqlite_is_refused(
    corpus_db: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 23, 1))
    with pytest.raises(PlanpinError, match="too old"):
        sqlite.explain(corpus_db, "SELECT 1")


@pytest.mark.parametrize(
    "bad",
    [
        3,
        {"kind": "teleport"},
        {"kind": "search", "table": 4},
        {"kind": "search", "terms": "a"},
        {"kind": "step", "children": [None]},
    ],
)
def test_malformed_nodes(bad: Any) -> None:
    with pytest.raises(PlanpinError):
        p.node_from_dict(bad)


def test_round_trip(catalog: Catalog) -> None:
    for name in QUERIES:
        for node in recorded("3.54.1", name, catalog):
            assert p.node_from_dict(node.to_dict()) == node
