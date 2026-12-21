// Activity by pane keeps the keyboard's place across a refetch: the row last read stays the rows'
// tab stop after the slider moves the time and the day's history is redrawn. Needs the Makefile's
// Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a refetch keeps the row last read as the tab stop", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open({ width: 1440, height: 900 }, "light", "#view=panes");
    await page.waitForSelector("#dash-page .af-row");
    const focused = () => page.evaluate(() => document.activeElement.dataset.row ?? document.activeElement.className);
    await page.locator("#dash-page .af-row").first().focus();
    await page.keyboard.press("ArrowDown");
    assert.equal(await focused(), "1");
    await page.keyboard.press("Shift+Tab");
    assert.equal(await focused(), "af-range");
    await page.keyboard.press("ArrowRight"); // a new time, which closes the row's tip
    // A minute on, the next render refetches the day and redraws the view.
    const now = await page.evaluate(() => Date.now()), slider = await page.$("#dash-page .af-range");
    await page.clock.setSystemTime(now + 61000);
    const refetched = page.waitForResponse((r) => r.url().includes("/api/history/panes") && r.ok());
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await refetched;
    await page.waitForFunction((old) => !old.isConnected, slider); // the view was redrawn
    assert.equal(await focused(), "af-range");
    await page.keyboard.press("Tab");
    assert.equal(await focused(), "1");
  } finally { await api.close(); }
});
