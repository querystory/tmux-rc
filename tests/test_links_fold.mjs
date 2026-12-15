// A pane's scratch pages past the third unfold under the first, as its pull requests do; opening
// them all in Scratch is a link of its own. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a pane's scratch pages unfold in place, and open in Scratch by their own link", { skip: !browser && "no Playwright", timeout: 120000 }, async () => {
  const demo = await browser.startDemo(), shots = process.env.LINKS_SHOTS;
  try {
    for (const [size, name] of [[browser.PHONE, "phone"], [browser.WIDE, "wide"]]) {
      const pages = (n) => Array.from({ length: n }, (_, i) => ({ href: `page-${i}/`, title: `Page ${i}`, at: 0 }));
      let count = 5;
      const page = await demo.open(size, "light", "#pane=%2548", undefined, (p) =>
        p.route("**/api/panes/*/scratch", (route) => route.fulfill({ json: pages(count) })));
      const more = page.locator("#more-pages"), rest = page.locator("#page-more"), group = page.locator("#page-group");
      await more.waitFor();
      assert.equal(await more.textContent(), "2 more");
      assert.ok(!await rest.isVisible());
      await group.scrollIntoViewIfNeeded();
      if (shots) await group.screenshot({ path: `${shots}/${name}-shut.png` });
      await more.click();
      assert.equal(await rest.locator("a:visible").count(), 2);
      assert.equal(await more.getAttribute("aria-expanded"), "true");
      assert.match(page.url(), /pane=%2548/); // it left for nowhere
      if (shots) await group.screenshot({ path: `${shots}/${name}-open.png` });
      count = 2; // three or fewer: nothing to unfold, and the link is still there
      await page.evaluate(() => { location.hash = "#pane=%2544"; });
      await page.waitForFunction(() => document.querySelector("#page-group .count").textContent === "2");
      assert.ok(!await more.isVisible() && !await rest.isVisible());
      await page.locator("#see-pages").click();
      await page.waitForFunction(() => location.hash.includes("view=scratch"));
      await page.waitForFunction(() => document.querySelector('iframe[src*="/scratch/?pane="]'));
      await page.close();
    }
  } finally { await demo.close(); }
});
