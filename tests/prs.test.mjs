// The Pull requests view's slice of its list, and what it says needs you (web/m/prs.js).
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const inline = (file, deps = {}) => {
  let code = readFileSync(new URL(`../web/${file}`, import.meta.url), "utf8");
  for (const [spec, url] of Object.entries(deps)) code = code.replaceAll(`"${spec}"`, JSON.stringify(url));
  return `data:text/javascript,${encodeURIComponent(code)}`;
};
const { slice, needs, ago } = await import(inline("m/prs.js", { "/m/pane-model.js": "data:text/javascript,export const esc = String;" }));
const { parseHash, formatHash, historyMode } = await import(inline("m/url-state.js"));
const pr = (number, group, state, repo = "example-org/garden") => ({ number, group, state, repo });
const PRS = [pr(1, "ready", "ready"), pr(2, "call", "call"), pr(3, "progress", "wait", "example-org/shed"),
  pr(4, "unsent", "wait"), pr(5, "parked", "ready"), pr(6, "landed", "merged"), pr(7, "reviews", "call")];

test("a slice keeps what matches, and counts only what is in flight", () => {
  const all = slice(PRS, {});
  assert.deepEqual(all.states, { ready: 1, call: 2, wait: 1 });
  assert.deepEqual(all.repos, ["example-org/garden", "example-org/shed"]);
  assert.deepEqual(slice(PRS, { repo: "example-org/garden", state: "ready" }).shown.map((p) => p.number), [1, 5]);
});

test("needs you names what to merge and decide, never what only waits to be sent", () => {
  assert.equal(needs(PRS), "merge garden#1; decide on garden#2; review garden#7");
  assert.equal(needs(PRS.slice(2, 6)), "nothing");
  assert.equal(needs([1, 2, 3, 4, 5, 6].map((n) => pr(n, "ready", "ready"))), "merge garden#1, garden#2, garden#3, garden#4 and 2 more");
});

test("the URL holds the slice, on this view alone, and changing it adds no Back step", () => {
  const hash = formatHash({ dashboard: true, page: "prs", prs: { state: "ready", repo: "example-org/garden" } });
  assert.equal(hash, "view=prs&state=ready&repo=example-org/garden");
  assert.deepEqual(parseHash(`#${hash}`).prs, { state: "ready", repo: "example-org/garden" });
  assert.equal(formatHash({ dashboard: true, page: "usage", prs: { state: "ready" } }), "view=usage");
  assert.equal(historyMode("view=prs", hash), "replace");
});

test("ages", () => assert.deepEqual([10, 300, 7200, 259200].map((s) => ago(1e6 - s, 1e9)), ["just now", "5 min ago", "2 h ago", "3 d ago"]));
