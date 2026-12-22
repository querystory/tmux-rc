// Recent scratch keeps up with scratch: /api/state's scratch_changes reads it again, and a page
// being made or updated spins (web/m/pane-model.js scratchRow, onChange).
import test from "node:test";
import assert from "node:assert/strict";
import { scratchRow, onChange } from "../web/m/pane-model.js";

test("a scratch change in the state push reads Recent scratch again, its page on top", () => {
  let recent = [{ title: "Old", href: "old/", at: 1 }];
  const server = [{ title: "Fresh", href: "fresh/", at: 2 }, ...recent]; // the page just written
  const changed = onChange(() => { recent = server; });
  for (const seq of [undefined, 3, 3]) changed(seq); // the first state, then one unchanged
  assert.equal(recent[0].title, "Old");
  changed(4); // a later scan saw scratch change
  assert.match(recent.map((s) => scratchRow(s, "<svg>")).join(""), /^<a href="\/scratch\/fresh\/"/);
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
