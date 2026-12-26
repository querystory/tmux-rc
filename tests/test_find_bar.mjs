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
    await sessions.evaluate(() => { document.getElementById("sessions").scrollTop = 600; });
    assert.equal((await header.boundingBox()).y, before); // the list scrolls under it

    const prs = await demo.open(browser.PHONE, "light", "#view=prs");
    await prs.locator(".prs-view article").first().waitFor();
    await prs.evaluate(() => { document.getElementById("landing").scrollTop = 600; });
    const head = await prs.locator("#dash-page > .landing-head").boundingBox(), row = await prs.locator(".prs-view .find-row").boundingBox();
    assert.ok(Math.abs(row.y - (head.y + head.height)) < 2, `pinned under the view's head: ${row.y} vs ${head.y + head.height}`);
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
