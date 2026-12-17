// Settings' way back to the last good version: what it asks, what it sends, and how the last
// one ended when there is nothing left to go back to. Needs the Makefile's Playwright.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Going back names the version and Settings says how it ended", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let version = { running: { sha: "new", at: 1781600000 }, good: { sha: "old", at: 1781500000 } };
    const sent = [], page = await api.open({ width: 1200, height: 800 }, "light", "#view=dashboard", undefined, async (page) => {
      await page.route("**/api/live-version", (route) => route.fulfill({ json: version }));
      await page.route("**/api/live-version/back", (route) => { sent.push(route.request().postDataJSON()); route.fulfill({ json: { ok: true } }); });
    });
    await page.click("#settings-open");
    await page.click("#go-back");
    assert.match(await page.textContent("#expunge-what"), /Jun 16.*Jun 15/);
    assert.ok(!await page.isVisible("#expunge-caveat"));
    assert.deepEqual(sent, []);
    await page.click("#expunge-confirm");
    await page.waitForSelector("#settings:not([open])", { state: "attached" });
    assert.deepEqual(sent, [{ to: "old" }]);
    version = { running: { sha: "old", at: 1781500000 }, said: "Went back, and it works" };
    await page.click("#settings-open");
    await page.waitForSelector("#live-said:has-text('Went back, and it works')");
    assert.ok(!await page.isVisible("#go-back"));
  } finally { await api.close(); }
});
