# Architecture

```
planpin.toml, *.sql ──> project ──┐
                                  ├─> sqlite / postgres ──> Plan ──> diff ──> report
pytest fixture, capture() ────────┘        (normalise)       │
                                                             └─> snapshot (plans/*.json)
```

| Module | Responsibility |
| --- | --- |
| `sqltext` | Tokenizer. Finds statement boundaries, parameters, the leading keyword and table aliases |
| `plan` | `Node`, the engine-independent plan step, `IndexDef`, and `Catalog`, what exists in the database |
| `sqlite`, `postgres` | Open a session, run `EXPLAIN`, turn its output into nodes, read the catalogue |
| `diff` | Compares two plans; decides severity and wording |
| `snapshot` | File format, validation, results and their text |
| `project` | `planpin.toml`, query files, check and update |
| `capturing`, `pytest_plugin` | Plans from a live DB-API connection; the fixture |
| `cli` | Arguments, output, exit codes |

## Decisions

**Compare structure, not text.** `EXPLAIN QUERY PLAN` text changes between SQLite releases, and
PostgreSQL's JSON is full of costs. Both become a tree of `Node`s holding only planner decisions.

**Match table accesses as a multiset.** The same table can appear twice in a query. Matching by
table name alone would let one healthy lookup hide a new scan of the same table. Identical accesses
are removed first, then the rest are paired by table and alias.

**No silent difference.** If two plans differ, something is reported. A test compares every pair of
recorded plans to hold this true.

**A pass needs evidence.** The plan text alone cannot show whether a change is harmless: an index can
keep its name and lose its `WHERE` or its columns. So a snapshot also stores the definition of every
index in the plan, and `diff` compares what narrows each search, column by column. What cannot be
shown to be harmless is `cannot tell`, which fails. `tests/test_verdicts.py` holds this against the
number of virtual machine steps that SQLite really takes, for random schemas, changes and queries.

**Nesting counts.** A lookup costs more when it moves into a loop, and its own line does not change.
The tables of each query block are therefore compared in order; leaving loops out is fine, new or
reordered ones are `cannot tell`.

**Say what is known, then what is likely.** The catalogue of the current database tells whether the
lost index still exists. That is a fact and is stated as one. Reasons why an existing index was not
chosen are worded as things to look at.

**No SQL parser.** Understanding SQL would need a large dependency. The tokenizer is enough to
find statement boundaries and aliases. A mistake in alias lookup could hide a table scan, so a name
counts as a subquery only if the text proves it. An unclear name is treated as a table. Statement
boundaries do not rest on the tokenizer alone; see below.

## Safety of EXPLAIN

1. One statement only, checked by the tokenizer first. A tokenizer can be wrong, so the database
   checks again: Python's `sqlite3` refuses a second statement, and so does the extended query
   protocol of PostgreSQL. planpin uses that protocol with pg8000 and psycopg 3. psycopg2
   and client-side cursors of psycopg 3 (`ClientCursor`) do not offer it, so there a text that
   contains any semicolon is refused.
2. The first keyword must be on an allowlist. SQLite documents that a `PRAGMA` may take effect while
   it is being prepared, even behind `EXPLAIN` (<https://www.sqlite.org/pragma.html>).
3. `ANALYZE` never follows `EXPLAIN`. PostgreSQL executes the statement only when that option is
   used (<https://www.postgresql.org/docs/current/sql-explain.html>).
4. On PostgreSQL, `EXPLAIN` runs read-only and is rolled back. On a connection from outside this is a
   savepoint inside the open transaction, or a transaction of its own under autocommit.
   `tests/test_postgres_live.py` switches the tokenizer off and checks that a table keeps its rows.

Not covered: PostgreSQL evaluates `IMMUTABLE` functions while planning, and a function can have
effects that no rollback undoes, such as `dblink`. SECURITY.md lists them.

Schema and seed files are different: they are executed, because that is their purpose.
