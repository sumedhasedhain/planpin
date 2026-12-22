"""The live PostgreSQL path. Runs only when PLANPIN_TEST_DATABASE_URL is set.

The database must be disposable. tools/record/serve.mjs provides one (PostgreSQL
compiled to WebAssembly) where no server is installed.
"""

import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from planpin import capture, plan, postgres, project
from planpin.capturing import catalog_of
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


def test_capture_on_a_db_api_connection() -> None:
    import pg8000.dbapi

    url = urlsplit(os.environ[URL_ENV])
    connection = pg8000.dbapi.connect(
        url.username,
        host=url.hostname,
        port=url.port or 5432,
        password=url.password,
        database=url.path.strip("/"),
    )
    try:
        wrapped = capture(connection)
        cursor = wrapped.cursor()
        cursor.execute("CREATE TEMP TABLE pp_t (id integer PRIMARY KEY)")
        cursor.execute("SELECT * FROM pp_t WHERE id = %s", (1,))
        assert cursor.fetchall() == ()
        (captured,) = wrapped.planpin_plans
        assert captured.explained.engine == "postgres"
        assert [n.table for n, _ in plan.walk(captured.explained.plan) if n.table] == ["pp_t"]
        assert "pp_t_pkey" in catalog_of(connection, "postgres").index_tables
        connection.rollback()
    finally:
        connection.close()
