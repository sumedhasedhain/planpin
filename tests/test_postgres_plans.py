"""Normalisation of EXPLAIN (FORMAT JSON), checked against real recorded output."""

import json
from pathlib import Path
from typing import Any

import pytest

from planpin import plan as p
from planpin import postgres
from planpin.errors import PlanpinError
from planpin.plan import render

from .conftest import CORPUS, recording

VERSIONS = ["16.4", "17.5", "19.0"]
QUERIES: dict[str, str] = CORPUS["postgres"]["queries"]
# The planners chose different strategies here; the rest must normalise to the same plan.
REAL_DIFFERENCES = {"join_hash", "group_by", "union"}


def recorded(version: str, name: str) -> p.Plan:
    return postgres.normalise(recording(f"postgres-{version}")["plans"][name])


def test_example_from_the_documentation() -> None:
    plans = recording("postgres-docs")["plans"]
    assert render(postgres.normalise(plans["foo"])) == ["full-scan foo"]
    assert render(postgres.normalise(json.dumps(plans["parallel_sort"]))) == [
        "Gather Merge",
        "  sort [tenk1.tenthous]",
        "    full-scan tenk1",
    ]


@pytest.mark.parametrize("name", QUERIES)
def test_versions_agree(name: str) -> None:
    plans = [recorded(version, name) for version in VERSIONS]
    assert (plans[0] == plans[1] == plans[2]) == (name not in REAL_DIFFERENCES)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("full_scan", ["full-scan orders"]),
        ("index_search", ["search users via users_pkey (id = ?)"]),
        (
            "index_only",
            ["search orders via idx_orders_user (user_id = ? AND status = ?) [index only]"],
        ),
        ("bitmap", ["search users via idx_users_city (city = ?) [bitmap]"]),
        (
            "bitmap_or",
            [
                "Bitmap Heap Scan on users",
                "  BitmapOr on users",
                "    search users via idx_users_city (city = ?) [bitmap]",
                "    search users via users_pkey (id = ?) [bitmap]",
            ],
        ),
        (
            "range",
            ["search orders via idx_orders_created (created >= ? AND created <= ?) [bitmap]"],
        ),
        ("in_list", ["search orders via idx_orders_user (user_id = ANY (?)) [bitmap]"]),
        ("sort", ["sort [total, id]", "  full-scan orders"]),
        (
            "incremental_sort",
            [
                "Limit",
                "  partial-sort (last 1) [user_id, total]",
                "    index-scan orders via idx_orders_user",
            ],
        ),
        (
            "init_plan",
            ["full-scan users", "  InitPlan", "    Aggregate (Plain)", "      full-scan users"],
        ),
        ("cte", ["READ CTE", "  CTE", "    full-scan orders"]),
        ("delete", ["DELETE on orders", "  search orders via orders_pkey (id = ?)"]),
    ],
)
def test_known_plans(version: str, name: str, expected: list[str]) -> None:
    assert render(recorded(version, name)) == expected


def test_costs_and_unknown_keys_do_not_matter() -> None:
    raw = recording("postgres-19.0")["plans"]["index_search"]
    changed = json.loads(json.dumps(raw))
    changed[0]["Plan"].update({"Total Cost": 9e9, "Plan Rows": 1, "Key From The Future": [1]})
    assert postgres.normalise(changed) == postgres.normalise(raw)


@pytest.mark.parametrize(
    ("condition", "terms"),
    [
        ("(id = 7)", ("id = ?",)),
        ("((a = 'x AND y'::text) AND (b > '-1.5'::numeric))", ("a = ?", "b > ?")),
        ("(created >= '2026-01-01 00:00:00'::timestamp without time zone)", ("created >= ?",)),
        ("((email)::text = 'it''s'::text)", ("email = ?",)),
        ("(id = $0)", ("id = ?",)),
        ("(id = (InitPlan expr_1).col1)", ("id = ?",)),
        ("(id = (InitPlan 1).col1)", ("id = ?",)),
        ("(col2 = o.id2)", ("col2 = o.id2",)),
        ("(price = '1'::numeric(10,2))", ("price = ?",)),
        ("(ROW(a, b) > ROW(1, 2))", ("ROW(a, b) > ROW(?, ?)",)),
    ],
)
def test_conditions_lose_their_constants(condition: str, terms: tuple[str, ...]) -> None:
    raw = [{"Plan": {"Node Type": "Index Scan", "Index Name": "i", "Index Cond": condition}}]
    assert postgres.normalise(raw)[0].terms == terms


