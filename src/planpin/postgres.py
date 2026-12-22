"""PostgreSQL: normalise EXPLAIN (FORMAT JSON) and, experimentally, run it."""

import json
import os
import re
import secrets
import ssl
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from . import plan as p
from .errors import PlanpinError
from .plan import Catalog, Explained, IndexDef, Node, Plan
from .sqltext import leading_keyword, parameters, single_statement, split_statements, words

# Planner settings that may be set in planpin.toml, on top of every enable_* switch.
SETTINGS = frozenset(
    {
        "cpu_index_tuple_cost",
        "cpu_operator_cost",
        "cpu_tuple_cost",
        "effective_cache_size",
        "jit",
        "max_parallel_workers_per_gather",
        "plan_cache_mode",
        "random_page_cost",
        "seq_page_cost",
        "work_mem",
    }
)

_JOINS = {"Nested Loop", "Hash Join", "Merge Join"}
_DERIVED = {
    "CTE Scan",
    "Function Scan",
    "Named Tuplestore Scan",
    "Subquery Scan",
    "Table Function Scan",
    "Values Scan",
    "WorkTable Scan",
}
_CAST = re.compile(
    r"::(?:\"[^\"]+\"|[a-z_][\w.]*)(?: varying| precision| with(?:out)? time zone)?"
    r"(?:\([?\d,]+\))?(?:\[\])*"
)
_LITERAL = re.compile(
    r"[eE]?'(?:[^']|'')*+'"  # strings
    r"|\((?:InitPlan|SubPlan) [^()]*\)(?:\.col\d+)?"  # 17 and later
    r"|\$\d+"  # parameters, and initplan results up to 16
    r"|(?<![\w.\"])-?\d+(?:\.\d+)?(?:e[+-]?\d+)?(?![\w\"])"
)


def _generalise(condition: str) -> str:
    """Replace constants with ? and drop casts, so values never reach a snapshot."""
    return _CAST.sub("", _LITERAL.sub("?", condition))


def _strip_parentheses(text: str) -> str:
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for i, char in enumerate(text):
            depth += (char == "(") - (char == ")")
            if depth == 0 and i < len(text) - 1:
                return text
        text = text[1:-1]
    return text


def _terms(condition: str) -> tuple[str, ...]:
    """Split "((a = 1) AND (b > 2))" into ("a = ?", "b > ?")."""
    text = _strip_parentheses(_generalise(condition))
    parts, depth, start = [], 0, 0
    for i, char in enumerate(text):
        depth += (char == "(") - (char == ")")
        if depth == 0 and text.startswith(" AND ", i):
            parts.append(text[start:i])
            start = i + 5
    parts.append(text[start:])
    return tuple(re.sub(r"\((\w+)\)", r"\1", _strip_parentheses(part)) for part in parts)


