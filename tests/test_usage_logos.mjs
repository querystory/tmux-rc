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
    // Each row as drawn: exactly one logo, named by its src, then its text. A logo with an alt
    // must name the provider its src draws; a chip's label must too.
    const BY_SRC = Object.fromEntries(Object.entries(LOGOS).map(([k, v]) => [v, k]));
    const read = async (rows, ending = "") => (await rows.evaluateAll((els) => els.map((e) => ({ label: e.getAttribute("aria-label"), text: e.textContent.trim(),
      logos: [...e.querySelectorAll("img")].map((i) => [i.alt, new URL(i.src).pathname]) })))).map((r) => {
      assert.equal(r.logos.length, 1, r.text);
      const [[alt, src]] = r.logos, provider = BY_SRC[src];
      if (alt) assert.equal(NAMES[alt], provider);
      if (r.label) assert.match(r.label, new RegExp(`\\(${Object.keys(NAMES).find((n) => NAMES[n] === provider)}\\b`));
      return `${provider} ${r.text.replace(ending, "")}`;
    }).sort();
    const ALL = ["antigravity Antigravity", "claude Personal", "claude Work", "codex Work"];
    assert.deepEqual(await read(weekly.locator(".uv-pick")), ALL);
    await page.click(".uv-filter summary");
    assert.deepEqual(await read(page.locator(".uv-filter .acct-opt:not([data-id=''])")), ALL);
    // The touch reading over the weekly chart, and the Google login's menu dot against its plotted line.
    const touch = async () => {
      await page.keyboard.press("Escape");
      await weekly.locator(".uv-chart canvas").waitFor(); // echarts loads late: a touch before it lands reads nothing
      const box = await weekly.locator(".uv-chart").boundingBox();
      await page.mouse.click(box.x + box.width * 0.6, box.y + box.height / 2);
      await weekly.locator(".uv-tip span").first().waitFor();
      return read(weekly.locator(".uv-tip span"), / \d+%$/);
    };
    const google = page.locator(".uv-filter .acct-opt", { hasText: "Antigravity" });
    const colours = () => Promise.all([google.locator(".acct-dot").evaluate((e) => getComputedStyle(e).backgroundColor),
      weekly.locator(".uv-chart").evaluate((el) => { const c = document.createElement("i");
        c.style.color = window.echarts.getInstanceByDom(el).getOption().series.find((s) => s.name === "Antigravity" && s.type === "line").lineStyle.color;
        document.body.append(c); const rgb = getComputedStyle(c).color; c.remove(); return rgb; })]);
    assert.deepEqual(await touch(), ALL);
    const [menu, line] = await colours();
    assert.equal(line, menu);
    await page.click(".uv-filter summary");
    await google.click(); // that login alone: its colour stays
    assert.deepEqual(await touch(), ["antigravity Antigravity"]);
    assert.deepEqual(await colours(), [menu, menu]);
  } finally { await api.close(); }
});
