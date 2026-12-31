import assert from "node:assert/strict";
import { test } from "node:test";
import { matchesFilter, activityLabel, activityClass, isRunning, isRecent, listed, INTERNAL } from "../web/m/pane-model.js";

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
  assert.equal(listed(own, ""), false);
  assert.equal(listed(own, INTERNAL), true);
  assert.equal(listed({ ...own, activity: "waiting", waiting_on: "user" }, ""), true);
  assert.equal(listed({ ...idle, session: "work" }, ""), true);
  assert.equal(listed({ ...idle, session: `lab:${INTERNAL}` }, ""), false); // another machine's
  assert.equal(listed({ ...idle, session: `lab:${INTERNAL}` }, `lab:${INTERNAL}`), true);
});

test("a shell running a program (a dev server) reads Running but is no agent at work", () => {
  const pane = { pane_id: "%4", tool: "shell", activity: "running", state_since: now / 1000 - 3600 };
  assert.equal(activityLabel(pane), "Running");
  assert.equal(activityClass(pane), "idle");
  assert.equal(isRunning(pane), false);
  assert.equal(isRecent(pane, now), false);
  assert.deepEqual(["working", "finished", "idle"].filter((f) => matchesFilter(pane, [f], now)), ["idle"]);
  assert.equal(isRunning({ ...pane, tool: "claude" }), true);
});
