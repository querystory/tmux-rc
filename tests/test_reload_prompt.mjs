// Tapping Reload asks only when a reload loses something, and names exactly that. Needs the
// Makefile's Playwright (make screenshots installs it); skipped without it.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";

const demo = await import("../scripts/demo_browser.mjs").catch(() => null);
const opts = { skip: !demo && "no Playwright" };
let api;
before(async () => { api = await demo?.startDemo(); });
after(() => api?.close());

const open = (hash = "#pane=%259", { size = demo.PHONE, ...rest } = {}) => api.open(size, "light", hash, rest.socket, rest.prepare);
// Each pane's title differs, so a new one says its composer is the one on screen.
const goto = async (page, pane) => {
  const was = await page.locator("#pane-title").textContent();
  await page.evaluate((id) => { location.hash = `pane=${encodeURIComponent(id)}`; }, pane);
  await page.waitForFunction((t) => ![t, "Loading pane"].includes(document.getElementById("pane-title").textContent), was);
};
const type = async (page, text, box = "#reply") => { await page.locator(box).click(); await page.keyboard.type(text); };
const attach = async (page, button = "#attach", file = { name: "notes.txt", mimeType: "text/plain" }) => {
  const picker = page.waitForEvent("filechooser");
  await page.click(button);
  await (await picker).setFiles({ ...file, buffer: Buffer.from("x") });
};
// The GETs at `url`, each answer changed by `edit`.
const answer = (url, edit) => (page) => page.route(url, async (route) => {
  try {
    const to = new URL(route.request().url()); to.search = ""; // no long poll
    const response = await route.fetch({ url: to.href }), body = await response.json();
    await route.fulfill({ response, json: { ...body, ...await edit(body) } });
  } catch { /* the page went meanwhile */ }
});
// The pane's Chat button starts one at once; its minus leaves it as the floating button.
const chat = async (page, ask) => {
  await page.click("#chat");
  await page.waitForFunction(() => document.getElementById("voice-status").textContent === "Connected");
  if (ask) { await type(page, ask, "#chat-input"); await page.keyboard.press("Enter"); }
};
const minimize = async (page) => { await page.click("#voice-close"); await page.locator(".chat-bubble").waitFor(); };
// Tap Reload: what the app asks, or "" when it reloads at once. The button itself, whatever
// the version: with nothing open, an update would have reloaded the page already.
async function reload(page) {
  await page.evaluate(() => { window.before = true; document.getElementById("reload-update").click(); });
  await page.waitForFunction(() => !window.before || document.getElementById("expunge-dialog").open, null, { timeout: 4000 });
  return page.evaluate(() => window.before ? [document.getElementById("expunge-what").textContent, ...[...document.getElementById("expunge-rows").children].map((row) => row.textContent)].join(" | ") : "").catch(() => "");
}
// Tap the sheet's row that reads `label`: the sheet goes and nothing reloads.
const tap = async (page, label) => {
  const row = page.locator("#expunge-rows button").filter({ hasText: label });
  assert.ok((await row.boundingBox()).height >= 40);
  await row.click();
  assert.equal(await page.evaluate(() => window.before && !document.getElementById("expunge-dialog").open), true);
};
const says = (page, box, text) => page.waitForFunction(([b, t]) => { const el = document.querySelector(b); return el?.checkVisibility() && el.textContent.replace(/\u200B/g, "") === t; }, [box, text]);
const confirm = async (page) => { await page.click("#expunge-confirm"); await page.waitForFunction(() => !window.before); };

test("nothing open: no prompt", opts, async () => {
  assert.equal(await reload(await open()), "");
});

test("an idle minimised chat: an update waits for the tap, which then asks nothing", opts, async () => {
  let update = {};
  const page = await open(undefined, { prepare: answer("**/api/version", () => update) });
  await chat(page); await minimize(page);
  await page.evaluate(() => { window.before = true; });
  update = { version: "next" };
  await page.locator("#update-notice").waitFor({ timeout: 15000 });
  await page.waitForTimeout(6000); // past another version poll
  assert.equal(await page.evaluate(() => window.before), true); // never on its own over an open chat
  update = {}; // the page that loads next is current
  assert.equal(await reload(page), "");
});

