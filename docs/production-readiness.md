# Production readiness

An honest assessment of version 0.1.

**Ready to use:** checking SQLite query plans in CI, from `.sql` files or pytest. planpin runs in
development and CI only, never in production, so the worst realistic outcome is a wrong verdict.

**Not ready:** PostgreSQL. The connection code has been run only against PGlite, a single-user
WebAssembly build of PostgreSQL, over an unencrypted local connection. TLS, password methods,
psql-flavoured dumps, large schemas and concurrent use are untried. CI defines a job with a real
PostgreSQL 17 server; until it has passed on GitHub, treat this path as unproven.

| Area | State |
| --- | --- |
| Tests | Unit and integration tests on real in-memory databases, recorded plans of 5 SQLite and 3 PostgreSQL versions |
| Python | Run on 3.13 on Windows. 3.11, 3.12 and Linux are in the CI matrix but had not been run when 0.1 was written |
| ORMs | SQLAlchemy on SQLite tested; Django and psycopg connections not tried |
| Scale | No large project tried. All queries run on one connection, one after another |
| Input limits | Query files 1 MB, scripts 50 MB, snapshots 1 MB, plan depth 200 |
| Secrets | The database URL is read from the environment and never printed, tested with malformed URLs |
| Upgrades | Snapshot files carry a format number. No migration exists yet, because there is one format |

Known weaknesses:

- SQLite does not promise a stable `EXPLAIN QUERY PLAN` format. A future release can produce steps
  planpin reports as unknown.
- Upgrading SQLite or PostgreSQL can change plans without any change of yours. Expect to review and
  update snapshots then.
- Snapshots from a tiny seed say whether an index can be used, not whether production will use it.
