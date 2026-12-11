// Side by side in the browser against the demo fleet: launching one agent is unchanged, the
// compare mode says what is missing, and a discard is asked for twice. Needs the Makefile's
// Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const skip = !demo && "no Playwright";

test("compare mode adds the tapped agents to one run", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light"), sent = [];
    await page.route("**/api/windows", (r) => { sent.push(["one", r.request().postDataJSON()]); return r.fulfill({ status: 404, json: { detail: "stop here" } }); });
    await page.route("**/api/side-by-side", (r) => { if (r.request().method() === "GET") return r.fallback(); sent.push(["many", r.request().postDataJSON()]); return r.fulfill({ status: 409, json: { detail: "disk full" } }); });
    const agent = (name) => page.click(`#launch-choices button:has-text("${name}")`), why = () => page.textContent("#compare-why");
    await page.click("#new-window");
    await agent("OpenCode");
    await page.waitForFunction(() => document.getElementById("launch-error").textContent === "stop here");
    assert.deepEqual(sent.map(([k, b]) => [k, b.launcher]), [["one", "OpenCode"]]);

    await page.click("#launch-several");
    await page.fill("#compare-dir", "/work/shop-api");
    await page.locator("#compare-dir").blur();
    await page.waitForFunction(() => /7be41c09/.test(document.getElementById("compare-src").textContent));
    await page.dispatchEvent("#compare-go", "click"); // greyed, and says why
    assert.equal(await why(), "Add at least two agents.");
    await agent("Freehand");
    assert.match(await why(), /Freehand: takes no opening prompt/);
    await agent("OpenCode"); await agent("OpenCode");
    await page.selectOption('[data-model="1"]', "example/small-2");
    await page.dispatchEvent("#compare-go", "click");
    assert.equal(await why(), "Write the prompt to send.");
    await page.fill("#compare-prompt", "Sort the rows");
    const warned = await page.textContent("#compare-warn");
    assert.match(warned, /happens twice/); assert.match(warned, /2 uncommitted changes/);
    await page.dispatchEvent("#compare-go", "click");
    await page.waitForFunction(() => document.getElementById("compare-why").textContent === "disk full");
    assert.deepEqual(sent.slice(1), [["many", { cwd: "/work/shop-api", prompt: "Sort the rows", entries: [{ launcher: "OpenCode", model: null }, { launcher: "OpenCode", model: "example/small-2" }] }]]);

    await page.click("#launch-several"); // back: a tap starts one agent again
    await agent("Codex");
    await page.waitForFunction(() => document.getElementById("launch-error").textContent === "stop here");
    assert.deepEqual(sent.at(-1).map((x) => x.launcher || x), ["one", "Codex"]);
  } finally { await api.close(); }
});

test("compare mode leaves a pending account step, and Start waits for a new folder's answer", { skip }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await api.open(demo.PHONE, "light");
    await page.click("#new-window"); await page.waitForSelector("#launch-dialog .acct-picker", { state: "attached" });
    await page.click('#launch-choices button:has-text("Claude")');
    await page.waitForSelector("#launch-dialog .acct-picker:not([hidden])");
    await page.click("#launch-several");
    await page.waitForSelector("#launch-dialog .acct-picker", { state: "hidden" });
    await page.fill("#compare-dir", "/work/shop-api"); await page.fill("#compare-prompt", "Sort the rows");
    for (let i = 0; i < 2; i++) await page.click('#launch-choices button:has-text("OpenCode")');
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    let answer;
    await page.route("**/api/side-by-side/source?*", (r) => { answer = () => r.fallback(); });
    await page.fill("#compare-dir", "/work/shop-web"); await page.locator("#compare-dir").blur();
    await page.waitForSelector('#compare-go[aria-disabled="true"]');
    assert.equal(await page.getAttribute("#compare-go", "data-why"), "Checking the repository...");
    answer();
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
  } finally { await api.close(); }
});

