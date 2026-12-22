"""Regenerate docs/evidence from real runs. Usage: python tools/evidence.py

The PostgreSQL file is only written when PLANPIN_TEST_DATABASE_URL is set.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "evidence"


def run(folder: Path, *command: str) -> str:
    result = subprocess.run(
        [sys.executable, "-m", *command], cwd=folder, capture_output=True, text=True, check=False
    )
    shown = f"$ python -m {' '.join(command)}\n{result.stdout}{result.stderr}"
    return f"{shown.rstrip()}\n[exit code {result.returncode}]\n\n"


def write(name: str, text: str) -> None:
    (OUT / name).write_text(text.rstrip() + "\n", encoding="utf-8", newline="\n")


with tempfile.TemporaryDirectory() as temporary:
    shop = Path(temporary) / "shop"
    shutil.copytree(ROOT / "examples" / "shop", shop)
    text = run(shop, "planpin", "show") + run(shop, "planpin", "check")
    migration = "DROP INDEX idx_orders_customer;\n"
    (shop / "migrations" / "002_cleanup.sql").write_text(migration)
    text += f"$ cat migrations/002_cleanup.sql\n{migration}\n"
    text += run(shop, "planpin", "check") + run(shop, "planpin", "update")
    write("dropped-index.txt", text + run(shop, "planpin", "check"))

    if "PLANPIN_TEST_DATABASE_URL" in os.environ:
        live = Path(temporary) / "live"
        (live / "queries").mkdir(parents=True)
        (live / "planpin.toml").write_text(
            'engine = "postgres"\nschema = ["schema.sql"]\nanalyze = true\n\n'
            '[postgres]\nurl_env = "PLANPIN_TEST_DATABASE_URL"\n'
        )
        schema = live / "schema.sql"
        schema.write_text(
            "CREATE TABLE orders (id integer PRIMARY KEY, customer_id integer, placed_on date);\n"
            "INSERT INTO orders SELECT i, i % 500, date '2026-01-01' + i % 365\n"
            "  FROM generate_series(1, 20000) i;\n"
            "CREATE INDEX idx_orders_customer ON orders (customer_id, placed_on);\n"
        )
        (live / "queries" / "orders.sql").write_text(
            "-- name: orders_of_customer\n-- param: customer = 7\n"
            "SELECT id FROM orders WHERE customer_id = :customer ORDER BY placed_on LIMIT 5;\n"
        )
        text = f"$ cat planpin.toml\n{(live / 'planpin.toml').read_text()}\n"
        text += f"$ cat schema.sql\n{schema.read_text()}\n"
        text += run(live, "planpin", "show") + run(live, "planpin", "update")
        with schema.open("a") as file:
            file.write("DROP INDEX idx_orders_customer;\n")
        text += "$ echo 'DROP INDEX idx_orders_customer;' >> schema.sql\n\n"
        note = (
            "Run against PGlite (PostgreSQL compiled to WebAssembly, tools/record/serve.mjs),\n"
            "NOT against a regular PostgreSQL server.\n\n"
        )
        write("postgres-pglite.txt", note + text + run(live, "planpin", "check"))
