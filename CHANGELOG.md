# Changelog

## Unreleased

- `planpin check --json` reports results and findings for other tools.

## 0.1.0

First version.

- `check`, `update` and `show` for named queries in `.sql` files.
- SQLite plans, normalised across versions 3.24 and newer.
- PostgreSQL plans (experimental).
- Explanations in plain language. Changes that planpin cannot show to be harmless fail, as
  "cannot tell".
- Snapshots contain the definitions of the indexes in the plan (file format 2).
- On PostgreSQL, `EXPLAIN` runs in a read-only transaction or savepoint that is rolled back.
- `planpin` pytest fixture and `planpin.capture()` for DB-API connections.
