"""The live PostgreSQL path. Runs only when PLANPIN_TEST_DATABASE_URL is set.

The database must be disposable. tools/record/serve.mjs provides one (PostgreSQL
compiled to WebAssembly) where no server is installed.
"""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from planpin import capture, capturing, plan, postgres, project
from planpin.cli import main
from planpin.errors import PlanpinError

URL_ENV = "PLANPIN_TEST_DATABASE_URL"
pytestmark = pytest.mark.skipif(URL_ENV not in os.environ, reason=f"{URL_ENV} is not set")

SCHEMA = """
CREATE TABLE pp_orders (id integer PRIMARY KEY, customer_id integer NOT NULL, note text);
CREATE INDEX pp_orders_customer ON pp_orders (customer_id);
INSERT INTO pp_orders SELECT i, i % 500, 'note; ' || i FROM generate_series(1, 5000) i;
"""
CONFIG = f"""
engine = "postgres"
schema = ["schema.sql"]
analyze = true
[postgres]
url_env = "{URL_ENV}"
[postgres.settings]
enable_bitmapscan = "off"
"""
QUERY = """
-- name: by_customer
-- param: customer = 7
SELECT note FROM pp_orders WHERE customer_id = :customer;
-- name: remove
-- param: id = 3
DELETE FROM pp_orders WHERE id = :id;
"""


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    (tmp_path / "queries").mkdir()
    (tmp_path / "queries" / "q.sql").write_text(QUERY)
    (tmp_path / "schema.sql").write_text(SCHEMA)
    (tmp_path / "planpin.toml").write_text(CONFIG)
    return tmp_path


