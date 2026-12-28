import assert from "node:assert/strict";
import { test } from "node:test";
import "./helpers/web.mjs";

const { reportHtml, setupReport } = await import("../web/m/report.js");

const licon = () => "";
const pr = (number, state, more = {}) => ({ repo: "example-org/garden", number, state, title: `Bed ${number}`, draft: false, ...more });
const report = (more = {}) => ({ started: "2026-06-12T09:10:00Z", stepped_in: 3, prs: [pr(7, "MERGED")],
  left: { asked: "Plan the beds.", left: "The plan was in review.", state: "loose" }, ...more });
const said = (r, opts = {}) => reportHtml(r, { licon, ...opts }).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");

test("where it ended and what became of it are told apart", () => {
  const text = said(report());
  assert.match(text, /Where it ended Loose end The plan was in review\. What became of it Bed 7 example-org\/garden#7 Merged/);
  assert.match(text, /You stepped in 3 messages after your first, since Jun 1\d/);
});

test("a part with no evidence says it can't tell, never a guess", () => {
  const text = said(report({ left: null, prs: [], stepped_in: null }));
  assert.equal(text.match(/Can't tell/g).length, 4);
  assert.match(said(report({ prs: [pr(7, null)] })), /Can't tell: no state from GitHub yet for 1 pull request/);
});

test("a closed PR names the one its work moved to", () => {
  const text = said(report({ prs: [pr(5, "CLOSED", { by: pr(9, "MERGED") }), pr(8, "OPEN", { draft: true })] }));
  assert.match(text, /1 closed, 1 draft/);
  assert.match(text, /Bed 5 example-org\/garden#5 Closed Its work moved to Bed 9 example-org\/garden#9 Merged/);
});

test("a working session is not given an ending", () => {
  const text = said(report(), { working: true });
  assert.match(text, /Where it is Still working\./);
  assert.doesNotMatch(text, /Loose end|Where it ended/);
});

function view(answers, unseen) {
  const node = () => ({ kids: [], html: "", attrs: {}, listeners: {}, append(...k) { this.kids = k; }, setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(t, fn) { this.listeners[t] = fn; }, set innerHTML(v) { this.html = v; } });
  globalThis.document = { createElement: node };
  const asked = [], mount = node();
  const update = setupReport({ mount, licon, slow: 0, unseen, request: async (url) => { asked.push(url); const a = answers.shift(); if (a instanceof Error) throw a; return a; } });
  return { update, asked, mount, open: () => mount.kids[0].onclick(), body: () => mount.kids[1].html };
}
const pane = (more = {}) => ({ pane_id: "%4", birth: "100", tool: "claude", activity: "idle", state_since: 1, ...more });
const settle = () => new Promise((r) => setTimeout(r));

test("nothing is asked for until it is opened, and once per quiet spell", async () => {
  const v = view([report(), report({ stepped_in: 4 })]);
  v.update(pane());
  assert.equal(v.asked.length, 0);
  v.open();
  assert.match(v.body(), /Reading this Claude session/);
  await settle();
  v.update(pane());
  assert.deepEqual(v.asked, ["/api/panes/%254/report?birth=100"]);
  v.update(pane({ activity: "running", state_since: 2 }));
  assert.equal(v.asked.length, 1); // still working: what it says would be out of date at once
  v.update(pane({ state_since: 3 }));
  await settle();
  assert.equal(v.asked.length, 2);
  assert.match(v.body(), /4 messages/);
});

test("a refusal is shown, and not asked again on every poll", async () => {
  const v = view([Object.assign(new Error("Request failed (409)"), { detail: "neither its title nor its status line names it" })]);
  v.update(pane({ tool: "codex" })); v.open(); await settle();
  v.update(pane({ tool: "codex" }));
  assert.match(v.body(), /Can't tell: neither its title/);
  assert.equal(v.asked.length, 1);
});

test("a new conversation in the same pane starts folded, without the last one's report", async () => {
  const v = view([report()]);
  v.update(pane()); v.open(); await settle();
  v.update(pane(), true); // /clear: fresh, the pane and its shell the same
  v.update(pane({ state_since: 9 }));
  assert.equal(v.body(), "");
});

test("another pane starts folded, and one with no report shows none", async () => {
  const v = view([report()]);
  v.update(pane()); v.open(); await settle();
  v.update(pane({ pane_id: "%5" }));
  assert.equal(v.body(), "");
  for (const [p, fresh] of [[pane({ tool: "shell" }), false], [pane(), true], [null, false]]) {
    v.update(p, fresh);
    assert.equal(v.mount.hidden, true);
  }
});

test("a reopening keeps its own answer, though the first one's arrives later", async () => {
  let first;
  const v = view([new Promise((r) => { first = r; }), report({ stepped_in: 4 })]);
  v.update(pane());
  v.open(); v.open(); v.open(); // open, fold, open again: both ask the same
  await settle();
  first(report({ stepped_in: 1 }));
  await settle();
  assert.match(v.body(), /4 messages/);
});

test("covered by a page, a new conversation still resets it, and nothing is asked until it is seen", async () => {
  let covered = false;
  const v = view([report(), report({ stepped_in: 9 })], () => covered);
  v.update(pane()); v.open(); await settle();
  covered = true;
  v.update(pane({ state_since: 5 }), true); // a new conversation in the same pane: folded afresh
  v.update(pane({ activity: "running", state_since: 6 }));
  covered = false; v.update(pane({ activity: "running", state_since: 6 }));
  assert.doesNotMatch(v.body(), /Plan the beds/); // seen again, the old conversation's report is gone
  covered = true;
  v.update(pane({ state_since: 7 })); v.open(); covered = true; v.update(pane({ state_since: 8 }));
  assert.equal(v.asked.length, 2); // its own tap asks; a covered render does not
  covered = false; v.update(pane({ state_since: 8 })); await settle();
  assert.equal(v.asked.length, 3); // seen again, it catches up
});
