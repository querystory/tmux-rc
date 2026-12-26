// Typed drafts come back after a reload of the tab, in the browser against the demo fleet.
// Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const skip = !demo && "no Playwright";
const PROMPT = "Sort the seed packets.\nThen label each drawer.";
let api;
before(async () => { if (demo) api = await demo.startDemo(); });
after(() => api?.close());

// The fleet with births (the demo has none), a plain pane to type in, and a new app version.
async function open(broken = false) {
  const fake = { birth: 7, secret: false, hidden: false, version: null, id: null };
  const page = await api.open(demo.WIDE, "light", "", undefined, async (p) => {
    let n = 1000;
    await p.route("**/api/state*", async (r) => {
      await new Promise((done) => setTimeout(done, 200));
      const data = await fetch(`${api.base}/api/state`).then((d) => d.json()).catch(() => null); // the test ended meanwhile
      if (!data) return;
      fake.id ||= data.panes.find((q) => q.activity === "idle").pane_id;
      for (const q of data.panes) q.birth = 7;
      const pane = data.panes.find((q) => q.pane_id === fake.id);
      Object.assign(pane, { birth: fake.birth, secret: fake.secret });
      if (fake.hidden) data.panes.splice(data.panes.indexOf(pane), 1);
      await r.fulfill({ json: { ...data, version: ++n } }).catch(() => {});
    });
    await p.route("**/api/version", async (r) => { const d = await r.fetch().then((x) => x.json()).catch(() => null); if (d) await r.fulfill({ json: { ...d, version: fake.version || d.version } }).catch(() => {}); });
    if (broken) await p.addInitScript(() => { Storage.prototype.setItem = () => { throw new Error("full"); }; });
  });
  await page.evaluate((id) => { location.hash = `pane=${encodeURIComponent(id)}`; }, fake.id);
  const dialogs = [];
  page.on("framenavigated", () => { fake.version = null; }); // the page it loads is the new one
  page.on("dialog", (d) => { dialogs.push(d.message()); return fake.accept ? d.accept() : d.dismiss(); });
  await page.waitForFunction(() => document.getElementById("send").dataset.why === "Nothing to send yet.");
  return { page, fake, dialogs };
}
async function type(page) {
  await page.click("#reply");
  const [first, second] = PROMPT.split("\n");
  await page.keyboard.type(first); await page.keyboard.press("Shift+Enter"); await page.keyboard.type(second);
}
const back = (page, want = PROMPT) => page.waitForFunction((t) => document.getElementById("reply").innerText.trim() === t, want);
const listed = (page) => page.waitForFunction(() => document.getElementById("send").dataset.why !== "This pane is not available right now." && document.getElementById("connection").classList.contains("online"));
const stored = (page) => page.evaluate(() => sessionStorage.getItem("tmuxrc-drafts"));

test("Reload brings a typed draft back without asking, and never reloads by itself over it", { skip }, async () => {
  const { page, fake, dialogs } = await open();
  await type(page);
  await page.evaluate(() => { window.same = true; });
  fake.version = "next";
  await page.clock.fastForward(120000);
  await page.waitForSelector("#update-notice:not([hidden])");
  await page.waitForTimeout(1000);
  assert.ok(await page.evaluate(() => window.same), "no reload by itself");
  await Promise.all([page.waitForNavigation(), page.click("#reload-update")]);
  await back(page);
  assert.deepEqual(dialogs, []);
  assert.equal(await page.getAttribute("#send", "aria-disabled"), "false");
  assert.equal(await stored(page), null, "taken out as it came back");
  await page.reload(); await back(page); // and again
  await page.click("#reply"); await page.keyboard.press("Control+A"); await page.keyboard.press("Delete");
  await page.reload(); await listed(page);
  assert.equal(await page.textContent("#reply"), "", "emptied stays empty");
  await page.context().close();
});

test("a draft waits for a slow list, joins what was typed meanwhile, and never reaches a recycled id", { skip }, async () => {
  const { page, fake } = await open();
  await type(page);
  await page.evaluate(() => { location.hash = ""; }); // a missing pane would be left
  fake.hidden = true;
  await page.waitForFunction((id) => !document.querySelector(`[href*="${encodeURIComponent(encodeURIComponent(id))}"]`), fake.id).catch(() => {});
  fake.hidden = false;
  await page.waitForTimeout(1500);
  await page.goBack(); await back(page);
  await page.reload(); await back(page);
  fake.birth = 8;
  await page.reload(); await listed(page); await page.waitForTimeout(500);
  assert.equal(await page.textContent("#reply"), "");
  await page.context().close();
});

test("nothing typed is kept for a password prompt", { skip }, async () => {
  const { page, fake } = await open();
  await type(page);
  fake.secret = true;
  await page.waitForSelector("#secret:not([hidden])");
  await page.fill("#secret", "hunter2");
  await page.evaluate(() => dispatchEvent(new PageTransitionEvent("pagehide")));
  assert.equal(await stored(page), "[]");
  // Typed before the prompt was known: dropped as the pane comes back at one.
  fake.secret = false;
  await page.reload(); await listed(page); await type(page);
  fake.secret = true;
  await page.reload();
  await page.waitForSelector("#secret:not([hidden])");
  assert.equal(await page.evaluate(() => document.getElementById("reply").textContent), "");
  assert.equal(await stored(page), null);
  await page.context().close();
});

test("a file is still listed as lost, and the text around it comes back", { skip }, async () => {
  const { page, fake, dialogs } = await open();
  await type(page);
  const [chooser] = await Promise.all([page.waitForEvent("filechooser"), page.click("#attach")]);
  await chooser.setFiles({ name: "drawer.txt", mimeType: "text/plain", buffer: Buffer.from("beans") });
  await page.waitForSelector("#reply .attach-chip");
  fake.version = "next";
  await page.clock.fastForward(120000);
  await page.waitForSelector("#update-notice:not([hidden])");
  await page.click("#reload-update");
  assert.match(dialogs[0], /Attached files/);
  assert.equal(await stored(page), null, "a declined reload leaves nothing behind");
  fake.accept = true;
  await Promise.all([page.waitForNavigation(), page.click("#reload-update")]);
  await back(page);
  await page.context().close();
});

test("without storage, Reload warns as before", { skip }, async () => {
  const { page, fake, dialogs } = await open(true);
  await type(page);
  fake.version = "next";
  await page.clock.fastForward(120000);
  await page.waitForSelector("#update-notice:not([hidden])");
  await page.click("#reload-update");
  assert.equal(dialogs.length, 1);
  await back(page);
  await page.context().close();
});