test("a chat with a turn in it is gone after a reload, so it is named", opts, async () => {
  const sockets = [], frames = [];
  const page = await open(undefined, { socket: (ws) => {
    sockets.push(new URL(ws.url()).searchParams.get("session"));
    ws.send(JSON.stringify({ type: "status", status: "listening" }));
    ws.onMessage((raw) => {
      const frame = JSON.parse(raw); frames.push(frame.action);
      if (frame.action === "text") ws.send(JSON.stringify({ type: "transcript", role: "user", text: frame.text }));
      if (frame.text === "finish") ws.send('{"type":"turn_complete"}'), ws.send('{"type":"turn_complete"}');
    });
  } });
  await chat(page, "what is running?");
  await minimize(page);
  assert.equal(await reload(page), "You’ll lose: | your chat with the assistant (still answering)");
  await tap(page, "your chat"); // brought back, as its bubble does
  await page.locator("#voice-log .voice-entry").first().waitFor();
  await type(page, "finish", "#chat-input"); await page.keyboard.press("Enter");
  await page.waitForFunction(() => !document.querySelector(".chat-dots"));
  await type(page, "and then", "#chat-input");
  await minimize(page);
  assert.equal(await reload(page), "You’ll lose: | your chat with the assistant | a draft for the assistant");
  await confirm(page);
  await page.waitForLoadState();
  assert.equal(await page.locator(".chat-bubble").isVisible(), false);
  frames.length = 0;
  await chat(page);
  assert.equal(await page.locator("#voice-log .voice-entry").count(), 0); // another session, with none of it
  assert.equal(await page.locator("#chat-input").textContent(), "");
  assert.notEqual(sockets.at(-1), sockets[0]);
  assert.ok(!frames.includes("resume"));
});

test("drafts and attached files, by pane", opts, async () => {
  const page = await open("#pane=%251");
  const name = () => page.locator("#pane-title").textContent();
  await page.waitForFunction(() => !/Loading/.test(document.getElementById("pane-title").textContent));
  const first = await name();
  await type(page, "try it headed");
  await goto(page, "%9");
  const second = await name();
  assert.equal(await reload(page), `You’ll lose: | a draft for “${first}”`);
  await page.click("#expunge-cancel");
  await attach(page);
  assert.equal(await reload(page), `You’ll lose: | a draft for “${first}” | 1 attached file for “${second}”`);
  await page.click("#expunge-cancel");
  await type(page, "see this");
  assert.equal(await reload(page), `You’ll lose: | a draft for “${first}” | a draft for “${second}” with 1 attached file`);
  await page.click("#expunge-cancel");
  for (const pane of ["%2", "%3", "%4"]) { await goto(page, pane); await type(page, "later"); }
  assert.equal((await reload(page)).split(" | ").length, 6); // every one listed, the last a scroll away
  assert.ok((await page.locator("#expunge-rows").boundingBox()).height <= demo.PHONE.height * 0.4 + 1);
  await tap(page, `a draft for “${first}”`);
  await says(page, "#reply", "try it headed");
  assert.equal(await name(), first);
  await page.locator("#reply").fill(""); // emptied there, it is no longer listed
  const left = await reload(page);
  assert.equal(left.split(" | ").length, 5);
  assert.ok(!left.includes(`“${first}”`));
  await confirm(page);
});

test("an update waits for a draft in another pane, then Reload names it", opts, async () => {
  let update = {};
  const page = await open("#pane=%251", { prepare: answer("**/api/version", () => update) });
  await type(page, "try it headed");
  await goto(page, "%9");
  await page.evaluate(() => { window.before = true; });
  update = { version: "next" };
  await page.locator("#update-notice").waitFor({ timeout: 15000 });
  await page.waitForTimeout(6000); // past another version poll
  assert.equal(await page.evaluate(() => window.before), true);
  await page.click("#reload-update");
  assert.equal(await page.locator("#expunge-rows").textContent(), "a draft for “release notes agent”");
});

test("a slow Expunge preview leaves the open Reload sheet alone", opts, async () => {
  let preview;
  const page = await open("#pane=%258", { prepare: (p) => p.route("**/expunge?*", async (route) => {
    await new Promise((r) => { preview = r; });
    await route.continue();
  }) });
  await type(page, "one more");
  await page.evaluate(() => {
    const json = Response.prototype.json;
    Response.prototype.json = async function () {
      const body = await json.call(this);
      if (this.url.includes("/expunge?")) setTimeout(() => { window.previewed = true; }); // once the app has acted on it
      return body;
    };
  });
  const sent = page.waitForRequest("**/expunge?*");
  await page.evaluate(() => document.getElementById("expunge-pane").click());
  await sent;
  const asked = await reload(page);
  preview(); await page.waitForFunction(() => window.previewed);
  assert.equal(`${await page.locator("#expunge-what").textContent()} | ${await page.locator("#expunge-rows").textContent()}`, asked);
  assert.equal(await page.locator("#expunge-confirm").textContent(), "Reload");
  await confirm(page); // and it reloads
});

