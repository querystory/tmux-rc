// On a phone a dashboard card's page carries the account picker and pill in its head bar, and
// a page without a card (Scratch) keeps the pill in the find row, below its bar. Runs app.js's placePill() alone, against
// stand-in nodes.
import assert from "node:assert/strict";
import { test } from "node:test";
import vm from "node:vm";
import { cut, read } from "./helpers/web.mjs";

const block = cut(read("m/app.js"), "function placePill()", "\n}\n", { through: true });

class Node {
  constructor(name) { this.name = name; this.kids = []; this.parentElement = null; }
  append(kid) { kid.parentElement?.kids.splice(kid.parentElement.kids.indexOf(kid), 1); kid.parentElement = this; this.kids.push(kid); }
  sibling(step) { return this.parentElement?.kids[this.parentElement.kids.indexOf(this) + step] ?? null; }
  get previousElementSibling() { return this.sibling(-1); }
  get nextElementSibling() { return this.sibling(1); }
  insert(kid, step) { kid.parentElement?.kids.splice(kid.parentElement.kids.indexOf(kid), 1); kid.parentElement = this.parentElement; this.parentElement.kids.splice(this.parentElement.kids.indexOf(this) + step, 0, kid); }
  before(kid) { this.insert(kid, 0); }
  after(kid) { this.insert(kid, 1); }
}

function place(page, own = null, { wide = false, drawn = true, led = false } = {}) { // own: Plan usage's account picker, once its view is drawn
  const root = new Node("root"), nodes = {};
  for (const id of ["dash-page", "find", "new-window", "heat-card", "picker", "pill"]) root.append(nodes[id] = new Node(id));
  const bar = new Node("landing-head"), view = new Node("usage-view");
  view.append(new Node("uv-bar"));
  if (own) view.kids[0].append(own);
  nodes["dash-page"].append(bar);
  nodes.app = { classList: { toggle: (name, on) => { nodes.app[name] = on; } } };
  nodes["dash-page"].querySelector = (sel) => sel.includes("landing-head") ? (drawn ? bar : null) : led ? new Node("find-back") : null; // led: a view its own pill leads (Pull requests, Side by side)
  const sandbox = { page, dashboard: true, WIDE: { matches: wide }, CARDS: { heat: "heat-card", usage: "usage-panel", graph: "graph-card" },
    $: (id) => nodes[id], usageView: Object.assign(view, { firstChild: view.kids[0], querySelector: () => own }), renderSidebar: { picker: nodes.picker }, accounts: { pill: nodes.pill }, document: { querySelector: () => nodes.find }, };
  vm.runInNewContext(`${block}; placePill();`, sandbox);
  return { bar, ...nodes };
}

test("a card's page puts the picker and the pill in its head bar", () => {
  for (const page of ["heat", "usage", "graph"]) {
    const { bar, picker, pill } = place(page);
    assert.equal(picker.parentElement, bar);
    assert.equal(pill.previousElementSibling, picker);
  }
});

test("Plan usage's head holds its own account picker, and the list's leaves it", () => {
  const own = new Node("uv-filter"), { bar, picker } = place("usage", own);
  assert.equal(own.parentElement, bar);
  assert.notEqual(picker.parentElement, bar);
});

test("a page without a card keeps the pill in the find row, out of its head", () => {
  const { bar, find, pill } = place("scratch");
  assert.equal(pill.previousElementSibling, find);
  assert.equal(bar.kids.length, 0);
});

test("a view's own bar is marked before the window narrows, and unmarked once it is left", () => {
  for (const wide of [true, false]) {
    assert.equal(place("heat", null, { wide }).app["view-bar"], true);
    assert.equal(place(null, null, { wide, drawn: false }).app["view-bar"], false);
    assert.equal(place("prs", null, { wide, drawn: false, led: true }).app["view-bar"], true);
  }
});
