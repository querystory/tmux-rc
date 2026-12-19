// Plan usage draws every quota of a window on one chart: Claude's Fable on Weekly, and an
// Antigravity login's two model families as one account, each told apart by its row's words and
// its line. A tap on a row picks that quota out, and a second lets go. Needs the Makefile's
// Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Plan usage folds each quota into its window's chart, and a row picks one out", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=usage");
    const weekly = page.locator(".uv-card", { has: page.locator("h3", { hasText: /^Weekly 7d$/ }) });
    await weekly.locator(".uv-chart canvas").waitFor();
    assert.deepEqual(await page.locator(".uv-card h3").allTextContents(), ["5-hour 5h", "Weekly 7d"]); // no Weekly Fable
    const rows = weekly.locator(".uv-pick");
    assert.deepEqual((await rows.allTextContents()).map((t) => t.trim()).sort(),
      ["Antigravity · Claude & GPT", "Antigravity · Gemini", "Codex", "Work", "Work · Fable"]);
    // One account, one colour; its quotas by their lines, the plain one solid.
    const lines = () => weekly.locator(".uv-chart").evaluate((el) => window.echarts.getInstanceByDom(el).getOption().series // each one's first line: its earlier windows
      .filter((s) => s.type === "line" && s.name).reduce((o, s) => ({ ...o, [s.name]: o[s.name] || s.lineStyle }), {}));
    let style = await lines();
    assert.equal(style["Work · Fable"].color, style.Work.color);
    assert.equal(style["Antigravity · Gemini"].color, style["Antigravity · Claude & GPT"].color);
    assert.equal(style.Work.type, "solid");
    assert.notDeepEqual(style["Work · Fable"].type, "solid");
    assert.notDeepEqual(style["Antigravity · Gemini"].type, style["Antigravity · Claude & GPT"].type);
    // Picked out: pressed, the rest dimmed, and the touch reading is its alone.
    const fable = rows.filter({ hasText: "Fable" }), touch = async () => {
      await weekly.locator(".uv-chart").scrollIntoViewIfNeeded();
      const box = await weekly.locator(".uv-chart").boundingBox();
      await page.mouse.click(box.x + box.width * 0.6, box.y + box.height / 2);
      await weekly.locator(".uv-tip span").first().waitFor();
      return (await weekly.locator(".uv-tip em").allTextContents()).sort();
    };
    await fable.click();
    assert.equal(await fable.getAttribute("aria-pressed"), "true");
    style = await lines();
    assert.ok(style.Work.opacity < style["Work · Fable"].opacity / 2, JSON.stringify(style));
    assert.deepEqual(await touch(), ["Work · Fable"]);
    await fable.click(); // a second tap lets go
    assert.equal(await fable.getAttribute("aria-pressed"), "false");
    assert.equal((await touch()).length, 5);
  } finally { await api.close(); }
});
