// Plan usage names each account's provider by its logo: a Claude and a Codex account under one
// name tell apart on the chips, in the account menu and in a touch reading.
// Needs the Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Plan usage names each account's provider, even under one name", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await api.open(demo.PHONE, "light", "#view=usage", undefined, (page) => page.route("**/api/accounts", async (route) => {
      const response = await route.fetch(), data = await response.json();
      for (const p of data.profiles) if (p.provider === "codex") p.name = p.label = "Work"; // Claude's Work's name
      await route.fulfill({ response, json: data });
    }));
    const weekly = page.locator(".uv-card", { has: page.locator("h3", { hasText: /^Weekly 7d$/ }) });
    await weekly.locator(".uv-pick", { hasText: "Personal" }).waitFor();
    const named = (el) => el.evaluateAll((els) => els.map((e) => `${e.querySelector("img")?.alt} ${e.textContent.trim()}`));
    assert.deepEqual((await named(weekly.locator(".uv-pick"))).sort(), ["Claude Personal", "Claude Work", "Codex Work"]);
    await page.click(".uv-filter summary");
    assert.deepEqual((await named(page.locator(".uv-filter .acct-opt:not([data-id=''])"))).sort(), ["Claude Personal", "Claude Work", "Codex Work"]);
    await page.keyboard.press("Escape");
    await weekly.scrollIntoViewIfNeeded();
    await weekly.locator(".uv-chart canvas").waitFor(); // echarts loads late: a touch before it lands reads nothing
    const chart = await weekly.locator(".uv-chart").boundingBox();
    await page.mouse.click(chart.x + chart.width * 0.6, chart.y + chart.height / 2);
    const tip = weekly.locator(".uv-tip span");
    await tip.first().waitFor();
    assert.deepEqual((await named(tip)).map((s) => s.replace(/ \d+%$/, "")).sort(), ["Claude Personal", "Claude Work", "Codex Work"]);
  } finally { await api.close(); }
});
