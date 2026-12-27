import assert from "node:assert/strict";
import { test } from "node:test";
import { wallOf, wanted } from "../web/m/screens.js";

const now = Date.now() / 1000;
const pane = (id, cls, age) => ({ pane_id: id, cls, state_since: now - age, activity: ["running", "compacting"].includes(cls) ? cls : "idle" });
const badge = (p) => ({ cls: p.cls });

test("the wall shows Needs you then working, newest first, and only counts the idle", () => {
  const w = wallOf([pane("a", "idle", 50), pane("b", "running", 9), pane("c", "waiting", 5), pane("d", "snoozed", 1), pane("e", "compacting", 2)], badge);
  assert.deepEqual(w.tiles.map((p) => p.pane_id), ["c", "e", "b"]);
  assert.equal(w.idle, 2);
});

test("a phone reads the screen in view and its neighbours, the desk every tile", () => {
  const ids = ["a", "b", "c", "d", "e"];
  assert.deepEqual(wanted(ids, 0, true), ["a", "b"]);
  assert.deepEqual(wanted(ids, 2, true), ["b", "c", "d"]);
  assert.deepEqual(wanted(ids, 2, false), ids);
});
