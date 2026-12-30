// The one filter bar (style.css .find-bar): pinned while its list scrolls, the same pill on every
// page, and Scratch's grid two columns on a phone. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import test from "node:test";

const browser = await import("../scripts/demo_browser.mjs").catch(() => null);
const pill = (el) => { const s = getComputedStyle(el); return [s.height, s.borderRadius, s.backgroundColor].join(" "); };

test("the filter bar stays pinned and looks the same on Sessions, PRs and Scratch, whose phone grid is two columns", { skip: !browser && "no Playwright", timeout: 180000 }, async () => {
  const demo = await browser.startDemo();
  try {
    const sessions = await demo.open(browser.PHONE, "light");
    const header = sessions.locator(".app-header");
    const look = await header.evaluate(pill), before = (await header.boundingBox()).y;
    assert.ok(await sessions.evaluate(() => (document.getElementById("sessions").scrollTop = 600, document.getElementById("sessions").scrollTop)) > 0);
    assert.equal((await header.boundingBox()).y, before); // the list scrolls under it

    const prs = await demo.open(browser.PHONE, "light", "#view=prs");
    await prs.locator(".prs-view article").first().waitFor();
    assert.ok(await prs.evaluate(() => (document.getElementById("landing").scrollTop = 600, document.getElementById("landing").scrollTop)) > 0);
    assert.equal((await prs.locator(".prs-view .find-row").boundingBox()).y, 0); // pinned atop the screen, no head over it
    assert.equal(await prs.locator(".prs-view .find-bar").evaluate(pill), look);

    const app = await demo.open(browser.PHONE, "light", "#view=scratch");
    const frame = await (await app.waitForSelector(".scratch-frame")).contentFrame();
    await frame.click('[data-view="grid"]');
    await frame.evaluate(() => scrollTo(0, 700));
    assert.ok(await frame.evaluate(() => scrollY) > 0);
    assert.equal(await frame.locator(".find-row").evaluate((el) => el.getBoundingClientRect().top), 0);
    assert.equal(await frame.locator(".find-bar").evaluate(pill), look);
    const [a, b] = await frame.locator("article").evaluateAll((all) => all.slice(0, 2).map((el) => el.getBoundingClientRect().toJSON()));
    assert.equal(a.top, b.top); // side by side
    assert.ok(a.width < 195 && b.left > a.right, `two columns at 390px: ${a.width}`);
  } finally { await demo.close(); }
});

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

test("a phone's views lead with their pill, Back at its left, and nothing scrolls sideways", { skip: !browser && "no Playwright", timeout: 180000 }, async () => {
  const demo = await browser.startDemo();
  try {
    for (const [hash, row] of [["#view=prs", ".prs-view .find-row"], ["#view=stale", ".restore-card .find-row"]]) {
      const page = await demo.open(browser.PHONE, "light", hash);
      const top = await page.locator(row).boundingBox();
      assert.ok(top.y < 20, `${hash}: the pill is the top of the view, at ${top.y}`);
      assert.equal(await page.locator(".app-header").isVisible(), false);
      const landing = await page.evaluate(() => [document.getElementById("landing").scrollWidth, document.getElementById("landing").clientWidth]);
      assert.equal(landing[0], landing[1], `${hash}: the list scrolls sideways`); // #landing scrolls, inside a fixed shell
      await page.click(`${row} .find-back`);
      await page.waitForFunction(() => !/view=(prs|stale)/.test(location.hash));
    }
    const [app, frame] = await scratch(demo);
    await frame.locator(".find-back").waitFor(); // shown: the app tells its frame it is on a phone
    assert.ok((await app.locator(".scratch-frame").boundingBox()).y < 20, "no head over the gallery");
    assert.ok((await app.locator("#dash-page .landing-head").boundingBox()).height <= 1, "its head is only for screen readers");
    await frame.click(".find-back");
    await app.waitForFunction(() => !location.hash.includes("view=scratch"));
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
      const [a, b] = await frame.locator(".find-row").evaluate((el) => [el.getBoundingClientRect().left, innerWidth - el.getBoundingClientRect().right]);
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