test("a run just started is the one shown, not an older one", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light");
    const old = (await page.evaluate(() => fetch("/api/side-by-side").then((r) => r.json()))).runs[0];
    const fresh = { ...old, id: "f00dcafe", prompt: "Sort the rows" };
    let made = false;
    await page.route("**/api/side-by-side", (r) => { const get = r.request().method() === "GET"; made ||= !get; return r.fulfill({ json: get ? { runs: made ? [fresh, old] : [old], most: 4 } : fresh }); });
    await page.click("#new-window"); await page.waitForSelector("#launch-choices button"); await page.click("#launch-several");
    await page.fill("#compare-dir", "/work/shop-api"); await page.fill("#compare-prompt", "Sort the rows");
    for (let i = 0; i < 2; i++) await page.click('#launch-choices button:has-text("OpenCode")');
    await page.waitForSelector('#compare-go[aria-disabled="false"]');
    await page.click("#compare-go");
    await page.waitForSelector(".sbs-entry");
    assert.equal(await page.textContent(".sbs-prompt"), "Sort the rows");
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth && document.querySelector(".sbs-card").scrollWidth <= innerWidth));
  } finally { await api.close(); }
});

test("a later turn's changes show, however quick, and only on the server that opened the pane", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    let version = 1, server = "demo", changed = false, told = false, poll;
    const turn = new Promise((go) => { poll = go; }); // called before the long poll is out, it still answers it
    const page = await api.open(demo.PHONE, "light", "#view=compare", undefined, async (page) => {
      await page.route("**/api/side-by-side", async (r) => { const res = await r.fetch(), d = await res.json();
        d.runs[0].entries.forEach((e) => { e.server = "demo"; }); d.server = server; await r.fulfill({ json: d }); });
      await page.route("**/api/side-by-side/*/2", (r) => r.fulfill({ json: { files: changed ? [{ path: "late.ts", added: 1, removed: 0 }] : [], diff: "", cut: false, commits: 0, uncommitted: 0 } }));
      // A first poll as it is; a long one only once told to, its idle panes having had a turn.
      await page.route("**/api/state*", async (r) => { try { if (r.request().url().includes("?v=")) await (told ? new Promise(() => {}) : turn);
        const res = await r.fetch({ url: r.request().url().replace(/\?.*/, ""), timeout: 0 }), d = await res.json();
        d.version = version++; if (changed) { told = true; d.panes.forEach((p) => { p.state_since += 5; }); } await r.fulfill({ json: d }); } catch (e) { if (!/closed/.test(e.message)) throw e; } });
    });
    const codex = page.locator(".sbs-entry").nth(2);
    await page.waitForFunction(() => /No changes/.test(document.querySelectorAll(".sbs-entry")[2]?.textContent));
    assert.match(await codex.textContent(), /Open pane/);
    changed = true; server = "rebooted"; poll();
    await page.waitForFunction(() => /late\.ts/.test(document.querySelectorAll(".sbs-entry")[2].textContent));
    assert.match(await codex.textContent(), /Window closed/);
    assert.doesNotMatch(await codex.textContent(), /Open pane/);
  } finally { await api.close(); }
});

test("a discard waits for a pick and a second tap", { skip }, async () => {
  const api = await demo.startDemo();
  try {
    const page = await api.open(demo.PHONE, "light", "#view=compare"), sent = [];
    const run = (await page.evaluate(() => fetch("/api/side-by-side").then((r) => r.json()))).runs[0];
    await page.route("**/api/side-by-side/*/{pick,discard}", (r) => {
      const { entry } = r.request().postDataJSON(), act = r.request().url().split("/").pop();
      sent.push([act, entry]);
      if (act === "pick") run.pick = entry; else run.entries[entry].discarded = 1;
      return r.fulfill({ json: run });
    });
    await page.waitForSelector(".sbs-entry details");
    const card = (n) => page.locator(".sbs-entry").nth(n);
    assert.match(await card(2).textContent(), /No changes/);
    assert.equal(await page.locator("[data-ask]").count(), 0); // nothing picked: nothing to discard
    await card(0).locator("[data-pick]").click();
    await page.waitForSelector(".sbs-entry.picked");
    await card(1).locator("[data-ask]").click();
    assert.deepEqual(sent, [["pick", 0]]);
    assert.match(await card(1).locator(".sbs-ask").textContent(), /committed to its branch, which stays/);
    await card(1).locator("[data-discard]").click();
    await page.waitForFunction(() => document.querySelectorAll(".sbs-entry")[1].textContent.includes("Discarded"));
    assert.deepEqual(sent, [["pick", 0], ["discard", 1]]);
  } finally { await api.close(); }
});
