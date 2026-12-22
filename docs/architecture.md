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
| `plan` | `Node`, the engine-independent plan step, and `Catalog`, what exists in the database |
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

**No silent difference.** If two plans differ and no specific rule applies, a generic warning is
reported. A test compares every pair of recorded plans to hold this true.

**Say what is known, then what is likely.** The catalogue of the current database tells whether the
lost index still exists. That is a fact and is stated as one. Reasons why an existing index was not
chosen are worded as things to look at.

**No SQL parser.** Understanding SQL would need a large dependency. The tokenizer is enough to
refuse a second statement and to find aliases, and mistakes in alias lookup only affect a name.

## Safety of EXPLAIN

1. One statement only, checked by the tokenizer. Python's `sqlite3` refuses a second statement
   itself, and on PostgreSQL the extended query protocol does.
2. The first keyword must be on an allowlist. SQLite documents that a `PRAGMA` may take effect while
   it is being prepared, even behind `EXPLAIN` (<https://www.sqlite.org/pragma.html>).
3. `ANALYZE` never follows `EXPLAIN`. PostgreSQL executes the statement only when that option is
   used (<https://www.postgresql.org/docs/current/sql-explain.html>).
4. On PostgreSQL the transaction is also set to read only before the first `EXPLAIN`, and rolled
   back at the end. The planner can still evaluate functions declared `IMMUTABLE` while planning.

Schema and seed files are different: they are executed, because that is their purpose.
