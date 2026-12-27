// A scratch message whose send fails is back in its box, picture included, whatever its pane
// does next, and the notice says how much of it the pane got.
import assert from "node:assert/strict";
import { demoTest, demo } from "./helpers/demo.mjs";

const PASSWORD = "The pane is asking for a password: use the password field.";
const refusal = (message, typed) => (route) => route.fulfill({ status: 409, json: { detail: { message, typed } } });
const CASES = [
  // The typed half can read as a prompt itself, which used to empty the box.
  ["asks for a password, then closes", (p) => [{ ...p, secret: true }], '#viewer-reply[contenteditable="false"]', refusal(PASSWORD, true), /^At least part of this message was typed in the pane\./],
  ["closes", () => [], "#viewer-to[hidden]", refusal("The pane now runs something else.", false), /^Nothing was sent: The pane now/],
  ["stays, the answer lost", (p) => [p], "#viewer-to:not([hidden])", (route) => route.abort(), /could not be confirmed/],
  ["stays, the upload lost", (p) => [p], "#viewer-to:not([hidden])", null, /^Nothing was sent/],
];

async function openPage(page) {
  await page.frameLocator("iframe").first().locator('article[data-name="checkout-variants"] h2 a').click();
  await page.waitForSelector("#viewer-reply");
}

for (const [next, after, shown, answer, said] of CASES) demoTest(`a failed scratch send is kept: its pane ${next}`, async (api) => {
  let failed = false, closed = false, version = 1000;
  const page = await api.open(demo.PHONE, "light", "#view=scratch", undefined, async (page) => {
    await page.route("**/api/state*", async (route) => {
      const state = await (await fetch(`${api.base}/api/state`)).json();
      if (failed) state.panes = state.panes.flatMap((p) => p.pane_id === "%5" ? closed ? [] : after(p) : [p]);
      await new Promise((done) => setTimeout(done, 100));
      await route.fulfill({ json: { ...state, version: ++version } }).catch(() => {});
    });
    await page.route(answer ? "**/compose" : "**/uploads/*", (route) => { failed = true; return answer ? answer(route) : route.abort(); });
  });
  await openPage(page);
  await page.fill("#viewer-reply", "Use the stepped one");
  await page.evaluate(() => {
    const clipboardData = new DataTransfer(); clipboardData.items.add(new File(["x"], "a.png", { type: "image/png" }));
    document.querySelector("#viewer-reply").dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true }));
  });
  await page.click("#viewer-send");
  await page.waitForSelector("#viewer-notice:not([hidden])");
  await page.waitForSelector(shown, { state: "attached" }); // the pane's next state, drawn
  for (const at of ["#viewer-notice", "#viewer-status"]) assert.match(await page.textContent(at), said);
  assert.equal((await page.textContent("#viewer-reply")).replaceAll("\u200b", ""), "Use the stepped one");
  assert.equal(await page.locator("#viewer-reply img").count(), 1);
  if (!next.endsWith("then closes")) return;
  await page.click("#close-viewer"); // to look at the pane, and back: the draft still says how it failed
  await openPage(page);
  assert.match(await page.textContent("#viewer-status"), said);
  closed = true;
  await page.waitForSelector('#viewer-to[hidden]', { state: "attached" });
  await page.click("#viewer-reply img"); // read-only no more
  assert.equal(await page.locator("#viewer-reply img").count(), 0);
  await page.fill("#viewer-reply", "Use A");
  assert.equal(await page.textContent("#viewer-status"), "");
});
