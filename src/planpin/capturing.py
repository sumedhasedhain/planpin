"""Capture the plans of statements that an ORM or other code sends to a DB-API connection."""

import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from . import postgres, sqlite
from .errors import PlanpinError
from .plan import Catalog, Explained
from .sqltext import EXPLAINABLE, leading_keyword, single_statement, split_statements
from .sqltext import fingerprint as fingerprint_of

_POSTGRES_DRIVERS = {"psycopg", "psycopg2", "pg8000"}


def engine_of(connection: Any) -> str:
    if isinstance(connection, Capture):
        return connection.planpin_engine
    if isinstance(connection, sqlite3.Connection):
        return "sqlite"
    if _driver(connection) in _POSTGRES_DRIVERS and hasattr(connection, "cursor"):
        return "postgres"
    raise PlanpinError(
        f"planpin cannot tell which database {type(connection).__qualname__} talks to. Pass a "
        "sqlite3, psycopg, psycopg2 or pg8000 connection (the driver's own, not the ORM's)."
    )


def _driver(connection: Any) -> str:
    return type(connection).__module__.split(".")[0]


def _tuples(rows: Iterable[Any]) -> list[tuple[Any, ...]]:
    """Undo row factories that return dictionaries."""
    return [tuple(row.values()) if isinstance(row, Mapping) else tuple(row) for row in rows]


def _run(connection: Any, sql: str, fetch: bool = True) -> list[tuple[Any, ...]]:
    """Run one of planpin's own statements, never a user's."""
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return _tuples(cursor.fetchall()) if fetch else []
    finally:
        cursor.close()


@contextmanager
def _undone(connection: Any) -> Iterator[None]:
    """Make the server refuse changes, and take back whatever happens in here.

    An open transaction of the caller continues afterwards as if nothing had happened.
    """
    try:
        _run(connection, "SAVEPOINT planpin_guard", fetch=False)
        undo = ["ROLLBACK TO SAVEPOINT planpin_guard", "RELEASE SAVEPOINT planpin_guard"]
    except Exception:  # autocommit, so there is no transaction yet, or a failed one
        try:
            _run(connection, "BEGIN", fetch=False)
        except Exception as error:
            raise PlanpinError(
                "planpin cannot start a transaction on this connection: "
                f"{postgres.message(error)}. Roll back the failed one first."
            ) from None
        undo = ["ROLLBACK"]
    try:
        _run(connection, "SET LOCAL transaction_read_only = on", fetch=False)
        yield
    finally:
        for sql in undo:
            _run(connection, sql, fetch=False)


def _explain_rows(connection: Any, statement: str, params: Any) -> list[tuple[Any, ...]]:
    """Send EXPLAIN in a way that lets the server take one statement only."""
    sql = "EXPLAIN (FORMAT JSON) " + statement
    if _driver(connection) == "pg8000" and not params:
        # cursor.execute() would use the simple protocol, which accepts several statements.
        return _tuples(connection.execute_unnamed(sql).rows)
    cursor = connection.cursor()
    try:
        # psycopg2, and the client-side cursors of psycopg 3, have nothing but the simple
        # protocol. Without a semicolon there can be no second statement, however the server
        # reads quotes and comments.
        simple = _driver(connection) == "psycopg2" or hasattr(cursor, "mogrify")
        if simple and ";" in statement:
            raise PlanpinError(
                "This connection can only send plain text, so planpin refuses statements that "
                "contain a semicolon, even inside quotes. Pass the text as a parameter, or use "
                "pg8000 or a server-side cursor of psycopg 3."
            )
        options = {"prepare": True} if _driver(connection) == "psycopg" else {}
        cursor.execute(sql, params or None, **options) if options or params else cursor.execute(sql)
        return _tuples(cursor.fetchall())
    finally:
        cursor.close()


def catalog_of(connection: Any, engine: str) -> Catalog:
    if engine == "sqlite":
        return sqlite.read_catalog(connection)
    return postgres.read_catalog(lambda sql: _run(connection, sql))