def _node(raw: Any, table: str = "", alias: str = "", depth: int = 0) -> Node:
    """Translate one plan node. Only the keys read here can influence a snapshot:
    costs, row counts, widths, buffers and keys added by future versions are ignored."""
    if not isinstance(raw, dict) or not isinstance(raw.get("Node Type"), str):
        raise PlanpinError("This is not EXPLAIN (FORMAT JSON) output: a node has no 'Node Type'.")
    if depth > p.MAX_DEPTH:
        raise PlanpinError("The plan is nested too deeply.")
    kind = raw["Node Type"]
    inherits = kind in ("Bitmap Index Scan", "BitmapOr", "BitmapAnd")
    if not inherits:  # those three do not name the table; the heap scan above them does
        table, alias = str(raw.get("Relation Name", "")), str(raw.get("Alias", ""))
    if alias == table or re.fullmatch(re.escape(table) + r"_\d+", alias):
        alias = ""  # users_1 is a name PostgreSQL made up
    raw_children = raw.get("Plans", [])
    if not isinstance(raw_children, list):
        raise PlanpinError("This is not EXPLAIN (FORMAT JSON) output: 'Plans' is not a list.")
    below = (table, alias) if inherits or kind == "Bitmap Heap Scan" else ("", "")
    children = tuple(_node(child, *below, depth + 1) for child in raw_children)
    index = str(raw.get("Index Name", ""))
    condition = raw.get("Index Cond") or raw.get("TID Cond")
    terms = _terms(str(condition)) if condition else ()

    if kind in ("Seq Scan", "Sample Scan"):
        node = Node(p.FULL_SCAN, table, alias, children=children)
    elif kind in ("Index Scan", "Index Only Scan", "Bitmap Index Scan"):
        node = Node(
            p.SEARCH if terms else p.INDEX_SCAN,
            table,
            alias,
            index,
            terms,
            covering=kind == "Index Only Scan",
            detail="bitmap" if kind == "Bitmap Index Scan" else "",
            children=children,
        )
    elif kind == "Bitmap Heap Scan" and len(children) == 1 and children[0].kind in p.ACCESS:
        node = children[0]
    elif kind in ("Tid Scan", "Tid Range Scan"):
        node = Node(p.SEARCH, table, alias, "ctid", terms, children=children)
    elif kind in ("Sort", "Incremental Sort"):
        left = len(raw.get("Sort Key", [])) - len(raw.get("Presorted Key", []))
        keys = ", ".join(_generalise(str(key)) for key in raw.get("Sort Key", []))
        node = Node(
            p.SORT if kind == "Sort" else p.PARTIAL_SORT,
            terms=() if kind == "Sort" else (f"last {left}",),
            detail=keys or "unnamed key",
            children=children,
        )
    elif kind in _JOINS:
        node = Node(p.JOIN, detail=f"{kind} ({raw.get('Join Type', 'Inner')})", children=children)
    elif kind in _DERIVED:
        node = Node(p.STEP, detail=f"READ {kind.removesuffix(' Scan').upper()}", children=children)
    else:
        words = [kind]
        if kind == "Aggregate":
            words = [raw.get("Partial Mode", ""), kind, f"({raw.get('Strategy', 'Plain')})"]
            words = [str(word) for word in words if word != "Simple"]
        elif kind == "ModifyTable":
            words = [str(raw.get("Operation", kind)).upper()]
        elif kind == "SetOp":
            words = [kind, str(raw.get("Command", ""))]
        if table:
            words.append(f"on {table}")
        node = Node(p.STEP, detail=" ".join(filter(None, words)), children=children)

    relationship = raw.get("Parent Relationship")
    if relationship in ("InitPlan", "SubPlan"):
        is_cte = str(raw.get("Subplan Name", "")).startswith("CTE ")
        node = Node(p.STEP, detail="CTE" if is_cte else str(relationship), children=(node,))
    return node


def normalise(document: Any) -> Plan:
    """Build the comparable plan from EXPLAIN (FORMAT JSON) output, text or parsed."""
    if isinstance(document, (str, bytes)):
        try:
            document = json.loads(document)
        except (ValueError, RecursionError) as error:
            raise PlanpinError(f"This is not EXPLAIN (FORMAT JSON) output: {error}") from None
    if not isinstance(document, list) or not document:
        raise PlanpinError("This is not EXPLAIN (FORMAT JSON) output: expected a list.")
    # A statement rewritten by rules can yield several plans.
    return tuple(
        _node(entry.get("Plan") if isinstance(entry, dict) else None) for entry in document
    )


# Tables on the search path, then others whose name is not taken by one of those.
_VISIBLE = """
n.nspname NOT IN ('pg_catalog', 'pg_toast', 'information_schema')
 AND (pg_table_is_visible(t.oid) OR NOT EXISTS (
   SELECT 1 FROM pg_class v WHERE v.relname = t.relname AND pg_table_is_visible(v.oid)))
 ORDER BY pg_table_is_visible(t.oid)
"""
_INDEX_SQL = f"""
SELECT i.relname, t.relname, pg_get_indexdef(x.indexrelid, 0, true),
       ARRAY(SELECT pg_get_indexdef(x.indexrelid, k, true)
               FROM generate_series(1, x.indnkeyatts) AS k ORDER BY k),
       pg_get_expr(x.indpred, x.indrelid, true),
       x.indisunique AND x.indpred IS NULL AND NOT EXISTS (
         SELECT 1 FROM generate_series(0, x.indnkeyatts - 1) AS k
           LEFT JOIN pg_attribute a ON a.attrelid = x.indrelid AND a.attnum = x.indkey[k]
          WHERE x.indkey[k] = 0 OR NOT a.attnotnull)
  FROM pg_index x
  JOIN pg_class i ON i.oid = x.indexrelid
  JOIN pg_class t ON t.oid = x.indrelid
  JOIN pg_namespace n ON n.oid = t.relnamespace
 WHERE {_VISIBLE}
"""
_COLUMN_SQL = f"""
SELECT t.relname, a.attname,
       EXISTS (SELECT 1 FROM pg_trigger g WHERE g.tgrelid = t.oid)
  FROM pg_class t
  JOIN pg_namespace n ON n.oid = t.relnamespace
  JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
 WHERE t.relkind IN ('r', 'p') AND {_VISIBLE}
"""


