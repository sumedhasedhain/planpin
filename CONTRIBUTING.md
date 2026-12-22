# Contributing

Set up a virtual environment, then:

```sh
python -m pip install -e ".[dev]"
python -m pytest -n 2
python -m ruff check . && python -m ruff format --check . && python -m mypy
```

- A plan line that planpin does not recognise is a welcome bug report. Include the line, the query,
  the schema and the database version.
- Changes to normalisation need a recorded plan. Add the query to `tests/data/corpus.json` and run
  `npm ci --ignore-scripts && npm run record` in `tools/record` (Node 24).
- The live PostgreSQL tests run when `PLANPIN_TEST_DATABASE_URL` names a disposable database.
  Without a server, `npm run serve` in `tools/record` offers one at
  `postgresql://postgres:postgres@127.0.0.1:4206/postgres?sslmode=disable`.
- `python tools/evidence.py` regenerates the transcripts in `docs/evidence`.
- Do not claim support in the README for anything that has not been run.
