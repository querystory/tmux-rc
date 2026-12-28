// A search's matches come right under the box, in both layouts: the cards above the list
// (Restore, Old sessions, Side by side, the PR nudge) hide, and a Needs-you pane the search
// misses is not listed, while one it matches is, though Needs you still counts them all.
// A search looks past the Needs you tab too. Clearing the search brings it all back.
// Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const CARDS = "#restore, #stale, #side-by-side, #nudge";

test("a search lists its matches first, in both layouts", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    for (const viewport of [demo.PHONE, demo.WIDE]) {
      const page = await api.open(viewport, "light");
      const [rows, need] = viewport === demo.PHONE ? ["#pane-list .pane-row", ".needs-you"] : ["#side-list :is(.sb-row, .sb-card)", ".need"];
      const visible = (sel) => page.locator(sel).evaluateAll((els) => els.filter((e) => e.offsetParent).map((e) => e.textContent));
      await page.waitForFunction((sel) => document.querySelector(sel), rows);
      for (const card of CARDS.split(", ")) await page.locator(card).waitFor(); // two of them come just after the rows
      const cards = (await visible(CARDS)).length;
      const needCount = () => page.locator('#side-list .sb-group [data-s="need"]').textContent();
      const needs = viewport === demo.WIDE && await needCount();
      assert.ok(cards > 0, "the demo shows cards above the list");
      await page.fill("#search", "docs");
      await page.waitForFunction((sel) => !document.querySelector(sel)?.offsetParent, "#nudge");
      assert.deepEqual(await visible(CARDS), []);
      const first = page.locator(rows).first();
      assert.match(await first.textContent(), /docs/);
      assert.equal(await page.locator(`${rows}${need}`).count(), 0); // refunds and preview deploy miss "docs"
      if (needs) assert.equal(await needCount(), needs); // the heading and its count stay
      // The search box sits right above the first match.
      const box = await page.locator("#search").boundingBox(), row = await first.boundingBox();
      assert.ok(row.y >= box.y + box.height && row.y - (box.y + box.height) < 120, `first match ${row.y - box.y - box.height}px under the box`);
      await page.fill("#search", "refunds");
      await page.waitForFunction((sel) => [...document.querySelectorAll(sel)].map((e) => e.textContent).join().includes("refunds"), rows);
      assert.equal(await page.locator(rows).count(), 1);
      if (needs) {
        assert.equal(await needCount(), needs);
        // A Reply the search hid comes back, draft and all, when it clears.
        await page.fill("#search", "");
        await page.locator("#side-list .sb-card", { hasText: "refunds" }).getByRole("button", { name: "Reply", exact: true }).click();
        await page.locator("#side-reply").fill("ship it");
        await page.fill("#search", "docs");
        await page.locator("#side-reply").waitFor({ state: "hidden" });
        await page.fill("#search", "");
        await page.locator("#side-reply").waitFor();
        assert.match(await page.locator("#side-reply").textContent(), /ship it/);
      } else { // the phone's Needs you tab (its bar shows once the keyboard is down)
        const tab = async (f) => { await page.locator("#search").blur(); await page.click(`#list-nav [data-filter="${f}"]`); };
        await page.fill("#search", "");
        await tab("attention");
        await page.fill("#search", "docs");
        await page.waitForFunction((sel) => document.querySelector(sel)?.textContent.includes("docs"), rows);
        await tab("all");
        await tab("attention"); // opening the tab ends the search
        assert.equal(await page.inputValue("#search"), "");
        await tab("all");
      }
      await page.fill("#search", "");
      await page.waitForFunction((sel) => document.querySelector(sel)?.offsetParent, "#nudge");
      assert.equal((await visible(CARDS)).length, cards);
      // The agent filter (Gemini's one pane) holds the list, but not a search; clearing it applies again.
      const docs = async () => (await visible(rows)).filter((t) => t.includes("docs")).length;
      await page.evaluate(() => { location.hash = "agent=gemini"; });
      await page.locator('[data-n="1"]').first().waitFor({ state: "attached" }); // the filter button counts it
      const gemini = () => page.waitForFunction((sel) => [...document.querySelectorAll(sel)].some((e) => e.offsetParent && e.textContent.includes("competitor scan")), rows);
      await gemini();
      const filtered = await docs();
      await page.fill("#search", "docs");
      await page.waitForFunction(([sel, n]) => [...document.querySelectorAll(sel)].filter((e) => e.textContent.includes("docs")).length > n, [rows, filtered]);
      assert.ok(!(await visible(rows)).some((t) => t.includes("competitor scan")), "the filter's own row, missing the search, leaves");
      await page.fill("#search", "");
      await page.waitForFunction(([sel, n]) => [...document.querySelectorAll(sel)].filter((e) => e.offsetParent && e.textContent.includes("docs")).length === n, [rows, filtered]);
      await gemini();
      if (viewport === demo.WIDE) await page.evaluate(() => { location.hash = "agent=gemini&pane=%251"; }); // and the open pane stays
      await page.fill("#search", "zzz"); // nothing matches: Show opens Needs you in place, the filter kept
      const show = page.locator("#empty-needs");
      await show.waitFor();
      assert.match(await show.textContent(), /^\d+ panes need you · Show$/);
      await show.click();
      await page.waitForFunction(() => /filter=attention/.test(location.hash));
      assert.match(await page.evaluate(() => location.hash), viewport === demo.WIDE ? /(?=.*agent=gemini)(?=.*pane=%251)/ : /agent=gemini/);
      assert.equal(await page.inputValue("#search"), "");
      await page.context().close();
    }
  } finally { await api.close(); }
});
