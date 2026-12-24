// A page that reloads itself in the viewer (scratch_ask.js: a placeholder, an updating page) waits
// while a message is being written in the viewer's box: a fresh frame took the box's focus mid-word.
// Once the box is left empty, the next ask reloads it. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const SANDBOX = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; form-action 'none'; connect-src 'none'"; // openbus/scratch.py

test("an asked-for reload waits for the message being written", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.WIDE, "light", "#view=scratch&open=/scratch/t/r.html", undefined, async (p) => {
      await p.route("**/scratch/t/r.html", (route) => route.fulfill({ contentType: "text/html", headers: { "content-security-policy": SANDBOX },
        body: `<script>setInterval(() => parent.postMessage({ reload: true }, "*"), 500);</script>R` })); // as scratch_ask.js asks
      await p.route("**/api/scratch/t/pane*", (route) => route.fulfill({ json: { pane: "%1", birth: null, about: "From t:" } })); // the demo fleet's first claude pane
    });
    const box = page.locator("#viewer-reply");
    await box.waitFor();
    const frame = () => page.evaluate(() => { const f = document.querySelector("#scratch-viewer iframe"); return (f.tag ??= Math.random()); });
    await box.click(); await page.keyboard.type("hel");
    const typing = await frame();
    await page.waitForTimeout(1500); // three asks
    await page.keyboard.type("lo");
    assert.equal(await frame(), typing);
    assert.equal(await box.textContent(), "hello");
    assert.equal(await page.evaluate(() => document.activeElement.id), "viewer-reply");
    await page.keyboard.press("ControlOrMeta+a"); await page.keyboard.press("Backspace");
    await page.evaluate(() => document.activeElement.blur());
    await page.waitForFunction((t) => document.querySelector("#scratch-viewer iframe").tag !== t, typing);
  } finally { await api.close(); }
});
