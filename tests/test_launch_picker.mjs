// With several Claude accounts, an agent (or Teleport) first shows the account step. Switching
// the session to New session… hides Teleport, so its step must go too: the agents come back,
// and Start can no longer post a teleport with no session. A launcher's step stays, with the
// account tapped. Needs the Makefile's Playwright; skipped without it.
import assert from "node:assert/strict";
import { test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch((e) => { if (process.env.NEED_BROWSER) throw e; return null; }); // CI's job for these must not skip them

// The New window sheet on the two-account demo, once the app has booted (the button waits for it).
async function openSheet(page) {
  await page.waitForFunction(() => !document.getElementById("new-window").disabled);
  await page.evaluate(() => document.getElementById("new-window").click());
  await page.waitForSelector('#launch-choices button[data-provider="claude"]');
  return page;
}
// An agent tapped: its account step, once drawn (it may wait for the accounts).
const tapClaude = async (page) => { await page.click('#launch-choices button[data-provider="claude"]'); await page.waitForSelector("#launch-dialog .acct-pick"); };
const open = async (api) => openSheet(await api.open(demo.WIDE, "dark"));
const shown = (page) => page.evaluate(() => ({ agents: !document.getElementById("launch-choices").hidden,
  step: !!document.querySelector("#launch-dialog .acct-picker:not([hidden])"),
  pick: document.querySelector('#launch-dialog .acct-pick [aria-pressed="true"]')?.dataset.dir }));

test("another session cancels a pending account step", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await open(api);
    const teleport = page.locator("#teleport-go");
    assert.equal(await teleport.isDisabled(), true);
    await page.fill("#teleport-id", "   ");
    assert.equal(await teleport.isDisabled(), true);
    await page.fill("#teleport-id", "session_01ExampleSeedPlanner");
    assert.equal(await teleport.isEnabled(), true);
    await page.press("#teleport-id", "Enter");
    await page.waitForSelector("#launch-dialog .acct-pick");
    assert.deepEqual(await shown(page), { agents: false, step: true, pick: "~/.claude" });
    await page.click('#launch-dialog .acct-pick button[data-dir="~/.claude-personal"]');
    await page.selectOption("#launch-session", "");
    assert.deepEqual(await shown(page), { agents: true, step: false, pick: undefined });
    await page.selectOption("#launch-session", "ci"); // on work: a launcher shows it, not the account tapped for the teleport
    await tapClaude(page);
    assert.equal((await shown(page)).pick, "~/.claude");
  } finally { await api.close(); }
});

test("another session keeps a launcher's account step and the account tapped", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await open(api);
    await tapClaude(page);
    const pickIn = async (session) => { await page.selectOption("#launch-session", session); return (await shown(page)).pick; };
    // Untapped, the pick follows each session's default (the demo's research is on personal, ci on work).
    const personal = "~/.claude-personal";
    assert.equal(await pickIn("research"), personal);
    assert.equal(await pickIn("ci"), "~/.claude");
    await page.click(`#launch-dialog .acct-pick button[data-dir="${personal}"]`);
    const want = { agents: false, step: true, pick: personal };
    for (const session of await page.$$eval("#launch-session option", (o) => o.map((x) => x.value))) {
      await page.selectOption("#launch-session", session);
      assert.deepEqual(await shown(page), want, `session ${session || "New session…"}`);
    }
    await page.selectOption("#launch-session", ""); // New session…: its first window starts on the pick
    await page.fill("#launch-name", "picked");
    const sent = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/api/sessions"));
    await page.click("#launch-dialog .acct-picker [data-start]");
    const { name, account } = (await sent).postDataJSON();
    assert.deepEqual({ name, account }, { name: "picked", account: personal }, "Start sends the account shown");
  } finally { await api.close(); }
});

test("a default still saving stays held, in a reopened sheet too, until it lands", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await open(api);
    const personal = "~/.claude-personal";
    let land, sent;
    await page.route("**/api/accounts/default", async (route) => { sent = route.request().postDataJSON(); await new Promise((r) => { land = r; }); await route.continue(); });
    const box = page.locator("#launch-dialog [data-default-for=claude]");
    const toCi = async () => { await tapClaude(page); await page.selectOption("#launch-session", "ci"); };
    await toCi();
    await page.click(`#launch-dialog .acct-pick button[data-dir="${personal}"]`);
    await box.click(); // the box is redrawn held at once, so not check(), which reads the old one
    assert.deepEqual([await box.isDisabled(), await box.isChecked()], [true, true]);
    assert.equal(await page.evaluate(() => document.activeElement.dataset.dir), personal, "focus moves to the account, off the held box");
    await page.click("#close-launch");
    await openSheet(page);
    await toCi();
    assert.deepEqual([await box.isDisabled(), await box.isChecked()], [true, true], "reopened mid-save");
    assert.deepEqual(sent, { session: "ci", dir: personal, provider: "claude" });
    // The save lands: the next accounts read has ci on personal (the demo keeps no defaults of its own).
    await page.route("**/api/accounts", async (route) => {
      const response = await route.fetch(), json = await response.json();
      json.sessions.ci = { ...json.sessions.ci, claude: personal };
      await route.fulfill({ response, json });
    });
    land();
    await page.waitForFunction(() => !document.querySelector("#launch-dialog [data-default-for=claude]").disabled);
    assert.deepEqual([await box.isChecked(), (await shown(page)).pick], [true, personal], "the saved default shows");
  } finally { await api.close(); }
});

test("the account picked signing out returns to the agents, says so, and Enter launches nothing", { skip: !demo && "no Playwright" }, async () => {
  const api = await demo.startDemo(undefined, { TMUXRC_DEMO_ACCOUNTS: "2" });
  try {
    const page = await open(api);
    const personal = "~/.claude-personal";
    let out = false; // a third account, so two remain once personal signs out elsewhere (the 20s refresh says so)
    await page.route("**/api/accounts", async (route) => {
      const response = await route.fetch(), json = await response.json();
      const work = json.profiles.find((p) => p.dir === "~/.claude");
      json.profiles = [...json.profiles, { ...work, dir: "~/.claude-spare", tilde: "~/.claude-spare", name: "Spare", panes: [] }]
        .map((p) => p.dir === personal && out ? { ...p, signed_in: false } : p);
      await route.fulfill({ response, json });
    });
    await page.click("#close-launch");
    await openSheet(page); // reads the three
    await tapClaude(page);
    await page.click(`#launch-dialog .acct-pick button[data-dir="${personal}"]`);
    await page.focus("#launch-dialog .acct-picker [data-start]");
    out = true;
    await page.waitForSelector("#launch-dialog .acct-picker[hidden]", { state: "attached", timeout: 30000 });
    assert.match(await page.textContent("#launch-error"), /signed out/);
    assert.equal(await page.evaluate(() => document.activeElement.id), "launch-session", "focus moves to the session, not a launcher");
    let launched = false;
    page.on("request", (r) => { launched ||= r.method() === "POST" && /\/api\/(sessions|windows)$/.test(r.url()); });
    await page.keyboard.press("Enter");
    assert.equal(launched, false);
  } finally { await api.close(); }
});
