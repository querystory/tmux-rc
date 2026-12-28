// Pinned sessions in the list (docs/design/sidebar.md): the sidebar's groups and the phone's
// rows, each pane once, and then the real app over the demo fleet, pinned from the pane's menu.
// The last needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";
import { needsYou, isRunning, isRecent, newestFirst, pinnedOf, FILTERS } from "../web/m/pane-model.js";

const read = (file) => readFileSync(new URL(`../web/m/${file}`, import.meta.url), "utf8");
const cut = (source, from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)) + to.length);

const now = Date.now() / 1000;
const pane = (id, activity, ago, more) => ({ pane_id: id, activity, state_since: now - ago, session: id < "%4" ? "web" : "ops", ...more });
const fleet = [
  pane("%1", "running", 5), pane("%2", "idle", 90000, { pinned: 200 }), pane("%3", "waiting", 30),
  pane("%4", "running", 9, { pinned: 100 }), pane("%5", "waiting", 60, { pinned: 300 }), pane("%6", "idle", 20),
];
const ids = (list) => list.map((p) => p.pane_id).join(" ");
const without = (id) => fleet.map((p) => p.pane_id === id ? { ...p, pinned: null } : p);

function sidebar(by, panes = fleet, sort = "updated") {
  const prefs = { by, fold: {}, cards: {} };
  const box = vm.createContext({ prefs, oneSession: () => false });
  const source = read("sidebar.js");
  const states = [["run", "working"], ["done", "finished"], ["idle", "idle"]].map(([id, f]) => [id, id, (p) => FILTERS[f](p)]);
  Object.assign(box, { needsYou, pinnedOf, newestFirst, STATES: states, bySession: () => by === "session", rank: (p) => needsYou(p) ? 0 : isRunning(p) ? 1 : isRecent(p) ? 2 : 3 });
  vm.runInContext(`${cut(source, "const searched = ", "\n}\n")}; this.groups = groups;`, box);
  return [...box.groups([...panes], "", sort)].map((g) => `${g.label}: ${ids(g.panes)}`);
}

test("the sidebar leads with the pinned, above Needs you, in the order pinned, each pane once", () => {
  for (const sort of ["updated", "session"]) assert.deepEqual(sidebar("state", fleet, sort), ["Pinned: %4 %2", "Needs you: %3 %5", "run: %1", "done: %6"]);
  assert.deepEqual(sidebar("session"), ["Pinned: %4 %2", "Needs you: %3 %5", "web: %1", "ops: %6"]);
});

test("a pinned pane keeps its place as its state changes, and no group shows with none pinned", () => {
  const moved = fleet.map((p) => p.pane_id === "%4" ? { ...p, activity: "idle", state_since: now - 90000 } : p);
  assert.ok(sidebar("state", moved).includes("Pinned: %4 %2"));
  assert.ok(!sidebar("state", fleet.map((p) => ({ ...p, pinned: null }))).some((g) => g.startsWith("Pinned")));
});

test("a row that becomes a card moves none of the rows kept around it", () => {
  const box = vm.createContext({ document: { activeElement: null } }), app = read("app.js"), moves = [];
  const list = { children: [], insertBefore(node, at) { moves.push(node._key); this.children = this.children.filter((n) => n !== node); this.children.splice(at ? this.children.indexOf(at) : this.children.length, 0, node); } };
  const build = () => ({ contains: () => false, remove() { list.children = list.children.filter((n) => n !== this); } });
  const reconcile = vm.runInContext(`${cut(app, "const moved = ", ";\n")} ${cut(app, "function reconcile(", "\n}\n")}; reconcile`, box);
  const paint = (...keys) => reconcile(list, keys, (key) => key, build, () => {});
  paint("%4", "usage", "banners"); moves.length = 0;
  paint("ask:%4", "usage", "banners");
  assert.deepEqual([moves, list.children.map((n) => n._key)], [["ask:%4"], ["ask:%4", "usage", "banners"]]); // the meters keep their scroll
});

