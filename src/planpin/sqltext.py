"""A small SQL tokenizer.

It exists for safety and naming, not for understanding SQL: it finds statement
boundaries, bind parameters, the leading keyword and table aliases without being
fooled by strings, quoted names or comments.
"""

import hashlib
import re
from collections.abc import Iterable, Mapping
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
    (?P<space>[ \t\r\n\f\v]+|--{comment})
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
            comment=r"[^\n]*",
            names=r"|`(?:[^`]|``)*+`|\[[^\]]*\]",
            param=r"\?\d*|[:@$]\w+",
            ops="[^'\"`\\[]",
        ),
        re.VERBOSE,
    ),
    "postgres": re.compile(
        _COMMON.format(
            string=r"[eE]'(?:[^'\\]|\\.|'')*+'|\$(?P<tag>(?:[^\W\d]\w*)?)\$.*?\$(?P=tag)\$|",
            comment=r"[^\r\n]*",  # a lone carriage return ends the comment, too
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


DERIVED = ""  # stands for a CTE, view or FROM-subquery in the result of plan_names()

# Words that can follow a table name in SQL but are never its alias.
_NOT_ALIAS = re.compile(
    r"AS|CROSS|DEFAULT|EXCEPT|FULL|GROUP|HAVING|INDEXED|INNER|INTERSECT|JOIN|LEFT|LIMIT|NATURAL|NOT"
    r"|OFFSET|ON|ORDER|OUTER|RETURNING|RIGHT|SELECT|SET|UNION|USING|VALUES|WHERE|WINDOW",
    re.IGNORECASE,
)
# What can stand directly before a table name.
_BEFORE_TABLE = re.compile(
    r"FROM|JOIN|INTO|UPDATE|IN|ABORT|FAIL|IGNORE|REPLACE|ROLLBACK|[,(.]", re.IGNORECASE
)
_QUERY = {"SELECT", "VALUES", "WITH"}


def words(sql: str, engine: str) -> frozenset[str]:
    """Every bare word of the statement, in upper case."""
    return frozenset(t.text.upper() for t in tokenize(sql, engine) if t.kind == "word")


def _brackets(tokens: list[Token]) -> tuple[dict[int, int], list[int]]:
    """Map each closing bracket to its opening one, and give every token's depth."""
    opening: list[int] = []
    pairs, depths = {}, []
    for i, token in enumerate(tokens):
        if token.kind == "op" and token.text == ")" and opening:
            pairs[i] = opening.pop()
        depths.append(len(opening))
        if token.kind == "op" and token.text == "(":
            opening.append(i)
    return pairs, depths


def _alias_after(tokens: list[Token], i: int) -> str | None:
    following = tokens[i + 1 : i + 3]
    explicit = bool(following) and following[0].text.upper() == "AS"
    if len(following) <= explicit:
        return None
    token = following[explicit]
    if token.kind in ("name", "string") or (
        token.kind == "word" and not _NOT_ALIAS.fullmatch(token.text)
    ):
        return unquote(token).lower()
    return None


def _ctes(tokens: list[Token], pairs: dict[int, int], depths: list[int]) -> dict[str, bool]:
    """Names defined by WITH; True when the definition covers the whole statement."""
    found: dict[str, bool] = {}
    whole = bool(tokens) and tokens[0].text.upper() == "WITH"
    for i, token in enumerate(tokens):
        if i == 0 or token.kind != "word" or token.text.upper() != "AS":
            continue
        body = i + 1
        while body < len(tokens) and tokens[body].text.upper() in ("NOT", "MATERIALIZED"):
            body += 1
        start = [t.text.upper() for t in tokens[body : body + 2]]
        if len(start) < 2 or start[0] != "(" or start[1] not in _QUERY:
            continue
        name = i - 1
        if name in pairs:  # WITH n(a, b) AS (...)
            name = pairs[name] - 1
        if name >= 0 and tokens[name].kind in ("word", "name"):
            key = unquote(tokens[name]).lower()
            found[key] = found.get(key, True) and whole and depths[name] == 0
    return found


def plan_names(sql: str, tables: Iterable[str], views: Mapping[str, str]) -> dict[str, set[str]]:
    """Map each name a SQLite plan may print (lower case) to everything it can stand for.

    That is a set of tables, plus DERIVED. More than one entry means that the plan text
    does not tell which is meant, and a name that is missing is one this function could not
    explain. Callers must treat both as a possible scan of a table.
    """
    known = {table.lower(): table for table in tables}
    view_sql = {name.lower(): text for name, text in views.items()}
    found: dict[str, set[str]] = {}
    queue, done = [sql], set()
    while queue:
        tokens = tokenize(queue.pop(), "sqlite")
        pairs, depths = _brackets(tokens)
        ctes = _ctes(tokens, pairs, depths)
        for i, token in enumerate(tokens):
            if i in pairs:  # "(SELECT ...) AS x", but also "(orders) AS x"
                alias = _alias_after(tokens, i)
                inner = [t for t in tokens[pairs[i] : i] if t.text != "("]
                if alias and inner:
                    named = {known[n] for t in inner if (n := unquote(t).lower()) in known}
                    subquery = inner[0].text.upper() in _QUERY
                    found.setdefault(alias, set()).update({DERIVED} if subquery else named)
                continue
            if token.kind not in ("word", "name", "string") or i == 0:
                continue
            before = tokens[i - 1].text
            following = tokens[i + 1].text if i + 1 < len(tokens) else ""
            if not _BEFORE_TABLE.fullmatch(before) or following == ".":
                continue
            name = unquote(token).lower()
            meaning = {known[name]} if name in known else set()
            if name in view_sql:
                meaning.add(DERIVED)
                if name not in done:
                    done.add(name)
                    queue.append(view_sql[name])
            if name in ctes and before != ".":
                meaning = {DERIVED} if ctes[name] else meaning | {DERIVED}
            if meaning:
                found.setdefault(_alias_after(tokens, i) or name, set()).update(meaning)
    return found
