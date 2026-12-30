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
  const fake = { birth: 7, secret: false, hidden: false, booted: true, sent: 0, version: null, id: null };
  const page = await api.open(demo.WIDE, "light", "", undefined, async (p) => {
    let n = 1000;
    await p.route("**/api/state*", async (r) => {
      for (let i = 0; !i || fake.held && i < 100; i++) await new Promise((done) => setTimeout(done, 200)); // a long poll
      const partial = !fake.booted;
      const data = await fetch(`${api.base}/api/state`).then((d) => d.json()).catch(() => null); // the test ended meanwhile
      if (!data) return;
      fake.id ||= data.panes.find((q) => q.activity === "idle").pane_id;
      for (const q of data.panes) q.birth = 7;
      if (fake.extra) data.panes.push({ ...data.panes[0], pane_id: "%99", question: null, activity: "idle", birth: fake.extra });
      const pane = data.panes.find((q) => q.pane_id === fake.id);
      Object.assign(pane, { birth: fake.birth, secret: fake.secret });
      if (fake.hidden) data.panes.splice(data.panes.indexOf(pane), 1);
      await r.fulfill({ json: { ...data, booted: !partial, version: ++n } }).catch(() => {});
      fake.sent++;
    });
    await p.route("**/api/version", async (r) => { const d = await r.fetch().then((x) => x.json()).catch(() => null); if (d) await r.fulfill({ json: { ...d, version: fake.version || d.version } }).catch(() => {}); });
    // The fake clock leaves no word on how a page was started: a window named for it says.
    await p.addInitScript(() => { performance.getEntriesByType = () => [{ type: window.name || "reload" }]; });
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
const listed = (page) => page.waitForFunction(() => document.getElementById("send").dataset.why !== "This pane is not available right now." && document.getElementById("app").classList.contains("online"));
// The page has read a list as `fake` now has it: one answer may be on its way, the next is so,
// and a third means that one was read.
async function caughtUp(page, fake) {
  const from = fake.sent;
  for (let i = 0; fake.sent < from + 3; i++) { assert.ok(i < 200, "the page stopped asking"); await page.waitForTimeout(100); }
}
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
  fake.held = true;
  await page.reload();
  await page.click("#reply"); await page.keyboard.type("Twice.");
  await page.waitForTimeout(500);
  assert.equal(await page.textContent("#reply"), "Twice.");
  fake.hidden = true; fake.booted = false; fake.held = false; // a list still loading
  await caughtUp(page, fake);
  assert.equal(await page.textContent("#reply"), "Twice.");
  fake.hidden = false; fake.booted = true;
  await back(page, `${PROMPT}\nTwice.`);
  await page.keyboard.type(" Done.");
  await back(page, `${PROMPT}\nTwice. Done.`);
  // The id is another agent's now, seen by this page before it reloads or not.
  for (const seen of [true, false]) {
    fake.birth++;
    if (seen) await caughtUp(page, fake);
    await page.reload(); await listed(page); await page.waitForTimeout(500);
    assert.equal(await page.textContent("#reply"), "");
    await type(page);
  }
  // Emptied and typed again, with no new list between: text for the pane now listed.
  fake.birth++; await caughtUp(page, fake); fake.held = true; await page.waitForTimeout(500);
  await page.click("#reply"); await page.keyboard.press("Control+A"); await page.keyboard.press("Delete");
  await type(page);
  fake.held = false;
  await page.reload(); await back(page);
  await page.context().close();
});

test("a message refused after its pane was replaced is still the old pane's", { skip }, async () => {
  const { page, fake } = await open();
  await type(page);
  fake.birth++; await caughtUp(page, fake);
  await page.route("**/compose", (r) => r.fulfill({ status: 409, json: { detail: "the pane changed" } }));
  await page.click("#send"); await back(page);
  await page.waitForFunction(() => /Draft kept/.test(document.getElementById("notice").textContent));
  await page.reload(); await listed(page); await page.waitForTimeout(500);
  assert.equal(await page.textContent("#reply"), "");
  await page.context().close();
});

test("a held message is the pane's the server named, whoever is listed next", { skip }, async () => {
  const { page, fake } = await open(), sent = [];
  await page.route("**/api/windows", (r) => r.fulfill({ json: { ok: true, pane_id: "%99" } }));
  await page.route("**/api/panes/%2599/**", (r) => r.request().url().includes("/compose")
    ? r.fulfill({ status: 409, json: { detail: sent.push(r.request().postData()) === 1 ? { held: true, message: "It is asking something.", birth: 7 } : "the pane changed" } })
    : r.fulfill({ json: { ok: true, frame: "f", alt: false, text: "$ ", top: 0, screen: "120" } }));
  await page.click("#new-window"); await page.click('#launch-choices button:has-text("Shell")');
  await page.waitForFunction(() => location.hash.includes("99"));
  await type(page);
  await page.click("#send");
  await page.waitForFunction(() => /Held, not sent/.test(document.getElementById("notice").textContent));
  fake.extra = 8; await caughtUp(page, fake); // another agent, under the same id
  await page.click('#notice button:has-text("Send anyway")');
  await page.waitForFunction(() => /Draft kept/.test(document.getElementById("notice").textContent));
  assert.match(sent[1], /name="birth"\s+7\s/);
  await back(page);
  await page.reload(); await listed(page); await page.waitForTimeout(500);
  assert.equal(await page.textContent("#reply"), "");
  await page.context().close();
});

test("a sidebar Reply's draft comes back in its Reply", { skip }, async () => {
  const { page } = await open();
  await page.evaluate(() => { location.hash = ""; });
  const reply = async () => { // a list just drawn holds taps a moment: tap until the Reply opens
    for (let i = 0; !await page.$("#side-reply"); i++) { assert.ok(i < 50, "Reply never opened"); await page.locator('#pane-list button:has-text("Reply"), .sb-card button:has-text("Reply")').first().click(); await page.waitForTimeout(100); }
  };
  await reply(); await page.keyboard.type("Label them.");
  await page.reload(); await reply();
  await page.waitForFunction(() => document.getElementById("side-reply")?.textContent === "Label them.");
  await page.context().close();
});

test("a page started by any other move takes nothing, and leaves nothing behind", { skip }, async () => {
  const { page } = await open();
  await type(page);
  await page.evaluate(() => { window.name = "navigate"; });
  await page.reload(); await listed(page); await page.waitForTimeout(500);
  assert.equal(await page.textContent("#reply"), "");
  assert.equal(await stored(page), null);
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
  await page.click("#reply"); await page.keyboard.type("Compare");
  const [chooser] = await Promise.all([page.waitForEvent("filechooser"), page.click("#attach")]);
  await chooser.setFiles({ name: "drawer.txt", mimeType: "text/plain", buffer: Buffer.from("beans") });
  await page.waitForSelector("#reply .attach-chip");
  await page.keyboard.type("with yesterday");
  fake.version = "next";
  await page.clock.fastForward(120000);
  await page.waitForSelector("#update-notice:not([hidden])");
  await page.click("#reload-update");
  assert.match(dialogs[0], /Attached files/);
  assert.equal(await stored(page), null, "a declined reload leaves nothing behind");
  fake.accept = true;
  await Promise.all([page.waitForNavigation(), page.click("#reload-update")]);
  await back(page, "Compare with yesterday");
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
