# Security

Please report vulnerabilities through GitHub's private vulnerability reporting ("Report a
vulnerability" on the Security tab of this repository), not in a public issue. Only the latest
version receives fixes.

What planpin promises:

- `check`, `update` and `show` never execute your queries, only `EXPLAIN` without `ANALYZE`.
- Input with more than one statement is refused. On PostgreSQL that does not rest on planpin's own
  reading of the text: the statement goes through the extended protocol, for which the server
  accepts one statement only. psycopg2 and the client-side
  cursors of psycopg 3 lack that protocol, so there any semicolon is refused.
- On PostgreSQL, `EXPLAIN` runs in a read-only transaction or savepoint that is rolled back
  afterwards. Your own open transaction continues as it was.
- When PostgreSQL rejects a statement of a schema file, planpin names the file and line and does not
  repeat the statement. If it contains the word `password`, the server's message is withheld, too.
- The database URL is read from the environment and never printed or stored.
- Sample parameter values are not written to snapshots.

What it does not promise:

- PostgreSQL evaluates functions declared `IMMUTABLE` while it plans, so `EXPLAIN` can run them.
  The read-only transaction stops ordinary writes. It does not stop effects outside the
  transaction: `dblink`, functions in untrusted languages that open files or connections, advisory
  locks, or a function that simply takes long. Do not explain queries you do not trust with a
  privileged role.
- `planpin.watch()` and `planpin.capture()` let your code run its statements. That is their purpose.
- Snapshots contain table, column and index names, index definitions with the constants in their
  `WHERE`, and expressions. They do not contain rows.

Schema and seed files are executed as they are. Treat them like any other
code in your repository, and give planpin a disposable PostgreSQL database.