// A page's box with `text` typed, then back in the gallery.
const VARIANTS = "/scratch/checkout-variants/", DRAFT = "a draft on the scratch page “Checkout flow, two variants”";
const closeViewer = async (page) => { // and its step back through history, which would cancel a reload
  await page.click("#close-viewer");
  await page.waitForFunction(() => !location.hash.includes("open="));
};
const typeUnder = async (page, text) => {
  await page.locator("#viewer-reply").waitFor();
  await type(page, text, "#viewer-reply");
  await closeViewer(page);
};

test("a draft under a scratch page: its page by title, opened with the draft in its box", opts, async () => {
  const page = await open(`#view=scratch&open=${VARIANTS}`);
  await typeUnder(page, "use the second");
  for (const at of ["gallery", "viewer"]) { // and with the viewer already over the app
    assert.equal(await reload(page), `You’ll lose: | ${DRAFT}`, at);
    await tap(page, DRAFT);
    await says(page, "#viewer-reply", "use the second");
    await page.waitForFunction(() => document.getElementById("viewer-title").textContent === "Checkout flow, two variants");
    assert.ok(page.url().includes(`open=${VARIANTS}`));
  }
  let found;
  const held = new Promise((r) => { found = r; });
  await page.route("**/api/scratch/checkout-variants/pane", async (route) => { await held; await route.fallback().catch(() => {}); });
  await closeViewer(page); await reload(page); await tap(page, DRAFT);
  await says(page, "#viewer-reply", "use the second"); // shown while the server is still asked where it goes
  assert.deepEqual([await page.locator("#viewer-send").isVisible(), await page.locator("#viewer-move-picker").isVisible()], [false, false]);
  let asked = 0;
  page.on("request", (r) => { if (r.url().endsWith("/api/scratch/checkout-variants/pane")) asked++; });
  await page.evaluate(() => document.getElementById("viewer-reload").click()); // an update's reload drops the first answer, so it asks again
  found();
  await page.locator("#viewer-send[aria-disabled=false]").waitFor();
  assert.equal(asked, 1);
  await page.unroute("**/api/scratch/checkout-variants/pane");
  await page.locator("#viewer-reply").fill("");
  await closeViewer(page);
  assert.equal(await reload(page), "");
});