@pytest.mark.parametrize(
    "bad", ["", "nope", "{}", "[]", "[1]", '[{"Plan": {}}]', '[{"Plan": {"Node Type": 3}}]']
)
def test_malformed_documents(bad: Any) -> None:
    with pytest.raises(PlanpinError, match="not EXPLAIN"):
        postgres.normalise(bad)


def test_excessive_nesting() -> None:
    raw: dict[str, Any] = {"Node Type": "Limit"}
    for _ in range(p.MAX_DEPTH + 5):
        raw = {"Node Type": "Limit", "Plans": [raw]}
    with pytest.raises(PlanpinError, match="too deeply"):
        postgres.normalise([{"Plan": raw}])


@pytest.mark.parametrize(
    "script",
    [
        "COMMIT",
        "SELECT 1; commit;",
        "begin;",
        "ROLLBACK",
        "PREPARE TRANSACTION 'x'",
        "COPY a FROM STDIN",
    ],
)
def test_scripts_cannot_end_the_transaction(script: str) -> None:
    with pytest.raises(PlanpinError, match=r"not (allowed|supported)"):
        postgres.check_script(Path("s.sql"), script)


SECRET = "hunter2-sentinel"


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://user:{SECRET}@127.0.0.1:1/db",  # nothing listens on port 1
        f"postgresql://user:x@{SECRET}:notaport/db",
        f"postgresql://user:p@ss:{SECRET}@[::1/db",
        f"mysql://user:{SECRET}@localhost/db",
        SECRET,
    ],
)
def test_url_is_never_shown(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    from planpin.cli import main

    monkeypatch.setenv("PLANPIN_DATABASE_URL", url)
    (tmp_path / "queries").mkdir()
    (tmp_path / "queries" / "q.sql").write_text("-- name: a\nSELECT 1")
    (tmp_path / "planpin.toml").write_text('engine = "postgres"')
    assert main(["check", "--config", str(tmp_path / "planpin.toml")]) == 2
    captured = capsys.readouterr()
    assert "PLANPIN_DATABASE_URL" in captured.err
    assert SECRET not in captured.out + captured.err


class FakeConnection:
    """Rejects one kind of statement the way pg8000 does."""

    def __init__(self, rejected: str) -> None:
        self.rejected = rejected
        self.closed = False

    def run(self, sql: str, **_: str) -> list[list[str]]:
        if sql.startswith(self.rejected):
            raise RuntimeError({"S": "ERROR", "M": "permission denied"})
        return [["17.0"]]

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    "rejected", ["BEGIN", "CREATE SCHEMA", "ANALYZE", "SHOW", "\nSELECT i.rel"]
)
def test_setup_problems_exit_with_2(
    rejected: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from planpin.cli import main

    connection = FakeConnection(rejected)
    monkeypatch.setattr(postgres, "_connect", lambda *_: connection)
    monkeypatch.setenv("PLANPIN_DATABASE_URL", "postgresql://u@h/d")
    (tmp_path / "queries").mkdir()
    (tmp_path / "queries" / "q.sql").write_text("-- name: a\nSELECT 1")
    (tmp_path / "s.sql").write_text("CREATE TABLE t (id integer)")
    config = tmp_path / "planpin.toml"
    config.write_text('engine = "postgres"\nschema = "s.sql"\nanalyze = true')
    assert main(["check", "--config", str(config)]) == 2
    assert "permission denied" in capsys.readouterr().err
    assert connection.closed


def test_missing_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLANPIN_X", raising=False)
    with (
        pytest.raises(PlanpinError, match="Set the environment variable PLANPIN_X"),
        postgres.session([], False, "PLANPIN_X", {}),
    ):
        pass
