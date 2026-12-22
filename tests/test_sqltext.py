import pytest

from planpin.errors import PlanpinError
from planpin.sqltext import (
    fingerprint,
    parameters,
    single_statement,
    split_statements,
    table_names,
)


@pytest.mark.parametrize(
    ("engine", "sql"),
    [
        ("sqlite", "SELECT 1; SELECT 2"),
        ("sqlite", "SELECT 1; DROP TABLE t"),
        ("sqlite", "SELECT 'a\\'; DROP TABLE t; --'"),  # backslash does not escape
        ("sqlite", "SELECT /* /* */ 1; DROP TABLE t -- */"),  # SQLite does not nest comments
        ("postgres", "SELECT 1; DROP TABLE t"),
        ("postgres", "SELECT E'\\\\'; DROP TABLE t; --'"),
        ("postgres", "SELECT $a$ $b$ $a$; DROP TABLE t"),
        ("postgres", "SELECT /* /* */ */ 1; DROP TABLE t"),
    ],
)
def test_second_statement_is_refused(engine: str, sql: str) -> None:
    with pytest.raises(PlanpinError, match="statements where exactly one"):
        single_statement(sql, engine)


@pytest.mark.parametrize(
    ("engine", "sql"),
    [
        ("sqlite", "SELECT ';' AS \"a;b\", [c;d], `e;f` -- ; x\n /* ; */ ;"),
        ("sqlite", "SELECT 'it''s;'"),
        ("postgres", "SELECT E'\\';', $$ ; $$, $x$ ; $$ ; $x$, 'a'';' ;"),
        ("postgres", "SELECT 1 /* /* ; */ ; */"),
        ("postgres", "(SELECT 1) UNION (SELECT 2)"),
    ],
)
def test_semicolons_in_quotes_and_comments_are_fine(engine: str, sql: str) -> None:
    assert single_statement(sql, engine)


@pytest.mark.parametrize(
    "sql",
    [
        "PRAGMA journal_mode = DELETE",
        "/* x */ PRAGMA user_version = 3",
        "EXPLAIN SELECT 1",
        "ANALYZE SELECT 1",
        "DROP TABLE t",
        "ATTACH 'x' AS y",
        "'SELECT' 1",
    ],
)
def test_other_statements_are_refused(sql: str) -> None:
    with pytest.raises(PlanpinError, match="only explains"):
        single_statement(sql, "sqlite")


def test_explain_options_cannot_be_smuggled_in() -> None:
    with pytest.raises(PlanpinError, match="only explains"):
        single_statement("ANALYZE DELETE FROM t", "postgres")


@pytest.mark.parametrize("sql", ["", "  -- nothing\n", ";;"])
def test_empty(sql: str) -> None:
    with pytest.raises(PlanpinError, match="no SQL statement"):
        single_statement(sql, "sqlite")


@pytest.mark.parametrize("sql", ["SELECT 'a", 'SELECT "a', "SELECT [a", "SELECT `a", "SELECT /* a"])
def test_unclosed_quotes(sql: str) -> None:
    with pytest.raises(PlanpinError, match="never closed"):
        single_statement(sql, "sqlite")


def test_nul_and_size_limits() -> None:
    with pytest.raises(PlanpinError, match="NUL"):
        single_statement("SELECT \0", "sqlite")
    with pytest.raises(PlanpinError, match="longer than"):
        single_statement("SELECT 1" + " " * 1_000_000, "sqlite")


def test_parameters() -> None:
    assert parameters("SELECT :b, ':x', :a, :b -- :c", "sqlite") == ["a", "b"]
    assert parameters("SELECT a::text, :b::int, x->>'k' ? 'z'", "postgres") == ["b"]
    for sql in ("SELECT ?", "SELECT @a", "SELECT $a", "SELECT ?1"):
        with pytest.raises(PlanpinError, match="write it as :name"):
            parameters(sql, "sqlite")
    with pytest.raises(PlanpinError, match="write it as :name"):
        parameters("SELECT $1", "postgres")


def test_fingerprint_ignores_layout_and_comments_only() -> None:
    assert fingerprint("SELECT  1 -- x", "sqlite") == fingerprint("SELECT\n1", "sqlite")
    assert fingerprint("SELECT 'a  b'", "sqlite") != fingerprint("SELECT 'a b'", "sqlite")


def test_table_names() -> None:
    sql = "SELECT u.id FROM Users u JOIN main.orders AS o ON u.id = o.x, tags WHERE users.a = 1"
    names = table_names(sql, ["users", "orders", "tags"])
    assert names == {"u": {"users"}, "o": {"orders"}, "tags": {"tags"}}


def test_split() -> None:
    parts = split_statements("CREATE TABLE a (b text); ; INSERT INTO a VALUES (';')", "postgres")
    assert [part[0].text for part in parts] == ["CREATE", "INSERT"]