test("a scratch draft whose session has closed, or whose page moved or was archived", opts, async () => {
  let closed = false, secret = "", seq = 0, to = {};
  const page = await open(`#view=scratch&open=${VARIANTS}`, { prepare: async (p) => {
    await answer("**/api/state*", async ({ panes }) => {
      if (seq) await new Promise((r) => setTimeout(r, 300));
      return { version: ++seq, panes: panes.filter((q) => !closed || q.pane_id !== "%5").map((q) => q.pane_id === secret ? { ...q, secret: true } : q) };
    })(p);
    await answer("**/api/scratch/checkout-variants/pane", () => to)(p);
  } });
  await typeUnder(page, "use the second");
  const polled = async () => { for (let polls = 0; polls < 3; polls++) await page.waitForResponse("**/api/state*"); };
  closed = true; to = { pane: null, birth: null }; await polled();
  assert.equal(await reload(page), `You’ll lose: | ${DRAFT}`);
  await tap(page, DRAFT);
  await says(page, "#viewer-reply", "use the second"); // to read or copy with no pane
  await page.locator("#viewer-send").waitFor(); // once the server has said where it goes
  await page.click("#viewer-send", { force: true }); // greyed, it says why
  assert.equal(await page.locator("#viewer-status").textContent(), "Choose the pane to send to.");
  await closeViewer(page);

  to = { about: null, pane: null, birth: null }; // archived or deleted
  await reload(page); await tap(page, DRAFT);
  await says(page, "#viewer-reply", "use the second"); // at once, before the server says where it goes
  await page.waitForFunction(() => /^This page takes no messages now\./.test(document.getElementById("viewer-status").textContent));
  assert.equal(await page.locator("#viewer-about").isVisible(), false); // nor can the page be moved
  await closeViewer(page);

  const { panes } = await (await page.request.get(`${api.base}/api/state`)).json(), where = (id) => { const { pane_id: pane, birth } = panes.find((p) => p.pane_id === id); return { pane, birth }; };
  const goesTo = async ({ pane, birth }) => {
    await page.waitForFunction((key) => document.getElementById("viewer-move").value === key, `${pane}@${birth}`);
    await says(page, "#viewer-reply", "use the second");
    assert.equal(await page.locator("#viewer-send").getAttribute("aria-disabled"), "false");
  };
  to = { pane: null, birth: null }; // closed, then another pane picked for the page
  await reload(page); await tap(page, DRAFT);
  await says(page, "#viewer-reply", "use the second");
  to = where("%9");
  await page.locator("#viewer-move").evaluate((select, key) => { select.value = key; select.dispatchEvent(new Event("change")); }, `${to.pane}@${to.birth}`);
  await goesTo(to);
  await closeViewer(page);
  to = where("%1"); // moved on another device
  await reload(page); await tap(page, DRAFT);
  await goesTo(to);
  await closeViewer(page);

  to = where("%9");
  await reload(page); await tap(page, DRAFT);
  await goesTo(to);
  secret = "%9"; await polled(); // then at a password prompt, which empties the pane's own drafts
  await says(page, "#viewer-reply", "use the second");
  assert.equal(await page.locator("#viewer-send").getAttribute("aria-disabled"), "true");
  secret = ""; await polled();
  await goesTo(to);
  await page.locator("#viewer-reply").fill("typed to this pane");
  secret = "%9"; await polled(); // typed to the pane now asking, so perhaps the password
  await says(page, "#viewer-reply", "");
  secret = ""; await polled();
  await says(page, "#viewer-reply", "");
  await page.locator("#viewer-reply").fill("use the second");
  await closeViewer(page);

  await answer("**/api/scratch/checkout-variants/pane?archived=1", () => ({ title: "Checkout flow, two variants", live: false }))(page);
  await page.evaluate(() => { location.hash = "view=scratch&open=/scratch/.archive/checkout-variants/"; }); // the same page, from the Archive
  await says(page, "#viewer-reply", "use the second");
  await page.locator("#viewer-reply").fill("use the first"); // typed in there too
  await closeViewer(page);
  await reload(page); await tap(page, DRAFT);
  await says(page, "#viewer-reply", "use the first");
});

test("two pages of one pane, and a pane that holds a draft of its own", opts, async () => {
  let moved = false;
  const page = await open(`#view=scratch&open=${VARIANTS}`, { prepare: async (p) => {
    let sweep, variants;
    const where = ({ pane, birth }) => ({ pane, birth });
    await answer("**/api/scratch/ab-sweep-interim/pane", (body) => sweep = where(body))(p);
    await answer("**/api/scratch/checkout-variants/pane", (body) => moved ? sweep : variants = where(body))(p);
    await answer("**/api/scratch/cost-breakdown/pane", () => variants)(p);
  } });
  const visit = async (path) => { await page.evaluate((h) => { location.hash = h; }, `view=scratch&open=${path}`); await page.locator("#viewer-reply").waitFor(); };
  await typeUnder(page, "use the second");
  await visit("/scratch/cost-breakdown/"); // the same pane's, so the same box
  await says(page, "#viewer-reply", "use the second");
  await closeViewer(page);
  assert.equal(await reload(page), `You’ll lose: | ${DRAFT}`); // still the page it was typed on
  await page.click("#expunge-cancel");
  await visit("/scratch/cost-breakdown/");
  await page.locator("#viewer-reply").fill("by region too"); // typed over there, it is that page's
  await closeViewer(page);
  assert.match(await reload(page), /^You’ll lose: \| a draft on the scratch page “Monthly cost breakdown”$/);
  await page.click("#expunge-cancel");
  await visit(VARIANTS);
  let sent;
  await page.route("**/compose", async (route) => { await new Promise((r) => { sent = r; }); await route.fulfill({ status: 500, json: {} }); });
  await page.click("#viewer-send"); // slow, and then fails
  await page.waitForFunction(() => !document.getElementById("viewer-reply").textContent);
  await page.locator("#viewer-reply").fill("use the second"); // typed meanwhile, here
  while (!sent) await page.waitForTimeout(50);
  sent(); await page.waitForFunction(() => document.getElementById("viewer-reply").textContent.startsWith("by region too"));
  await closeViewer(page);
  assert.equal(await reload(page), `You’ll lose: | ${DRAFT}`);
  await page.click("#expunge-cancel");
  await visit(VARIANTS);
  await page.locator("#viewer-reply").fill("use the second");
  await closeViewer(page);

  await visit("/scratch/ab-sweep-interim/");
  await typeUnder(page, "stop at run 120");
  moved = true; // onto the pane that holds that one
  await reload(page); await tap(page, DRAFT);
  await says(page, "#viewer-reply", "use the second");
  await closeViewer(page);
  await visit("/scratch/ab-sweep-interim/"); // from the gallery too
  await says(page, "#viewer-reply", "stop at run 120");
  await closeViewer(page);
  assert.equal((await reload(page)).split(" | ").length, 3); // both, apart
  await tap(page, "on the scratch page “Prompt A/B sweep");
  await says(page, "#viewer-reply", "stop at run 120");
});

