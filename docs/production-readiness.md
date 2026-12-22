# Production readiness

An assessment of version 0.1.

**Ready to use:** checking SQLite query plans in CI, from `.sql` files or pytest. planpin runs in
development and CI only, never in production, so the worst realistic outcome is a wrong verdict.

**Not ready:** PostgreSQL. The connection code has been run only against PGlite, a single-user
WebAssembly build of PostgreSQL, over an unencrypted local connection. TLS, password methods,
psql-flavoured dumps, large schemas and concurrent use are untried. CI has a job with a real
PostgreSQL 17 server; look at its result on GitHub, because it could not be run on the machine
where planpin was written.

| Area | State |
| --- | --- |
| Tests | Unit and integration tests on real in-memory databases, recorded plans of 5 SQLite and 3 PostgreSQL versions |
| Python | Run on 3.13 on Windows. The suite also passed on 3.12 with SQLite 3.53.1. 3.11 and Linux are only covered by CI |
| ORMs | SQLAlchemy on SQLite tested; Django not tried. pg8000, psycopg 3 and psycopg2 tried on PGlite |
| Scale | No large project tried. All queries run on one connection, one after another |
| Input limits | Query files 1 MB, scripts 50 MB, snapshots 1 MB, plan depth 200 |
| Secrets | The database URL is read from the environment and never printed, tested with malformed URLs |
| Upgrades | Snapshot files carry a format number. A file of another format is refused with a message, not guessed at |

Known weaknesses:

- Work inside triggers, and foreign key lookups on PostgreSQL, cannot be seen. planpin says so, and
  passes.
- The comparison with real work covers SQLite. The PostgreSQL verdicts follow the same rules, but
  only single cases are tested. An index that narrows by the same columns can still be slower.
- `cannot tell` includes harmless changes. In random index changes on SQLite, a little under half of
  the failing cases took at most a fifth more steps than before.
- SQLite does not promise a stable `EXPLAIN QUERY PLAN` format. A future release can produce steps
  planpin reports as unknown.
- Upgrading SQLite or PostgreSQL can change plans without any change of yours. Expect to review and
  update snapshots then.
- Snapshots from a tiny seed say whether an index can be used, not whether production will use it.
