// A pane screen is never left, nor the page reloaded, while its composer holds anything: in the
// browser against the demo fleet, whose new window %99 state lists only when told to. Needs the
// Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const skip = !demo && "no Playwright";
const PROMPT = "Sort the seed packets by sowing month, then label each drawer.";
const GONE = "This pane isn't running. Your draft is kept here to copy.";
let api;
before(async () => { if (demo) api = await demo.startDemo(); });
after(() => api?.close());

// Launch a window from New session, with the fleet's answers about it in `fake`.
async function launched(viewport = demo.PHONE) {
  const fake = { listed: false, live: 200, asked: 0, version: null };
  const page = await api.open(viewport, "light", "", undefined, async (p) => {
    let n = 1000;
    await p.route("**/api/state*", async (r) => {
      for (let i = 0; !i || fake.held && i < 100; i++) await new Promise((done) => setTimeout(done, 200)); // a long poll
      const data = await fetch(`${api.base}/api/state`).then((d) => d.json()).catch(() => null); // the test ended meanwhile
      if (!data) return;
      if (fake.listed) data.panes.push({ ...data.panes[0], pane_id: "%99", title: "Seed drawers", question: null, activity: "idle", secret: !!fake.secret });
      await r.fulfill({ json: { ...data, version: ++n } }).catch(() => {});
    });
    await p.route("**/api/windows", (r) => r.fulfill({ json: { ok: true, pane_id: "%99" } }));
    await p.route("**/api/panes/%2599/**", async (r) => {
      if (r.request().url().includes("/compose")) {
        for (let i = 0; fake.sending && i < 100; i++) await new Promise((done) => setTimeout(done, 200));
        return r.fulfill({ status: 404, json: { detail: "pane not found" } }).catch(() => {});
      }
      if (!r.request().url().includes("/live")) return r.fulfill({ json: { ok: true, killed: [["%99", null]] } });
      fake.asked++;
      await new Promise((done) => setTimeout(done, 200));
      await r.fulfill(fake.live === 200 ? { json: { frame: "f", alt: false, text: "$ ", top: 0, screen: "120" } } : { status: fake.live, json: { detail: "pane not found" } }).catch(() => {});
    });
    await p.route("**/api/version", async (r) => { const d = await r.fetch().then((x) => x.json()).catch(() => null); if (d) await r.fulfill({ json: { ...d, version: fake.version || d.version } }).catch(() => {}); });
  });
  await page.click("#new-window");
  await page.click('#launch-choices button:has-text("Shell")');
  await page.waitForFunction(() => location.hash.includes("99"));
  return { page, fake };
}
const type = async (page, text = PROMPT) => { await page.click("#reply"); await page.keyboard.type(text); };
const kill = async (page) => {
  await page.click("#pane-menu-button"); await page.click("#kill-pane");
  await page.click('dialog[open] button:has-text("Kill")');
};
const onPane = (page) => page.evaluate(() => location.hash.includes("99"));
const says = (page, id, want) => page.waitForFunction(([i, t]) => document.getElementById(i).textContent === t, [id, want]);

for (const [name, view] of [["phone", "PHONE"], ["wide", "WIDE"]]) {
  test(`${name}: a launched pane state is slow to list stays, past any clock, with or without text`, { skip }, async () => {
    const { page, fake } = await launched(demo[view]);
    await page.clock.fastForward(60000);
    await page.waitForTimeout(1000);
    assert.ok(await onPane(page), "an empty composer: /live answers for it");
    await type(page);
    await page.clock.fastForward(60000);
    await page.waitForTimeout(1000);
    assert.ok(await onPane(page));
    assert.equal(await page.textContent("#reply"), PROMPT);
    fake.listed = true;
    await says(page, "pane-title", "Seed drawers");
    assert.equal(await page.textContent("#reply"), PROMPT);
    assert.equal(await page.getAttribute("#send", "aria-disabled"), "false");
    await page.context().close();
  });
}