test("a sidebar Reply: its pane opens with the draft", opts, async () => {
  const page = await open("", { size: demo.WIDE });
  await page.locator("#panes button, .sb-card button").filter({ hasText: /^Reply/ }).first().click();
  await type(page, "both", "#side-reply");
  assert.match(await reload(page), /^You’ll lose: \| a draft for “[^”]+”$/);
  await tap(page, "a draft for");
  await says(page, "#reply", "both");
});

test("a draft for the assistant, with no chat running", opts, async () => {
  const page = await open("", { size: demo.WIDE });
  await page.click("#chat");
  await type(page, "which one broke", "#chat-input");
  await page.click("#voice-close");
  assert.equal(await reload(page), "You’ll lose: | a draft for the assistant");
  await tap(page, "a draft for the assistant");
  await says(page, "#chat-input", "which one broke");
});

test("a voice call", opts, async () => {
  const page = await open(undefined, { prepare: answer("**/api/version", (v) => ({ live_models: [...v.live_models, { label: "Demo voice" }] })) });
  await page.click("#live-mode");
  await page.click("#voice-models button");
  await page.locator("#voice-mute").waitFor();
  await minimize(page);
  assert.equal(await reload(page), "This ends your voice call.");
  await page.click("#expunge-cancel");
  await page.click(".chat-bubble");
  await type(page, "and then", "#chat-input");
  await minimize(page);
  assert.equal(await reload(page), "This ends your voice call. You’ll lose: | a draft for the assistant");
  await tap(page, "a draft for the assistant");
  await says(page, "#chat-input", "and then");
});

test("text left from a voice call that ended, with no chat model", opts, async () => {
  const page = await open(undefined, { prepare: answer("**/api/version", () => ({ live_models: [{ label: "Demo voice" }] })) });
  await page.click("#live-mode");
  await page.click("#voice-models button");
  await page.locator("#voice-mute").waitFor();
  await type(page, "and then", "#chat-input");
  await page.click("#voice-start"); // End Live Mode
  await page.click("#voice-close");
  assert.equal(await reload(page), "You’ll lose: | a draft for the assistant");
  await tap(page, "a draft for the assistant");
  await says(page, "#chat-input", "and then");
  assert.equal(await page.locator("#voice-status").textContent(), "No chat model is set up");
  await page.evaluate(() => { window.decoded = 0; window.createImageBitmap = async () => { window.decoded++; throw new Error("decoded"); }; });
  await attach(page, ".chat-attach", { name: "shot.png", mimeType: "image/png" });
  await page.locator("#chat-input").press("Enter"); // nothing to send it to: it says so, and keeps it
  await page.locator("#voice-log .voice-entry.error").filter({ hasText: "No chat model is set up; not sent" }).waitFor();
  assert.deepEqual(await page.evaluate(() => [window.decoded, document.querySelectorAll("#chat-input .attach-chip").length]), [0, 1]);
  await says(page, "#chat-input", "and then");
});

test("no false drafts: blank, sent, or for a pane that has closed", opts, async () => {
  let closed = "", seq = 0;
  const page = await open("#pane=%251", { prepare: answer("**/api/state*", async ({ panes }) => {
    if (seq) await new Promise((r) => setTimeout(r, 300));
    return { version: ++seq, machines: [{ name: "kestrel", online: true, booted: true }, { name: "lab", online: false, booted: false }], // another machine's list says nothing of this one's
      panes: panes.filter((q) => q.pane_id !== closed) };
  }) });
  await type(page, "   "); await page.keyboard.press("Shift+Enter");
  await goto(page, "%2");
  await page.locator("#reply").evaluate((box) => { box.innerHTML = "<div><br></div><div><br></div>"; }); // as iOS leaves one
  await goto(page, "%3");
  await type(page, "go on"); await page.click("#send");
  await page.waitForFunction(() => document.getElementById("draft-status").textContent === "Sent");
  await goto(page, "%4");
  await type(page, "never mind");
  await goto(page, "%9");
  assert.match(await reload(page), /^You’ll lose: \| a draft for “[^”]*”$/);
  await page.click("#expunge-cancel");
  closed = "%4";
  for (let polls = 0; polls < 3; polls++) await page.waitForResponse("**/api/state*"); // the third is asked for once the second, without it, is in
  assert.equal(await reload(page), "");
});

