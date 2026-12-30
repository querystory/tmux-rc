// With peers (docs/design/multi-machine.md): each machine's scratch news on its own clock.
import assert from "node:assert/strict";
import { test } from "node:test";
import { freshNews } from "../web/m/machines.js";

test("a peer whose clock is fast hides no other machine's news", () => {
  const marks = new Map(), told = [];
  const news = (list, machines) => told.push(...freshNews(list, machines, marks).map((n) => n.title));
  const item = (title, at, machine) => ({ title, at, machine }), lab = { name: "lab", online: true }, desk = { name: "desk", online: true };
  news([item("old", 5)], [desk, { ...lab, online: false }]);
  news([item("old", 5), item("lab's old", 900, "lab")], [desk, lab]); // as lab comes online: old
  assert.deepEqual(told, []);
  news([item("lab's", 1000, "lab")], [desk, lab]);
  news([item("lab's", 1000, "lab"), item("mine", 6)], [desk, lab]);
  assert.deepEqual(told, ["lab's", "mine"]);
  news([item("lab's", 1000, "lab"), item("mine", 6)], [desk, lab]); // each told once
  assert.equal(told.length, 2);
});
