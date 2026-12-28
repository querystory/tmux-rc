import assert from "node:assert/strict";
import { test } from "node:test";
import { sendBlock } from "../web/m/composer.js";
import vm from "node:vm";
import { demoTest, demo } from "./helpers/demo.mjs";
import { cut, read } from "./helpers/web.mjs";

test("a draft that can go has no reason", () => {
  assert.equal(sendBlock({ empty: false }), "");
});

test("each block names its reason, an in-flight send first", () => {
  assert.match(sendBlock({ sending: new Set(["%1"]), pane: "%1", available: false, empty: true }), /sending/);
  assert.match(sendBlock({ available: false, online: false, empty: false }), /Reconnecting/);
  assert.match(sendBlock({ available: false, empty: false }), /not available/);
  assert.match(sendBlock({ empty: true }), /Nothing to send/);
  assert.match(sendBlock({ secret: true, empty: true }), /password/);
});

test("a send in flight blocks only its own pane", () => {
  const sending = new Set(["%1"]);
  assert.match(sendBlock({ sending, pane: "%1", empty: false }), /sending/);
  assert.equal(sendBlock({ sending, pane: "%2", empty: false }), "");
});

test("overlapping sends' warnings share the bar, each with its own named button, until their pane sends again or is gone", () => {
  const app = read("m/app.js"), box = { hidden: true, children: [], append(...nodes) { this.children.push(...nodes); } };
  const sandbox = { $: (id) => (id === "scratch-viewer" ? {} : box), show() {}, text: (node, said) => { node.children = [said]; },
    clearTimeout() {}, setTimeout() {}, noticeTimer: 0, warned: [], panes: ["%1", "%2", "%3"].map((pane_id) => ({ pane_id })), document: { createElement: (tagName) => ({ tagName }) } };
  vm.runInNewContext(`${cut(app, "function notice(", "const accounts = ")}${cut(app, "function warn(", "async function sendKeys(")}
    this.notice = notice; this.warn = warn;`, sandbox);
  const said = () => box.children.map((n) => n.textContent ?? n).join("");
  const retried = [], retry = (id) => ["Send anyway", () => retried.push(id)];
  sandbox.warn("%1", "Build", "Held, not sent.", retry("%1"));
  sandbox.warn("%2", "Build (b, %2)", "Held, not sent.", retry("%2"));
  sandbox.warn("%3", "Docs", "Nothing was sent.");
  sandbox.warn("%3", "Docs", "Delivery could not be confirmed.");
  assert.equal(said(), "Build: Held, not sent. Send anyway Build (b, %2): Held, not sent. Send anyway Docs: Delivery could not be confirmed.");
  const buttons = box.children.filter((n) => n.tagName);
  assert.deepEqual(buttons.map((b) => b.ariaLabel), ["Send anyway: Build", "Send anyway: Build (b, %2)"]);
  buttons[0].onclick();
  assert.deepEqual(retried, ["%1"]);
  sandbox.warn("%1"); // its send starts
  sandbox.warn(); // another pane opens
  assert.equal(said(), "Build (b, %2): Held, not sent. Send anyway Docs: Delivery could not be confirmed.");
  sandbox.notice("Copied"); // a passing word, then the warnings again
  assert.equal(said(), "Copied");
  sandbox.notice();
  assert.equal(said(), "Build (b, %2): Held, not sent. Send anyway Docs: Delivery could not be confirmed.");
  sandbox.panes.splice(1, 1); // %2 closes
  sandbox.warn();
  assert.equal(said(), "Docs: Delivery could not be confirmed.");
});

test("a cursor pick waits for another pane's pick before it opens its pane", async () => {
  const navigated = [], noticed = [], pane = { pane_id: "%2", question: { prompt: "Pick", answer_style: "cursor" } };
  const sandbox = { panes: [pane], active: "%1", sending: new Map(), offersOf: () => [], rawNeedsYou: () => true,
    isAnswered: () => false, hold: () => () => {}, questionKey: (q) => q.prompt, navigate: (id) => navigated.push(id),
    notice: (said) => noticed.push(said), picking: () => true, BUSY: "busy", answerBody() {}, pickCursorRow() {} };
  vm.runInNewContext(`${cut(read("m/app.js"), "async function answer(", "// A brand-new session")} this.answer = answer;`, sandbox);
  await sandbox.answer("%2", "Yes", 0);
  assert.deepEqual([navigated, noticed], [[], ["busy"]]);
});

// The wide layout's case: a sidebar card's Reply goes while the open pane's message is still out.
// That first message failing after the user has moved on and sent from another pane leaves its Sent alone.
demoTest("a sidebar Reply goes while another pane is still sending", { timeout: 60000 }, async (api) => {
  const { panes } = await (await fetch(`${api.base}/api/state`)).json();
  const asking = panes.find((p) => p.question?.options?.length && p.activity === "waiting" && !p.secret);
  const own = panes.find((p) => p !== asking && p.activity === "running" && !p.secret && !p.question);
  const [mine, theirs] = [own, asking].map((p) => encodeURIComponent(p.pane_id));
  const reached = { [mine]: Promise.withResolvers(), [theirs]: Promise.withResolvers() };
  const answer = { [mine]: Promise.withResolvers(), [theirs]: Promise.withResolvers() };
  const page = await api.open(demo.WIDE, "light", `#pane=${mine}`, undefined, (page) =>
    page.route("**/compose", async (route) => {
      const pane = route.request().url().split("/").at(-2);
      reached[pane].resolve();
      await route.fulfill(await answer[pane].promise).catch(() => {});
    }));
  try {
    await page.fill("#reply", "Sort the seed packets");
    await page.click("#send");
    await reached[mine].promise;
    const first = Date.now(), card = page.locator(`#side-list .sb-card:has(a[href*="${theirs}"])`);
    await card.getByRole("button", { name: "Reply" }).click();
    await page.fill("#side-reply", "Water the basil");
    await card.locator("button[type=submit]").click();
    await reached[theirs].promise;
    assert.ok(Date.now() - first < 30000, "the Reply waited for the first send to time out"); // the app's is 45s
    answer[theirs].resolve({ json: { ok: true } });
    const title = await page.textContent("#pane-title");
    await page.evaluate((to) => { location.hash = `#pane=${to}`; }, theirs);
    await page.waitForFunction((was) => document.querySelector("#pane-title").textContent !== was, title); // its composer is up
    await page.fill("#reply", "Label the trays");
    await page.click("#send");
    await page.waitForFunction(() => document.querySelector("#draft-status").textContent === "Sent");
    answer[mine].resolve({ status: 500, json: {} });
    await page.getByText("Delivery could not be confirmed").waitFor();
    assert.equal(await page.textContent("#draft-status"), "Sent");
  } finally { for (const a of Object.values(answer)) a.resolve({ json: { ok: true } }); }
});
