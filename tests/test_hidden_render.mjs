// A hidden tab's polls skip drawing the page, which is drawn as soon as it is seen. The first
// tests run the head of app.js's drawPage() and its visibilitychange listener, alone; the last,
// the app itself (skipped without the Makefile's Playwright).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";

const source = readFileSync(new URL("../web/m/app.js", import.meta.url), "utf8");
const start = source.indexOf("function drawPage(");
const head = source.slice(start, source.indexOf('  show("sessions"', start));
const listener = source.split("\n").find((line) => line.startsWith('document.addEventListener("visibilitychange"') && line.includes("render()"));

function tab(active, panes = [{ pane_id: "%1" }]) {
  const seen = { tab: 0, page: 0 }, nothing = () => {};
  const context = { active, panes, launched: null, awayPane: null, WIDE: { matches: true }, isRunning: (p) => p.running,
    paintViewerForm: nothing, startState: nothing, restartDetail: nothing, fitViewport: nothing,
    updateComposer: nothing, isAnswered: nothing, renderSidebar: { answers: { prune: nothing } },
    paintTab: () => seen.tab++, drawn: () => seen.page++,
    document: { hidden: true, addEventListener: (_, f) => { context.changed = f; } } };
  vm.runInNewContext(`${head} drawn(); }\nvar render = drawPage;\n${listener}`, context);
  return { context, seen };
}

test("a hidden tab keeps its icon and title, and draws the page once it is seen", () => {
  for (const active of [null, "%1"]) {
    const { context, seen } = tab(active);
    context.render(); context.render();
    assert.deepEqual(seen, { tab: 2, page: 0 });
    context.document.hidden = false; context.changed();
    assert.deepEqual(seen, { tab: 3, page: 1 });
  }
});

test("work seen running while hidden is still noted for the icon's done state", () => {
  const { context } = tab("%1", [{ pane_id: "%1", running: true }]);
  context.render();
  assert.equal(context.awayPane, "%1");
});

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);

test("a hidden tab still ends what a poll ends, draws a move and leaves a closed pane", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(), pause = (ms) => new Promise((done) => setTimeout(done, ms));
  const until = async (done, what) => { for (let tries = 200; !done(); await pause(50)) assert.ok(tries--, `never ${what}`); };
  let gate = false, held = false; // while the gate is shut, the next poll waits at it
  try {
    const state = await (await fetch(`${api.base}/api/state`)).json();
    const own = state.panes.find((p) => p.activity === "running" && !p.question), asking = state.panes.find((p) => p.question?.options?.length && p.question.answer_style !== "cursor" && p.activity === "waiting");
    let panes, version = 100, polls = 0;
    const set = (mine, theirs) => { panes = state.panes.map((p) => p === own ? { ...p, ...mine } : p === asking ? { ...p, ...theirs } : p); };
    set({ secret: true });
    const page = await api.open(demo.WIDE, "light", `#pane=${encodeURIComponent(own.pane_id)}`, undefined, async (page) => {
      await page.addInitScript(() => { window.away = false; Object.defineProperty(document, "hidden", { get: () => window.away }); });
      await page.route("**/api/state*", async (route) => {
        await pause(100);
        while (gate) { held = true; await pause(20); }
        await route.fulfill({ json: { ...state, version: ++version, panes } }).catch(() => {}); polls++;
      });
    });
    const polled = () => { const to = polls + 3; return until(() => polls >= to, "polled"); }; // three, as the first may predate a change
    const hide = (away) => page.evaluate((away) => { window.away = away; document.dispatchEvent(new Event("visibilitychange")); }, away);

    await page.fill("#secret", "not-a-password");
    const card = page.locator(`#side-list .sb-card:has(a[href*="${encodeURIComponent(asking.pane_id)}"])`);
    const askAgain = async (between) => { // both prompts end and come back the same, all while hidden, with no poll during `between`
      await hide(true);
      set({ secret: false }, { activity: "running", question: null }); await polled();
      held = false; gate = true; await until(() => held, "held a poll"); await between?.();
      set({ secret: true }); gate = false; await polled();
      await hide(false);
    };
    await card.getByRole("button", { name: "Reply" }).click();
    await page.waitForSelector("#side-reply");
    let fail; // the password's send, still out as its prompt ends
    await page.route("**/compose", async (route) => { await new Promise((go) => { fail = go; }); await route.fulfill({ status: 500, json: {} }); });
    await page.click("#send");
    await askAgain(async () => { fail(); await page.getByText("Delivery could not be confirmed").first().waitFor({ state: "attached" }); });
    assert.equal(await page.inputValue("#secret"), "");
    assert.equal(await page.locator("#side-reply").count(), 0);
    await card.getByRole("button", { name: asking.question.options[0], exact: true }).click();
    await card.getByText("Sent, waiting for the agent").waitFor(); // the tapped answer holds the card
    await askAgain();
    assert.equal(await card.getByRole("button", { name: asking.question.options[0], exact: true }).getAttribute("aria-disabled"), "false");

    await hide(true);
    await page.evaluate(() => { location.hash = "#view=heat"; });
    await page.waitForFunction(() => document.activeElement.matches("#dash-page .landing-head h2"));
    await page.evaluate((id) => { location.hash = `#pane=${id}`; }, encodeURIComponent(own.pane_id));
    await polled();
    panes = panes.filter((p) => p.pane_id !== own.pane_id);
    await page.waitForFunction(() => !location.hash);
    assert.match(await page.textContent("#notice"), /isn't running/);
  } finally { gate = false; await api.close(); }
});