def test_dropped_index_is_explained(shop: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = ["--config", str(shop / "planpin.toml")]
    assert main(["update", *config]) == 0
    assert main(["check", *config]) == 0
    with (shop / "schema.sql").open("a") as schema:
        schema.write("DROP INDEX pp_orders_customer;")
    capsys.readouterr()
    assert main(["check", *config]) == 1
    out = capsys.readouterr().out
    assert "index pp_orders_customer is no longer used; the whole table is read" in out
    assert "Index pp_orders_customer does not exist in the current schema" in out
    assert "7" not in (shop / "plans" / "by_customer.json").read_text().split('"plan"')[1]


def test_nothing_is_executed_or_left_behind(shop: Path) -> None:
    config = project.load_config(shop / "planpin.toml")
    scripts = [(Path("schema.sql"), SCHEMA)]
    with postgres.session(scripts, True, URL_ENV, config.settings) as session:
        session.explain("DELETE FROM pp_orders", {})
        assert session._connection.run("SELECT count(*) FROM pp_orders") == [[5000]]
        with pytest.raises(Exception, match="read-only"):
            session._connection.run("DELETE FROM pp_orders")
    with postgres.session([], False, URL_ENV, {}) as session:
        assert session._connection.run("SELECT to_regclass('pp_orders')") == [[None]]
        rows = session._connection.run(
            "SELECT count(*) FROM pg_namespace WHERE nspname LIKE 'planpin%'"
        )
        assert rows == [[0]]


def test_server_refuses_a_second_statement() -> None:
    """The second line of defence, should the tokenizer ever miss a semicolon."""
    with postgres.session([], False, URL_ENV, {}) as session:
        with pytest.raises(Exception, match="multiple commands"):
            session._connection.prepare("EXPLAIN SELECT 1; SELECT 2")
        with pytest.raises(PlanpinError, match="2 statements"):
            session.explain("SELECT 1; SELECT 2", {})


def test_failing_query_does_not_stop_the_others(shop: Path) -> None:
    (shop / "queries" / "a.sql").write_text("-- name: broken\nSELECT nope FROM pp_orders")
    results = project.check(project.load_config(shop / "planpin.toml"))
    assert [result.status for result in results] == ["error", "new", "new"]
    assert 'column "nope" does not exist' in results[0].notes[0]


def connect(driver: str) -> Any:
    driver, _, client_side = driver.partition(" ")
    module = pytest.importorskip(driver, exc_type=ImportError)
    url = urlsplit(os.environ[URL_ENV])
    name = "database" if driver == "pg8000.dbapi" else "dbname"
    connection = module.connect(
        user=url.username,
        host=url.hostname,
        port=url.port or 5432,
        password=url.password,
        **{name: url.path.strip("/")},
    )
    if client_side:  # what Django uses
        connection.cursor_factory = module.ClientCursor
    return connection


DRIVERS = ["pg8000.dbapi", "psycopg", "psycopg client-side", "psycopg2"]


@pytest.fixture(params=DRIVERS)
def connection(request: pytest.FixtureRequest) -> Iterator[Any]:
    connection = connect(request.param)
    try:
        yield connection
    finally:
        connection.close()


def run(connection: Any, sql: str) -> list[Any]:
    cursor = connection.cursor()
    cursor.execute(sql)
    rows = [tuple(row) for row in cursor.fetchall()] if cursor.description else []
    cursor.close()
    return rows


# What the tokenizer has to find, and the same with the tokenizer switched off.
SMUGGLED = [
    "SELECT a FROM victim --\r; DELETE FROM victim WHERE a>\n0",
    "SELECT a FROM victim; DELETE FROM victim; COMMIT",
    "SELECT a FROM victim; COMMIT; DELETE FROM victim",
]


@pytest.mark.parametrize("autocommit", [True, False])
@pytest.mark.parametrize("sql", SMUGGLED)
@pytest.mark.parametrize("tokenizer", ["on", "off"])
def test_a_second_statement_never_reaches_the_table(
    connection: Any, sql: str, autocommit: bool, tokenizer: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if tokenizer == "off":
        monkeypatch.setattr(capturing, "single_statement", lambda text, engine: text)
    connection.autocommit = True
    run(connection, "DROP TABLE IF EXISTS victim")
    run(connection, "CREATE TABLE victim AS SELECT 1 AS a UNION ALL SELECT 2")
    connection.autocommit = autocommit
    try:
        with pytest.raises(
            Exception, match=r"2 statements|3 statements|multiple commands|semicolon"
        ):
            capturing.explain(connection, "postgres", sql)
        assert run(connection, "SELECT count(*) FROM victim") == [(2,)]
    finally:
        if not autocommit:
            connection.rollback()
        connection.autocommit = True
        run(connection, "DROP TABLE victim")


def test_a_function_cannot_write_while_the_query_is_planned(connection: Any) -> None:
    """PostgreSQL runs IMMUTABLE functions of constants for EXPLAIN, too."""
    connection.autocommit = True
    run(connection, "DROP TABLE IF EXISTS victim")
    run(connection, "CREATE TABLE victim (a int)")
    run(
        connection,
        "CREATE OR REPLACE FUNCTION pp_sneaky(int) RETURNS int IMMUTABLE LANGUAGE plpgsql AS "
        "$$ BEGIN EXECUTE 'INSERT INTO victim VALUES (1)'; RETURN $1; END $$",
    )
    try:
        with pytest.raises(Exception, match=r"read-only|not allowed in a non-volatile"):
            capturing.explain(connection, "postgres", "SELECT * FROM victim WHERE a = pp_sneaky(1)")
        assert run(connection, "SELECT count(*) FROM victim") == [(0,)]
    finally:
        run(connection, "DROP FUNCTION pp_sneaky(int)")
        run(connection, "DROP TABLE victim")


def test_an_open_transaction_goes_on_undisturbed(connection: Any) -> None:
    run(connection, "CREATE TEMP TABLE pp_t (id integer PRIMARY KEY)")
    captured = capturing.explain(connection, "postgres", "SELECT * FROM pp_t WHERE id = %s", (1,))
    assert captured.indexes["pp_t_pkey"].columns == ("id",)
    with pytest.raises(Exception, match="nope"):
        capturing.explain(connection, "postgres", "SELECT nope FROM pp_t")
    run(connection, "INSERT INTO pp_t VALUES (1)")  # still writable, and the table still there
    assert run(connection, "SELECT * FROM pp_t") == [(1,)]
    connection.rollback()
    assert run(connection, "SELECT to_regclass('pp_t')") == [(None,)]
    connection.rollback()


def test_capture_on_a_db_api_connection(connection: Any) -> None:
    wrapped = capture(connection)
    cursor = wrapped.cursor()
    cursor.execute("CREATE TEMP TABLE pp_t (id integer PRIMARY KEY)")
    cursor.execute("SELECT * FROM pp_t WHERE id = %s", (1,))
    assert len(cursor.fetchall()) == 0
    (captured,) = wrapped.planpin_plans
    assert captured.explained.engine == "postgres"
    assert [n.table for n, _ in plan.walk(captured.explained.plan) if n.table] == ["pp_t"]
    connection.rollback()


def test_partial_index_and_invisible_work(shop: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = ["--config", str(shop / "planpin.toml")]
    schema = shop / "schema.sql"
    schema.write_text(
        SCHEMA
        + "CREATE INDEX pp_partial ON pp_orders (id) WHERE note = 'x';\n"
        + "CREATE TABLE pp_lines (order_id integer REFERENCES pp_orders);\n"
    )
    (shop / "queries" / "q.sql").write_text(
        "-- name: q\nSELECT customer_id FROM pp_orders WHERE note = 'x';\n"
        "-- name: d\nDELETE FROM pp_orders WHERE id = 1;\n"
    )
    assert main(["update", *config]) == 0
    schema.write_text(schema.read_text().replace("CREATE INDEX pp_partial", "-- "))
    capsys.readouterr()
    assert main(["check", *config]) == 1
    out = capsys.readouterr().out
    assert "pp_orders: index pp_partial no longer limits what is read" in out
    assert "pp_orders has triggers or foreign keys" in out


def test_a_rejected_statement_is_not_repeated(
    shop: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with (shop / "schema.sql").open("a") as schema:
        schema.write("CREATE ROLE x BADOPT PASSWORD 'S3cretPw';")
    assert main(["check", "--config", str(shop / "planpin.toml")]) == 2
    captured = capsys.readouterr()
    assert "S3cretPw" not in captured.out + captured.err
    assert "schema.sql:5: PostgreSQL rejected the statement" in captured.err


def test_a_table_of_the_same_name_elsewhere_does_not_interfere(
    shop: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The indexes of public.pp_orders say nothing about the one in planpin's schema."""

    def outside(*statements: str) -> None:  # one connection at a time, for PGlite
        connection = connect("pg8000.dbapi")
        connection.autocommit = True
        for sql in statements:
            run(connection, sql)
        connection.close()

    partial = "CREATE INDEX pp_partial ON pp_orders (customer_id) WHERE note = 'x';"
    config = ["--config", str(shop / "planpin.toml")]
    (shop / "queries" / "q.sql").write_text(
        QUERY + "-- name: p\nSELECT id FROM pp_orders WHERE note = 'x' ORDER BY customer_id;"
    )
    try:
        outside(
            "CREATE TABLE pp_orders (id integer, customer_id integer, note text)",
            "CREATE INDEX pp_orders_customer ON pp_orders (customer_id)",
            partial,
        )
        (shop / "schema.sql").write_text(SCHEMA + partial)
        assert main(["update", *config]) == 0
        changed = SCHEMA.replace("(customer_id);", "(id, customer_id);")
        (shop / "schema.sql").write_text(changed)
        capsys.readouterr()
        assert main(["check", *config]) == 1
    finally:
        outside("DROP TABLE pp_orders")
    out = capsys.readouterr().out
    assert "Index pp_orders_customer was redefined" in out
    assert "Index pp_partial does not exist in the current schema" in out
