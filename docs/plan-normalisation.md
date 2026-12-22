# Plan normalisation

## SQLite

SQLite warns that the output of `EXPLAIN QUERY PLAN` "is intended for interactive debugging only"
and that "the output format may change between SQLite releases"
(<https://www.sqlite.org/eqp.html>). planpin depends on it anyway, so it parses each line instead
of storing it, and turns lines it does not know into an `unknown` step, which fails when it is new.

The formats come from the SQLite source (`wherecode.c`, `where.c`, `select.c`, `expr.c`) and from
running one set of 44 queries on SQLite 3.28.0, 3.35.0, 3.39.3, 3.45.2 and 3.54.1. The untouched
output is in `tests/data/recorded`; `tools/record` regenerates it.

| Older wording | Newer wording | Stored as |
| --- | --- | --- |
| `SCAN TABLE orders AS o` | `SCAN o` | full scan of `orders`, alias `o` |
| `SCAN SUBQUERY 1 AS q` | `SCAN q`, `SCAN (subquery-1)` | `READ SUBQUERY` |
| `CO-ROUTINE 1`, `MATERIALIZE 2` | `CO-ROUTINE q`, `MATERIALIZE y` | without the name |
| `USE TEMP B-TREE FOR RIGHT PART OF ORDER BY` | `... FOR LAST TERM OF`, `LAST 2 TERMS OF ORDER BY` | partial sort, with the number where it is known |
| `SCAN 3 CONSTANT ROWS` | `SCAN 3-ROW VALUES CLAUSE` | `CONSTANT ROWS` |
| no suffix | `LEFT-JOIN` | dropped |

Points that are easy to get wrong:

- **Aliases.** Newer versions print only the alias. planpin finds the table from the index named on
  the line, or else by looking for `table [AS] alias` in the query and in views. A name becomes
  `READ SUBQUERY` only if the query defines it as a CTE, view or subquery. If it could also be a
  table, or stands for different tables in different places, the plan shows it as printed and
  treats it as a table.
- **`SEARCH orders` without an index** is what SQLite prints for `min()` or `max()` without a
  usable index. That reads every row, unless the argument is the rowid, where only one end of the
  table is read. The text is the same in both cases, so planpin looks at the bytecode (`EXPLAIN`):
  if the loop jumps out right after its first row, one end is read. Otherwise it is a full scan.
- **`sqlite_autoindex_orders_1`** is a permanent index behind a `UNIQUE` or `PRIMARY KEY`
  constraint. **`AUTOMATIC COVERING INDEX`** is the opposite: built for one run and thrown away.

Six of the 44 queries differ after normalisation because the versions really behave (or report)
differently. They are listed in `REAL_DIFFERENCES` in `tests/test_sqlite_plans.py`: co-routine
instead of materialisation, automatic indexes on subqueries, Bloom filters, the B-tree of `count(DISTINCT ...)` that 3.28 and 3.35
do not print, and `UNION` by merging in 3.54.

## PostgreSQL

Only named keys are read (`Node Type`, `Relation Name`, `Alias`, `Index Name`, `Index Cond`,
`TID Cond`, `Sort Key`, `Join Type`, `Strategy`, `Partial Mode`, `Operation`, `Command`,
`Parent Relationship`, `Subplan Name`), so costs, row counts and keys added by future versions
cannot change a snapshot.

- Constants, parameters and references such as `$0` (up to 16) or `(InitPlan 1).col1` (from 17)
  become `?`. Type casts are removed. Sample values therefore do not end up in snapshots.
- A bitmap heap scan over one index becomes a search through that index, marked `bitmap`.
- `users_1`, a name PostgreSQL makes up for a second use of `users`, is dropped.
- `Filter` conditions are not compared.
- Index definitions come from `pg_get_indexdef`, and the `WHERE` of partial ones from `indpred`.

The recordings come from PGlite builds of PostgreSQL 16.4, 17.5 and 19.0. In addition,
`postgres-docs.json` holds the example from the `EXPLAIN` manual page and a parallel sort from
PostgreSQL's own regression tests. Three of the 19 recorded queries got different plans on different
versions (`REAL_DIFFERENCES` in `tests/test_postgres_plans.py`).

## Severity

Whether a change is a regression or a warning is planpin's own heuristic, listed in the README. It
follows from what the engines document (a scan reads all rows, a search a subset, a temporary
B-tree is a sort), not from measurements.
