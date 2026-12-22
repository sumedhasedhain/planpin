"""A small SQL tokenizer.

It exists for safety and naming, not for understanding SQL: it finds statement
boundaries, bind parameters, the leading keyword and table aliases without being
fooled by strings, quoted names or comments.
"""

import hashlib
import re
from collections.abc import Iterable
from typing import NamedTuple

from .errors import PlanpinError

MAX_SQL = 1_000_000

EXPLAINABLE = {
    "sqlite": {"SELECT", "WITH", "VALUES", "INSERT", "UPDATE", "DELETE", "REPLACE"},
    "postgres": {"SELECT", "WITH", "VALUES", "INSERT", "UPDATE", "DELETE", "MERGE"},
}


class Token(NamedTuple):
    kind: str  # word, name (quoted), string, number, param or op
    text: str
    start: int


_COMMON = r"""
    (?P<space>\s+|--[^\n]*)
  | (?P<string>{string}'(?:[^']|'')*+')
  | (?P<name>"(?:[^"]|"")*+"{names})
  | (?P<param>{param})
  | (?P<word>[^\W\d][\w$]*)
  | (?P<number>(?:\d[\w.]*|\.\d\w*))
  | (?P<op>{ops})
"""
_PATTERNS = {
    "sqlite": re.compile(
        _COMMON.format(
            string="",
            names=r"|`(?:[^`]|``)*+`|\[[^\]]*\]",
            param=r"\?\d*|[:@$]\w+",
            ops="[^'\"`\\[]",
        ),
        re.VERBOSE,
    ),
    "postgres": re.compile(
        _COMMON.format(
            string=r"[eE]'(?:[^'\\]|\\.|'')*+'|\$(?P<tag>(?:[^\W\d]\w*)?)\$.*?\$(?P=tag)\$|",
            names="",
            param=r"\$\d+|(?<!:):[^\W\d]\w*",
            ops="::|[^'\"]",
        ),
        re.VERBOSE | re.DOTALL,
    ),
}


def _skip_block_comment(sql: str, start: int, nested: bool) -> int:
    """Return the offset after the comment. PostgreSQL nests them, SQLite does not."""
    depth, pos = 1, start + 2
    while depth:
        end = sql.find("*/", pos)
        if end < 0:
            raise PlanpinError("The SQL has a /* comment that is never closed.")
        inner = sql.find("/*", pos, end) if nested else -1
        if inner >= 0:
            depth, pos = depth + 1, inner + 2
        else:
            depth, pos = depth - 1, end + 2
    return pos


def tokenize(sql: str, engine: str) -> list[Token]:
    if len(sql) > MAX_SQL:
        raise PlanpinError(f"The SQL is longer than {MAX_SQL:,} characters.")
    if "\0" in sql:
        raise PlanpinError("The SQL contains a NUL character.")
    pattern = _PATTERNS[engine]
    tokens = []
    pos = 0
    while pos < len(sql):
        if sql.startswith("/*", pos):
            pos = _skip_block_comment(sql, pos, nested=engine == "postgres")
            continue
        match = pattern.match(sql, pos)
        if match is None:
            line = sql.count("\n", 0, pos) + 1
            raise PlanpinError(f"The SQL has a quote that is never closed (line {line}).")
        kind = str(match.lastgroup)
        if kind != "space":
            tokens.append(Token(kind, match.group(), pos))
        pos = match.end()
    return tokens


def split_statements(sql: str, engine: str) -> list[list[Token]]:
    """Split on semicolons. Only for scripts without CREATE TRIGGER style bodies."""
    statements: list[list[Token]] = [[]]
    for token in tokenize(sql, engine):
        if token.text == ";" and token.kind == "op":
            statements.append([])
        else:
            statements[-1].append(token)
    return [statement for statement in statements if statement]


def leading_keyword(tokens: list[Token], engine: str) -> str:
    for token in tokens:
        if engine == "postgres" and token.text == "(":
            continue
        return token.text.upper() if token.kind == "word" else token.text
    return ""