def read_catalog(fetch: Callable[[str], Sequence[Sequence[Any]]]) -> Catalog:
    indexes = {}
    for name, table, text, columns, where, single in fetch(_INDEX_SQL):
        definition = str(text).split(" USING ", 1)[-1]
        names = tuple(str(column) for column in columns)
        indexes[str(name)] = IndexDef(str(table), definition, names, str(where or ""), bool(single))
    tables: dict[str, set[str]] = {}
    triggers = set()
    for table, column, has_trigger in fetch(_COLUMN_SQL):
        tables.setdefault(str(table), set()).add(str(column))
        if has_trigger:
            triggers.add(str(table))
    return Catalog(
        columns={table: frozenset(names) for table, names in tables.items()},
        indexes=indexes,
        triggers=frozenset(triggers),
    )


def explained(version: str, document: Any, statement: str, catalog: Catalog) -> Explained:
    plan = normalise(document)
    steps = {node.detail for node, _ in p.walk(plan) if node.kind == p.STEP}
    limits = {"LIMIT"} if "Limit" in steps else set()  # may come from a view
    changed = {
        table
        for table in catalog.triggers
        if any(f"{verb} on {table}" in steps for verb in ("INSERT", "UPDATE", "DELETE", "MERGE"))
    }
    return Explained(
        engine="postgres",
        engine_version=version,
        plan=plan,
        indexes=p.used_indexes(plan, catalog),
        words=words(statement, "postgres") | limits,
        notes=tuple(
            f"{table} has triggers or foreign keys. EXPLAIN does not show the queries they run, "
            "so planpin cannot tell whether those changed."
            for table in sorted(changed)
        ),
    )


class Session:
    """One transaction on one connection, always rolled back.

    pg8000 is typed as Any because it ships no type information.
    """

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.version = str(self._fetch("SHOW server_version")[0][0]).split(" ")[0]
        self.catalog = read_catalog(self._fetch)

    def _fetch(self, sql: str) -> Any:
        try:
            return self._connection.run(sql)
        except Exception as error:
            raise PlanpinError(f"Could not read the PostgreSQL catalog: {message(error)}") from None

    def explain(self, sql: str, params: Mapping[str, Any]) -> Explained:
        statement = single_statement(sql, "postgres")
        parameters(statement, "postgres")  # refuses $1 and friends with a clear message
        self._connection.run("SAVEPOINT planpin")
        try:
            # prepare() uses the extended protocol, in which the server itself refuses more
            # than one statement. run() without parameters would not.
            prepared = self._connection.prepare("EXPLAIN (FORMAT JSON) " + statement)
            try:
                rows = prepared.run(**params)
            finally:
                prepared.close()
        except Exception:
            self._connection.run("ROLLBACK TO SAVEPOINT planpin")
            raise
        self._connection.run("RELEASE SAVEPOINT planpin")
        return explained(self.version, rows[0][0], statement, self.catalog)


