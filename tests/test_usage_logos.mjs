// Plan usage names each account's provider by its logo: a Claude and a Codex account under one
// name tell apart on the chips, in the account menu and in a touch reading, and a Gemini CLI login's
// colour is the same in the menu as on the chart. Needs the Makefile's Playwright (make
// screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { LOGOS } from "../web/m/pane-model.js";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const NAMES = { Claude: "claude", Codex: "codex", Antigravity: "antigravity", "Gemini CLI": "gemini" };

test("Plan usage names each account's provider, even under one name", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  const edit = (page, url, change) => page.route(url, async (route) => {
    const response = await route.fetch(), data = await response.json();
    change(data);
    await route.fulfill({ response, json: data });
  });
  try {
    const page = await api.open(demo.PHONE, "light", "#view=usage", undefined, async (page) => {
      await demo.editAccounts(page, (data) => { for (const p of data.profiles) if (p.provider === "codex") p.name = p.label = "Work"; }); // Claude's Work's name
      // A Gemini CLI login (never a profile) after the profiled ones: its colour comes from its place.
      await edit(page, "**/api/usage*", (data) => { const codex = data.accounts.find((a) => a.provider === "codex");
        data.accounts.push({ ...codex, provider: "gemini", name: "sam@example.com", dirs: [] }); });
    });
    const weekly = page.locator(".uv-card", { has: page.locator("h3", { hasText: /^Weekly 7d$/ }) });
    await weekly.locator(".uv-pick", { hasText: "Personal" }).first().waitFor();
    // Each row as drawn: exactly one logo, named by its src, then its text. The provider is said
    // aloud too: by the logo's alt, or a Gemini chip's own words; a chart chip's label names it.
    const BY_SRC = Object.fromEntries(Object.entries(LOGOS).map(([k, v]) => [v, k]));
    const read = async (rows, ending = "", labelled = false) => (await rows.evaluateAll((els) => els.map((e) => ({ label: e.getAttribute("aria-label"), text: e.textContent.trim(),
      logos: [...e.querySelectorAll("img")].map((i) => [i.alt, new URL(i.src).pathname]) })))).map((r) => {
      assert.equal(r.logos.length, 1, r.text);
      const [[alt, src]] = r.logos, provider = BY_SRC[src], name = Object.keys(NAMES).find((n) => NAMES[n] === provider);
      assert.ok(alt ? NAMES[alt] === provider : r.text.startsWith(name), `${r.text}: ${alt}`);
      if (labelled) assert.match(r.label ?? "", new RegExp(`\\(${name}\\b`));
      return `${provider} ${r.text.replace(ending, "")}`;
    }).sort();
    // A row per quota, an account once in the menu: Antigravity's two families, each Claude plan's Fable.
    // A provider with several accounts names them; its only one is named by its quota, or the provider.
    const ACCOUNTS = ["antigravity Antigravity", "claude Personal", "claude Work", "codex Codex", "gemini Gemini CLI"];
    // An account's other quotas sit under its row, by line and name only: no logo, but said aloud.
    const ALL = ["antigravity Gemini", "claude Personal", "claude Work", "codex Codex", "gemini Gemini CLI"];
    assert.deepEqual(await read(weekly.locator(".uv-read:not(.uv-sub) .uv-pick"), "", true), ALL);
    assert.deepEqual(await weekly.locator(".uv-sub .uv-pick").evaluateAll((els) => els.map((e) => [e.textContent.trim(), e.getAttribute("aria-label").replace(/,.*/, "")])),
      [["· Claude & GPT", "Pick out Claude & GPT (Antigravity"], ["· Fable", "Pick out Work · Fable (Claude"], ["· Fable", "Pick out Personal · Fable (Claude"]]);
    await page.click(".uv-filter summary");
    assert.deepEqual(await read(page.locator(".uv-filter .acct-opt:not([data-id=''])")), ACCOUNTS);
    // The touch reading over the weekly chart, and the Gemini login's menu dot against its plotted lines.
    const touch = async () => {
      await page.keyboard.press("Escape");
      await weekly.locator(".uv-chart canvas").waitFor(); // echarts loads late: a touch before it lands reads nothing
      await weekly.locator(".uv-chart").scrollIntoViewIfNeeded(); // below a phone's first screen, under a row per quota
      const box = await weekly.locator(".uv-chart").boundingBox();
      await page.mouse.click(box.x + box.width * 0.6, box.y + box.height / 2);
      await weekly.locator(".uv-tip span").first().waitFor();
      return read(weekly.locator(".uv-tip span"), / \d+%$/);
    };
    const google = page.locator(".uv-filter .acct-opt", { hasText: "Gemini CLI" });
    const colours = () => Promise.all([google.locator(".acct-dot").evaluate((e) => getComputedStyle(e).backgroundColor),
      weekly.locator(".uv-chart").evaluate((el) => {
        // Its earlier, current and forecast lines, each as the browser reads its colour.
        return window.echarts.getInstanceByDom(el).getOption().series.filter((s) => s.name === "Gemini CLI" && s.type === "line").map((s) => {
          const c = document.body.appendChild(document.createElement("i"));
          c.style.color = s.lineStyle.color; const rgb = getComputedStyle(c).color; c.remove(); return rgb; }); })]);
    assert.deepEqual(await touch(), ["antigravity Claude & GPT", "antigravity Gemini", "claude Personal", "claude Personal · Fable",
      "claude Work", "claude Work · Fable", "codex Codex", "gemini Gemini CLI"]); // every quota, each with its logo
    const [menu, lines] = await colours();
    assert.deepEqual(lines, [menu, menu, menu]);
    await page.click(".uv-filter summary");
    await google.click(); // that login alone: its colour stays
    assert.deepEqual(await touch(), ["gemini Gemini CLI"]);
    assert.deepEqual(await colours(), [menu, [menu, menu, menu]]);
  } finally { await api.close(); }
});
