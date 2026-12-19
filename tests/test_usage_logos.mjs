// Plan usage names each account's provider by its logo: a Claude and a Codex account under one
// name tell apart on the chips, in the account menu and in a touch reading, and a Google login's
// colour is the same in the menu as on the chart. Needs the Makefile's Playwright (make
// screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { LOGOS } from "../web/m/pane-model.js";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const NAMES = { Claude: "claude", Codex: "codex", Antigravity: "antigravity" };

test("Plan usage names each account's provider, even under one name", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  const edit = (page, url, change) => page.route(url, async (route) => {
    const response = await route.fetch(), data = await response.json();
    change(data);
    await route.fulfill({ response, json: data });
  });
  try {
    const page = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (page) => {
      await edit(page, "**/api/accounts", (data) => { for (const p of data.profiles) if (p.provider === "codex") p.name = p.label = "Work"; }); // Claude's Work's name
      // A Google login after the profiled accounts: its colour comes from its place, not a profile.
      await edit(page, "**/api/usage*", (data) => { const codex = data.accounts.find((a) => a.provider === "codex");
        data.accounts.push({ ...codex, provider: "antigravity", name: "sam@example.com", dirs: [] }); });
    });
    const weekly = page.locator(".uv-card", { has: page.locator("h3", { hasText: /^Weekly 7d$/ }) });
    await weekly.locator(".uv-pick", { hasText: "Personal" }).waitFor();
    // Each row as read aloud and as drawn: its name, and its logo's alt, which must match its src.
    const read = (rows) => rows.evaluateAll((els) => els.map((e) => ({ label: e.getAttribute("aria-label"), text: e.textContent.trim(),
      logos: [...e.querySelectorAll("img")].map((i) => [i.alt, new URL(i.src).pathname]) })));
    const logos = (rows) => { for (const r of rows) for (const [alt, src] of r.logos) if (alt) assert.equal(src, LOGOS[NAMES[alt]], alt); return rows; };
    const picks = logos(await read(weekly.locator(".uv-pick")));
    assert.deepEqual(picks.map((r) => r.label.match(/\((\w+)/)?.[1] + " " + r.text).sort(), ["Antigravity Antigravity", "Claude Personal", "Claude Work", "Codex Work"]);
    await page.click(".uv-filter summary");
    const opts = logos(await read(page.locator(".uv-filter .acct-opt:not([data-id=''])")));
    assert.deepEqual(opts.map((r) => `${r.logos[0][0]} ${r.text}`).sort(), ["Antigravity Antigravity", "Claude Personal", "Claude Work", "Codex Work"]);
    // The touch reading over the weekly chart, and its Google login's dot against the menu's.
    const touch = async () => {
      await page.keyboard.press("Escape");
      await weekly.locator(".uv-chart canvas").waitFor(); // echarts loads late: a touch before it lands reads nothing
      const chart = await weekly.locator(".uv-chart").boundingBox();
      await page.mouse.click(chart.x + chart.width * 0.6, chart.y + chart.height / 2);
      await weekly.locator(".uv-tip span").first().waitFor();
      return logos(await read(weekly.locator(".uv-tip span")));
    };
    const google = page.locator(".uv-filter .acct-opt", { hasText: "Antigravity" });
    const colour = async (tip) => [await google.locator(".acct-dot").evaluate((e) => getComputedStyle(e).backgroundColor),
      await weekly.locator(".uv-tip span", { hasText: "Antigravity" }).locator("i").evaluate((e) => getComputedStyle(e).backgroundColor), tip];
    const tip = await touch();
    assert.deepEqual(tip.map((r) => `${r.logos[0][0]} ${r.text.replace(/ \d+%$/, "")}`).sort(), ["Antigravity Antigravity", "Claude Personal", "Claude Work", "Codex Work"]);
    const [menu, chart] = await colour();
    assert.equal(chart, menu);
    await page.click(".uv-filter summary");
    await google.click(); // that login alone: its colour stays
    assert.deepEqual((await touch()).length, 1);
    assert.deepEqual((await colour()).slice(0, 2), [menu, menu]);
  } finally { await api.close(); }
});
