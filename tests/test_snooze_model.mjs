import assert from "node:assert/strict";
import test from "node:test";
import {
  FILTERS,
  activityClass,
  activityLabel,
  isRunning,
  isSnoozed,
  needsYou,
  rawNeedsYou,
  snoozeLabel,
  snoozeRemaining,
  snoozeUntilText,
} from "../web/m/pane-model.js";

globalThis.matchMedia ??= () => ({ matches: false, addEventListener() {} });
const { stateOf } = await import("../web/m/atlas.js");

const NOW = Date.UTC(2026, 11, 14, 14, 0, 0);
const NOW_S = NOW / 1000;

const askPane = (extra = {}) => ({
  pane_id: "%48",
  activity: "waiting",
  waiting_on: "user",
  ...extra,
});

test("snoozed pane leaves Needs you without counting as Running", () => {
  const p = askPane({ snooze: { until: NOW_S + 7200 } });
  assert.equal(rawNeedsYou(p), true);
  assert.equal(isSnoozed(p, NOW), true);
  assert.equal(needsYou(p, NOW), false);
  assert.equal(activityClass(p, NOW), "snoozed");
  assert.equal(isRunning(p, NOW), false);
  assert.equal(activityLabel(p, NOW), "Snoozed · 2h");
  assert.equal(stateOf(p, NOW), 2); // Idle in Atlas/Graph, never Needs you (0) or Running/Waiting (5)
});

test("expired snooze immediately returns to Needs you", () => {
  const p = askPane({ snooze: { until: NOW_S - 1 } });
  assert.equal(isSnoozed(p, NOW), false);
  assert.equal(needsYou(p, NOW), true);
  assert.equal(activityClass(p, NOW), "waiting");
  assert.equal(activityLabel(p, NOW), "Needs you");
  assert.equal(stateOf(p, NOW), 0);
});

test("indefinite snooze (until: null) stays snoozed", () => {
  const p = askPane({ snooze: { until: null } });
  assert.equal(isSnoozed(p, NOW), true);
  assert.equal(needsYou(p, NOW), false);
  assert.equal(snoozeRemaining(p, NOW), "");
  assert.equal(snoozeLabel(p, NOW), "Snoozed");
  assert.equal(snoozeUntilText(null, NOW), "Snoozed until new ask");
});

test("FILTERS keep snoozed disjoint from attention, working, and idle", () => {
  const p = askPane({ snooze: { until: NOW_S + 1800 } });
  const matched = Object.entries(FILTERS)
    .filter(([, fn]) => fn(p, NOW))
    .map(([name]) => name);
  assert.deepEqual(matched, ["snoozed"]);
});

test("snoozeRemaining formats minutes, hours, and days concisely", () => {
  assert.equal(snoozeRemaining(askPane({ snooze: { until: NOW_S + 30 } }), NOW), "<1m");
  assert.equal(snoozeRemaining(askPane({ snooze: { until: NOW_S + 1800 } }), NOW), "30m");
  assert.equal(snoozeRemaining(askPane({ snooze: { until: NOW_S + 5400 } }), NOW), "1h 30m");
  assert.equal(snoozeRemaining(askPane({ snooze: { until: NOW_S + 172800 } }), NOW), "2d");
});

test("non-waiting pane with stray snooze field is not treated as snoozed", () => {
  const p = { pane_id: "%9", activity: "running", snooze: { until: NOW_S + 3600 } };
  assert.equal(isSnoozed(p, NOW), false);
  assert.equal(isRunning(p, NOW), true);
});
