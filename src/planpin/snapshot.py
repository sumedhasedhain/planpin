"""Snapshot files: one small JSON file per query, meant to be read in code review."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import diff, sqltext
from . import plan as p
from .diff import Finding
from .errors import PlanpinError
from .plan import Catalog, Explained, IndexDef, Plan

FORMAT = 2  # 1 had no index definitions
MAX_SNAPSHOT = 1_000_000
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}")

OK, CHANGED, FAILED, NEW, ERROR = "ok", "changed", "failed", "new", "error"


@dataclass(frozen=True)
class Snapshot:
    engine: str
    engine_version: str
    sql_sha256: str
    plan: Plan
    settings: dict[str, str] = field(default_factory=dict)
    indexes: dict[str, IndexDef] = field(default_factory=dict)
    # Not stored: only needed for the current plan.
    words: frozenset[str] = frozenset()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Result:
    name: str
    status: str
    findings: tuple[Finding, ...] = ()
    notes: tuple[str, ...] = ()
    where: str = ""

    @property
    def failed(self) -> bool:
        return self.status in (FAILED, NEW, ERROR)


def check_name(name: str) -> str:
    if not NAME.fullmatch(name):
        raise PlanpinError(
            f"{name[:100]!r} is not a valid query name. Use letters, digits, '_', '-' and '.', "
            "at most 100 characters, not starting with '-' or '.'."
        )
    return name


def path_for(directory: Path, name: str) -> Path:
    return directory / f"{check_name(name)}.json"


def make(explained: Explained, sql: str, settings: Mapping[str, str] | None = None) -> Snapshot:
    fingerprint = sqltext.fingerprint(sql, explained.engine)
    return Snapshot(
        explained.engine,
        explained.engine_version,
        fingerprint,
        explained.plan,
        dict(settings or {}),
        explained.indexes,
        explained.words,
        explained.notes,
    )


def load(path: Path) -> Snapshot | None:
    try:
        if path.stat().st_size > MAX_SNAPSHOT:
            raise PlanpinError(f"{path}: the snapshot is larger than {MAX_SNAPSHOT:,} bytes.")
        data = json.loads(path.read_text("utf-8"))
        if not isinstance(data, dict):
            raise PlanpinError("it is not a JSON object")
        if data.get("planpin") != FORMAT:
            raise PlanpinError(f"its format is {data.get('planpin')!r}, not {FORMAT}")
        settings, indexes = data.get("settings", {}), data.get("indexes", {})
        engine, version, sha = (data.get(k) for k in ("engine", "engine_version", "sql_sha256"))
        if (
            not all(isinstance(text, str) for text in (engine, version, sha))
            or not isinstance(data.get("plan"), list)
            or not isinstance(settings, dict)
            or not isinstance(indexes, dict)
        ):
            raise PlanpinError("a required field is missing or has the wrong type")
        plan = tuple(p.node_from_dict(node) for node in data["plan"])
        clean = {str(key): str(value) for key, value in settings.items()}
        known = {str(name): p.index_from_dict(index) for name, index in indexes.items()}
        return Snapshot(str(engine), str(version), str(sha), plan, clean, known)
    except FileNotFoundError:
        return None
    except (PlanpinError, ValueError, RecursionError) as error:
        raise PlanpinError(
            f"Cannot use snapshot {path}: {error}. Restore it from version control, or delete it "
            "and record it again."
        ) from None


def save(path: Path, name: str, snapshot: Snapshot) -> None:
    data: dict[str, Any] = {
        "planpin": FORMAT,
        "query": name,
        "engine": snapshot.engine,
        "engine_version": snapshot.engine_version,
        "sql_sha256": snapshot.sql_sha256,
    }
    if snapshot.settings:
        data["settings"] = dict(sorted(snapshot.settings.items()))
    data["plan"] = [node.to_dict() for node in snapshot.plan]
    if snapshot.indexes:
        data["indexes"] = {name: item.to_dict() for name, item in snapshot.indexes.items()}
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def is_current(old: Snapshot | None, new: Snapshot) -> bool:
    """True when saving would change nothing but the recorded engine version."""
    return old is not None and (
        (old.engine, old.sql_sha256, old.plan, old.settings, old.indexes)
        == (new.engine, new.sql_sha256, new.plan, new.settings, new.indexes)
    )


def compare(
    name: str, old: Snapshot | None, new: Snapshot, catalog: Catalog, where: str = ""
) -> Result:
    if old is None:
        scans = tuple(
            f"The recorded plan {diff.describe(node)}."
            for node, _ in p.walk(new.plan)
            if node.kind in (p.FULL_SCAN, p.AUTO_INDEX)
        )
        return Result(name, NEW, notes=scans + new.notes, where=where)
    if old.engine != new.engine:
        raise PlanpinError(
            f"The snapshot of {name} was recorded on {old.engine}, but this run uses {new.engine}."
        )
    same_sql = old.sql_sha256 == new.sql_sha256
    findings = tuple(
        diff.compare(
            old.plan,
            new.plan,
            new.engine,
            catalog,
            same_sql=same_sql,
            old_indexes=old.indexes,
            words=new.words,
        )
    )
    if not findings:
        return Result(name, OK, notes=new.notes, where=where)
    notes = list(new.notes)
    if not same_sql:
        notes.append("The query text has changed since the snapshot was recorded.")
    if old.engine_version != new.engine_version:
        notes.append(
            f"Recorded on {new.engine} {old.engine_version}, now running {new.engine_version}: "
            "the planner itself may have changed."
        )
    if old.settings != new.settings:
        notes.append("The planner settings differ from those the snapshot was recorded with.")
    failed = any(finding.severity in diff.FAILING for finding in findings)
    return Result(name, FAILED if failed else CHANGED, findings, tuple(notes), where)


def printable(text: str) -> str:
    """Keep names and messages from a repository or server from steering the terminal."""
    return "".join(char if char.isprintable() else "?" for char in text)


def report(result: Result, heading: str = "") -> list[str]:
    heading = (
        heading
        or {
            OK: "ok     ",
            CHANGED: "CHANGED",
            FAILED: "FAILED ",
            NEW: "NEW    ",
            ERROR: "ERROR  ",
        }[result.status]
    )
    lines = [f"{heading} {result.name}" + (f"  ({result.where})" if result.where else "")]
    for finding in result.findings:
        lines.append(f"  {finding.severity}: {finding.title}")
        lines += [f"      {detail}" for detail in finding.details]
    lines += [f"  note: {note}" for note in result.notes]
    return [printable(line) for line in lines]
