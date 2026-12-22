// A phone's terminal at its tail stays there when the bar under it grows (the session chips
// wrapping to a second row once they arrive): the box shrinks under the same scrollTop, so the
// last lines slid out of view and output stopped being followed. Needs the Makefile's
// Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("the terminal's last line stays in view when the chip bar grows", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#pane=%259&view=terminal");
    await page.waitForFunction(() => document.getElementById("capture").textContent.trim());
    await page.waitForTimeout(1000); // the chips have landed and the view has settled at the tail
    const hidden = () => page.evaluate(() => {
      const box = document.getElementById("terminal-scroll"), last = document.getElementById("capture").lastElementChild;
      return Math.round(last.getBoundingClientRect().bottom - box.getBoundingClientRect().bottom);
    });
    assert.ok(await hidden() <= 0, "at the tail once open");
    await page.evaluate(() => { document.getElementById("session-chips").style.paddingBottom = "120px"; });
    await page.waitForTimeout(500);
    assert.ok(await hidden() <= 0, `last line ${await hidden()}px below the view`);
    // Read further up, a shrink leaves the view where it was.
    const first = () => page.evaluate(() => Math.round(document.getElementById("capture").firstElementChild.getBoundingClientRect().top));
    await page.evaluate(() => { const box = document.getElementById("terminal-scroll"); box.scrollTop = box.scrollHeight - box.clientHeight - 200; });
    await page.waitForTimeout(500);
    const before = await first();
    await page.evaluate(() => { document.getElementById("session-chips").style.paddingBottom = "240px"; });
    await page.waitForTimeout(500);
    assert.equal(await first(), before);
  } finally { await api.close(); }
});
