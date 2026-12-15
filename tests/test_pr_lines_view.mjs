// A pull request opened in a pane's overview, on the demo server.
// Needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a pull request opens on its files, and a file being read stays open when the list is redrawn", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const asked = [];
    const page = await demo.open(browser.PHONE, "light", "#pane=%259", undefined, (p) => p.route("**/prs/diff?**", (route) => {
      asked.push(route.request().url());
      return asked.length === 1 ? route.fulfill({ status: 500 }) : route.continue();
    }));
    const entry = page.locator("#pr-links .pr-line"), file = entry.locator("details").first();
    await entry.waitFor();
    assert.match(await entry.locator("> summary").textContent(), /#412.*\+49 −18/);
    await entry.locator("> summary").click();
    await file.locator("summary").click();
    await file.getByText("couldn't be read").waitFor();
    assert.equal(asked.length, 1); // a failure isn't asked again until it is opened again
    for (let i = 0; i < 2; i++) await file.locator("summary").click();
    await file.locator(".pr-diff").waitFor();
    assert.equal(asked.length, 2);
    assert.match(await file.locator(".pr-diff").textContent(), /applyCoupon/);
    await entry.locator("details").nth(1).locator("summary").click();
    await entry.locator(".pr-diff", { hasText: "ledger.refunded" }).waitFor(); // another file, its own lines
    assert.equal(asked.length, 3);
    await page.evaluate(() => { location.hash = "#pane=%2548"; }); // another pane's list, then back: the row is made anew
    await page.waitForFunction(() => !document.querySelector("#pr-links").textContent.includes("#412"));
    await page.evaluate(() => { location.hash = "#pane=%259"; });
    await file.locator(".pr-diff").waitFor();
    assert.equal(asked.length, 3);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), 0);
    await file.locator("summary").click();
    await page.evaluate(() => { location.hash = "#pane=%2548"; });
    await page.waitForFunction(() => !document.querySelector("#pr-links").textContent.includes("#412"));
    await page.evaluate(() => { location.hash = "#pane=%259"; });
    await entry.locator("details").first().waitFor();
    assert.equal(await file.evaluate((d) => d.open), false); // and one shut stays shut
  } finally { await demo.close(); }
});
