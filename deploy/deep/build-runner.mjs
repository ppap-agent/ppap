import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";

// Node's TypeScript parser reserves virtual memory that the guest needs for the review.
const source = readFileSync(new URL("./pi-runner.ts", import.meta.url), "utf8");
const directory = new URL("./dist/", import.meta.url);
mkdirSync(directory, { recursive: true });
writeFileSync(new URL("pi-runner.mjs", directory), stripTypeScriptTypes(source), { mode: 0o755 });
