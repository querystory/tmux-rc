// Claude's working logo moves by transforms the compositor runs, its disc still. The screenshots turn
// motion off, so only this sees it. Needs the Makefile's Playwright (make screenshots installs it).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);

test("the spark moves and stops for reduced motion, and its SVG holds no motion of its own", { skip: !browser && "no Playwright" }, async () => {
  assert.doesNotMatch(readFileSync(new URL("../web/claude-working.svg", import.meta.url), "utf8"), /<animate|animation/);
  const demo = await browser.startDemo();
  try {
    const page = await demo.open(browser.PHONE, "light", "#view=sessions");
    const spark = page.locator('#pane-list .working[data-tool="claude"]').first();
    await spark.waitFor();
    await page.evaluate(() => document.querySelectorAll("style").forEach((s) => s.textContent.includes("demo-still") && s.remove()));
    // The spark's scale and turn at a beat's start and at its squeeze, whether they run, and its disc.
    const look = () => spark.evaluate((img) => {
      const runs = img.getAnimations(), play = runs.map((a) => a.playState), disc = getComputedStyle(img.parentElement, "::before");
      const at = [0, 450].map((ms) => { for (const a of runs) a.currentTime = ms; const { scale, rotate } = getComputedStyle(img); return [scale, rotate]; });
      return { play, at, disc: [disc.content, disc.width, disc.scale, disc.rotate], discMoves: img.parentElement.getAnimations({ subtree: true }).length - runs.length };
    });
    const width = await spark.evaluate((img) => getComputedStyle(img.parentElement).width), disc = ['""', width, "none", "none"];
    const still = { play: [], at: [["none", "none"], ["none", "none"]], disc, discMoves: 0 };
    assert.deepEqual(await look(), still);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    const moving = await look(), turn = parseFloat(moving.at[1].pop());
    assert.deepEqual(moving, { play: ["running", "running"], at: [["1", "0deg"], ["0.62"]], disc, discMoves: 0 });
    assert.ok(Math.abs(turn - 29) < 1, `turned ${turn}deg`);
    await page.emulateMedia({ reducedMotion: "reduce" });
    assert.deepEqual(await look(), still);
  } finally { await demo.close(); }
});
