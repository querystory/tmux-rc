// A scratch message whose send fails is back in its box, picture included, whatever its pane
// does next, and the notice says how much of it the pane got.
import assert from "node:assert/strict";
import { demoTest, demo } from "./helpers/demo.mjs";

const PASSWORD = "The pane is asking for a password: use the password field.";
const refusal = (message, typed) => (route) => route.fulfill({ status: 409, json: { detail: { message, typed } } });
const CASES = [
  // The typed half can read as a prompt itself, which used to empty the box.
  ["asks for a password", (p) => [{ ...p, secret: true }], refusal(PASSWORD, true), /^At least part of this message was typed in the pane\./],
  ["closes", () => [], refusal("The pane now runs something else.", false), /^Nothing was sent: The pane now/],
  ["stays, the answer lost", (p) => [p], (route) => route.abort(), /could not be confirmed/],
  ["stays, the upload lost", (p) => [p], null, /^Nothing was sent/],
];

for (const [next, after, answer, said] of CASES) demoTest(`a failed scratch send is kept: its pane ${next}`, async (api) => {
  let failed = false, version = 1000, polls = 0;
  const page = await api.open(demo.PHONE, "light", "#view=scratch", undefined, async (page) => {
    await page.route("**/api/state*", async (route) => {
      const state = await (await fetch(`${api.base}/api/state`)).json(), now = failed;
      if (now) state.panes = state.panes.flatMap((p) => p.pane_id === "%5" ? after(p) : [p]);
      await new Promise((done) => setTimeout(done, 100));
      await route.fulfill({ json: { ...state, version: ++version } }).catch(() => {});
      if (now) polls++;
    });
    await page.route(answer ? "**/compose" : "**/uploads/*", (route) => { failed = true; return answer ? answer(route) : route.abort(); });
  });
  await page.frameLocator("iframe").first().locator('article[data-name="checkout-variants"] h2 a').click();
  await page.fill("#viewer-reply", "Use the stepped one");
  await page.evaluate(() => {
    const clipboardData = new DataTransfer(); clipboardData.items.add(new File(["x"], "a.png", { type: "image/png" }));
    document.querySelector("#viewer-reply").dispatchEvent(new ClipboardEvent("paste", { clipboardData, bubbles: true, cancelable: true }));
  });
  await page.click("#viewer-send");
  await page.waitForSelector("#viewer-notice:not([hidden])");
  for (const to = polls + 3; polls < to;) await page.waitForTimeout(50); // the pane's next state drawn
  assert.match(await page.textContent("#viewer-notice"), said);
  assert.equal((await page.textContent("#viewer-reply")).replaceAll("\u200b", ""), "Use the stepped one");
  assert.equal(await page.locator("#viewer-reply img").count(), 1);
  if (process.env.SHOTS) for (const [w, h] of [[390, 844], [1440, 900]]) { await page.setViewportSize({ width: w, height: h }); await page.waitForTimeout(300); await page.screenshot({ path: `${process.env.SHOTS}/${next.replaceAll(/\W+/g, "-")}-${w}.png` }); }
});
