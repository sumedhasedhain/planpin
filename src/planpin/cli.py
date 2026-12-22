"""Command line: planpin check | update | show."""

import argparse
import io
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from . import __version__, project, snapshot
from .errors import PlanpinError
from .plan import render
from .snapshot import printable


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="planpin",
        description="Snapshot tests for query plans. Queries are explained, never executed.",
        epilog="Exit codes: 0 no regression, 1 regression or missing snapshot, 2 usage or setup "
        "error.",
    )
    parser.add_argument("--version", action="version", version=f"planpin {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("check", "compare the current plans with the snapshots"),
        ("update", "record the current plans as the new snapshots"),
        ("show", "print the current plans"),
    ):
        command = commands.add_parser(name, help=text, description=text.capitalize() + ".")
        command.add_argument("names", nargs="*", metavar="query", help="only these queries")
        command.add_argument(
            "--config", type=Path, default=Path("planpin.toml"), help="default: planpin.toml"
        )
        if name == "check":
            command.add_argument(
                "--strict", action="store_true", help="fail on every change, even harmless ones"
            )
    return parser


def _check(config: project.Config, names: Sequence[str], strict: bool) -> int:
    results = project.check(config, names)
    for result in results:
        print("\n".join(snapshot.report(result)))
    stale = [] if names else project.orphans(config)
    for path in stale:
        print(printable(f"note: {path.name} belongs to no query; 'planpin update' removes it."))
    counts = Counter(result.status for result in results)
    print(
        f"\nchecked {len(results)}: {counts[snapshot.OK]} ok, {counts[snapshot.CHANGED]} changed "
        f"without regression, {counts[snapshot.FAILED]} failed, {counts[snapshot.NEW]} without "
        f"snapshot, {counts[snapshot.ERROR]} not plannable"
    )
    if counts[snapshot.FAILED] or counts[snapshot.CHANGED] or counts[snapshot.NEW]:
        print("If a change is intended, run 'planpin update' and commit the snapshots.")
    failed = any(result.failed or (strict and result.status != snapshot.OK) for result in results)
    return 1 if failed else 0


def _update(config: project.Config, names: Sequence[str]) -> int:
    results, removed = project.update(config, names)
    for result in results:
        if result.status != snapshot.OK:
            print("\n".join(snapshot.report(result, "RECORDED")))
    for path in removed:
        print(printable(f"removed {path.name}: it belonged to no query"))
    changed = sum(result.status != snapshot.OK for result in results)
    print(f"{changed} of {len(results)} snapshots recorded, the rest already matched.")
    return 0


def _show(config: project.Config, names: Sequence[str]) -> int:
    outcomes, _ = project.explain_all(config, names)
    failed = False
    for query, outcome in outcomes:
        print(printable(f"{query.name}  ({query.where})"))
        if isinstance(outcome, PlanpinError):
            failed = True
            print(printable(f"  error: {outcome}"))
        else:
            print("\n".join("  " + printable(line) for line in render(outcome.plan)))
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):  # legacy Windows code pages
        sys.stdout.reconfigure(errors="backslashreplace")
    args = _parser().parse_args(argv)
    try:
        config = project.load_config(args.config)
        if args.command == "check":
            return _check(config, args.names, args.strict)
        if args.command == "update":
            return _update(config, args.names)
        return _show(config, args.names)
    except (PlanpinError, OSError) as error:
        print(printable(f"planpin: {error}"), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
