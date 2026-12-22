# Security

Please report vulnerabilities through GitHub's private vulnerability reporting ("Report a
vulnerability" on the Security tab of this repository), not in a public issue. Only the latest
version receives fixes.

What planpin promises:

- `check`, `update` and `show` never execute your queries, only `EXPLAIN` without `ANALYZE`.
- Input with more than one statement is refused.
- The database URL is read from the environment and never printed or stored.
- Sample parameter values are not written to snapshots.

What it does not promise: schema and seed files are executed as they are. Treat them like any other
code in your repository, and give planpin a disposable PostgreSQL database.