test("another machine's pane: its draft goes by that machine's list, not this one's", opts, async () => {
  let here = true, lab = true, online = true, listed = true, polls = 0;
  const page = await open("#pane=lab%3A%254", { prepare: answer("**/api/state*", async ({ panes }) => {
    if (polls) await new Promise((r) => setTimeout(r, 300));
    return { version: ++polls, booted: here, machines: [{ name: "kestrel", online: true, booted: here }, { name: "lab", online, booted: lab }],
      panes: panes.filter((p) => listed || p.pane_id !== "%4").map((p) => p.pane_id === "%4" ? { ...p, pane_id: "lab:%4" } : p) };
  }) });
  await type(page, "later");
  await goto(page, "%9");
  assert.match(await reload(page), /^You’ll lose: \| a draft for “[^”]+”$/);
  await page.click("#expunge-cancel");
  const polled = async () => { for (let i = 0; i < 3; i++) await page.waitForResponse("**/api/state*"); };
  lab = listed = false;
  for (online of [false, true]) { // unreachable, then answering with its list still loading
    await polled();
    assert.equal(await reload(page), "You’ll lose: | a draft");
    await tap(page, "a draft");
    await says(page, "#reply", "later");
    await goto(page, "%9");
  }
  lab = true; here = false; await polled(); // back without it, while this machine's list loads
  assert.equal(await reload(page), "");
});

test("a shared link waiting for a pane, until its notice is cancelled", opts, async () => {
  const page = await open("?url=https://example.org/a");
  assert.equal(await reload(page), "You’ll lose: | the link you shared");
  await tap(page, "the link you shared"); // still there to pick a pane for
  await page.locator("#notice button").click();
  assert.equal(await reload(page), "");
});

for (const tapped of [true, false]) test(`a page archived keeps its draft${tapped ? "" : ", never tapped in the sheet"}, and a new live page of its name starts with none`, opts, async () => {
  const archived = "/scratch/.archive/checkout-variants/";
  const page = await open(`#view=scratch&open=${VARIANTS}`, { prepare: (p) => p.route("**/api/scratch", (route) => route.request().method() === "POST"
    ? route.fulfill({ json: { done: JSON.parse(route.request().postData()).names } }) : route.fallback()) });
  await typeUnder(page, "use the second");
  if (tapped) {
    await reload(page); await tap(page, DRAFT); // the page's own draft from now on
    await says(page, "#viewer-reply", "use the second");
    await closeViewer(page);
  }
  const gallery = () => page.frames().find((f) => new URL(f.url()).pathname === "/scratch/");
  const view = async (href) => {
    const asked = page.waitForResponse((r) => r.url().includes("/api/scratch/checkout-variants/pane"));
    await gallery().evaluate((open) => parent.postMessage({ open }, "*"), href);
    await asked;
  };
  await view(archived); // an older page of its name, archived: the live one's draft is not its
  await page.waitForTimeout(300);
  assert.equal(await page.locator("#viewer-reply").isVisible(), false);
  await closeViewer(page);
  await view(VARIANTS); // where it still is
  await says(page, "#viewer-reply", "use the second");
  await closeViewer(page);
  await gallery().evaluate(() => parent.postMessage({ scratch: "archive", names: ["checkout-variants"] }, "*"));
  await page.waitForFunction(() => document.getElementById("notice").textContent.startsWith("Archived 1 page."));
  await reload(page); await tap(page, DRAFT); // the sheet opens the archived page, not a new one of its name
  await says(page, "#viewer-reply", "use the second");
  assert.ok(page.url().includes(`open=${archived}`));
  await closeViewer(page);
  await view(VARIANTS); // a new live page of its name starts empty
  await page.locator("#viewer-reply").waitFor();
  assert.equal((await page.locator("#viewer-reply").textContent()).replace(/\u200B/g, ""), "");
});
