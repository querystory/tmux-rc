// A phone's terminal at its tail stays there when the bar under it grows (the session chips
// wrapping to a second row once they arrive): the box shrinks under the same scrollTop, so the
// last lines slid out of view and output stopped being followed.
import assert from "node:assert/strict";
import { demo, demoTest } from "./helpers/demo.mjs";

demoTest("the terminal's last line stays in view when the chip bar grows", async (api) => {
  // Output can land between the shrink and the ResizeObserver's callback: hold the callback
  // (window.release() delivers it), and grow() answers the live poll with 30 rows more.
  let grow, last, sent = false;
  const grown = new Promise((r) => { grow = r; });
  const page = await api.open(demo.PHONE, "light", "#pane=%259&view=terminal", undefined, async (p) => {
    await p.addInitScript(() => {
      const Native = window.ResizeObserver;
      window.ResizeObserver = class extends Native {
        constructor(cb) { super((...a) => { if (window.held) window.held = () => cb(...a); else cb(...a); }); }
      };
      window.release = () => { const cb = window.held; window.held = null; if (typeof cb === "function") cb(); };
    });
    await p.route("**/api/panes/*/live*", async (route) => {
      const polled = route.fetch({ timeout: 0 }).then(async (response) => ({ response, data: await response.json() }));
      const got = await Promise.race([polled, grown.then(() => null)]).catch(() => undefined);
      if (got === undefined) return; // the page closed meanwhile
      // Once sent, the grown frame is unchanged: a long poll answers with no text after a wait,
      // so only the resize, never a repaint, can keep the view in place.
      if (!got && sent) return setTimeout(() => route.fulfill({ json: { frame: "grown" } }).catch(() => {}), 1000);
      if (!got) { // output above the composer: its seven status rows stay under it, blank rows under them
        sent = true;
        const rows = last.text.split("\n");
        return route.fulfill({ json: { ...last, text: [...rows.slice(0, -8), ...Array(30).fill("new row"), ...rows.slice(-8), "   ", ""].join("\n"), frame: "grown" } });
      }
      if (typeof got.data.text === "string") last = got.data;
      await route.fulfill({ response: got.response, json: got.data });
    });
  });
  await page.waitForFunction(() => document.getElementById("capture").textContent.trim());
  await page.waitForTimeout(1000); // the chips have landed and the view has settled at the tail
  // The tail is the composer: the demo card's input_below status rows stay below the fold.
  const hidden = () => page.evaluate(() => {
    const box = document.getElementById("terminal-scroll"), rows = [...document.getElementById("capture").children];
    const input = rows.findLast((row) => row.textContent.trim() === "❯");
    return Math.round(input.getBoundingClientRect().bottom - box.getBoundingClientRect().bottom);
  });
  assert.ok(Math.abs(await hidden()) <= 1, "at the input once open");
  const atTail = async (when) => { // soon, and still there a moment later
    for (let i = 0; i < 100 && Math.abs(await hidden()) > 1; i++) await page.waitForTimeout(20);
    await page.waitForTimeout(100);
    assert.ok(Math.abs(await hidden()) <= 1, `${when}: input row ${await hidden()}px off the bottom edge`);
  };
  // An idle terminal: no frame repaints it, so only the observer keeps the tail in view.
  await page.evaluate(() => { document.getElementById("session-chips").style.paddingBottom = "60px"; });
  await atTail("idle");
  const rows = await page.evaluate(() => document.getElementById("capture").childElementCount);
  await page.evaluate(() => { window.held = true; document.getElementById("session-chips").style.paddingBottom = "120px"; });
  grow();
  await page.waitForFunction((n) => document.getElementById("capture").childElementCount > n, rows);
  await page.evaluate(() => window.release());
  await atTail("grown");
  // The keyboard closing: a box that grows by more than the rows under the input clamps the scroll.
  await page.evaluate(() => { document.getElementById("session-chips").style.paddingBottom = "420px"; });
  await atTail("shrunk");
  await page.evaluate(() => { document.getElementById("session-chips").style.paddingBottom = "0px"; });
  await atTail("box grew");
  await page.evaluate(() => document.getElementById("zoom-in").click());
  await atTail("zoomed"); // every row grew
  // Read further up, above the input and the rows under it, a shrink leaves the view where it was.
  const first = () => page.evaluate(() => Math.round(document.getElementById("capture").firstElementChild.getBoundingClientRect().top));
  await page.evaluate(() => { const box = document.getElementById("terminal-scroll"); box.scrollTop = box.scrollHeight - box.clientHeight - 600; });
  await page.waitForTimeout(500);
  const before = await first();
  await page.evaluate(() => { document.getElementById("session-chips").style.paddingBottom = "240px"; });
  await page.waitForTimeout(500);
  assert.equal(await first(), before);
});
