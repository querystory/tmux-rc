// Recent scratch keeps up with scratch: /api/state's scratch_rev reads it again, and a page
// being made or updated spins (web/m/pane-model.js liveRecent, scratchRow).
import test from "node:test";
import assert from "node:assert/strict";
import { scratchRow, liveRecent } from "../web/m/pane-model.js";

const later = () => { let settle; const p = new Promise((ok, no) => { settle = { ok, no }; }); return [p, settle]; };

test("a state naming a newer Recent reads it again, once, and the edited page goes on top", async () => {
  const asks = [], shown = [];
  const recent = liveRecent(() => { const [p, s] = later(); asks.push(s); return p; }, (r) => shown.push(r));
  recent.load(); // the app's first read
  asks[0].ok({ rev: "a", scratch: [{ title: "Old", href: "old/", at: 1 }] });
  await new Promise(setImmediate);
  recent.seen("a"); // the same version: nothing to read
  assert.equal(asks.length, 1);
  recent.seen("b"); recent.seen("b"); // a scan saw a page edited: one read, however many states
  assert.equal(asks.length, 2);
  asks[1].no(new Error("offline")); // failed: the next state asks again
  await new Promise(setImmediate);
  recent.seen("b");
  asks[2].ok({ rev: "b", scratch: [{ title: "Fresh", href: "fresh/", at: 2 }, { title: "Old", href: "old/", at: 1 }] });
  await new Promise(setImmediate);
  assert.match(shown.at(-1).scratch.map((s) => scratchRow(s, "<svg>")).join(""), /^<a href="\/scratch\/fresh\/"/);
  recent.seen("b");
  assert.equal(asks.length, 3);
});

test("an older read answering last never replaces a newer one", async () => {
  const asks = [], shown = [];
  const recent = liveRecent(() => { const [p, s] = later(); asks.push(s); return p; }, (r) => shown.push(r.rev));
  recent.load(); recent.seen("new"); // the drawer opened, then a state named a newer version
  asks[1].ok({ rev: "new" }); asks[0].ok({ rev: "old" });
  await new Promise(setImmediate);
  assert.deepEqual(shown, ["new"]);
});

test("a page being updated spins, its update in the tooltip; one at rest shows its glyph", () => {
  const busy = scratchRow({ title: "Plan", href: "plan/", at: 1, updating: "adding <costs>" }, "<svg>");
  assert.match(busy, /<span class="pane-icon pending"><\/span>/);
  assert.match(busy, /title="Plan: adding &#60;costs&#62;"/);
  assert.match(scratchRow({ title: "Soon", href: "soon/", at: 1, pending: true }, "<svg>"), /pending/);
  const still = scratchRow({ title: "Done", href: "done/", at: 1, updating: "" }, "<svg>");
  assert.doesNotMatch(still, /pending/);
  assert.match(still, /<svg><span>Done<\/span>/);
});
