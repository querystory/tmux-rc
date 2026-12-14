import assert from "node:assert/strict";
import { test } from "node:test";

globalThis.matchMedia = () => ({ matches: false, addEventListener() {} }); // atlas.js reads it on import
const { recent, idleWithin } = await import("../web/m/graph.js");

const now = Date.now() / 1000, DAY = 86400;
const pane = (id, activity, age, more = {}) => ({ pane_id: id, tool: "claude", activity, state_since: now - age, ...more });
const fleet = [pane("run", "running", 9 * DAY), pane("ask", "waiting", 9 * DAY, { waiting_on: "user" }),
  pane("fresh", "idle", 2 * DAY), pane("old", "idle", 5 * DAY), pane("ancient", "idle", 40 * DAY)];
const ids = () => recent(fleet).map((p) => p.pane_id);

test("the graph leaves out panes idle past the pick, never one running or asking", () => {
  assert.equal(idleWithin(), "3d"); // the default
  assert.deepEqual(ids(), ["run", "ask", "fresh"]);
  idleWithin("7d");
  assert.deepEqual(ids(), ["run", "ask", "fresh", "old"]);
  idleWithin("1d");
  assert.deepEqual(ids(), ["run", "ask"]);
  idleWithin("All");
  assert.equal(ids().length, fleet.length);
});
