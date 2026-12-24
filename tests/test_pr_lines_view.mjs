// A pull request nothing is known of but its changed lines, opened in a pane's overview on the
// demo server: as with no export set, or one newer than it.
// Needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a pull request opens on its files, and a file being read stays open when the list is redrawn", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const asked = [];
    const page = await demo.open(browser.PHONE, "light", "#pane=%259", undefined, async (p) => {
      await p.route("**/api/prs?**", (route) => route.fulfill({ json: { prs: [], states: {}, complete: true, configured: false } }));
      await p.route("**/prs/diff?**", (route) => {
        asked.push(route.request().url());
        return asked.length === 1 ? route.fulfill({ status: 500 }) : route.continue();
      });
    });
    const entry = page.locator("#pr-links .pr-entry"), file = entry.locator(".pr-file").first(), row = entry.locator("[data-pr-open]");
    await entry.waitFor();
    assert.match((await entry.innerText()).replace(/\s+/g, " "), /^#412 .* Open \+274 −330$/); // and no word for what isn't known
    const ref = entry.getByRole("link", { name: "#412" }); // its #N opens GitHub from the row, which stays shut
    assert.equal(await ref.evaluate((a) => a.closest("button")), null); // a sibling of the row's button, not inside it
    await page.context().route("https://github.com/**", (route) => route.fulfill({ body: "" }));
    const [tab] = await Promise.all([page.waitForEvent("popup"), ref.click()]);
    assert.equal(tab.url(), "https://github.com/example-org/shop-web/pull/412");
    await tab.close();
    assert.equal(await row.getAttribute("aria-expanded"), "false");
    await entry.locator(".pr-name b").click({ force: true }); // a tap on the title: the row's cover button takes it
    assert.match(await entry.locator(".pr-body p").first().textContent(), /^6 files · .*#412 on GitHub$/);
    assert.doesNotMatch(await entry.textContent(), /Impact|CI:|undefined/);
    await file.locator("summary").click();
    await file.getByText("couldn't be read").waitFor();
    assert.equal(asked.length, 1); // a failure isn't asked again until it is opened again
    for (let i = 0; i < 2; i++) await file.locator("summary").click();
    await file.locator(".pr-diff").waitFor();
    assert.equal(asked.length, 2);
    assert.ok(asked.every((url) => url.includes("/api/panes/"))); // the pane's own machine answers
    assert.match(await file.locator(".pr-diff").textContent(), /MAX_TRIES/);
    await entry.locator(".pr-file", { hasText: "checkout.spec.ts" }).locator("summary").click();
    await entry.locator(".pr-diff", { hasText: "queue.delays" }).waitFor(); // another file, its own lines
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
    await file.waitFor();
    assert.equal(await file.evaluate((d) => d.open), false); // and one shut stays shut
  } finally { await demo.close(); }
});
