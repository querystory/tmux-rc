import assert from "node:assert/strict";
import { test } from "node:test";

const { layout } = await import("../web/m/history-graph.js");

// An invented month: one busy repository of 300 sessions and two quiet ones.
const areas = [["widgets", "#4e79a7"], ["gadgets", "#f28e2b"], ["garden-planner", "#59a14f"]];
const sessions = [300, 20, 6].flatMap((n, a) => Array.from({ length: n }, (_, i) => ({
  title: i % 3 ? "" : `Task ${i}`, area: areas[a][0], size: 1e4 * (1 + (i * 7919) % 500), steered: i % 3 === 0,
  runs: 1, messages: 1, last: 0, tool: "claude", parent: i % 3 ? i - (i % 3) + (a ? [0, 300, 320][a] : 0) : -1, branch: "" })));

test("a busy repository shrinks every circle to fit, and no two circles overlap", () => {
  const W = 358, L = layout({ areas, sessions, links: [[0, 1]] }, W, W * W * 0.14);
  assert.equal(L.nodes.length, sessions.length);
  assert.ok(L.nodes.every((n) => n.x - n.r >= 0 && n.x + n.r <= W), "every circle inside the width");
  for (const [i, a] of L.nodes.entries()) for (const b of L.nodes.slice(i + 1)) assert.ok(Math.hypot(a.x - b.x, a.y - b.y) >= a.r + b.r, "circles overlap");
  assert.ok(L.H < 2.5 * W, `a card-sized picture, not ${L.H}px tall`);
  assert.deepEqual(L.labels.map((l) => l.text), ["widgets", "gadgets", "garden-planner"]);
});
