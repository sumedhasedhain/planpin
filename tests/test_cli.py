import json
import subprocess
import sys
from pathlib import Path

import pytest

from planpin.cli import main

EXAMPLE = Path(__file__).parent.parent / "examples" / "shop"


def run(folder: Path, *args: str) -> int:
    return main([*args, "--config", str(folder / "planpin.toml")])


def replace(path: Path, old: str, new: str) -> None:
    text = path.read_text("utf-8")
    assert old in text
    path.write_text(text.replace(old, new), "utf-8")


Capsys = pytest.CaptureFixture[str]


def test_whole_workflow(project_dir: Path, capsys: Capsys) -> None:
    assert run(project_dir, "check") == 1
    assert "2 without snapshot" in capsys.readouterr().out

    assert run(project_dir, "update") == 0
    assert "2 of 2 snapshots recorded" in capsys.readouterr().out
    snapshot = project_dir / "plans" / "by_customer.json"
    assert b"\r" not in snapshot.read_bytes()
    data = json.loads(snapshot.read_text("utf-8"))
    assert data["plan"] == [
        {
            "kind": "search",
            "table": "orders",
            "alias": "o",
            "index": "idx_customer",
            "terms": ["customer=?"],
        }
    ]

    assert run(project_dir, "check") == 0
    replace(project_dir / "schema.sql", "CREATE INDEX idx_customer", "-- CREATE INDEX")
    capsys.readouterr()
    assert run(project_dir, "check") == 1
    out = capsys.readouterr().out
    assert "FAILED  by_customer  (queries/orders.sql:1)" in out
    assert "orders: index idx_customer is no longer used; the whole table is read instead" in out
    assert "Index idx_customer does not exist in the current schema" in out
    assert "new temporary B-tree for ORDER BY" in out
    assert "1 ok" in out

    assert run(project_dir, "update") == 0
    out = capsys.readouterr().out
    assert "RECORDED by_customer" in out
    assert "regression:" in out  # says what is being accepted
    assert run(project_dir, "check") == 0


