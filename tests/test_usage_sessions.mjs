// A picked Claude account's usage by session, under the window's chart. Needs the Makefile's
// Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Picking a Claude account opens its sessions; a pane's opens the pane", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const asked = [];
    const page = await api.open(demo.PHONE, "light", "#view=usage");
    page.on("request", (r) => { if (r.url().includes("/api/usage/sessions")) asked.push(new URL(r.url()).searchParams); });
    const card = page.locator(".uv-card").first(), row = (name) => card.locator(".uv-pick", { hasText: new RegExp(`^\\s*${name}\\s*$`) });
    const by = card.locator(".uv-by"), items = by.locator("li");
    await card.locator(".uv-chart canvas").waitFor();
    await row("Gemini").click();
    assert.equal(await by.count(), 0); // Claude's alone
    await row("Claude").click();
    await items.first().waitFor();
    assert.match((await items.allTextContents()).join(), /^\s*api contract diff \d+%,.*, *Other \d+%$/); // biggest first
    // Bars, on the chart's own zoom.
    const [chart, bars] = await card.evaluate((el) => [...el.querySelectorAll(".uv-chart")].map((c) => window.echarts.getInstanceByDom(c).getOption()));
    assert.ok(bars.series.length === 6 && bars.series[0].data.some((d) => d[1] > 0));
    assert.deepEqual([bars.dataZoom[0].startValue, bars.dataZoom[0].endValue], [chart.dataZoom[0].startValue, chart.dataZoom[0].endValue]);
    // A new range asks for that span, and shows its shares.
    const week = await items.first().textContent();
    await page.locator(".uv-bar button", { hasText: "1d" }).click();
    await items.first().filter({ hasNotText: week.trim() }).waitFor();
    assert.deepEqual(asked.map((q) => Math.round((q.get("until") - q.get("since")) / 864e5)), [7, 1]);
    await row("Claude").click(); // a second tap closes it
    assert.equal(await by.count(), 0);
    await row("Claude").click();
    await items.locator("a[href]").first().click();
    await page.waitForURL(/#pane=%254/);
  } finally { await api.close(); }
});
