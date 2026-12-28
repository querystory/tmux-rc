// A scratch message whose send fails is back in its box, picture included, and the notice says
// how much of it the pane got.
import assert from "node:assert/strict";
import { demoTest, demo } from "./helpers/demo.mjs";

const PASSWORD = "The pane is asking for a password: use the password field.";
const CASES = [
  // What was typed can read as a prompt itself; the pane's next state used to empty the box.
  ["part typed, and it reads as a password prompt", "**/compose", { status: 409, json: { detail: { message: PASSWORD, typed: true } } }, /^At least part of this message was typed in the pane\./],
  ["the answer lost, the page reopened meanwhile", "**/compose", null, /could not be confirmed/],
  ["the upload lost", "**/uploads/*", null, /^Nothing was sent/],
];

async function open(page) {
  await page.frameLocator("iframe").first().locator('article[data-name="checkout-variants"] h2 a').click();
  await page.waitForSelector("#viewer-form:not([hidden])");
}
const reopen = async (page) => { await page.click("#close-viewer"); await open(page); };

for (const [name, url, answer, said] of CASES) demoTest(`a failed scratch send is kept: ${name}`, async (api) => {
  let failed = false, version = 1000, fail;
  const late = name.includes("reopened") && new Promise((go) => { fail = go; });
  const page = await api.open(demo.PHONE, "light", "#view=scratch", undefined, async (page) => {
    await page.route("**/api/state*", async (route) => {
      const state = await (await fetch(`${api.base}/api/state`)).json();
      if (failed && answer) state.panes.find((p) => p.pane_id === "%5").secret = true;
      await new Promise((done) => setTimeout(done, 100));
      await route.fulfill({ json: { ...state, version: ++version } }).catch(() => {});
    });
    await page.route(url, async (route) => { failed = true; await late; return answer ? route.fulfill(answer) : route.abort(); });
  });
  await open(page);
  await page.fill("#viewer-reply", "Use the stepped one");
  await page.evaluate(() => {
    const clipboardData = new DataTransfer(); clipboardData.items.add(new File(["x"], "a.png", { type: "image/png" }));
    document.querySelector("#viewer-reply").dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true }));
  });
  await Promise.all([page.waitForRequest(url), page.click("#viewer-send")]);
  if (late) { await reopen(page); fail(); }
  await page.waitForSelector("#viewer-notice:not([hidden])");
  await page.waitForSelector(`#viewer-reply[contenteditable="${!answer}"]`); // the pane's next state, drawn
  assert.match(await page.textContent("#viewer-notice"), said);
  if (!late) await reopen(page); // back from checking the pane
  await page.waitForSelector("#viewer-status:not(:empty)");
  assert.match(await page.textContent("#viewer-status"), said);
  assert.equal((await page.textContent("#viewer-reply")).replaceAll("\u200b", ""), "Use the stepped one");
  assert.equal(await page.locator("#viewer-reply img").count(), 1);
});

demoTest("Sent shows only on the visit that sent it", async (api) => {
  for (const left of [false, true]) {
    let go; const gate = new Promise((done) => { go = done; });
    const page = await api.open(demo.PHONE, "light", "#view=scratch", undefined, (page) =>
      page.route("**/compose", async (route) => { await gate; await route.fulfill({ json: { ok: true } }); }));
    await open(page);
    await page.fill("#viewer-reply", "Use the stepped one");
    await Promise.all([page.waitForRequest("**/compose"), page.click("#viewer-send")]);
    if (left) await reopen(page);
    await page.evaluate(() => {
      const status = document.querySelector("#viewer-status"); window.said = [];
      new MutationObserver(() => window.said.push(status.textContent)).observe(status, { childList: true, characterData: true, subtree: true });
    });
    go();
    // A tap says this only once the send has ended, its outcome shown or not.
    await page.waitForFunction(() => { document.querySelector("#viewer-form").requestSubmit(); return document.querySelector("#viewer-status").textContent === "Nothing to send yet."; });
    assert.equal(await page.evaluate(() => window.said.includes("Sent")), !left);
  }
});

