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
  const open = () => page.frameLocator("iframe").first().locator('article[data-name="checkout-variants"] h2 a').click();
  await open();
  await page.fill("#viewer-reply", "Use the stepped one");
  await page.evaluate(() => {
    const clipboardData = new DataTransfer(); clipboardData.items.add(new File(["x"], "a.png", { type: "image/png" }));
    document.querySelector("#viewer-reply").dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true }));
  });
  const reopen = async () => { await page.click("#close-viewer"); await open(); await page.waitForSelector("#viewer-form:not([hidden])"); };
  await page.click("#viewer-send");
  if (late) { while (!failed) await page.waitForTimeout(20); await reopen(); fail(); }
  await page.waitForSelector("#viewer-notice:not([hidden])");
  await page.waitForSelector(`#viewer-reply[contenteditable="${!answer}"]`); // the pane's next state, drawn
  assert.match(await page.textContent("#viewer-notice"), said);
  if (!late) await reopen(); // back from checking the pane
  await page.waitForSelector("#viewer-status:not(:empty)");
  assert.match(await page.textContent("#viewer-status"), said);
  assert.equal((await page.textContent("#viewer-reply")).replaceAll("\u200b", ""), "Use the stepped one");
  assert.equal(await page.locator("#viewer-reply img").count(), 1);
});
