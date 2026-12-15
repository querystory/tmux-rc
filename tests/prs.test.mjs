// What the Pull requests view says in few words (web/m/prs.js).
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const code = readFileSync(new URL("../web/m/prs.js", import.meta.url), "utf8").replace('"/m/pane-model.js"', '"data:text/javascript,export const esc = String;"');
const { within, span, footprint, chips } = await import(`data:text/javascript,${encodeURIComponent(code)}`);

test("the folded line counts what it holds, finished work first", () => {
  const prs = ["wait", "ready", "notlive", "fix", "ready", "wait"].map((state) => ({ state }));
  assert.equal(within(prs), "2 ready, 1 not live, 3 in progress");
  assert.equal(within([{ state: "call" }]), "1 your call");
});

test("the footprint says where in words, and a wait in one unit", () => {
  assert.equal(footprint({ files: 1, areas: ["web"] }), "1 file in web");
  assert.equal(footprint({ files: 140, areas: ["web", "docs", "tests", "a", "b"] }), "140 files in web, docs, tests, 2 more");
  assert.deepEqual([20, 600, 7200, 259200].map(span), ["1 min", "10 min", "2 h", "3 d"]);
});

test("the line shows only what there is to weigh", () => {
  const lines = [["Complexity", "higher"], ["Irreversible", "yes"], ["LLM", "none"], ["Performance", "unclear"]].map(([name, word]) => ({ name, word }));
  assert.deepEqual(chips({ impact: { lines }, flags: ["Prompt changed"] }), ["More complex", "Can't be undone", "Prompt changed"]);
  assert.deepEqual(chips({ impact: null, flags: [] }), []);
});
