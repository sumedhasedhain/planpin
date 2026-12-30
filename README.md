# planpin

Snapshot tests for query plans, so an index that stops being used fails CI.

A migration drops an index, reorders its columns or changes a column type. Every test still
passes, because the query still returns the right rows. It just reads the whole table now, and
nobody notices until production is slow. planpin records how the database *plans* to run each of
your queries, stores that next to your code, and fails when it gets worse:

```
$ python -m planpin check
FAILED  orders_of_customer  (queries/orders.sql:1)
  regression: orders: index idx_orders_customer is no longer used; the whole table is read instead
      Before: looks up rows of orders through index idx_orders_customer (customer_id=?).
      Now:    reads every row of orders (full table scan).
      Index idx_orders_customer does not exist in the current schema. If a migration dropped or renamed it by accident, put it back.
  regression: new temporary B-tree for ORDER BY
      Rows are now collected and sorted at run time; before, no such step was needed.
ok      open_orders_by_city  (queries/orders.sql:8)
```

That is real output; the whole session is in
[docs/evidence/dropped-index.txt](docs/evidence/dropped-index.txt).

It is for back-end teams that keep SQL in files or send it through an ORM.

| Database | Status |
| --- | --- |
| SQLite 3.24 or newer | Tested on real databases with SQLite 3.50.4, and against plans recorded from 3.28, 3.35, 3.39, 3.45 and 3.54 |
| PostgreSQL | **Experimental.** CI runs the live tests against a PostgreSQL 17 server with small, freshly made tables. The recorded plans of versions 16, 17 and 19 come from [PGlite](https://pglite.dev), which is PostgreSQL compiled to WebAssembly. Not yet tried on a production-sized database |

## Quick start

planpin needs Python 3.11 or newer (developed and tested on 3.13) and has no dependencies. It is
not on PyPI yet, so install it from a clone:

```sh
git clone https://github.com/sumedhasedhain/planpin
cd planpin
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
python -m pip install .
```

Try the example, then break it:

```sh
cd examples/shop
python -m planpin check       # 3 ok
echo "DROP INDEX idx_orders_customer;" > migrations/002_oops.sql
python -m planpin check       # fails and says why
rm migrations/002_oops.sql
```

## Use it in your project

`planpin.toml`:

```toml
engine = "sqlite"
schema = ["migrations/*.sql"]   # applied in this order, each pattern sorted by name
seed = ["seed.sql"]             # optional
queries = ["queries/*.sql"]     # this is the default
snapshots = "plans"             # this is the default
analyze = false                 # run ANALYZE after the seed
```

Query files hold one or more named statements. Parameters are written `:name`, and each needs a
sample value in JSON:

```sql
-- name: orders_of_customer
-- param: customer = 1
SELECT id, placed_on, total_cents
FROM orders
WHERE customer_id = :customer
ORDER BY placed_on DESC;
```

| Command | What it does |
| --- | --- |
| `python -m planpin check [query ...]` | Compares with the snapshots. `--strict` fails on any change |
| `python -m planpin update [query ...]` | Records the current plans, prints what you are accepting, and removes snapshots of deleted queries |
| `python -m planpin show [query ...]` | Prints the current plans |

Commit the `plans` folder. `check` exits with 0 when nothing got worse, 1 for a regression, a
missing snapshot or a query the database rejects, and 2 for a setup problem.

For scripts, `python -m planpin check --json` writes one JSON object to standard output:

- `results` lists each query's `name`, `where` (file and line), `status`, `findings` (each with
  `severity`, `title` and `details`) and `notes`.
- `counts` gives the number of queries in each status: `ok`, `changed`, `failed`, `new` (no
  snapshot) and `error` (could not plan).
- `orphans` lists snapshot filenames with no query. It is empty when checking selected queries.
- `failed` is true for exit code 1. With `--strict`, a `changed` result also fails the check.

Exit codes are the same as for text output. On a usage or setup error (exit code 2), read
standard error instead; there is no JSON report.

### What fails and what only warns

A change passes only if the two plans and the index definitions show that no more rows are read.
If they show the opposite, planpin reports a `regression`. If they do not show it either way, it
reports `cannot tell`. Both fail.

| | Examples |
| --- | --- |
| **regression** (fails) | An index search became a scan of the table or of a whole index, or a temporary index is built on every run. A partial index was dropped or lost its `WHERE`. A search is narrowed by fewer columns. A table is scanned that was not read before. A new sort, or one that an index used to shorten |
| **cannot tell** (fails) | Another index is chosen that does not narrow by all the old columns. Join method, join order or nesting changed. A subquery became correlated. The order of reading changed in a query that may stop early (`LIMIT`, `EXISTS`, `min()`, `max()`). planpin does not know a step |
| **warning** (passes) | Another index narrows by the same columns and more. An index no longer covers the query. Everything was read before and still is. A search and a small sort replaced a walk through a whole index. A column was renamed together with its index |
| **improvement** (passes) | An index is used where everything was read before |

These are judgements about the shape of a plan, not measurements. A full scan of a ten-row table is
fine; accept it with `update`. A test changes the indexes under random queries on SQLite and counts
the virtual machine steps before and after, to check that nothing that passes does much more work.

### pytest

Installing planpin adds a `planpin` fixture. It works on a connection you already have:

```python
def test_order_page(planpin, db):  # db: a sqlite3 connection
    planpin.check("order_by_id", db, "SELECT * FROM orders WHERE id = ?", (1,))

    with planpin.watch("order_page", db) as watched:
        render_order_page(watched)  # your code; every distinct query is checked
```

