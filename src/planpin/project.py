"""A planpin.toml project: configuration, .sql query files, check and update."""

import json
import re
import sqlite3
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import postgres, snapshot, sqlite
from .errors import PlanpinError
from .plan import Catalog, Explained
from .snapshot import Result, Snapshot
from .sqltext import parameters, single_statement

MAX_SCRIPT = 50_000_000
MAX_QUERY_FILE = 1_000_000
_NAME = re.compile(r"\s*--\s*name:\s*(.*?)\s*")
_PARAM = re.compile(r"\s*--\s*param:\s*([^=\s]*)\s*=\s*(.*?)\s*")


@dataclass(frozen=True)
class Config:
    root: Path
    engine: str
    schema: tuple[str, ...]
    seed: tuple[str, ...]
    queries: tuple[str, ...]
    snapshots: Path
    analyze: bool = False
    url_env: str = "PLANPIN_DATABASE_URL"
    settings: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Query:
    name: str
    sql: str
    params: dict[str, Any]
    where: str


def load_config(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        raise PlanpinError(f"{path} does not exist. Create it, or pass --config.") from None
    except (OSError, ValueError) as error:
        raise PlanpinError(f"{path}: {error}") from None

    def fail(text: str) -> PlanpinError:
        return PlanpinError(f"{path}: {text}")

    known = {"engine", "schema", "seed", "queries", "snapshots", "analyze", "postgres"}
    if unknown := sorted(set(data) - known):
        raise fail(f"unknown key {unknown[0]!r}. Known keys: {', '.join(sorted(known))}.")

    def patterns(key: str, default: list[str]) -> tuple[str, ...]:
        value = data.get(key, default)
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
            raise fail(f"{key} must be a list of file names or patterns.")
        if any(Path(item).is_absolute() or ".." in Path(item).parts for item in value):
            raise fail(f"{key} must stay inside the folder of the configuration file.")
        return tuple(value)

    engine = data.get("engine")
    if engine not in ("sqlite", "postgres"):
        raise fail("engine must be 'sqlite' or 'postgres'.")
    analyze = data.get("analyze", False)
    if not isinstance(analyze, bool):
        raise fail("analyze must be true or false.")
    section = data.get("postgres", {})
    if not isinstance(section, dict) or set(section) - {"url_env", "settings"}:
        raise fail("[postgres] may only contain url_env and settings.")
    if section and engine != "postgres":
        raise fail("[postgres] is set, but engine is not 'postgres'.")
    url_env = section.get("url_env", "PLANPIN_DATABASE_URL")
    if not isinstance(url_env, str) or not re.fullmatch(r"[A-Za-z_]\w*", url_env):
        raise fail("url_env must be the name of an environment variable, not the URL itself.")
    settings = section.get("settings", {})
    if not isinstance(settings, dict):
        raise fail("[postgres.settings] must be a table.")
    clean = {}
    for name, value in settings.items():
        if name not in postgres.SETTINGS and not re.fullmatch(r"enable_[a-z_]+", name):
            raise fail(f"setting {name!r} is not a planner setting planpin knows.")
        if not isinstance(value, (str, int, float)):
            raise fail(f"setting {name!r} must be text, a number or true/false.")
        clean[name] = str(value).lower() if isinstance(value, bool) else str(value)
    schema = patterns("schema", [])
    if engine == "sqlite" and not schema:
        raise fail('schema is required for SQLite, for example schema = ["schema.sql"].')
    snapshots = patterns("snapshots", ["plans"])
    if len(snapshots) != 1:
        raise fail("snapshots must be one folder.")
    return Config(
        root=path.parent,
        engine=engine,
        schema=schema,
        seed=patterns("seed", []),
        queries=patterns("queries", ["queries/*.sql"]),
        snapshots=path.parent / snapshots[0],
        analyze=analyze,
        url_env=url_env,
        settings=clean,
    )


def _read(path: Path, limit: int) -> str:
    try:
        if path.stat().st_size > limit:
            raise PlanpinError(f"{path}: the file is larger than {limit:,} bytes.")
        return path.read_text("utf-8-sig")
    except (OSError, UnicodeDecodeError) as error:
        raise PlanpinError(f"{path}: {error}") from None


def _files(root: Path, patterns: Sequence[str]) -> list[Path]:
    """Expand patterns in the order given; files of one pattern sort by name."""
    found: list[Path] = []
    for pattern in patterns:
        matches = sorted(path for path in root.glob(pattern) if path.is_file())
        if not matches:
            raise PlanpinError(f"No file in {root} matches {pattern!r}.")
        found += [path for path in matches if path not in found]
    return found


def parse_queries(text: str, where: str, engine: str) -> list[Query]:
    queries: list[Query] = []
    name, line_of_name = "", 0
    params: dict[str, Any] = {}
    body: list[str] = []

    def finish() -> None:
        if not name:
            if any(line.strip() and not line.strip().startswith("--") for line in body):
                raise PlanpinError(f"{where}: put a '-- name: ...' line before the first query.")
            return
        location = f"{where}:{line_of_name}"
        try:
            sql = single_statement("\n".join(body), engine)
            wanted = parameters(sql, engine)
        except PlanpinError as error:
            raise PlanpinError(f"{location}: {name}: {error}") from None
        for missing in (item for item in wanted if item not in params):
            raise PlanpinError(
                f"{location}: {name} uses :{missing} but has no value for it. "
                f"Add a line '-- param: {missing} = ...' under the name."
            )
        for unused in sorted(set(params) - set(wanted)):
            raise PlanpinError(f"{location}: {name} sets {unused}, which the query does not use.")
        queries.append(Query(name, sql, dict(params), location))

    for number, line in enumerate(text.splitlines(), 1):
        if match := _NAME.fullmatch(line):
            finish()
            try:
                name = snapshot.check_name(match[1])
            except PlanpinError as error:
                raise PlanpinError(f"{where}:{number}: {error}") from None
            line_of_name, params, body = number, {}, []
        elif match := _PARAM.fullmatch(line):
            try:
                value = json.loads(match[2])
            except (ValueError, RecursionError):
                value = []
            if not name or not match[1].isidentifier() or isinstance(value, (list, dict)):
                raise PlanpinError(
                    f"{where}:{number}: write parameters under the query name as "
                    "'-- param: city = \"Oslo\"' (a JSON string, number, true, false or null)."
                )
            params[match[1]] = value
        else:
            body.append(line)
    finish()
    return queries


def load_queries(config: Config) -> list[Query]:
    queries: list[Query] = []
    seen: dict[str, str] = {}
    for path in _files(config.root, config.queries):
        where = path.relative_to(config.root).as_posix()
        for query in parse_queries(_read(path, MAX_QUERY_FILE), where, config.engine):
            # Snapshots are files, and some file systems ignore case.
            if other := seen.get(query.name.lower()):
                raise PlanpinError(f"{query.where}: {query.name} is already defined in {other}.")
            seen[query.name.lower()] = query.where
            queries.append(query)
    if not queries:
        raise PlanpinError("The query files contain no '-- name: ...' entry.")
    return queries


Explainer = Callable[[str, Mapping[str, Any]], Explained]


@contextmanager
def _open(config: Config) -> Iterator[tuple[Explainer, Catalog]]:
    paths = _files(config.root, config.schema) + _files(config.root, config.seed)
    scripts = [(path.relative_to(config.root), _read(path, MAX_SCRIPT)) for path in paths]
    if config.engine == "sqlite":
        with sqlite.session(scripts, config.analyze) as connection:
            catalog = sqlite.read_catalog(connection)
            yield lambda sql, params: sqlite.explain(connection, sql, params, catalog), catalog
    else:
        with postgres.session(scripts, config.analyze, config.url_env, config.settings) as session:
            yield session.explain, session.catalog()


def explain_all(
    config: Config, only: Sequence[str] = ()
) -> tuple[list[tuple[Query, Snapshot | PlanpinError]], Catalog]:
    """Explain the queries. One that the engine rejects does not stop the others."""
    queries = load_queries(config)
    if unknown := sorted(set(only) - {query.name for query in queries}):
        raise PlanpinError(f"There is no query named {unknown[0]!r}.")
    outcomes: list[tuple[Query, Snapshot | PlanpinError]] = []
    with _open(config) as (explain, catalog):
        for query in queries:
            if only and query.name not in only:
                continue
            try:
                explained = explain(query.sql, query.params)
                outcomes.append((query, snapshot.make(explained, query.sql, config.settings)))
            except PlanpinError as error:
                outcomes.append((query, error))
            except sqlite3.Error as error:
                outcomes.append((query, PlanpinError(str(error))))
            except Exception as error:
                if config.engine != "postgres":
                    raise
                outcomes.append((query, PlanpinError(postgres.message(error))))
    return outcomes, catalog


def orphans(config: Config) -> list[Path]:
    """Snapshots whose query is gone."""
    names = {query.name.lower() for query in load_queries(config)}
    return sorted(p for p in config.snapshots.glob("*.json") if p.stem.lower() not in names)


def check(config: Config, only: Sequence[str] = ()) -> list[Result]:
    outcomes, catalog = explain_all(config, only)
    results = []
    for query, outcome in outcomes:
        if isinstance(outcome, PlanpinError):
            note = f"{config.engine} could not plan this query: {outcome}"
            results.append(Result(query.name, snapshot.ERROR, notes=(note,), where=query.where))
            continue
        old = snapshot.load(snapshot.path_for(config.snapshots, query.name))
        results.append(snapshot.compare(query.name, old, outcome, catalog, query.where))
    return results


def update(config: Config, only: Sequence[str] = ()) -> tuple[list[Result], list[Path]]:
    """Record the current plans. Writes nothing if any query cannot be planned."""
    outcomes, catalog = explain_all(config, only)
    for query, outcome in outcomes:
        if isinstance(outcome, PlanpinError):
            raise PlanpinError(f"{query.where}: {query.name}: {outcome} Nothing was written.")
    results = []
    pending = []
    for query, outcome in outcomes:
        assert isinstance(outcome, Snapshot)  # noqa: S101
        path = snapshot.path_for(config.snapshots, query.name)
        old = snapshot.load(path)
        if old and old.engine != outcome.engine:  # the project moved to another database
            old = None
        results.append(snapshot.compare(query.name, old, outcome, catalog, query.where))
        if not snapshot.is_current(old, outcome):
            pending.append((path, query.name, outcome))
    for path, name, outcome in pending:
        snapshot.save(path, name, outcome)
    removed = [] if only else orphans(config)
    for path in removed:
        if snapshot.load(path) is not None:  # only ever delete files that are snapshots
            path.unlink()
    return results, removed
