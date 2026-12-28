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

// A lookup of where the page goes that fails (a 503, or no panes yet as the daemon starts) is
// asked again, and the message goes to the To chip's pane once it answers, rather than waiting to
// be sent again; an answer naming another pane (moved meanwhile) moves the chip and sends nothing,
// an edit meanwhile drops the send till a fresh tap, which sends the edited draft, and a daemon
// that stays down lets Send go after ten tries, nothing sent.
for (const kind of ["", "moved", "edited", "down"]) demoTest(`Send waits out a failed lookup of where the page goes${kind && `, ${kind} meanwhile`}`, async (api) => {
  const { panes } = await (await fetch(`${api.base}/api/state`)).json();
  const busy = [{ status: 503, json: { detail: "the daemon is starting; try again" } }, { json: { pane: null, about: "Re scratch x: " } }];
  let asked = null, to, other; // counted from the tap: the page's opening may ask more than once
  const page = await api.open(demo.PHONE, "light", "#view=scratch", undefined, (page) =>
    page.route("**/api/scratch/*/pane*", async (route) => {
      const answer = asked !== null && busy[kind === "down" ? 0 : asked++];
      if (answer && kind === "down") asked++;
      if (answer) return route.fulfill(answer);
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
  if (kind === "edited") {
    await page.waitForFunction(() => document.querySelector("#viewer-status").textContent.startsWith("Checking"));
    await page.type("#viewer-reply", ", please");
    await page.waitForFunction(() => document.querySelector("#viewer-send").getAttribute("aria-disabled") === "false");
    await page.waitForTimeout(3000); // past the retry's pause: nothing goes without a tap
    assert.equal(composed.length, 0);
    assert.equal(asked, 1); // nor is anything asked again
    await page.click("#viewer-send");
  }
  const said = { moved: "This page was moved: check the To chip, then send again.", down: "Could not check where this page goes. Your message is kept: send again." }[kind] || "Sent";
  await page.waitForFunction((said) => document.querySelector("#viewer-status").textContent === said, said, { timeout: 60000 });
  assert.equal(asked, kind === "down" ? 10 : 3);
  if (kind === "down") {
    assert.equal(composed.length, 0);
    assert.equal(await page.getAttribute("#viewer-send", "aria-disabled"), "false");
  } else if (kind === "moved") {
    assert.equal(await page.inputValue("#viewer-move"), `${other.pane_id}@${other.birth}`);
    assert.equal(composed.length, 0);
  } else {
    assert.deepEqual(composed.map((r) => r.url()), [`${api.base}/api/panes/${encodeURIComponent(to)}/compose`]);
    assert.match(composed[0].postDataBuffer().toString(), kind ? /, please/ : /Use the stepped one/); // the edit, sent
  }
});