function phone(panes, { sort = "updated", filter = [], shared = null, one = false, outside = [] } = {}) {
  let rows;
  const box = vm.createContext({ needsYou, newestFirst, pinnedOf, outside: new Set(outside), sort, filter, shared, oneSession: () => one, $: () => null, reconcile: (_el, list) => { rows = list; } });
  vm.runInContext(`${cut(read("app.js"), "function renderPhoneList(", "\n}\n")}; renderPhoneList`, box)([...panes], "");
  return rows.map((r) => r.heading ? `[${r.heading}]` : r.key ? `(${r.key})` : r.pane_id).join(" ");
}

test("the phone's list leads with the pinned, one that needs you in its place there, then the meters and banners", () => {
  assert.equal(phone(fleet), "[Pinned] %4 %2 %5 (usage) (banners) [Other sessions] %1 %6 %3");
  assert.equal(phone(fleet, { sort: "session" }), "[Pinned] %4 %2 %5 (usage) (banners) [web] %1 %3 [ops] %6");
  assert.equal(phone(fleet, { sort: "session", one: true }), "[Pinned] %4 %2 %5 (usage) (banners) [Other sessions] %1 %3 %6");
  assert.equal(phone(without("%2").filter((p) => p.pinned)), "[Pinned] %4 %5 (usage) (banners)"); // a filter left nothing else
  assert.equal(phone(fleet.map((p) => ({ ...p, pinned: null }))), "(usage) (banners) %1 %4 %6 %3 %5 %2");
});

test("a pinned pane shown only because it needs you, outside the filter, is not promoted", () => {
  assert.equal(phone(fleet.filter((p) => p.pinned), { outside: ["%5"] }), "[Pinned] %4 %2 (usage) (banners) [Other sessions] %5");
});

test("the Needs you tab and a shared link's list have no Pinned group", () => {
  assert.equal(phone(fleet.filter(needsYou), { filter: ["attention"] }), "(usage) (banners) %3 %5");
  assert.equal(phone(fleet, { shared: "https://example.com" }), "(usage) (banners) %3 %5 %1 %4 %6 %2");
});