def single_statement(sql: str, engine: str) -> str:
    """Return the one statement in `sql`, or refuse.

    Nothing but a single SELECT/INSERT/UPDATE/DELETE/... may follow EXPLAIN. In
    particular SQLite may carry out a PRAGMA while preparing it, even behind EXPLAIN.
    """
    statements = split_statements(sql, engine)
    if not statements:
        raise PlanpinError("There is no SQL statement here.")
    if len(statements) > 1:
        raise PlanpinError(
            f"Found {len(statements)} statements where exactly one is allowed. "
            "Give each statement its own '-- name:' entry."
        )
    tokens = statements[0]
    keyword = leading_keyword(tokens, engine)
    if keyword not in EXPLAINABLE[engine]:
        allowed = ", ".join(sorted(EXPLAINABLE[engine]))
        raise PlanpinError(
            f"The statement starts with {keyword[:40]!r}; planpin only explains {allowed}."
        )
    return sql[tokens[0].start : tokens[-1].start + len(tokens[-1].text)]


def parameters(sql: str, engine: str) -> list[str]:
    """Names of the :name parameters. Other styles are refused."""
    names = []
    for token in tokenize(sql, engine):
        if token.kind == "param":
            if not token.text.startswith(":") or token.text[1].isdigit():
                raise PlanpinError(f"Parameter {token.text!r} is not supported; write it as :name.")
            names.append(token.text[1:])
    return sorted(set(names))


def fingerprint(sql: str, engine: str) -> str:
    """Hash of the statement, unaffected by comments and layout."""
    text = " ".join(token.text for token in tokenize(sql, engine))
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def unquote(token: Token) -> str:
    if token.kind not in ("name", "string"):
        return token.text
    quote, body = token.text[0], token.text[1:-1]
    return body if quote == "[" else body.replace(quote * 2, quote)


# Words that can follow a table name in SQL but are never its alias.
_NOT_ALIAS = re.compile(
    r"AS|CROSS|DEFAULT|EXCEPT|FULL|GROUP|HAVING|INDEXED|INNER|INTERSECT|JOIN|LEFT|LIMIT|NATURAL|NOT"
    r"|OFFSET|ON|ORDER|OUTER|RETURNING|RIGHT|SELECT|SET|UNION|USING|VALUES|WHERE|WINDOW",
    re.IGNORECASE,
)


def table_names(sql: str, tables: Iterable[str]) -> dict[str, set[str]]:
    """Map each name a SQLite plan may print (lower case) to the tables it can mean."""
    known = {table.lower(): table for table in tables}
    tokens = tokenize(sql, "sqlite")
    # "WITH orders AS (...)": without a schema name, orders then means the CTE. SQLite
    # rejects the query ("circular reference") if the CTE itself uses the bare name.
    ctes = set()
    for i, token in enumerate(tokens[:-2]):
        words = [t.text.upper() for t in tokens[i + 1 : i + 5]]
        body = [word for word in words if word not in ("NOT", "MATERIALIZED")]
        if token.kind in ("word", "name") and body[:2] == ["AS", "("]:
            ctes.add(unquote(token).lower())
    found: dict[str, set[str]] = {}
    for i, token in enumerate(tokens):
        if unquote(token).lower() in ctes and (i == 0 or tokens[i - 1].text != "."):
            continue
        table = known.get(unquote(token).lower()) if token.kind in ("word", "name") else None
        following = tokens[i + 1 : i + 3]
        if table is None or (following and following[0].text == "."):
            continue
        explicit = bool(following) and following[0].text.upper() == "AS"
        candidate = following[explicit] if len(following) > explicit else None
        if candidate and (
            candidate.kind in ("name", "string")
            or (candidate.kind == "word" and not _NOT_ALIAS.fullmatch(candidate.text))
        ):
            found.setdefault(unquote(candidate).lower(), set()).add(table)
        else:
            found.setdefault(table.lower(), set()).add(table)
    return found
