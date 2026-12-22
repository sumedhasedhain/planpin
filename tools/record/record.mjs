// Runs every query of tests/data/corpus.json through EXPLAIN on several real
// engine versions (WebAssembly builds) and stores the untouched output.
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const require = createRequire(import.meta.url);
const here = path.dirname(fileURLToPath(import.meta.url));
const data = path.join(here, "../../tests/data");
const corpus = JSON.parse(fs.readFileSync(path.join(data, "corpus.json"), "utf8"));

function save(name, record) {
  const file = path.join(data, "recorded", `${name}.json`);
  fs.writeFileSync(file, JSON.stringify(record, null, 1) + "\n");
  console.log(name, Object.keys(record.plans).length, "plans");
}

for (const release of ["1.0.0", "1.5.0", "1.8.0", "1.10.3", "1.17.0"]) {
  const file = require.resolve(`sqljs-${release}/dist/sql-wasm.js`);
  const SQL = await require(file)({
    wasmBinary: fs.readFileSync(path.join(path.dirname(file), "sql-wasm.wasm")),
  });
  const db = new SQL.Database();
  const version = db.exec("SELECT sqlite_version()")[0].values[0][0];
  for (const statement of corpus.sqlite.schema) db.run(statement);
  const plans = {};
  for (const [name, sql] of Object.entries(corpus.sqlite.queries)) {
    plans[name] = db.exec("EXPLAIN QUERY PLAN " + sql)[0]?.values ?? [];
  }
  save(`sqlite-${version}`, { source: `npm sql.js ${release}`, version, plans });
}

for (const [spec, release] of [
  ["pglite-16", "0.2.17"],
  ["pglite-17", "0.3.15"],
  ["@electric-sql/pglite", "0.6.3"],
]) {
  const { PGlite } = await import(spec);
  const db = new PGlite();
  const version = (await db.query("SHOW server_version")).rows[0].server_version;
  for (const statement of corpus.postgres.schema) await db.exec(statement);
  const plans = {};
  for (const [name, sql] of Object.entries(corpus.postgres.queries)) {
    plans[name] = (await db.query("EXPLAIN (FORMAT JSON) " + sql)).rows[0]["QUERY PLAN"];
  }
  save(`postgres-${version}`, { source: `npm @electric-sql/pglite ${release}`, version, plans });
  await db.close();
}
process.exit(0); // sql.js 1.0 installs handlers that keep node alive
