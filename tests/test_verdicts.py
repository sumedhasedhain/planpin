"""Verdicts of `check`, compared with the work SQLite really does.

SQLite's progress handler counts virtual machine steps. That measure knows nothing about
planpin, so it shows whether a change that passes was harmless.
"""

import random
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from planpin.cli import main

TABLES = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, email, city, parent);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INT, placed_on INT, status TEXT,
                     total INT, note TEXT);
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200)
  INSERT INTO customers SELECT i, 'c' || i, 'city' || (i % 10), i / 2 FROM n;
WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 4000)
  INSERT INTO orders SELECT i, 1 + i * 7 % 200, i * 13 % 365,
    CASE WHEN i % 100 = 0 THEN 'open' ELSE 'done' END, i * 31 % 1009, 'Note ' || (i % 400) FROM n;
"""


def steps(script: str, sql: str) -> int:
    """Run the statement and count SQLite VM steps."""
    count = 0

    def tick() -> int:
        nonlocal count
        count += 1
        return 0

    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript(TABLES + script)
        connection.set_progress_handler(tick, 1)
        connection.execute(sql).fetchall()
        connection.set_progress_handler(None, 0)
    return count


class Shop:
    """A project whose schema and query can change between update and check."""

    def __init__(self, folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.folder, self.capsys = folder, capsys
        (folder / "queries").mkdir()
        (folder / "planpin.toml").write_text('engine = "sqlite"\nschema = ["s.sql"]\n')

    def run(self, command: str, script: str, sql: str) -> tuple[int, str]:
        (self.folder / "s.sql").write_text(TABLES + script)
        (self.folder / "queries" / "q.sql").write_text(f"-- name: q\n{sql}\n")
        code = main([command, "--config", str(self.folder / "planpin.toml")])
        captured = self.capsys.readouterr()
        return code, captured.out + captured.err

    def change(self, before: str, after: str, sql: str, new_sql: str = "") -> tuple[int, str]:
        assert self.run("update", before, sql)[0] == 0
        return self.run("check", after, new_sql or sql)


@pytest.fixture
def shop(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Shop:
    return Shop(tmp_path, capsys)


REBUILD = "CREATE TABLE t (a INTEGER, b, c{key}); INSERT INTO t SELECT id, total, note FROM orders;"
REBUILD += "CREATE INDEX tb ON t (b);"

WORSE = {
    "partial index dropped": (
        "CREATE INDEX i ON orders (placed_on) WHERE status = 'open';",
        "",
        "SELECT note FROM orders WHERE status = 'open'",
        ["Only the rows WHERE status = 'open' were read before.", "Index i does not exist"],
    ),
    "partial index made complete": (
        "CREATE INDEX i ON orders (placed_on) WHERE status = 'open';",
        "CREATE INDEX i ON orders (placed_on);",
        "SELECT note FROM orders INDEXED BY i WHERE status = 'open' ORDER BY placed_on",
        ["Index i was redefined: it was (placed_on) WHERE status = 'open' and is now (placed_on)."],
    ),
    "max() next to max() of a key of the same name": (
        "CREATE INDEX i ON orders (total);",
        "",
        "SELECT (SELECT max(id) FROM customers), (SELECT max(total) FROM orders)",
        ["reads every row of orders for min() or max()", "Index i does not exist"],
    ),
    "max() of a column that a subquery calls id": (
        "CREATE INDEX i ON orders (total);",
        "",
        "SELECT max(id) FROM (SELECT total AS id FROM orders)",
        ["reads every row of orders for min() or max()"],
    ),
    "max() within a group": (
        "CREATE INDEX i ON orders (status, total);",
        "CREATE INDEX i ON orders (status);",
        "SELECT max(total) FROM orders WHERE status = 'done'",
        ["how early depends on the order of the rows", "Index i was redefined"],
    ),
    "index redefined, another one steps in": (
        "CREATE INDEX st ON orders (status); CREATE INDEX i ON orders (customer_id, placed_on);",
        "CREATE INDEX st ON orders (status); CREATE INDEX i ON orders (total);",
        "SELECT note FROM orders WHERE customer_id = 5 AND placed_on > 3 AND status = 'done'",
        [
            "index st is used instead of index i",
            "it was (customer_id, placed_on) and is now (total)",
        ],
    ),
    "new index attracts the planner": (
        "CREATE INDEX i ON orders (customer_id);",
        "CREATE INDEX i ON orders (customer_id); CREATE INDEX st ON orders (status, total);",
        "SELECT note FROM orders WHERE customer_id = 5 AND status = 'done' AND total > 1",
        ["cannot tell", "Index i still exists and is unchanged (customer_id)"],
    ),
    "one of two expressions leaves the index": (
        "CREATE INDEX i ON orders (lower(note), lower(status));",
        "CREATE INDEX i ON orders (lower(status));",
        "SELECT total FROM orders WHERE lower(note) = 'note 5' AND lower(status) = 'done'",
        [
            "narrows the search by fewer columns",
            "No longer used to narrow the search: lower(note).",
        ],
    ),
    "expression replaced by another": (
        "CREATE INDEX i ON orders (lower(note));",
        "CREATE INDEX i ON orders (lower(status));",
        "SELECT total FROM orders WHERE lower(note) = 'note 5' AND lower(status) = 'done'",
        ["No longer used to narrow the search: lower(note)."],
    ),
    "table in brackets with an alias": (
        "CREATE INDEX i ON orders (customer_id);",
        "",
        "SELECT o.note FROM (orders) AS o WHERE o.customer_id = 5",
        ["orders: index i is no longer used; the whole table is read instead"],
    ),
    "alias with two meanings": (
        "CREATE INDEX i ON orders (customer_id);",
        "",
        "SELECT (SELECT x.city FROM customers x WHERE x.id = 3), "
        "(SELECT count(x.note) FROM orders x WHERE x.customer_id = 5)",
        ["orders: index i is no longer used", "Index i does not exist in the current schema"],
    ),
    "foreign key lookup, enforced": (
        "PRAGMA foreign_keys = ON; CREATE TABLE child (c INT REFERENCES customers (id));"
        "INSERT INTO child SELECT 1 + id % 100 FROM orders; CREATE INDEX i ON child (c);",
        "PRAGMA foreign_keys = ON; CREATE TABLE child (c INT REFERENCES customers (id));"
        "INSERT INTO child SELECT 1 + id % 100 FROM orders;",
        "DELETE FROM customers WHERE id = 150",
        ["child: index i is no longer used"],
    ),
}


@pytest.mark.parametrize("case", WORSE)
def test_more_work_fails_with_a_true_reason(shop: Shop, case: str) -> None:
    before, after, sql, expected = WORSE[case]
    assert steps(after, sql) > 3 * steps(before, sql)
    code, out = shop.change(before, after, sql)
    assert code == 1, out
    for text in expected:
        assert text in out


def test_primary_key_removed(shop: Shop) -> None:
    sql = "SELECT c FROM t WHERE a = 7 AND b = 217"
    before, after = REBUILD.format(key=", PRIMARY KEY (a)"), REBUILD.format(key="")
    code, out = shop.change(before, after, sql)
    assert code == 1, out
    assert "index tb is used instead of the primary key" in out
    assert "The rows of t were stored by (a) and are now stored by (rowid)." in out


BETTER = {
    "column renamed together with its index and query": (
        "CREATE INDEX i ON orders (customer_id);",
        "ALTER TABLE orders RENAME COLUMN customer_id TO buyer; CREATE INDEX i ON orders (buyer);",
        "SELECT note FROM orders WHERE customer_id = 5",
        "SELECT note FROM orders WHERE buyer = 5",
    ),
    "search and small sort instead of a full walk": (
        "CREATE INDEX i ON orders (placed_on);",
        "CREATE INDEX i ON orders (placed_on); CREATE INDEX c ON orders (customer_id);",
        "SELECT note FROM orders WHERE customer_id = 5 ORDER BY placed_on",
        "",
    ),
    "index renamed": (
        "CREATE INDEX i ON orders (customer_id);",
        "CREATE INDEX j ON orders (customer_id);",
        "SELECT note FROM orders WHERE customer_id = 5",
        "",
    ),
    "index made wider": (
        "CREATE INDEX i ON orders (customer_id);",
        "CREATE INDEX i ON orders (customer_id, placed_on);",
        "SELECT note FROM orders WHERE customer_id = 5",
        "",
    ),
}


@pytest.mark.parametrize("case", BETTER)
def test_no_false_alarm(shop: Shop, case: str) -> None:
    before, after, sql, new_sql = BETTER[case]
    assert steps(after, new_sql or sql) <= 2 * steps(before, sql)
    code, out = shop.change(before, after, sql, new_sql)
    assert code == 0, out


def test_new_sort_after_a_walk_that_could_stop_early_fails(shop: Shop) -> None:
    before = "CREATE INDEX i ON orders (placed_on, total);"
    after = "CREATE INDEX i ON orders (total, placed_on);"
    sql = "SELECT placed_on FROM orders WHERE total > 5 ORDER BY placed_on LIMIT 1"
    assert steps(after, sql) > 100 * steps(before, sql)
    code, out = shop.change(before, after, sql)
    assert code == 1
    assert "new temporary B-tree for ORDER BY" in out


def test_partial_sort_that_grows(shop: Shop) -> None:
    code, out = shop.change(
        "CREATE INDEX i ON orders (status, placed_on);",
        "CREATE INDEX i ON orders (status);",
        "SELECT * FROM orders ORDER BY status, placed_on, total",
    )
    assert code == 1
    exact = "Columns left to sort: before 1, now 2."
    assert exact in out or "does not say how many columns are left to sort" in out


def test_full_text_search_that_becomes_a_scan(shop: Shop) -> None:
    try:
        steps("CREATE VIRTUAL TABLE f USING fts5(b)", "SELECT 1")
    except sqlite3.OperationalError:
        pytest.skip("this SQLite has no FTS5")
    table = "CREATE VIRTUAL TABLE f USING fts5(b);"
    code, out = shop.change(
        table, table, "SELECT b FROM f WHERE f MATCH 'x'", "SELECT b FROM f WHERE b LIKE '%x%'"
    )
    assert code == 1
    assert "read with another strategy" in out


def test_triggers_and_unenforced_keys_are_pointed_out(shop: Shop) -> None:
    script = (
        "CREATE TABLE child (c INT REFERENCES customers (id));"
        "CREATE TRIGGER d AFTER DELETE ON customers BEGIN "
        "DELETE FROM orders WHERE customer_id = old.id; END;"
    )
    code, out = shop.change(script, script, "DELETE FROM customers WHERE id = 5")
    assert code == 0
    assert "customers has triggers. SQLite does not show the queries inside them" in out
    assert "put PRAGMA foreign_keys = ON in the schema" in out
    for sql in (
        "SELECT * FROM customers WHERE id = 5",
        "INSERT INTO orders (id) SELECT id FROM customers",
        "DELETE FROM orders WHERE id IN (SELECT id FROM customers)",
    ):
        code, out = shop.change(script, script, sql)
        assert "customers has triggers" not in out
        assert "Foreign keys refer" not in out
    for sql in (
        "UPDATE OR IGNORE main.customers AS c SET city = 1 WHERE id = 5",
        "INSERT OR REPLACE INTO [customers] (id) VALUES (5)",
        "REPLACE INTO customers (id) VALUES (5)",
        "WITH x AS (SELECT 1) DELETE FROM main . customers WHERE id = 5",
    ):
        code, out = shop.change(script, script, sql)
        assert "customers has triggers" in out, sql


COLUMNS = ["customer_id", "placed_on", "status", "total", "note", "lower(note)"]
VALUES = {
    "customer_id": "5",
    "placed_on": "200",
    "status": "'done'",
    "total": "500",
    "note": "'Note 7'",
    "lower(note)": "'note 7'",
}


def random_index(rng: random.Random, name: str) -> str:
    if rng.random() < 0.15:
        return f"CREATE INDEX {name} ON customers ({rng.choice(['city', 'parent', 'email'])});"
    columns = ", ".join(rng.sample(COLUMNS, rng.randint(1, 3)))
    where = rng.choice(["", "", "", " WHERE status = 'open'", " WHERE total > 900"])
    return f"CREATE INDEX {name} ON orders ({columns}){where};"


def random_condition(rng: random.Random, prefix: str) -> str:
    column = rng.choice(COLUMNS)
    value = rng.choice([VALUES[column], VALUES[column], "'open'" if column == "status" else "950"])
    name = column.replace("(", f"({prefix}") if "(" in column else prefix + column
    return f"{name} {rng.choice(['=', '=', '=', '>', '<'])} {value}"


def random_query(rng: random.Random) -> str:
    where = " AND ".join(random_condition(rng, "o.") for _ in range(rng.randint(1, 3)))
    if rng.random() < 0.15:
        where += f" OR {random_condition(rng, 'o.')}"
    if rng.random() < 0.2:
        where = f"o.status = 'open' AND ({where})"
    tail = rng.choice(["", "", " ORDER BY o.placed_on", " ORDER BY o.total, o.note"])
    column = rng.choice(["placed_on", "total", "id"])
    return rng.choice(
        [
            f"SELECT o.note FROM orders o WHERE {where}{tail}",
            f"SELECT o.note FROM orders o WHERE {where}{tail}",
            f"SELECT o.* FROM (orders) AS o WHERE {where}{tail}",
            f"SELECT {rng.choice(['min', 'max'])}(o.{column}) FROM orders o WHERE {where}",
            f"SELECT (SELECT max(id) FROM customers), (SELECT max(o.{column}) FROM orders o)",
            f"SELECT o.status, count(*) FROM orders o WHERE {where} GROUP BY o.status",
            f"SELECT c.city, o.note FROM customers c JOIN orders o ON o.customer_id = c.id "
            f"WHERE {where}{tail}",
            f"SELECT c.city FROM customers c WHERE c.parent = 9 AND c.id IN "
            f"(SELECT o.customer_id FROM orders o WHERE {where})",
            f"SELECT c.city FROM customers c WHERE c.city = 'city3' AND EXISTS "
            f"(SELECT 1 FROM orders o WHERE o.customer_id = c.id AND {where})",
            f"WITH r AS (SELECT * FROM orders o WHERE {where} LIMIT 50) "
            f"SELECT a.note FROM r a JOIN customers c ON c.id = a.customer_id",
        ]
    )


def random_cases(seed: int) -> Iterator[tuple[str, str, str]]:
    rng = random.Random(seed)  # noqa: S311
    while True:
        names = ["i", "j", "k"][: rng.randint(1, 3)]
        before = {name: random_index(rng, name) for name in names}
        after = dict(before)
        name = rng.choice(names)
        action = rng.choice(["drop", "drop", "redefine", "add"])
        if action == "drop":
            del after[name]
        elif action == "redefine":
            after[name] = random_index(rng, name)
        else:
            after["z"] = random_index(rng, "z")
        yield "".join(before.values()), "".join(after.values()), random_query(rng)


# A pass may cost a constant factor: a lookup in the table for each row found, building a
# temporary index instead of one scan, or a small sort.
FACTOR, SLACK = 4, 300


@pytest.mark.parametrize("seed", range(4))
def test_a_pass_never_means_much_more_work(shop: Shop, seed: int) -> None:
    cases = random_cases(seed)
    passed = failed = 0
    for _ in range(60):
        before, after, sql = next(cases)
        try:
            old, new = steps(before, sql), steps(after, sql)
        except sqlite3.InternalError:  # a bug in SQLite: "internal query planner error"
            continue
        code, out = shop.change(before, after, sql)
        assert code in (0, 1), out
        failed += code
        if code == 0:
            passed += 1
            assert new <= FACTOR * old + SLACK, f"{before}\n{after}\n{sql}\n{old} -> {new}\n{out}"
    assert passed > 10  # it would be easy to be safe by failing everything
    assert failed > 5
