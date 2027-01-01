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

// A one-key answer belongs to one reading of its question (`fp`). What is known to be past that
// reading is greyed and says why on a tap, on the list's card, the sidebar's and the pane's alike.
for (const [where, viewport, hash, buttons] of [["the list", demo?.PHONE, "#filter=attention", "#pane-list .sb-replies button"],
  ["the sidebar", demo?.WIDE, "", "#side-list .sb-replies button"], ["the pane", demo?.PHONE, "#pane=%2548", "#options button"]])
  demoTest(`an answer to a question that has changed can't be tapped again: ${where}`, async (api) => {
    const sent = [];
    let version = 1000, parsed_at = 1, question = { answer_style: "menu", fp: "a:1:b", outdated: false };
    const page = await api.open({ ...viewport, height: 1400 }, "light", hash, undefined, async (page) => {
      await page.route("**/api/state*", async (route) => {
        const state = await (await fetch(`${api.base}/api/state`)).json(), pane = state.panes.find((p) => p.pane_id === "%48");
        Object.assign(pane, { parsed_at }); Object.assign(pane.question, question);
        await new Promise((done) => setTimeout(done, 100));
        await route.fulfill({ json: { ...state, version: ++version } }).catch(() => {});
      });
      await page.route("**/api/panes/*/send", (route) => { sent.push(route.request().postDataJSON().question); return route.fulfill({ status: 409, json: { detail: "the pending question has changed" } }); });
    });
    const answer = page.locator(buttons, { hasText: "Merge both" });
    const reads = (grey) => page.waitForFunction(([buttons, grey]) => [...document.querySelectorAll(buttons)].filter((b) => /Merge both|Just #413/.test(b.textContent)).map((b) => b.getAttribute("aria-disabled")).join() === `${grey},${grey}`, [buttons, grey]);
    const tapSays = async () => {
      await page.evaluate(() => { document.querySelector("#notice").textContent = ""; });
      await page.waitForTimeout(600); // what the notice pushed down is back, and takes taps again (live-lists.js)
      await answer.click({ force: true });
      assert.match(await page.textContent("#notice"), /^The pane has moved on since this question was read/);
    };
    await reads(false); await page.waitForTimeout(3500); // its pull requests are in: the card is still
    await answer.click();
    await page.waitForSelector("#notice:not([hidden])");
    await reads(true); await page.waitForTimeout(400); // more polls of the same reading
    await reads(true); await tapSays();
    assert.deepEqual(sent, ["a:1:b"]);
    parsed_at = 2; // read again, the same question: live, as an unchanged one must be
    await reads(false);
    question = { ...question, outdated: true }; // input since, from anywhere: greyed before any tap
    await reads(true); await tapSays();
    question = { answer_style: "menu", fp: "c:2:d", outdated: false };
    await reads(false);
    assert.equal(sent.length, 1);
  });