def explain(connection: Any, engine: str, sql: str, params: Any = None) -> Explained:
    """Explain one statement on a live connection, without executing it."""
    if engine == "sqlite":
        return sqlite.explain(connection, sql, params if params is not None else ())
    statement = single_statement(sql, "postgres")
    with _undone(connection):
        version = str(_run(connection, "SHOW server_version")[0][0]).split(" ")[0]
        catalog = catalog_of(connection, engine)
        rows = _explain_rows(connection, statement, params)
    return postgres.explained(version, rows[0][0], statement, catalog)


@dataclass(frozen=True)
class Captured:
    sql: str
    explained: Explained


class Capture:
    """Stands in for a DB-API connection and records the plan of every distinct statement.

    Everything it does not handle itself is passed to the real connection.
    """

    _own = frozenset({"planpin_connection", "planpin_engine", "planpin_plans", "_planpin_seen"})
    planpin_connection: Any
    planpin_engine: str
    planpin_plans: list[Captured]
    _planpin_seen: set[str]

    def __init__(self, connection: Any) -> None:
        self.planpin_engine = engine_of(connection)
        self.planpin_connection = connection
        self.planpin_plans = []
        self._planpin_seen = set()

    def planpin_record(self, sql: Any, params: Any = None) -> None:
        """Explain a statement that has just run. Repeats and non-queries are skipped."""
        if not isinstance(sql, str) or sql in self._planpin_seen:
            return
        self._planpin_seen.add(sql)
        statements = split_statements(sql, self.planpin_engine)
        keyword = leading_keyword(statements[0], self.planpin_engine) if statements else ""
        if keyword not in EXPLAINABLE[self.planpin_engine]:
            return
        fingerprint = fingerprint_of(sql, self.planpin_engine)
        if fingerprint in self._planpin_seen:
            return
        self._planpin_seen.add(fingerprint)
        explained = explain(self.planpin_connection, self.planpin_engine, sql, params)
        self.planpin_plans.append(Captured(sql, explained))

    def cursor(self, *args: Any, **kwargs: Any) -> "_Cursor":
        return _Cursor(self, self.planpin_connection.cursor(*args, **kwargs))

    def execute(self, sql: Any, params: Any = None, **kwargs: Any) -> Any:
        """The shortcut that sqlite3 and psycopg 3 connections offer."""
        args = (sql,) if params is None else (sql, params)
        result = self.planpin_connection.execute(*args, **kwargs)
        self.planpin_record(sql, params)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self.planpin_connection, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self._own:
            super().__setattr__(name, value)
        else:
            setattr(self.planpin_connection, name, value)

    def __enter__(self) -> "Capture":
        self.planpin_connection.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self.planpin_connection.__exit__(*exc)


class _Cursor:
    def __init__(self, owner: Capture, cursor: Any) -> None:
        super().__setattr__("_owner", owner)
        super().__setattr__("_cursor", cursor)

    def execute(self, sql: Any, params: Any = None, **kwargs: Any) -> Any:
        args = (sql,) if params is None else (sql, params)
        result = self._cursor.execute(*args, **kwargs)
        self._owner.planpin_record(sql, params)
        return self if result is self._cursor else result

    def executemany(self, sql: Any, rows: Any, **kwargs: Any) -> Any:
        rows = rows if isinstance(rows, Sequence) else list(rows)
        result = self._cursor.executemany(sql, rows, **kwargs)
        if rows:
            self._owner.planpin_record(sql, rows[0])
        return self if result is self._cursor else result

    def __iter__(self) -> Iterator[Any]:
        yield from self._cursor

    def __next__(self) -> Any:
        return next(self._cursor)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cursor, name)

    def __setattr__(self, name: str, value: Any) -> None:
        setattr(self._cursor, name, value)

    def __enter__(self) -> "_Cursor":
        self._cursor.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._cursor.__exit__(*exc)


def capture(connection: Any) -> Capture:
    """Wrap a DB-API connection. Hand the result to the code under test."""
    return Capture(connection)
