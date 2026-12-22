import pytest

SUITE = """
import sqlite3
import pytest

@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b TEXT)")
    connection.execute({index!r})
    yield connection
    connection.close()

def test_one(planpin, db):
    planpin.check("one", db, "SELECT b FROM t WHERE a = ?", (1,))

def test_watch(planpin, db):
    with planpin.watch("page", db) as watched:
        watched.execute("SELECT b FROM t WHERE a = 1")
        {second}
"""
INDEX = "CREATE INDEX t_a ON t (a)"
SECOND = 'watched.execute("SELECT b FROM t WHERE id = 1")'


def write(pytester: pytest.Pytester, index: str = INDEX, second: str = SECOND) -> None:
    pytester.makepyfile(SUITE.format(index=index, second=second))


@pytest.fixture
def recorded(pytester: pytest.Pytester) -> pytest.Pytester:
    write(pytester)
    pytester.runpytest("--planpin-update").assert_outcomes(passed=2)
    return pytester


def test_missing_snapshot_fails(pytester: pytest.Pytester) -> None:
    write(pytester)
    result = pytester.runpytest()
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(["NEW * one*", "*--planpin-update*"])
    assert not (pytester.path / "tests" / "plans").exists()


def test_recorded_plans_pass(recorded: pytest.Pytester) -> None:
    folder = recorded.path / "tests" / "plans"
    assert sorted(path.name for path in folder.iterdir()) == [
        "one.json",
        "page.2.json",
        "page.json",
    ]
    recorded.runpytest().assert_outcomes(passed=2)


def test_regression_fails_with_the_explanation(recorded: pytest.Pytester) -> None:
    write(recorded, index="SELECT 1")
    result = recorded.runpytest()
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(
        [
            "*regression: t: index t_a is no longer used; the whole table is read instead",
            "*Index t_a does not exist in the current schema*",
        ]
    )


def test_harmless_change_warns(recorded: pytest.Pytester) -> None:
    write(recorded, index="CREATE INDEX t_other ON t (a)")
    result = recorded.runpytest("-Wdefault")
    result.assert_outcomes(passed=2, warnings=2)
    result.stdout.fnmatch_lines(["*index t_other is used instead of index t_a*"])


def test_query_added_in_front_is_reported_as_the_new_one(recorded: pytest.Pytester) -> None:
    source = recorded.path / "test_query_added_in_front_is_reported_as_the_new_one.py"
    text = source.read_text()
    first = '        watched.execute("SELECT b FROM t WHERE a = 1")\n'
    assert first in text
    source.write_text(text.replace(first, '        watched.execute("SELECT id FROM t")\n' + first))
    result = recorded.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["NEW * page.3*"])
    result.stdout.no_fnmatch_line("*regression*")


def test_fewer_queries_than_recorded(recorded: pytest.Pytester) -> None:
    write(recorded, second="pass")
    result = recorded.runpytest()
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(["*fewer than recorded*"])
    recorded.runpytest("--planpin-update").assert_outcomes(passed=2)
    recorded.runpytest().assert_outcomes(passed=2)


def test_nothing_captured_fails(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(
        """
        import sqlite3
        from contextlib import closing
        def test_none(planpin):
            with closing(sqlite3.connect(":memory:")) as db, planpin.watch("x", db):
                pass
        """
    )
    result = pytester.runpytest()
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*no query was sent*"])


def test_folder_can_be_configured(pytester: pytest.Pytester) -> None:
    write(pytester)
    pytester.makeini("[pytest]\nplanpin_snapshots = elsewhere")
    pytester.runpytest("--planpin-update").assert_outcomes(passed=2)
    assert (pytester.path / "elsewhere" / "one.json").exists()
