"""The `planpin` fixture."""

import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from . import capturing as cap
from . import snapshot, sqltext


class PlanChangeWarning(UserWarning):
    """A plan changed for the better or harmlessly, or a part of the work is invisible."""


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("planpin")
    group.addoption(
        "--planpin-update", action="store_true", help="record query plans instead of comparing them"
    )
    parser.addini("planpin_snapshots", "folder for planpin snapshots", default="tests/plans")


class Planpin:
    """Compares query plans with committed snapshots."""

    def __init__(self, directory: Path, update: bool) -> None:
        self.directory = directory
        self.update = update

    def check(self, name: str, connection: Any, sql: str, params: Any = None) -> None:
        """Explain one statement (without running it) and compare its plan."""
        engine = cap.engine_of(connection)
        if isinstance(connection, cap.Capture):
            connection = connection.planpin_connection
        captured = cap.Captured(sql, cap.explain(connection, engine, sql, params))
        self._compare({name: captured}, connection, engine)

    @contextmanager
    def watch(self, name: str, connection: Any) -> Iterator[cap.Capture]:
        """Compare the plan of every distinct statement sent through the yielded connection.

        The first is stored as `name`, later ones as `name.2`, `name.3` and so on. A statement
        is compared with the snapshot of the same text, wherever it was in the sequence.
        """
        wrapped = cap.capture(connection)
        yield wrapped
        plans = wrapped.planpin_plans
        if not plans:
            pytest.fail(f"planpin: no query was sent through the connection in {name!r}")
        engine = wrapped.planpin_engine

        recorded: dict[str, snapshot.Snapshot] = {}
        while old := snapshot.load(self._path(name, len(recorded) + 1)):
            recorded[self._numbered(name, len(recorded) + 1)] = old
        if self.update:
            for number in range(len(plans) + 1, len(recorded) + 1):
                self._path(name, number).unlink()
            numbered = {self._numbered(name, i): item for i, item in enumerate(plans, 1)}
            self._compare(numbered, connection, engine)
            return

        named: dict[str, cap.Captured] = {}
        rest = []
        for item in plans:
            text = sqltext.fingerprint(item.sql, engine)
            same = [n for n, old in recorded.items() if old.sql_sha256 == text and n not in named]
            if same:
                named[same[0]] = item
            else:
                rest.append(item)
        free = [n for n in recorded if n not in named]
        total = len(recorded)
        for item in rest:  # changed or new statements, in the order they were sent
            total += not free
            named[free.pop(0) if free else self._numbered(name, total)] = item
        self._compare(named, connection, engine)
        if free:
            pytest.fail(
                f"planpin: {name!r} now sends {len(plans)} distinct queries, fewer than "
                "recorded. If intended, run pytest with --planpin-update."
            )

    @staticmethod
    def _numbered(name: str, number: int) -> str:
        return name if number == 1 else f"{name}.{number}"

    def _path(self, name: str, number: int) -> Path:
        return snapshot.path_for(self.directory, self._numbered(name, number))

    def _compare(self, plans: dict[str, cap.Captured], connection: Any, engine: str) -> None:
        catalog = cap.catalog_of(connection, engine)
        failures = []
        for name, item in plans.items():
            path = snapshot.path_for(self.directory, name)
            old, new = snapshot.load(path), snapshot.make(item.explained, item.sql)
            if self.update:
                if not snapshot.is_current(old, new):
                    snapshot.save(path, name, new)
                continue
            result = snapshot.compare(name, old, new, catalog)
            text = "\n".join([*snapshot.report(result), "  " + snapshot.printable(item.sql)])
            if result.failed:
                failures.append(text)
            elif result.findings or result.notes:
                warnings.warn(PlanChangeWarning(text), stacklevel=4)
        if failures:
            hint = "If this is intended, run pytest with --planpin-update and commit the snapshots."
            pytest.fail("\n".join([*failures, hint]), pytrace=False)


@pytest.fixture
def planpin(request: pytest.FixtureRequest) -> Planpin:
    directory = request.config.rootpath / str(request.config.getini("planpin_snapshots"))
    return Planpin(directory, bool(request.config.getoption("--planpin-update")))
