// The one search pill (style.css .app-header), pinned and the same on every page of a phone, and
// Scratch's grid there, two across until pinched. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);
const pill = (el) => { const s = getComputedStyle(el); return [s.height, s.borderRadius, s.backgroundColor].join(" "); };

// A real two-finger pinch at (x, y), the fingers `from` px apart moving to `to` (Chrome's own touch input).
// (195, 200) is on the cards at any count across: only a pinch that starts there sets it.
async function pinch(page, from, to, x = 195, y = 200) {
  const cdp = await page.context().newCDPSession(page), at = (d) => [{ x: x - d / 2, y, id: 0 }, { x: x + d / 2, y, id: 1 }];
  await cdp.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: at(from) });
  for (let i = 1; i <= 5; i++) await cdp.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: at(from + (to - from) * i / 5) });
  await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
}
const across = (frame) => frame.locator("article").evaluateAll((all) => all.filter((el) => el.getBoundingClientRect().top === all[0].getBoundingClientRect().top).length);
const scratch = async (demo) => {
  const app = await demo.open(browser.PHONE, "light", "#view=scratch");
  const frame = await (await app.waitForSelector(".scratch-frame")).contentFrame();
  await frame.locator("article").first().waitFor();
  return [app, frame];
};

test("a phone's views lead with the one search pill, pinned, Back at its left, and nothing scrolls sideways", { skip: !browser && "no Playwright", timeout: 180000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const sessions = await demo.open(browser.PHONE, "light"), look = await sessions.locator(".app-header").evaluate(pill);
    for (const view of ["prs", "stale", "scratch", "graph", "notes", "compare"]) {
      const page = await demo.open(browser.PHONE, "light", `#view=${view}`), header = page.locator(".app-header");
      await page.locator("#dash-page > *").first().waitFor({ state: "attached" });
      assert.equal(await header.evaluate(pill), look, view);
      await page.evaluate(() => { document.getElementById("landing").scrollTop = 600; });
      assert.ok((await header.boundingBox()).y < 20, view);
      const [wide, room] = await page.evaluate(() => [document.getElementById("landing").scrollWidth, document.getElementById("landing").clientWidth]);
      assert.equal(wide, room, `${view} scrolls sideways`); // #landing scrolls, inside a fixed shell
      assert.equal(await page.locator("input[type=search]:visible").count(), 1, view);
      await page.click("#page-back");
      await page.waitForFunction((v) => !location.hash.includes(`view=${v}`), view);
      await page.close();
    }
  } finally { await demo.close(); }
});

test("a pinch on Scratch's phone grid sets 1, 2 or 3 across, remembered, and nothing scrolls sideways", { skip: !browser && "no Playwright", timeout: 180000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const opened = await scratch(demo), app = opened[0];
    let frame = opened[1];
    await frame.click('[data-view="grid"]');
    const wide = async (n) => {
      assert.equal(await across(frame), n);
      assert.ok(await app.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `the app at ${n} across`);
      assert.ok(await frame.evaluate(() => document.documentElement.scrollWidth <= innerWidth), `the gallery at ${n} across`);
      const [a, b] = await frame.locator("#cards").evaluate((el) => [el.getBoundingClientRect().left, innerWidth - el.getBoundingClientRect().right]);
      assert.ok(Math.abs(a - b) < 1, `even margins at ${n} across: ${a} and ${b}`);
    };
    await wide(2);
    await pinch(app, 200, 60); await wide(3); // in: more
    await pinch(app, 60, 100); await wide(2); // out: fewer, a step each third wider
    await pinch(app, 100, 200); await wide(1);
    assert.ok(await frame.locator("article > :not(.thumb, h2, .muted)").first().isVisible(), "1 across: the full card");
    await app.reload(); // the app keeps the choice for its sandboxed frame
    frame = await (await app.waitForSelector(".scratch-frame")).contentFrame();
    await frame.waitForFunction(() => document.getElementById("cards").classList.contains("c1")); // the app's message, after the first paint
    await wide(1);
  } finally { await demo.close(); }
});
