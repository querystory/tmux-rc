// A section's chevron folds it, with or without a search: a search opens every section,
// but a fold tapped during it holds until the search changes. Runs sidebar.js's groups()
// alone, with every pane in Needs you.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../web/m/sidebar.js", import.meta.url), "utf8");
const start = source.indexOf("const searched = ");
const block = source.slice(start, source.indexOf("\n}\n", start) + 3);

function sidebar() {
  const sandbox = { prefs: { fold: {}, cards: {} }, STATES: [], needsYou: () => true, rank: () => 0, newestFirst: () => 0, pinnedOf: () => [], bySession: () => false };
  vm.createContext(sandbox);
  vm.runInContext(`${block}; this.groups = groups;`, sandbox);
  const need = (query) => sandbox.groups([{ pane_id: "%1" }], query, "updated")[0];
  const tap = (query) => { const g = need(query); g.folds[g.id] = g.open; };
  return { need, tap };
}

test("the chevron folds and unfolds a section without a search", () => {
  const { need, tap } = sidebar();
  tap("");
  assert.equal(need("").open, false);
  tap("");
  assert.equal(need("").open, true);
});

test("a search opens a folded section, and a tap during it folds it again until the search changes", () => {
  const { need, tap } = sidebar();
  tap("");
  assert.equal(need("tmu").open, true);
  tap("tmu");
  assert.equal(need("tmu").open, false);
  assert.equal(need("tmux").open, true);
  assert.equal(need("").open, false); // the fold made without a search is still there
});

// Layout-thrashing regression test: fitNodes (sidebar.js) and the offer fold pass (app.js)
// must complete all layout reads before performing any DOM writes.
test("sidebar fitNodes batches all layout reads before writes", () => {
  const fitStart = source.indexOf("function fitNodes(nodes)");
  const fitEnd = source.indexOf("\n  const fit = ", fitStart);
  const fitBlock = source.slice(fitStart, fitEnd);
  const ops = [];
  const sandbox = {
    text: (el, v) => { ops.push("write:text"); el.textContent = v; },
  };
  vm.createContext(sandbox);
  vm.runInContext(`${fitBlock}; this.fitNodes = fitNodes;`, sandbox);

  const mkCard = (sh, ch, txt, full = false) => {
    const items = {
      textContent: txt,
      get scrollHeight() { ops.push("read:scrollHeight"); return sh; },
      get clientHeight() { ops.push("read:clientHeight"); return ch; },
    };
    const more = {
      _hidden: true,
      get hidden() { return this._hidden; },
      set hidden(v) { ops.push("write:hidden"); this._hidden = v; },
    };
    return {
      classList: { contains: () => full },
      querySelector: (sel) => sel === ".sb-items" ? items : more,
      _more: more,
    };
  };
  const cards = [mkCard(100, 40, "long question"), mkCard(30, 40, "short"), mkCard(100, 40, "expanded", true)];
  sandbox.fitNodes(cards);
  const firstWrite = ops.findIndex((o) => o.startsWith("write:"));
  const lastRead = ops.findLastIndex((o) => o.startsWith("read:"));
  assert.ok(firstWrite > lastRead, `expected all reads before writes, got: ${ops.join(", ")}`);
  assert.equal(cards[0]._more.hidden, false);
  assert.equal(cards[0]._more.textContent, "More");
  assert.equal(cards[1]._more.hidden, true);
  assert.equal(cards[2]._more.hidden, false);
  assert.equal(cards[2]._more.textContent, "Less");
});

test("app.js offer fold check batches all scrollWidth/clientWidth reads before classList writes", () => {
  const appSrc = readFileSync(new URL("../web/m/app.js", import.meta.url), "utf8");
  const idx = appSrc.indexOf("const offerFolds = ");
  assert.ok(idx > 0, "expected two-pass offerFolds loop in web/m/app.js");
  const snippet = appSrc.slice(idx, appSrc.indexOf("\n  renderFresh(pane);", idx));
  const ops = [];
  const mkFold = (sw, cw) => ({
    firstChild: {
      get scrollWidth() { ops.push("read:scrollWidth"); return sw; },
      get clientWidth() { ops.push("read:clientWidth"); return cw; },
    },
    fits: null,
    classList: { toggle(cls, v) { ops.push(`write:${cls}`); this.fits = v; } },
  });
  const folds = [mkFold(120, 100), mkFold(80, 100), mkFold(100, 100)];
  const sandbox = { $: () => ({ querySelectorAll: () => folds }) };
  vm.createContext(sandbox);
  vm.runInContext(snippet, sandbox);
  const firstWrite = ops.findIndex((o) => o.startsWith("write:"));
  const lastRead = ops.findLastIndex((o) => o.startsWith("read:"));
  assert.ok(firstWrite > lastRead, `expected all reads before writes, got: ${ops.join(", ")}`);
  assert.deepEqual(folds.map((f) => f.classList.fits), [false, true, true]);
});
