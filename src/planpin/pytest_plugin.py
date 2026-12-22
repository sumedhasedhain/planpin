"""The `planpin` fixture."""

import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from . import capturing as cap
from . import snapshot


class PlanChangeWarning(UserWarning):
    """A plan changed in a way that is not a regression."""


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

        The first is stored as `name`, later ones as `name.2`, `name.3` and so on.
        """
        wrapped = cap.capture(connection)
        yield wrapped
        plans = wrapped.planpin_plans
        if not plans:
            pytest.fail(f"planpin: no query was sent through the connection in {name!r}")
        named = {name if i == 1 else f"{name}.{i}": item for i, item in enumerate(plans, 1)}
        extra = snapshot.path_for(self.directory, f"{name}.{len(plans) + 1}")
        if extra.exists():
            if not self.update:
                pytest.fail(
                    f"planpin: {name!r} now sends {len(plans)} distinct queries, fewer than "
                    "recorded. If intended, run pytest with --planpin-update."
                )
            number = len(plans) + 1
            while (extra := snapshot.path_for(self.directory, f"{name}.{number}")).exists():
                extra.unlink()
                number += 1
        self._compare(named, connection, wrapped.planpin_engine)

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
            elif result.findings:
                warnings.warn(PlanChangeWarning(text), stacklevel=4)
        if failures:
            hint = "If this is intended, run pytest with --planpin-update and commit the snapshots."
            pytest.fail("\n".join([*failures, hint]), pytrace=False)


@pytest.fixture
def planpin(request: pytest.FixtureRequest) -> Planpin:
    directory = request.config.rootpath / str(request.config.getini("planpin_snapshots"))
    return Planpin(directory, bool(request.config.getoption("--planpin-update")))
