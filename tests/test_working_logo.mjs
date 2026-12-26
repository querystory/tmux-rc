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
    const moving = () => spark.evaluate((img) => [img, img.parentElement].map((el) => el.getAnimations({ subtree: el !== img }).map((a) => `${a.effect.target.tagName} ${a.animationName}`)));
    assert.deepEqual(await moving(), [[], []]);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    assert.deepEqual(await moving(), Array(2).fill(["IMG spark-clench", "IMG spark-turn"])); // nothing else in the holder
  } finally { await demo.close(); }
});
