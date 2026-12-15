// Merge on the Pull requests view where no session is known to take it, on the demo server.
// Needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a ready PR with no session open sends nothing until one is chosen, which is kept for its repository", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const page = await demo.open(browser.PHONE, "light", "#view=prs", undefined, (p) => p.route("**/api/prs", async (route) => {
      const response = await route.fetch(), data = await response.json();
      Object.assign(data.prs.find((p) => p.number === 377), { pane: null });
      await route.fulfill({ json: data });
    }));
    const line = (n) => page.locator("article", { hasText: `#${n}` }), what = () => page.textContent("#send-what");
    await line(377).getByRole("button", { name: "Merge" }).click();
    await page.waitForTimeout(700); // past the half second Send always waits
    assert.match(await what(), /to which session\?$/);
    assert.ok(await page.isDisabled("#send-go") && await page.isDisabled("#send-edit"));
    await page.click("#send-to-picker summary");
    await page.locator("#send-to-picker label", { hasText: "eval harness" }).click();
    assert.match(await what(), /to eval harness\?$/);
    await page.waitForFunction(() => !document.querySelector("#send-go").disabled);
    await page.click("#send-cancel");
    for (const [n, to] of [[412, "eval harness"], [81, "screenshot refresher"]]) { // of its repository, and of another
      await line(n).getByRole("button", { name: "Merge" }).click();
      assert.ok((await what()).endsWith(`to ${to}?`), await what());
      await page.click("#send-cancel");
    }
    await line(377).locator('[data-act="open"]').click();
    assert.equal(await line(377).getByRole("button", { name: "Resume its session" }).count(), 1);
  } finally { await demo.close(); }
});
