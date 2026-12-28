// Every script the daemon serves must parse as an ES module. Most of web/ is never
// imported by a node test, so a syntax error there would otherwise pass `make test`
// and only show up as a phone app that fails to boot.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { globSync } from "node:fs";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const web = fileURLToPath(new URL("../web/", import.meta.url));

test("every web/ script parses as an ES module", () => {
  const files = globSync("**/*.{js,mjs}", { cwd: web });
  assert.ok(files.includes("m/app.js"), `no scripts found under ${web}`);
  // One node parses them all: vm's module parser (a module's --check) is behind a flag.
  const r = spawnSync(process.execPath, ["--experimental-vm-modules", "--no-warnings", "-e", `
    const { SourceTextModule } = require("node:vm"), { readFileSync } = require("node:fs");
    for (const f of process.argv.slice(1)) try { new SourceTextModule(readFileSync(f, "utf8")); }
      catch (e) { console.error(f, e.message); process.exitCode = 1; }`, ...files.map((f) => web + f)], { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
});
