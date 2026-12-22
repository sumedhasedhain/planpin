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
| PostgreSQL | **Experimental.** The plan reader is tested against plans recorded from PostgreSQL 16, 17 and 19. The live connection has only been run against [PGlite](https://pglite.dev), which is PostgreSQL compiled to WebAssembly, and **never against a regular PostgreSQL server** |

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

### What fails and what only warns

| Fails (regression) | Reported, but passes |
| --- | --- |
| An index search became a scan of the table, a scan of a whole index, or a temporary index built on every run | Another index serves the same columns, or the planner prefers another index while the old one still exists |
| A new full scan of a table | An index no longer covers the query |
| A new sort, or a sort that an index used to shorten | An index scan of everything became a table scan of everything |
| A dropped or redefined index leaves only a search by other or fewer columns | Join method, join order and other plan steps changed |
| An index narrows the search by fewer columns than before | The plan got better |

These are judgements about the shape of a plan, not measurements. A full scan of a ten-row table is
fine; accept it with `update`.

### pytest

Installing planpin adds a `planpin` fixture. It works on a connection you already have:

```python
def test_order_page(planpin, db):  # db: a sqlite3 connection
    planpin.check("order_by_id", db, "SELECT * FROM orders WHERE id = ?", (1,))

    with planpin.watch("order_page", db) as watched:
        render_order_page(watched)  # your code; every distinct query is checked
```

`check` only explains the statement. `watch` lets your code run its statements as usual and
explains each one afterwards. PostgreSQL connections (psycopg, psycopg2, pg8000) are accepted too,
but only pg8000 has been tried. Run `pytest --planpin-update` to record. Snapshots go to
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

Your queries are never executed by `check`, `update` or `show`; only a single
`SELECT`, `INSERT`, `UPDATE`, `DELETE`, `REPLACE`, `MERGE`, `VALUES` or `WITH` statement is accepted
and it always runs behind `EXPLAIN`, without `ANALYZE`.

## Limits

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
  more there: it compares query *results*, cost and buffer baselines, and flags sequential scans.
  Choose it for a PostgreSQL project that wants all of that.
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