def check_script(path: Path, text: str) -> list[tuple[str, str]]:
    """Split a schema or seed file into (file:line, statement).

    Statements that would end our transaction are refused.
    """
    statements = []
    for tokens in split_statements(text, "postgres"):
        keyword = leading_keyword(tokens, "postgres")
        second = tokens[1].text.upper() if len(tokens) > 1 else ""
        if keyword in {"BEGIN", "START", "COMMIT", "END", "ROLLBACK", "ABORT"} or (
            keyword == "PREPARE" and second == "TRANSACTION"
        ):
            raise PlanpinError(
                f"{path}: {keyword} is not allowed. planpin applies PostgreSQL scripts inside "
                "one transaction that it rolls back; remove the transaction statements."
            )
        if keyword == "COPY":
            raise PlanpinError(f"{path}: COPY is not supported; use INSERT.")
        where = f"{path}:{text.count(chr(10), 0, tokens[0].start) + 1}"
        end = tokens[-1].start + len(tokens[-1].text)
        statements.append((where, text[tokens[0].start : end]))
    return statements


def _connect(url: str, variable: str) -> Any:
    try:
        import pg8000.native
    except ImportError:
        raise PlanpinError(
            "The PostgreSQL driver is missing. Install planpin with the 'postgres' extra."
        ) from None
    # No message below may quote the URL: even a parse error can contain the password.
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or 5432
        user, password = unquote(parts.username or ""), unquote(parts.password or "")
        database = unquote(parts.path.lstrip("/")) or user
        sslmode = parse_qs(parts.query).get("sslmode", ["prefer"])[-1]
        valid = parts.scheme in ("postgres", "postgresql") and bool(host) and bool(user)
    except ValueError:
        valid = False
    if not valid:
        raise PlanpinError(
            f"{variable} is not a usable URL. Expected postgresql://user:password@host:5432/name "
            "with special characters percent-encoded. (The value is not shown here.)"
        ) from None
    context: Any = {"disable": False, "prefer": None}.get(sslmode, ssl.create_default_context())
    try:
        return pg8000.native.Connection(
            user,
            host=host,
            port=port,
            database=database,
            password=password or None,
            ssl_context=context,
            timeout=60,
            application_name="planpin",
        )
    except Exception as error:
        raise PlanpinError(
            f"Could not connect to the PostgreSQL server named in {variable} "
            f"({type(error).__name__}). Check that it is running and that the user, password, "
            "database and sslmode are right."
        ) from None


@contextmanager
def session(
    scripts: Sequence[tuple[Path, str]],
    analyze: bool,
    url_env: str,
    settings: Mapping[str, str],
) -> Iterator[Session]:
    prepared = [item for path, text in scripts for item in check_script(path, text)]
    url = os.environ.get(url_env)
    if not url:
        raise PlanpinError(f"Set the environment variable {url_env} to a PostgreSQL URL.")
    connection = _connect(url, url_env)

    def run(sql: str, where: str = "PostgreSQL setup", **params: str) -> None:
        try:
            connection.run(sql, **params)
        except Exception as error:
            # The statement is not repeated, and neither is an answer that may quote a password.
            secret = re.search("password", sql, re.IGNORECASE)
            reason = "(message withheld: it may contain a password)" if secret else message(error)
            raise PlanpinError(f"{where}: PostgreSQL rejected the statement: {reason}") from None

    try:
        run("BEGIN")
        run("SET LOCAL statement_timeout = '60s'")
        run("SET LOCAL lock_timeout = '5s'")
        scratch = f"planpin_{secrets.token_hex(6)}"
        if prepared:
            run(f"CREATE SCHEMA {scratch}")
            run(f"SET LOCAL search_path = {scratch}, public")
        for where, statement in prepared:
            run(statement, where)
        if prepared:  # pg_dump output clears search_path
            run(f"SET LOCAL search_path = {scratch}, public")
        if analyze:
            run("ANALYZE")
        for name, value in settings.items():
            sql = "SELECT set_config(:name, :value, true)"
            run(sql, f"setting {name}", name=name, value=value)
        run("SET TRANSACTION READ ONLY")
        yield Session(connection)
    finally:
        # Closing the connection rolls back as well, so a failure here must not hide the cause.
        with suppress(Exception):
            connection.run("ROLLBACK")
        with suppress(Exception):
            connection.close()


def message(error: Exception) -> str:
    """The server's own message out of pg8000's field dictionary."""
    detail = error.args[0] if error.args else ""
    if isinstance(detail, dict):
        return str(detail.get("M", detail))
    return str(error) or type(error).__name__
