import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from planpin import sqlite
from planpin.plan import Catalog, Plan

pytest_plugins = ["pytester"]
DATA = Path(__file__).parent / "data"
CORPUS: dict[str, Any] = json.loads((DATA / "corpus.json").read_text("utf-8"))


def recording(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((DATA / "recorded" / f"{name}.json").read_text("utf-8"))
    return data


def without_aliases(plan: Plan) -> Plan:
    return tuple(replace(n, alias="", children=without_aliases(n.children)) for n in plan)


@pytest.fixture
def corpus_db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    for statement in CORPUS["sqlite"]["schema"]:
        connection.execute(statement)
    yield connection
    connection.close()


@pytest.fixture
def catalog(corpus_db: sqlite3.Connection) -> Catalog:
    return sqlite.read_catalog(corpus_db)


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """A small SQLite project on disk."""
    (tmp_path / "queries").mkdir()
    (tmp_path / "schema.sql").write_text(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer INTEGER, status TEXT, day TEXT);\n"
        "CREATE INDEX idx_customer ON orders (customer, day);\n"
    )
    (tmp_path / "queries" / "orders.sql").write_text(
        "-- name: by_customer\n-- param: c = 1\n"
        "SELECT * FROM orders AS o WHERE o.customer = :c ORDER BY o.day;\n"
        "-- name: by_id\nSELECT * FROM orders WHERE id = 1;\n"
    )
    (tmp_path / "planpin.toml").write_text('engine = "sqlite"\nschema = ["schema.sql"]\n')
    return tmp_path
