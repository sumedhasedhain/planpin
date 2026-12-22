"""Capture the plans of statements that an ORM or other code sends to a DB-API connection."""

import sqlite3
from collections.abc import Iterator, Sequence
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
    if type(connection).__module__.split(".")[0] in _POSTGRES_DRIVERS:
        return "postgres"
    raise PlanpinError(
        f"planpin cannot tell which database {type(connection).__qualname__} talks to. Pass a "
        "sqlite3, psycopg, psycopg2 or pg8000 connection (the driver's own, not the ORM's)."
    )


def _fetch(connection: Any, sql: str, params: Any = None) -> list[Any]:
    cursor = connection.cursor()
    try:
        cursor.execute(sql, params) if params else cursor.execute(sql)
        return list(cursor.fetchall())
    finally:
        cursor.close()


def catalog_of(connection: Any, engine: str) -> Catalog:
    if engine == "sqlite":
        return sqlite.read_catalog(connection)
    return postgres.read_catalog(lambda sql: _fetch(connection, sql))


def explain(connection: Any, engine: str, sql: str, params: Any = None) -> Explained:
    """Explain one statement on a live connection, without executing it."""
    if engine == "sqlite":
        return sqlite.explain(connection, sql, params if params is not None else ())
    statement = single_statement(sql, "postgres")
    version = str(_fetch(connection, "SHOW server_version")[0][0]).split(" ")[0]
    rows = _fetch(connection, "EXPLAIN (FORMAT JSON) " + statement, params)
    return Explained("postgres", version, postgres.normalise(rows[0][0]))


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
