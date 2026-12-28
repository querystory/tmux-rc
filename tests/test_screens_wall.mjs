import assert from "node:assert/strict";
import { test } from "node:test";
import { wallOf, wanted, inView } from "../web/m/screens.js";

const now = Date.now() / 1000;
const pane = (id, cls, age) => ({ pane_id: id, cls, state_since: now - age, activity: ["running", "compacting"].includes(cls) ? cls : "idle" });
const badge = (p) => ({ cls: p.cls });

test("the wall shows Needs you then working, newest first, and only counts the idle", () => {
  const w = wallOf([pane("a", "idle", 50), pane("b", "running", 9), pane("c", "waiting", 5), pane("d", "snoozed", 1), pane("e", "compacting", 2), pane("f", "quota_blocked", 1)], badge);
  assert.deepEqual(w.tiles.map((p) => p.pane_id), ["c", "e", "b"]);
  assert.equal(w.idle, 3); // a quota block waits: counted, not shown as work
});

test("a phone reads the screen in view and its neighbours, the desk every tile", () => {
  const ids = ["a", "b", "c", "d", "e"];
  assert.deepEqual(wanted(ids, 0, true), ["a", "b"]);
  assert.deepEqual(wanted(ids, 2, true), ["b", "c", "d"]);
  assert.deepEqual(wanted(ids, 2, false), ids);
});

test("the tile in view is the first whose middle is past the strip's edge, gaps and all", () => {
  const middles = (scrolled) => Array.from({ length: 40 }, (_, i) => 16 + i * (300 + 10) + 150 - scrolled); // 16px padding, 300px tiles, 10px gaps
  assert.equal(inView(middles(0), 0), 0);
  assert.equal(inView(middles(3 * 310), 0), 3); // snapped to the fourth: the third's sliver does not count
  assert.equal(inView(middles(35 * 310), 0), 35); // far along, where width alone (no gaps) would be two tiles off
  assert.deepEqual(wanted([...Array(40).keys()], inView(middles(35 * 310), 0), true), [34, 35, 36]);
  assert.equal(inView(middles(99999), 0), 0); // none: the first
});

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a phone's strip asks for the screen a long swipe lands on, one read at a time", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const asked = [];
    let hold = null;
    const page = await demo.open(browser.PHONE, "light", "", undefined, async (p) => {
      await p.addInitScript(() => { const later = setTimeout; window.setTimeout = (f, ms, ...a) => later(f, ms === 4000 ? 6e5 : ms, ...a); }); // no timed refresh: only swipes ask
      await p.route("**/api/screens", async (route) => { asked.push(JSON.parse(route.request().postData()).panes); await hold; await route.fallback(); });
    });
    const strip = page.locator("#screens-strip .sw-grid"), to = (i) => strip.evaluate((s, i) => { s.children[i].scrollIntoView({ inline: "start", block: "nearest" }); return s.children[i]._key; }, i);
    await strip.locator(".sw-tile pre:not(.sw-none)").first().waitFor(); await page.waitForTimeout(500);
    let release;
    hold = new Promise((r) => { release = r; });
    const n = asked.length;
    await to(11); await page.waitForTimeout(300); // its read is out, and held
    for (const i of [12, 14]) { await to(i); await page.waitForTimeout(300); }
    const shown = await to(13); await page.waitForTimeout(300);
    assert.equal(asked.length, n + 1, "a second read went out while one was held");
    release();
    await page.waitForTimeout(600);
    assert.equal(asked.length, n + 2, "the swipes meanwhile make exactly one more read");
    assert.ok(asked.at(-1).includes(shown), `the tile in view was not asked for: ${asked.at(-1)}`);
  } finally { await demo.close(); }
});