def test_json_check(project_dir: Path, capsys: Capsys) -> None:
    assert run(project_dir, "check", "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["failed"] is True
    assert report["counts"] == {"ok": 0, "changed": 0, "failed": 0, "new": 2, "error": 0}

    run(project_dir, "update")
    (project_dir / "plans" / "gone.json").write_text("{}")
    capsys.readouterr()
    assert run(project_dir, "check", "by_id", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["orphans"] == []
    assert report["results"] == [
        {
            "name": "by_id",
            "where": "queries/orders.sql:4",
            "status": "ok",
            "findings": [],
            "notes": [],
        }
    ]

    replace(project_dir / "schema.sql", "CREATE INDEX idx_customer", "-- CREATE INDEX")
    assert run(project_dir, "check", "--json") == 1
    report = json.loads(capsys.readouterr().out)
    assert report["orphans"] == ["gone.json"]
    assert report["counts"]["failed"] == report["counts"]["ok"] == 1
    finding = report["results"][0]["findings"][0]
    assert finding["severity"] == "regression"
    assert "index idx_customer is no longer used" in finding["title"]
    assert any("does not exist" in line for line in finding["details"])


def test_json_strict(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    replace(project_dir / "schema.sql", "INDEX idx_customer", "INDEX idx_renamed")
    capsys.readouterr()
    assert run(project_dir, "check", "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["failed"] is False
    assert report["counts"]["changed"] == 1
    assert run(project_dir, "check", "--strict", "--json") == 1
    assert json.loads(capsys.readouterr().out) == {**report, "failed": True}


def test_json_errors(project_dir: Path, capsys: Capsys) -> None:
    replace(project_dir / "queries" / "orders.sql", "o.day", "o.unknown")
    assert run(project_dir, "check", "--json") == 1
    result = json.loads(capsys.readouterr().out)["results"][0]
    assert result["status"] == "error"
    assert "no such column" in result["notes"][0]
    assert run(project_dir, "check", "missing", "--json") == 2
    output = capsys.readouterr()
    assert not output.out
    assert "no query named" in output.err


def test_harmless_change_passes_unless_strict(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    replace(project_dir / "schema.sql", "INDEX idx_customer", "INDEX idx_renamed")
    assert run(project_dir, "check") == 0
    assert "index idx_renamed is used instead of index idx_customer" in capsys.readouterr().out
    assert run(project_dir, "check", "--strict") == 1


def test_update_names_the_scans_it_records(project_dir: Path, capsys: Capsys) -> None:
    (project_dir / "queries" / "x.sql").write_text(
        "-- name: scan\nSELECT * FROM orders WHERE status = 'x'"
    )
    assert run(project_dir, "update") == 0
    assert "The recorded plan reads every row of orders" in capsys.readouterr().out


def test_removed_query(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    replace(project_dir / "queries" / "orders.sql", "-- name: by_id", "-- name: by_key")
    run(project_dir, "check")
    assert "by_id.json belongs to no query" in capsys.readouterr().out
    assert run(project_dir, "update") == 0
    assert sorted(path.name for path in (project_dir / "plans").iterdir()) == [
        "by_customer.json",
        "by_key.json",
    ]


def test_update_deletes_only_snapshots(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    other = project_dir / "plans" / "package.json"
    other.write_text("{}")
    assert run(project_dir, "update") == 2
    assert other.exists()


def test_broken_query_is_reported_and_the_rest_checked(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    replace(project_dir / "schema.sql", "day TEXT", "placed TEXT")
    replace(project_dir / "schema.sql", "customer, day", "customer")
    capsys.readouterr()
    assert run(project_dir, "check") == 1
    out = capsys.readouterr().out
    assert "ERROR   by_customer" in out
    assert "no such column" in out
    assert "ok      by_id" in out
    before = (project_dir / "plans" / "by_customer.json").read_bytes()
    assert run(project_dir, "update") == 2
    assert "Nothing was written" in capsys.readouterr().err
    assert (project_dir / "plans" / "by_customer.json").read_bytes() == before


def test_show_and_selection(project_dir: Path, capsys: Capsys) -> None:
    assert run(project_dir, "show", "by_id") == 0
    assert capsys.readouterr().out == (
        "by_id  (queries/orders.sql:4)\n  search orders via PRIMARY KEY (rowid=?)\n"
    )
    assert run(project_dir, "show", "nope") == 2
    assert "no query named 'nope'" in capsys.readouterr().err


def test_version_note(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    path = project_dir / "plans" / "by_id.json"
    data = json.loads(path.read_text())
    data["engine_version"] = "3.30.0"
    path.write_text(json.dumps(data))
    assert run(project_dir, "check") == 0  # another version alone is no change
    data["plan"][0]["index"] = "gone"
    path.write_text(json.dumps(data))
    capsys.readouterr()
    run(project_dir, "check")
    assert "Recorded on sqlite 3.30.0" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("config", "message"),
    [
        ("engine = ", "Invalid value"),
        ('engine = "mysql"', "must be 'sqlite' or 'postgres'"),
        ('engine = "sqlite"', "schema is required"),
        ('engine = "sqlite"\nschema = "s.sql"\nextra = 1', "unknown key 'extra'"),
        ('engine = "sqlite"\nschema = "../s.sql"', "must stay inside"),
        ('engine = "sqlite"\nschema = 4', "list of file names"),
        ('engine = "sqlite"\nschema = "none.sql"', "matches 'none.sql'"),
        ('engine = "sqlite"\nschema = "schema.sql"\n[postgres]\nurl_env = "A"', "not 'postgres'"),
        ('engine = "postgres"\n[postgres]\nurl_env = "postgresql://a:b@c/d"', "not the URL"),
        ('engine = "postgres"\n[postgres.settings]\nsearch_path = "x"', "not a planner setting"),
    ],
)
def test_bad_configuration(config: str, message: str, project_dir: Path, capsys: Capsys) -> None:
    (project_dir / "planpin.toml").write_text(config)
    assert run(project_dir, "check") == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize(
    ("queries", "message"),
    [
        ("SELECT 1", "before the first query"),
        ("-- only a comment", "no '-- name: ...' entry"),
        ("-- name: ../evil\nSELECT 1", "not a valid query name"),
        ("-- name: a\nSELECT 1; SELECT 2", "2 statements"),
        ("-- name: a\nPRAGMA user_version = 1", "only explains"),
        ("-- name: a\nSELECT :x", "has no value for it"),
        ("-- name: a\n-- param: x = 1\nSELECT 1", "does not use"),
        ("-- name: a\n-- param: x = Oslo\nSELECT :x", "a JSON string"),
        ("-- name: a\n-- param: x = [1]\nSELECT :x", "a JSON string"),
        ("-- name: a\nSELECT 1;\n-- name: A\nSELECT 2", "already defined in queries/orders.sql:1"),
        ("-- name: a\nSELECT 'x", "never closed"),
    ],
)
def test_bad_query_files(queries: str, message: str, project_dir: Path, capsys: Capsys) -> None:
    (project_dir / "queries" / "orders.sql").write_text(queries)
    assert run(project_dir, "check") == 2
    assert message in capsys.readouterr().err


def test_bad_schema_and_attach(project_dir: Path, capsys: Capsys) -> None:
    (project_dir / "schema.sql").write_text("CREATE TABL x")
    assert run(project_dir, "check") == 2
    assert "schema.sql: SQLite rejected the script" in capsys.readouterr().err
    target = project_dir / "other.db"
    (project_dir / "schema.sql").write_text(f"ATTACH '{target.as_posix()}' AS o")
    assert run(project_dir, "check") == 2
    assert "ATTACH" in capsys.readouterr().err
    assert not target.exists()


@pytest.mark.parametrize(
    "content", ["", "[]", '{"planpin": 2}', '{"planpin": 1}', "[" * 100_000, "x" * 1_000_001]
)
def test_damaged_snapshot(content: str, project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    (project_dir / "plans" / "by_id.json").write_text(content)
    assert run(project_dir, "check") == 2
    assert "by_id.json" in capsys.readouterr().err


def test_snapshot_from_another_engine(project_dir: Path, capsys: Capsys) -> None:
    run(project_dir, "update")
    replace(project_dir / "plans" / "by_id.json", '"sqlite"', '"postgres"')
    assert run(project_dir, "check") == 2
    assert "recorded on postgres" in capsys.readouterr().err
    assert run(project_dir, "update") == 0
    assert run(project_dir, "check") == 0


def test_control_characters_do_not_reach_the_terminal(project_dir: Path, capsys: Capsys) -> None:
    (project_dir / "queries" / "x.sql").write_text('-- name: x\nSELECT * FROM "\x1b[31mred"')
    run(project_dir, "check")
    assert "\x1b" not in capsys.readouterr().out


def test_seed_and_analyze(project_dir: Path, capsys: Capsys) -> None:
    (project_dir / "seed.sql").write_text(
        "INSERT INTO orders (customer) WITH RECURSIVE n(i) AS "
        "(SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 100) SELECT 1 FROM n;"
    )
    with (project_dir / "planpin.toml").open("a") as config:
        config.write('seed = ["seed.sql"]\nanalyze = true\n')
    assert run(project_dir, "update") == 0


def test_example_project_is_up_to_date() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "planpin", "check", "--strict"],
        cwd=EXAMPLE,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "checked 3: 3 ok" in result.stdout
