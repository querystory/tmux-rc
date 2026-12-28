// A mock open in the scratch viewer keeps its option, view and state when the viewer reloads it
// for an update, and draws nothing else first. Needs the Makefile's Playwright (make screenshots
// installs it); skipped without it.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const file = (name) => readFileSync(new URL(`../scripts/mock/${name}`, import.meta.url), "utf8");
const html = (body) => `<html><head></head><body>${body}</body></html>`;
const mock = (views) => `window.MOCK = ${JSON.stringify({ title: "T", note: "", widths: [390], css: [""], imgs: [], fragments: {},
  views: views.map((name) => ({ name, label: name })), states: [{ name: "n", label: "N", options: [[1, "One"], [2, "Two"]] }],
  variants: ["a", "A+B"].map((name) => ({ name, label: name, script: "v.js" })), scripts: { "v.js": `const drew = MOCK.variant + (MOCK.state.n === 2 ? " Two" : " One");
    console.log("drew", MOCK.view, drew); document.body.append(drew);` },
  snaps: {} })};`;
const snap = (name) => { // as the build writes one: list-light-390.js
  const [view, theme, width] = name.replace(".js", "").split("-");
  return `MOCK.snaps["${view}/${theme}/${width}"] = ${JSON.stringify({ html: html(`${view} `), css: 0 })};`;
};

test("a mock's choices survive the viewer's reload, and a dropped view falls back", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo();
  try {
    let views = ["list", "pane"], drawn = [];
    const page = await api.open(demo.PHONE, "light", "#view=scratch&open=/scratch/t/", undefined, (p) => (p.on("console", (m) => m.text().startsWith("drew") && drawn.push(m.text())), p.route("**/scratch/t/**", (route) => {
      const name = new URL(route.request().url()).pathname.split("/").pop();
      const isSnap = new URL(route.request().url()).pathname.includes("/snaps/");
      if (isSnap) drawn.push(name);
      return route.fulfill(isSnap ? { contentType: "text/javascript", body: snap(name) }
        : name === "data.js" ? { contentType: "text/javascript", body: mock(views) }
        : name === "harness.js" ? { contentType: "text/javascript", body: file(name) }
        : { contentType: "text/html", headers: { "content-security-policy": "sandbox allow-scripts" }, body: file("harness.html") });
    })));
    const outer = page.frameLocator("#scratch-viewer iframe"), shown = outer.frameLocator("iframe").locator("body");
    const reads = (text) => shown.filter({ hasText: text }).waitFor({ timeout: 10000 });
    await reads("list a One");
    await outer.locator("#options button").nth(1).tap();
    await reads("list A+B One");
    await outer.locator("#pill").tap();
    await outer.locator("#views select").selectOption({ label: "pane" });
    await outer.locator("#states select").selectOption({ label: "Two" });
    await reads("pane A+B Two");
    const reload = async () => {
      drawn = [];
      await page.evaluate(() => {
        document.querySelector("#scratch-viewer iframe").dataset.old = "1";
        document.querySelector("#viewer-reload").click();
      });
      await page.waitForSelector("#scratch-viewer iframe:not([data-old])");
    };
    await reload();
    await reads("pane A+B Two");
    assert.deepEqual(drawn, ["pane-light-390.js", "drew pane A+B Two"]);
    assert.equal(await outer.locator("#options button").nth(1).getAttribute("aria-pressed"), "true");
    views = ["list"]; // rebuilt without the view that was open
    await reload();
    await reads("list A+B Two");
  } finally { await api.close(); }
});
