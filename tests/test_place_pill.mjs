// On a phone the filter sits by the search on every screen it narrows, its chips under that bar.
// Runs app.js's placePill() alone, against stand-in nodes.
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
  insert(kid, step) { kid.parentElement?.kids.splice(kid.parentElement.kids.indexOf(kid), 1); kid.parentElement = this.parentElement; this.parentElement.kids.splice(this.parentElement.kids.indexOf(this) + step, 0, kid); }
  after(kid) { this.insert(kid, 1); }
}

function place(page, { own = null, wide = false } = {}) { // own: Plan usage's account picker, once its view is drawn
  const root = new Node("root"), nodes = {}, view = new Node("usage-view");
  for (const id of ["header", "find", "picker", "pill"]) root.append(nodes[id] = new Node(id));
  view.append(new Node("uv-bar"));
  if (own) view.kids[0].append(own);
  const sandbox = { page, dashboard: true, dashboardVisible: () => true, CARDS: { heat: 1, graph: 1, usage: 1 }, WIDE: { matches: wide }, graphView: { querySelector: () => null },
    $: (id) => nodes[id], usageView: Object.assign(view, { firstChild: view.kids[0], querySelector: () => own }), renderSidebar: { picker: nodes.picker }, accounts: { pill: nodes.pill }, document: { querySelector: () => nodes.header } };
  vm.runInNewContext(`${block}; placePill();`, sandbox);
  return { bar: view.kids[0], ...nodes };
}

test("the filter sits by the search, its chips under that bar, but on the pages it does not narrow", () => {
  for (const [page, narrows] of [[null, true], ["heat", true], ["graph", true], ["scratch", false]]) {
    const { header, find, picker, pill } = place(page);
    assert.deepEqual([picker.parentElement, picker.hidden, pill.previousElementSibling], [find, !narrows, narrows ? header : find], page);
  }
});

test("Plan usage's own account picker takes the filter's place, and stays in the view on a wide screen", () => {
  const own = new Node("uv-filter"), { find, picker } = place("usage", { own });
  assert.deepEqual([own.parentElement, picker.hidden], [find, true]);
  const wide = place("usage", { own, wide: true });
  assert.deepEqual([own.parentElement, wide.picker.hidden], [wide.bar, false]);
});
