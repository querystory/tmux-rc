// A hidden tab's polls paint its icon and title alone; the page is drawn as soon as it is
// seen. Runs the head of app.js's render() and its visibilitychange listener, alone.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../web/m/app.js", import.meta.url), "utf8");
const start = source.indexOf("function render(");
const head = source.slice(start, source.indexOf('  show("sessions"', start));
const listener = source.split("\n").find((line) => line.startsWith('document.addEventListener("visibilitychange"') && line.includes("render()"));

function tab(active, panes = [{ pane_id: "%1" }]) {
  const seen = { tab: 0, page: 0 }, nothing = () => {};
  const context = { active, panes, launched: null, awayPane: null, WIDE: { matches: true }, isRunning: (p) => p.running,
    paintViewerForm: nothing, startState: nothing, restartDetail: nothing, fitViewport: nothing,
    paintTab: () => seen.tab++, drawn: () => seen.page++,
    document: { hidden: true, addEventListener: (_, f) => { context.changed = f; } } };
  vm.runInNewContext(`${head} drawn(); }\n${listener}`, context);
  return { context, seen };
}

test("a hidden tab paints its icon and title only, then the page once it is seen", () => {
  for (const active of [null, "%1"]) {
    const { context, seen } = tab(active);
    context.render(); context.render();
    assert.deepEqual(seen, { tab: 2, page: 0 });
    context.document.hidden = false; context.changed();
    assert.deepEqual(seen, { tab: 3, page: 1 });
  }
});

test("work seen running while hidden is still noted for the icon's done state", () => {
  const { context } = tab("%1", [{ pane_id: "%1", running: true }]);
  context.render();
  assert.equal(context.awayPane, "%1");
});

test("a hidden tab still draws a move, and a pane that is gone, so it is left", () => {
  const moved = tab("%1"), gone = tab("%9");
  moved.context.render(true); gone.context.render();
  assert.equal(moved.seen.page + gone.seen.page, 2);
});
