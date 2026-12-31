// A scratch page opened with no pane to send to asks again when it reloads (its update's end may
// name one), unless the user is already moving it to a pane.
import assert from "node:assert/strict";
import { demoTest, demo } from "./helpers/demo.mjs";

demoTest("a reload finds the pane a page had none of, keeping a screenshot taken off and a pick under way", async (api) => {
  for (const picking of [false, true]) {
    let asked = 0, land;
    const held = new Promise((go) => { land = go; }), to = (pane) => ({ json: { about: "About the page:", pane, birth: null } });
    const page = await api.open(demo.PHONE, "light", "#view=scratch&open=/scratch/checkout-variants/", undefined, (page) =>
      page.route("**/api/scratch/checkout-variants/pane", async (route) => {
        if (route.request().method() === "PUT") { await held; return route.fulfill(to("%9")); }
        return route.fulfill(to(asked++ ? "%5" : null));
      }));
    const goesTo = (pane) => page.waitForFunction((id) => document.querySelector("#viewer-move").value === `${id}@null` && document.querySelector("#viewer-form #viewer-reply")?.isContentEditable, pane);
    await page.waitForSelector("#viewer-form:not([hidden])");
    assert.equal(await page.locator("#viewer-reply").count(), 0); // no pane: nowhere to type
    await page.click("#viewer-shot");
    if (picking) {
      await page.click("#viewer-move-picker summary");
      await Promise.all([page.waitForRequest((r) => r.method() === "PUT"), page.click("#viewer-move-picker label:has([value='%9@null'])")]);
    }
    await page.evaluate(() => { document.querySelector("#scratch-viewer iframe").dataset.old = "1"; document.querySelector("#viewer-reload").click(); });
    await page.waitForSelector("#scratch-viewer iframe:not([data-old])");
    land();
    await goesTo(picking ? "%9" : "%5");
    assert.equal(asked, picking ? 1 : 2);
    assert.equal(await page.getAttribute("#viewer-shot", "aria-pressed"), "false");
    await page.close();
  }
});
