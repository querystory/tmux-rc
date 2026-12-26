// A picked Claude account's usage by session: stacked bars under the window's chart, on its
// axis, and the shares of the span on screen. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Picking a Claude account opens its sessions; a pane's opens the pane", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const asked = [], held = [];
    let answer = (route) => { held.push(route); }; // unanswered: the first read is slow
    const page = await api.open(demo.PHONE, "light", "#view=usage", undefined, (p) => p.route("**/api/usage/sessions?*", (route) => { asked.push(new URL(route.request().url()).searchParams); return answer(route); }));
    const card = page.locator(".uv-card").first(), row = (name) => card.locator(".uv-pick", { hasText: new RegExp(`^\\s*${name}\\s*$`) });
    const by = card.locator(".uv-by"), say = by.locator("[role=status]"), items = by.locator("li");
    await card.locator(".uv-chart canvas").first().waitFor();
    await row("Gemini").click();
    assert.equal(await by.count(), 0); // Claude's alone
    await row("Claude").click();
    await say.filter({ hasText: "adding up" }).waitFor();
    answer = (route) => route.continue();
    while (!held.length) await page.waitForTimeout(20);
    await held.pop().abort();
    await say.filter({ hasText: "could not be read" }).waitFor();
    await say.locator("button").click();
    await items.first().waitFor();
    assert.equal(await say.textContent(), "");
    // Biggest first, Other last and grey, no two alike, none an account's colour.
    assert.equal(await items.count(), 6);
    assert.match(await items.first().textContent(), /^api contract diff\d+%$/);
    assert.match(await items.last().textContent(), /^Other\d+%$/);
    const shares = (await items.locator("b").allTextContents()).slice(0, 5).map(parseFloat);
    assert.deepEqual(shares, [...shares].sort((a, b) => b - a));
    const [dots, accounts] = await page.evaluate(() => {
      const css = getComputedStyle(document.documentElement), all = (name) => [0, 1, 2, 3, 4, 5].map((i) => css.getPropertyValue(`--${name}-${i}`).trim());
      return [all("sess"), all("acct")];
    });
    assert.equal(new Set([...dots, ...accounts]).size, 12);
    // Something is drawn: each stack stands on the one before it, and stays within the span asked for.
    const drawn = await by.locator(".uv-chart").evaluate((el) => window.echarts.getInstanceByDom(el).getOption().series.map((s) => s.data));
    assert.ok(drawn[0].some(([, , , base, top]) => top > base));
    assert.deepEqual(drawn[1].map((d) => d[3]), drawn[0].map((d) => d[4]));
    assert.equal(drawn[0][0][1], +asked.at(-1).get("since"));
    assert.equal(drawn[0].at(-1)[2], +asked.at(-1).get("until"));
    // Pane updates redraw the view; within the minute they ask nothing.
    const before = asked.length;
    await page.evaluate(() => window.dispatchEvent(new Event("resize")));
    await page.waitForTimeout(600);
    assert.equal(asked.length, before);
    // On the chart's own axis and zoom.
    const axes = await card.evaluate((el) => [...el.querySelectorAll(".uv-chart")].map((c) => {
      const chart = window.echarts.getInstanceByDom(c), { min, max } = chart.getOption().xAxis[0], z = chart.getOption().dataZoom[0];
      return [min, max, z.startValue, z.endValue, chart.convertToPixel({ xAxisIndex: 0 }, z.startValue), chart.convertToPixel({ xAxisIndex: 0 }, z.endValue)];
    }));
    assert.deepEqual(axes[0], axes[1]);
    // A new range asks for that span, and the shares follow.
    const week = await items.allTextContents(), days = (q) => Math.round((q.get("until") - q.get("since")) / 864e5);
    await page.locator(".uv-bar button", { hasText: "1d" }).click();
    await page.waitForFunction((was) => document.querySelector(".uv-by li").textContent !== was && !document.querySelector(".uv-by.stale"), week[0]);
    assert.deepEqual([days(asked[0]), days(asked.at(-1))], [7, 1]);
    // An open one's row goes to its pane; a second tap on the account closes it all.
    await row("Claude").click();
    assert.equal(await by.count(), 0);
    await row("Claude").click();
    await items.locator("a").first().click();
    await page.waitForURL(/#pane=%254/);
  } finally { await api.close(); }
});
