import assert from "node:assert/strict";
import { test } from "node:test";
import { matchesFilter, activityLabel, isRunning, inScope, INTERNAL } from "../web/m/pane-model.js";

const now = Date.now();
const idle = { pane_id: "%3", tool: "claude", activity: "idle", state_since: now / 1000 - 3600 };

test("a pane idle at its prompt while its subagents work counts as Working", () => {
  for (const pane of [{ ...idle, subagents: [{ label: "Port the converter", state: "running" }] },
                      { ...idle, subagents: [{ label: "Summarize", state: "compacting" }] },
                      { ...idle, agents: 2 }]) {  // omp's own count, with no roster
    assert.equal(matchesFilter(pane, ["working"], now), true);
    assert.equal(matchesFilter(pane, ["idle"], now), false);
    assert.equal(activityLabel(pane), "Working");
    assert.equal(isRunning(pane), true);
  }
});

test("finished or waiting subagents leave an idle pane idle", () => {
  const pane = { ...idle, agents: 0, subagents: [{ label: "a", state: "done" }, { label: "b", state: "waiting" }] };
  assert.equal(matchesFilter(pane, ["working"], now), false);
  assert.equal(activityLabel(pane), "Idle");
});

test("a question still needs you, whatever its subagents are doing", () => {
  const pane = { ...idle, activity: "waiting", waiting_on: "user", agents: 1 };
  assert.equal(matchesFilter(pane, ["working"], now), false);
  assert.equal(activityLabel(pane), "Needs you");
});

test("a stale pane is in Stale alone, however recently its state changed", () => {
  const pane = { ...idle, state_since: now / 1000 - 5, stale: { since: now / 1000 - 9 * 86400, rss: 4e8 } };
  const groups = ["attention", "working", "blocked", "finished", "stale", "idle"].filter((f) => matchesFilter(pane, [f], now));
  assert.deepEqual(groups, ["stale"]);
});

test("the app's own session is left out of the list unless picked or it needs you", () => {
  const own = { ...idle, session: INTERNAL };
  assert.equal(inScope(own, ""), false);
  assert.equal(inScope(own, INTERNAL), true);
  assert.equal(inScope({ ...own, activity: "waiting", waiting_on: "user" }, ""), true);
  assert.equal(inScope({ ...idle, session: "work" }, ""), true);
  assert.equal(inScope({ ...idle, session: `lab:${INTERNAL}` }, ""), false); // another machine's
  assert.equal(inScope({ ...idle, session: `lab:${INTERNAL}` }, `lab:${INTERNAL}`), true);
});
