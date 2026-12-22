// Serves an empty PGlite database over the PostgreSQL wire protocol, on
// localhost only, so that planpin's live PostgreSQL path can be exercised
// without installing a server. Usage: node serve.mjs [port]
import { PGlite } from "@electric-sql/pglite";
import { PGLiteSocketServer } from "@electric-sql/pglite-socket";

const port = Number(process.argv[2] ?? 4206);
const db = await PGlite.create();
const server = new PGLiteSocketServer({ db, port, host: "127.0.0.1" });
await server.start();
console.log(`PGlite listening on 127.0.0.1:${port} (pid ${process.pid})`);
