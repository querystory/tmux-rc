// A scratch page's reply bar sends to the open pane its To chip names at once: no lookup of
// where the page goes stands between Send and the pane, so a daemon still starting (503) or a
// slow transcript search can't turn a send into "send again". Needs the Makefile's Playwright.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("Send goes to the chosen open pane while the page's lookup fails", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    const { panes } = await (await fetch(`${api.base}/api/state`)).json();
    const to = panes.find((p) => p.pane_id === "%1"); // the demo fleet's first claude pane
    let asked = 0;
    const composed = [];
    const page = await api.open(demo.WIDE, "light", "#view=scratch&open=/scratch/t/index.html", undefined, async (page) => {
      await page.route("**/scratch/t/*", (route) => route.fulfill({ contentType: "text/html", body: "A page" })); // synthetic
      await page.route("**/api/scratch/t/pane*", (route) => asked++ // found once, then the daemon restarts
        ? route.fulfill({ status: 503, contentType: "application/json", body: '{"detail":"the daemon is starting; try again"}' })
        : route.fulfill({ contentType: "application/json", body: JSON.stringify({ pane: to.pane_id, birth: to.birth, about: "About the page t:", title: "T" }) }));
      page.on("request", (r) => r.method() === "POST" && r.url().includes("/compose") && composed.push(r.url()));
    });
    await page.waitForFunction(() => !document.getElementById("viewer-form").hidden && document.getElementById("viewer-reply"));
    await page.click("#viewer-reply");
    await page.keyboard.type("ship it");
    await page.click("#viewer-send");
    await page.waitForFunction(() => document.getElementById("viewer-status").textContent === "Sent");
    assert.deepEqual(composed, [`${api.base}/api/panes/%251/compose`]);
    assert.equal(asked, 1); // only the page's opening asked
  } finally { await api.close(); }
});