// A lookup of where the page goes that fails (a 503, or no pane yet as the daemon starts, or no
// folder mid-rewrite) is asked again, and the message goes to the To chip's pane once it answers,
// rather than waiting to be sent again. Meanwhile an edit, a screenshot toggled, a pick (even one
// that fails) or leaving drops the send, till a fresh tap; an answer naming another pane moves the
// chip; no pane for ten tries offers the picker; a daemon that stays down, or a refusal at once,
// releases Send; a page
// gone for ten tries hides the box. Nothing goes in any of those.
const down = { status: 503, json: { detail: "the daemon is starting; try again" } }, none = { json: { pane: null, about: "Re scratch x: " } };
const CHECKS = {
  "": [[down, none], "Sent", 3],
  "connection dropped": [["abort", none], "Sent", 3],
  refused: [[{ status: 403, json: { detail: "not yours" } }], "Could not check where this page goes. Your message is kept: send again.", 1],
  moved: [[down, none], "This page was moved: check the To chip, then send again.", 3],
  edited: [[down, none], "Sent", 3],
  "screenshot toggled": [[down, none], "Sent", 3],
  picked: [[down, none], "Sent", 3],
  left: [[down, none], null, 1],
  "no pane": [Array(10).fill(none), "No open pane takes this page now: choose one in the To chip.", 10],
  down: [Array(10).fill(down), "Could not check where this page goes. Your message is kept: send again.", 10],
  gone: [Array(10).fill({ json: { pane: null, about: null } }), null, 10],
};
for (const [kind, [answers, said, lookups]] of Object.entries(CHECKS)) demoTest(`Send waits out a failed lookup of where the page goes${kind && `: ${kind}`}`, async (api) => {
  const { panes } = await (await fetch(`${api.base}/api/state`)).json();
  let asked = null, to, other, release; // counted from the tap: the page's opening may ask more than once
  const held = new Promise((go) => { release = go; });
  const drop = {
    edited: () => page.type("#viewer-reply", ", please"),
    "screenshot toggled": () => page.click("#viewer-shot"),
    picked: () => page.evaluate((key) => { const move = document.querySelector("#viewer-move"); move.value = key; move.dispatchEvent(new Event("change")); }, `${other.pane_id}@${other.birth}`), // the picker's own select
    left: () => page.click("#close-viewer"),
  }[kind];
  const page = await api.open(demo.PHONE, "light", "#view=scratch", undefined, (page) =>
    page.route("**/api/scratch/*/pane*", async (route) => {
      if (route.request().method() === "PUT") return route.fulfill({ status: 500, json: { detail: "the move failed" } });
      if (asked === 0 && drop) await held; // Send's first answer waits for what drops it
      const answer = asked !== null && answers[asked++];
      if (answer) return answer === "abort" ? route.abort() : route.fulfill(answer);
      const json = await (await route.fetch()).json();
      return route.fulfill({ json: asked && kind === "moved" ? { ...json, pane: other.pane_id, birth: other.birth } : json });
    }));
  await open(page);
  await page.fill("#viewer-reply", "Use the stepped one");
  [to] = (await page.inputValue("#viewer-move")).split("@");
  other = panes.find((p) => p.tool === "claude" && p.pane_id !== to);
  const composed = [];
  page.on("request", (r) => r.url().endsWith("/compose") && composed.push(r));
  asked = 0;
  await page.click("#viewer-send");
  if (drop) {
    await page.waitForFunction(() => document.querySelector("#viewer-status").textContent.startsWith("Checking"));
    await drop();
    release();
    await page.waitForTimeout(3000); // past the retry's pause: nothing goes, nor is asked again, without a tap
    assert.equal(composed.length, 0);
    assert.equal(asked, 1);
    if (kind !== "left") {
      assert.match(await page.textContent("#viewer-status"), kind === "picked" ? /^Could not move the page/ : /^$/);
      await page.click("#viewer-send");
    }
  }
  if (said) await page.waitForFunction((said) => document.querySelector("#viewer-status").textContent === said, said, { timeout: 60000 });
  if (kind === "gone") {
    await page.waitForSelector("#viewer-form", { state: "hidden", timeout: 60000 });
    assert.match(await page.textContent("#viewer-notice"), /no longer in scratch/);
  }
  assert.equal(asked, lookups);
  if (said !== "Sent") {
    assert.equal(composed.length, 0);
    if (kind === "moved") assert.equal(await page.inputValue("#viewer-move"), `${other.pane_id}@${other.birth}`);
    if (kind === "no pane") assert.equal(await page.inputValue("#viewer-move"), ""); // Choose a pane
    if (kind === "down" || kind === "refused") assert.equal(await page.getAttribute("#viewer-send", "aria-disabled"), "false");
  } else {
    assert.deepEqual(composed.map((r) => r.url()), [`${api.base}/api/panes/${encodeURIComponent(to)}/compose`]);
    assert.match(composed[0].postDataBuffer().toString(), kind === "edited" ? /, please/ : /Use the stepped one/); // the edit, sent
  }
});