`check` only explains the statement. `watch` lets your code run its statements as usual and
explains each one afterwards, compared with the snapshot of the same text. PostgreSQL connections
of psycopg 3, psycopg2 and pg8000 work too (tried on PGlite); psycopg2 and the
client-side cursors of psycopg 3 can send several statements at once, so there planpin refuses any
text with a semicolon in it. Run `pytest --planpin-update` to record. Snapshots go to
`tests/plans`; set `planpin_snapshots` in the pytest configuration to change that. Regressions fail
the test; other changes raise a `PlanChangeWarning`.

### ORMs

`planpin.capture(connection)` wraps a DB-API connection and records plans. With SQLAlchemy, hand
the wrapped connection to the engine:

```python
db = planpin.capture(sqlite3.connect(":memory:"))
engine = sqlalchemy.create_engine("sqlite://", creator=lambda: db, poolclass=StaticPool)
...
for item in db.planpin_plans:
    print(item.sql, item.explained.plan)
```

`planpin.watch` yields the same kind of object. This is tested with SQLAlchemy 2.1 on SQLite; other
ORMs have not been tried.

### PostgreSQL (experimental)

```sh
python -m pip install ".[postgres]"
export PLANPIN_DATABASE_URL="postgresql://user:password@localhost:5432/scratch"
```

```toml
engine = "postgres"
schema = ["schema.sql"]
analyze = true

[postgres]
url_env = "PLANPIN_DATABASE_URL"   # the name of the variable, never the URL

[postgres.settings]                # optional planner settings
enable_seqscan = "off"
```

- **Use a disposable database.** Schema and seed files are executed, in a temporary schema inside a
  transaction that is always rolled back. A script that names another schema explicitly will lock
  objects there until then. Without `schema`, planpin explains against the database as it is.
- **Table size matters.** PostgreSQL's manual says that on a table of one disk page "you'll nearly
  always get a sequential scan plan whether indexes are available or not". Load a realistic amount
  of data, or set `enable_seqscan = "off"` to learn whether an index *can* be used.
- `sslmode=require` in the URL also verifies the certificate, unlike in libpq.

## How it works

planpin loads the schema into an in-memory SQLite database (or a rolled-back PostgreSQL
transaction), asks for `EXPLAIN QUERY PLAN` (or `EXPLAIN (FORMAT JSON)`), and reduces the answer to
the decisions in it: which table is read, through which index, narrowed by which columns, and what
is sorted. Costs, row estimates, numbering and constants are dropped. Wording that differs between
SQLite versions is mapped to the same plan. See [docs/architecture.md](docs/architecture.md) and
[docs/plan-normalisation.md](docs/plan-normalisation.md).

Your queries are never executed by `check`, `update` or `show`. On PostgreSQL the server enforces
that as well: planpin explains in a read-only transaction that is always rolled back, and a request
carries one statement only. What is still possible is listed in [SECURITY.md](SECURITY.md). Only a
single `SELECT`, `INSERT`, `UPDATE`, `DELETE`, `REPLACE`, `MERGE`, `VALUES` or `WITH` statement is accepted
and it always runs behind `EXPLAIN`, without `ANALYZE`.

## Limits

- **Triggers and foreign keys.** `EXPLAIN` does not show the queries that triggers run, nor the
  lookups for foreign keys on PostgreSQL, so losing an index there goes unnoticed. SQLite shows
  foreign key lookups only while `PRAGMA foreign_keys = ON`; put that line in the schema file if
  your application uses it. `check` prints a note when a statement writes to such a table; pytest does not.
- **PostgreSQL runs some functions while planning.** Functions declared `IMMUTABLE` are evaluated
  for `EXPLAIN`, too. See [SECURITY.md](SECURITY.md).
- Expect a few false alarms. `cannot tell` also appears for changes that turn out harmless.
- A plan depends on the schema, statistics and database version. planpin sees the plan for *its*
  database, not for production. It catches lost indexes well and misjudged statistics poorly.
- Planners change between versions. planpin says so when the version differs from the snapshot's,
  but cannot tell a planner change from yours. Use one version for recording and checking.
- It uses the SQLite library inside your Python, which may not be the one your application uses.
- Queries that need custom SQLite functions, collations or extensions cannot be planned from
  `.sql` files. Use the pytest fixture with your own connection.
- `ATTACH` is refused in SQLite schema files, and `COPY` and transaction statements in PostgreSQL
  ones. PostgreSQL scripts must be plain SQL, without psql commands.
- PostgreSQL filter conditions that no index serves are not compared.

## Alternatives

- [RegreSQL](https://github.com/boringSQL/regresql) (Go, PostgreSQL only) is the closest and does
  more there: it compares query *results*, stores baselines of cost and buffers, tracks changes in
  `EXPLAIN` plans, and flags sequential scans. Choose it for a PostgreSQL project that wants that.
- [pg_plan_guard](https://pgxn.org/dist/pg_plan_guard/) (PostgreSQL 19 extension) keeps approved
  plans inside the server and reports drift.
- [sqlc vet](https://docs.sqlc.dev/en/latest/howto/vet.html) checks rules you write against
  `EXPLAIN` output of PostgreSQL or MySQL. Its page describes no stored plans to compare with.
- [explain.dalibo.com](https://explain.dalibo.com/) visualises one PostgreSQL plan at a time.

planpin differs in covering SQLite, needing no server extension, running inside pytest, and naming
the index, the table and the likely reason in plain words.

## Development

```sh
python -m pip install -e ".[dev]"
python -m pytest -n 2
python -m ruff check . && python -m ruff format --check . && python -m mypy
```

See [CONTRIBUTING.md](CONTRIBUTING.md), [ROADMAP.md](ROADMAP.md) and
[docs/production-readiness.md](docs/production-readiness.md). MIT licence.