const demo = await import("../scripts/demo_browser.mjs").catch((e) => { if (process.env.NEED_BROWSER) throw e; return null; }); // CI's browser job must not skip it
test("Pin in the pane's menu puts it in the list's Pinned group, a filter still leaves it out, and Unpin takes it away", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const sent = [], pins = new Map(), serve = (page) => demo.servePins(page, pins, sent);
    const page = await api.open(demo.PHONE, "light", "#pane=%256", undefined, serve);
    const tap = async (label, on = page) => { await on.waitForFunction(() => document.getElementById("pane-title").textContent.includes("shop-api")); await on.click("#pane-menu-button"); assert.equal(await on.locator("#pin-pane").innerText(), label); await on.click("#pin-pane"); };
    const top = () => page.evaluate(() => [...document.querySelectorAll("#pane-list > *")].slice(0, 5).map((n) => n._p?.pane_id || n.id || n.textContent));
    await tap("Pin");
    await page.click("#back");
    await page.waitForFunction(() => document.querySelector("#pane-list > .session-label")?.textContent === "Pinned");
    assert.deepEqual(await top(), ["Pinned", "%6", "usage", "banners", "Other sessions"]);
    assert.equal(await page.evaluate(() => [...document.querySelectorAll("#pane-list > *")].filter((n) => n._p?.pane_id === "%6").length), 1);
    await page.click("#attention-tab"); // the pinned shell does not need you
    await page.waitForFunction(() => ![...document.querySelectorAll("#pane-list > *")].some((n) => n._p?.pane_id === "%6"));

    const wide = await api.open(demo.WIDE, "light", "#pane=%256", undefined, serve); // another device
    await wide.locator("#side-list .sb-group", { hasText: "Pinned" }).waitFor();
    assert.deepEqual(await wide.evaluate(() => [...document.querySelectorAll("#side-list .sb-group .l")].slice(0, 2).map((n) => n.textContent)), ["Pinned", "Needs you"]);
    assert.ok(await wide.evaluate(() => document.getElementById("banners").previousElementSibling.matches(".sb-row, .sb-card") && document.getElementById("banners").nextElementSibling.textContent.includes("Needs you")));
    // The focus stays where it was: on the meters as one window is narrowed and widened (they follow the
    // layout) and through polls that change nothing, and on the banners, the folded rail's too.
    const focused = (on = wide) => on.evaluate(() => document.activeElement.id);
    const keeps = async (id, on = wide) => {
      await on.locator(`#${id}`).waitFor(); await on.focus(`#${id}`);
      await on.evaluate((id) => { // a move would also reset the strip's scroll: none, not one undone
        const node = document.getElementById(id);
        window.moves = 0; window.watch?.disconnect();
        (window.watch = new MutationObserver((ms) => { window.moves += ms.filter((m) => [...m.removedNodes].some((r) => r.contains(node))).length; })).observe(document.body, { childList: true, subtree: true });
      }, id);
      for (let i = 0; i < 2; i++) await on.waitForResponse(/\/api\/state/);
      assert.deepEqual([await focused(on), await on.evaluate(() => window.moves)], [id, 0]);
    };
    await wide.evaluate(() => { location.hash = ""; }); // narrowed, a pane open would hide the list
    await keeps("usage");
    await wide.evaluate(() => { // where each wide redraw happens, read as it happens
      const u = document.getElementById("usage"), { set } = Object.getOwnPropertyDescriptor(Element.prototype, "innerHTML");
      window.drawnIn = [];
      Object.defineProperty(u, "innerHTML", { set(v) { if (matchMedia("(min-width: 1100px)").matches) window.drawnIn.push(u.parentElement.id); set.call(u, v); } });
    });
    for (const [size, at] of [[demo.PHONE, "pane-list"], [demo.WIDE, "usage-handle"]]) {
      await wide.evaluate(() => { window.drawnIn = []; addEventListener("resize", () => { document.getElementById("usage")._html = ""; }, { once: true }); }); // redrawn, as by a countdown, before the layout change is heard
      await wide.setViewportSize(size);
      await wide.waitForFunction((at) => [document.getElementById("usage").parentElement.id, document.getElementById("usage").previousElementSibling?.id].includes(at), at);
      assert.equal(await focused(), "usage");
      const drawn = size === demo.WIDE && await wide.evaluate(() => window.drawnIn); // widened, the strip is redrawn only where it shows
      if (drawn) assert.ok(drawn.length && !drawn.includes("pane-list"), drawn);
    }
    await wide.click("#collapse");
    await keeps("restore");
    await wide.click("#collapse");
    await keeps("restore");
    await page.goto(`${api.base}/m/`); // the phone's meters, under Pinned
    await page.waitForFunction(() => document.querySelector("#pane-list > .session-label")?.textContent === "Pinned" && document.getElementById("usage").checkVisibility());
    await keeps("usage", page);
    await tap("Unpin", await api.open(demo.PHONE, "light", "#pane=%256", undefined, serve)); // from a third device
    await wide.locator("#side-list .sb-group", { hasText: "Pinned" }).waitFor({ state: "detached" });
    await page.waitForFunction(() => document.querySelector("#pane-list").firstElementChild.id === "usage");
    assert.deepEqual([await focused(), await focused(page), await wide.evaluate(() => document.getElementById("side-list").firstElementChild.id)], ["restore", "usage", "banners"], "Pinned gone, the banners lead and keep the focus");
    assert.deepEqual(sent, [["%6", "born-%6", null], ["%6", "born-%6", 1]]);
  } finally { await api.close(); }
});