test("a pane that is really gone keeps its draft on screen, editable and unsendable, until it is emptied", { skip }, async () => {
  const { page, fake } = await launched();
  await type(page);
  fake.live = 404;
  await page.clock.fastForward(3000);
  await says(page, "draft-status", GONE);
  assert.equal(await page.textContent("#pane-title"), "Pane unavailable");
  await page.keyboard.type(" Twice.");
  assert.equal(await page.textContent("#reply"), `${PROMPT} Twice.`);
  assert.ok(await page.isVisible("#reply"));
  assert.equal(await page.getAttribute("#send", "aria-disabled"), "true");
  fake.live = 200; fake.listed = true; // it was only late
  await says(page, "draft-status", "Draft");
  assert.equal(await page.getAttribute("#send", "aria-disabled"), "false");
  fake.live = 404; fake.listed = false;
  await says(page, "draft-status", GONE);
  await page.click("#reply"); await page.keyboard.press("Control+A"); await page.keyboard.press("Delete");
  await page.waitForFunction(() => !location.hash.includes("99"));
  assert.match(await page.textContent("#notice"), /isn't running/);
  await page.context().close();
});

test("the terminal's word that a pane is gone blocks Send while state still lists it, and Kill keeps the draft", { skip }, async () => {
  const { page, fake } = await launched(demo.WIDE);
  fake.listed = true;
  await says(page, "pane-title", "Seed drawers");
  await type(page);
  fake.held = true;
  await page.waitForTimeout(500);
  fake.live = 404;
  await says(page, "draft-status", GONE);
  assert.equal(await page.getAttribute("#send", "aria-disabled"), "true");
  fake.live = 200; fake.held = false;
  await says(page, "draft-status", "Draft");
  await kill(page);
  await says(page, "draft-status", GONE);
  assert.equal(await page.textContent("#reply"), PROMPT);
  await page.context().close();
});

test("Kill while a message is going keeps the page, and the text comes back when the send fails", { skip }, async () => {
  const { page, fake } = await launched(demo.WIDE);
  await type(page);
  fake.sending = true;
  await page.click("#send");
  await page.waitForFunction(() => !document.getElementById("reply").textContent);
  await kill(page);
  await says(page, "pane-title", "Pane unavailable"); // killed before state ever listed it
  fake.sending = false;
  await says(page, "draft-status", GONE);
  assert.ok(await onPane(page));
  assert.equal(await page.textContent("#reply"), PROMPT);
  await page.context().close();
});

test("a hidden page stops asking after its launch, and asks again once shown", { skip }, async () => {
  const { page, fake } = await launched();
  const hide = (hidden) => page.evaluate((h) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => h });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
  const asks = async () => {
    const before = fake.asked;
    for (let i = 0; i < 3; i++) { await page.clock.fastForward(2500); await page.waitForTimeout(500); }
    return fake.asked - before;
  };
  assert.ok(await asks() > 0);
  await hide(true); await page.waitForTimeout(500);
  assert.equal(await asks(), 0);
  await hide(false);
  assert.ok(await asks() > 0);
  await page.context().close();
});

test("an attachment holds the page; a launch that died with nothing written is left", { skip }, async () => {
  const kept = await launched();
  const [chooser] = await Promise.all([kept.page.waitForEvent("filechooser"), kept.page.click("#attach")]);
  await chooser.setFiles({ name: "drawer.txt", mimeType: "text/plain", buffer: Buffer.from("beans") });
  kept.fake.live = 404;
  await kept.page.clock.fastForward(3000);
  await says(kept.page, "draft-status", GONE);
  assert.ok(await onPane(kept.page));
  await kept.page.context().close();

  const { page, fake } = await launched();
  fake.live = 404;
  await page.clock.fastForward(3000);
  await page.waitForFunction(() => !location.hash.includes("99"));
  await page.context().close();
});

test("a new version never reloads over a gone pane's draft, open or not; Reload asks first", { skip }, async () => {
  const { page, fake } = await launched();
  await type(page);
  fake.live = 404;
  await page.clock.fastForward(3000);
  await says(page, "draft-status", GONE);
  await page.evaluate(() => { window.same = true; });
  fake.version = "next";
  await page.clock.fastForward(120000);
  await page.waitForSelector("#update-notice:not([hidden])");
  await page.evaluate(() => { location.hash = ""; });
  await page.clock.fastForward(120000);
  await page.waitForTimeout(1000);
  assert.ok(await page.evaluate(() => window.same), "not reloaded");
  let asked = "";
  page.once("dialog", (d) => { asked = d.message(); d.dismiss(); });
  await page.click("#reload-update");
  assert.match(asked, /drafts that can't be kept, will be discarded/);
  await page.goBack();
  await says(page, "draft-status", GONE);
  assert.equal(await page.textContent("#reply"), PROMPT);
  await page.context().close();
});

test("a pane listed at a password prompt still empties a draft typed before it", { skip }, async () => {
  const { page, fake } = await launched();
  await type(page);
  fake.secret = fake.listed = true;
  await page.waitForSelector("#secret:not([hidden])");
  assert.equal(await page.evaluate(() => document.getElementById("reply").textContent), "");
  await page.context().close();
});
