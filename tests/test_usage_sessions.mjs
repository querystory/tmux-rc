// Which sessions spent a Claude or Codex account's usage, under the charts. Needs the
// Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("The fullest account's sessions show; a Codex row switches to its; a pane's opens the pane", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const asked = [];
    const page = await api.open(demo.PHONE, "light", "#view=usage");
    page.on("request", (r) => { if (r.url().includes("/api/usage/sessions")) asked.push(new URL(r.url()).searchParams); });
    const by = page.locator(".uv-by"), items = by.locator("li"), weekly = page.locator(".uv-card", { hasText: "Weekly" });
    await items.first().waitFor();
    assert.match((await items.allTextContents()).join(), /^\s*api contract diff \d+%,/); // Claude, at 89%, biggest first
    await page.locator(".uv-jump").click();
    // Bars, on the charts' own zoom.
    const [chart, bars] = await page.evaluate(() => [".uv-stack .uv-chart", ".uv-by .uv-chart"].map((s) => window.echarts.getInstanceByDom(document.querySelector(s)).getOption()));
    assert.ok(bars.series.length === 6 && bars.series[0].data.some((d) => d[1] > 0));
    assert.deepEqual([bars.dataZoom[0].startValue, bars.dataZoom[0].endValue], [chart.dataZoom[0].startValue, chart.dataZoom[0].endValue]);
    // Codex's row: its sessions, the runs nobody sat at as one row per folder.
    await weekly.locator(".uv-pick", { hasText: "Codex" }).click();
    await items.filter({ hasText: "shop-api, 212 runs with no pane" }).waitFor();
    assert.match(await by.locator("[role=status]").textContent(), /\d+% with no pane/);
    assert.equal((await by.locator("[data-acct][aria-pressed=true]").textContent()).trim(), "Codex");
    // A new range asks for that span.
    await page.locator(".uv-bar button", { hasText: "1d" }).click();
    await items.filter({ hasText: "tokenizer bench" }).waitFor({ state: "detached" }); // a week ago: not in a day
    assert.deepEqual(asked.map((q) => [q.get("provider"), Math.round((q.get("until") - q.get("since")) / 864e5)]).slice(-2), [["codex", 7], ["codex", 1]]);
    await by.locator("[data-acct]", { hasText: "Claude" }).click();
    await items.locator("a[href]").first().click();
    await page.waitForURL(/#pane=%254/);
    // Wide, a click on Codex's line opens its sessions too.
    const wide = await api.open(demo.WIDE, "light", "#view=usage"), wideBy = wide.locator(".uv-by li");
    await wideBy.first().waitFor();
    const at = await wide.locator(".uv-card", { hasText: "Weekly" }).locator(".uv-chart").evaluate((el) => {
      const chart = window.echarts.getInstanceByDom(el), series = chart.getOption().series, i = series.findIndex((s) => s.name === "Codex") + 1; // its current window
      const [t, v] = series[i].data[Math.floor(series[i].data.length / 2)], r = el.getBoundingClientRect(), [x, y] = chart.convertToPixel({ seriesIndex: i }, [t, v]);
      return [r.x + x, r.y + y];
    });
    await wide.mouse.click(...at);
    await wideBy.filter({ hasText: "shop-api" }).waitFor();
  } finally { await api.close(); }
});
