// New session's Try another agent: one folded row, closed every time the sheet opens,
// a line that opens to its install command, no row at all once every agent is installed, and an
// Install that opens the pane it made on its terminal.
// Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Try another agent folds the missing agents under one row", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_MISSING: "omp,gemini" });
  try {
    const page = await api.open(demo.PHONE, "light");
    const more = page.locator("#launch-more");
    const open = async () => { await page.click("#new-window"); await page.waitForSelector("#launch-more:not([hidden])"); };
    // The sheet opens on the list it last had: a reload starts from the server's answer.
    const refresh = async () => { const state = page.waitForResponse((r) => r.url().includes("/api/state")); await page.reload(); await state; };
    await open();
    assert.equal(await more.locator(":scope > summary").textContent(), "Try another agent…");
    assert.equal(await more.evaluate((d) => d.open), false);
    // The demo configures its menu (TMUXRC_LAUNCHERS, for its gcloud entry), which is left whole.
    assert.deepEqual(await page.locator("#launch-choices strong").allTextContents(), ["Claude", "Codex", "OpenCode", "omp", "Freehand", "Gemini", "Antigravity", "Copilot", "Grok", "Qwen Code", "Devin", "Amp", "Droid", "Kiro", "Auggie", "Shell", "Antigravity (gcloud)"]);
    await more.locator(":scope > summary").click();
    await more.locator("details summary", { hasText: "Gemini" }).click();
    assert.equal(await more.locator(":scope > details[open] > code").textContent(), "npm install -g --prefix ~/.local @google/gemini-cli");
    await page.click("#close-launch");
    await open();
    assert.equal(await more.evaluate((d) => d.open), false); // never remembered as open
    await page.click("#close-launch");
    await page.route("**/api/launchers", async (route) => {
      const response = await route.fetch(), data = await response.json();
      await route.fulfill({ response, json: { ...data, more: [] } });
    });
    await refresh();
    await page.click("#new-window");
    await page.waitForSelector("#launch-choices button");
    assert.equal(await more.isHidden(), true);
    await page.click("#close-launch");
    await page.unroute("**/api/launchers");
    await refresh();
    await open();
    await more.locator(":scope > summary").click();
    await more.locator("details summary", { hasText: "Gemini" }).click();
    // Install opens the pane it made on its terminal.
    await page.route("**/api/agents/gemini/install", (route) => route.fulfill({ json: { ok: true, pane_id: "%9" } }));
    await more.locator(":scope > details[open] > button").click();
    await page.waitForFunction(() => location.hash.includes("%259") && location.hash.includes("terminal"));
    assert.equal(await page.locator("#launch-dialog").evaluate((d) => d.open), false);
    // Till a list has it ready to start, the sheet asks afresh each time it opens and waits:
    // the server offers neither its Install nor its launcher while the installer runs.
    let ready = false;
    await page.route("**/api/launchers", async (route) => {
      const response = await route.fetch(), data = await response.json();
      const launchers = data.launchers.map((l) => l.icon === "gemini" ? { ...l, unavailable: ready ? undefined : "installing" } : l);
      await route.fulfill({ response, json: { ...data, launchers, more: data.more.filter((a) => a.name !== "gemini") } });
    });
    const gemini = page.locator("#launch-choices button", { hasText: "Gemini" }).first();
    await page.evaluate(() => { location.hash = ""; });
    await page.click("#new-window");
    await page.waitForSelector("#launch-choices button");
    assert.equal(await gemini.isDisabled(), true);
    await page.click("#close-launch");
    ready = true;
    await page.click("#new-window");
    await page.waitForSelector("#launch-choices button");
    assert.equal(await gemini.isDisabled(), false); // on the next open, not a third
  } finally { await api.close(); }
});
