import assert from "node:assert/strict";
import { test } from "node:test";
import "./helpers/web.mjs";

const { reportHtml, setupReport } = await import("../web/m/report.js");

const licon = () => "";
const pr = (number, state, more = {}) => ({ repo: "example-org/garden", number, state, title: `Bed ${number}`, draft: false, ...more });
const report = (more = {}) => ({ started: "2026-06-12T09:10:00Z", stepped_in: 3, prs: [pr(7, "MERGED")],
  left: { asked: "Plan the beds.", left: "The plan was in review.", state: "loose" }, ...more });
const said = (r, opts = {}) => reportHtml(r, { licon, ...opts }).replace(/<[^>]+>/g, " ").replace(/\s+/g, " ");

test("where it ended and what became of it are told apart", () => {
  const text = said(report());
  assert.match(text, /Where it ended Loose end The plan was in review\. What became of it Bed 7 example-org\/garden#7 Merged/);
  assert.match(text, /You stepped in 3 messages after your first, since Jun 1\d/);
});

test("a part with no evidence says it can't tell, never a guess", () => {
  const text = said(report({ left: null, prs: [], stepped_in: null }));
  assert.equal(text.match(/Can't tell/g).length, 4);
  assert.match(said(report({ prs: [pr(7, null)] })), /Can't tell: no state from GitHub yet for 1 pull request/);
});

test("a closed PR names the one its work moved to", () => {
  const text = said(report({ prs: [pr(5, "CLOSED", { by: pr(9, "MERGED") }), pr(8, "OPEN", { draft: true })] }));
  assert.match(text, /1 closed, 1 draft/);
  assert.match(text, /Bed 5 example-org\/garden#5 Closed Its work moved to Bed 9 example-org\/garden#9 Merged/);
});

test("a working session is not given an ending", () => {
  const text = said(report(), { working: true });
  assert.match(text, /Where it is Still working\./);
  assert.doesNotMatch(text, /Loose end|Where it ended/);
});

const titled = (more) => report({ left: { asked: "Plan the beds.", left: "Planted.", state: "done", title: "Garden bed plan" }, ...more });

test("a suggested title has a button, unless it is missing or already the name", () => {
  const html = (names) => reportHtml(titled({ session_id: "s1" }), { licon, names });
  assert.match(html(["misc"]), /Garden bed plan<\/b><button[^>]*data-retitle data-key="title s1 Garden bed plan" aria-disabled="false"/); // a tap meant for it never sends a newer one, nor for another conversation (live-lists.js)
  assert.match(html(["misc", "Garden bed plan"]), /Already its name/); // the tmux title, or the agent's own
  assert.doesNotMatch(html(["misc", "Garden bed plan"]), /data-retitle/);
  assert.doesNotMatch(said(report()), /Suggested title/);
  assert.match(reportHtml(titled(), { licon, why: 'Say "yes" first.' }), /aria-disabled="true" data-why="Say &#34;yes&#34; first\."/);
});

test("a title sent to a pane named by hand says that the list keeps that name", () => {
  const text = (byHand) => said(titled(), { names: [byHand || "misc"], byHand, sent: "Garden bed plan" });
  assert.match(text("my beds"), /Garden bed plan Sent\. The list still shows the name you set by hand\./);
  assert.match(text(""), /Garden bed plan Sent Asked/);
  assert.match(said(titled(), { names: ["my beds", "Garden bed plan"], byHand: "my beds" }), /Already its name\. The list still shows/); // reopened
});

function view(answers, { blocked = () => "", rename = async () => true } = {}) {
  const node = () => ({ kids: [], html: "", attrs: {}, listeners: {}, append(...k) { this.kids = k; }, setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(t, fn) { this.listeners[t] = fn; }, set innerHTML(v) { this.html = v; } });
  globalThis.document = { createElement: node };
  const asked = [], mount = node();
  const update = setupReport({ mount, licon, blocked, rename, slow: 0, request: async (url) => { asked.push(url); const a = answers.shift(); if (a instanceof Error) throw a; return a; } });
  return { update, asked, mount, head: () => mount.kids[0].html, open: () => mount.kids[0].onclick(), body: () => mount.kids[1].html,
    tap: (what) => mount.kids[1].listeners.click({ target: { closest: (s) => s === what } }) };
}
const pane = (more = {}) => ({ pane_id: "%4", birth: "100", tool: "claude", activity: "idle", state_since: 1, ...more });
const settle = () => new Promise((r) => setTimeout(r));

test("nothing is asked for until it is opened, and once per quiet spell", async () => {
  const v = view([report(), report({ stepped_in: 4 })]);
  v.update(pane());
  assert.equal(v.asked.length, 0);
  v.open();
  assert.match(v.body(), /Reading this Claude session/);
  await settle();
  v.update(pane());
  assert.deepEqual(v.asked, ["/api/panes/%254/report?birth=100"]);
  v.update(pane({ activity: "running", state_since: 2 }));
  assert.equal(v.asked.length, 1); // still working: what it says would be out of date at once
  v.update(pane({ state_since: 3 }));
  await settle();
  assert.equal(v.asked.length, 2);
  assert.match(v.body(), /4 messages/);
});

test("a refusal is shown, and not asked again on every poll", async () => {
  const v = view([Object.assign(new Error("Request failed (409)"), { detail: "neither its title nor its status line names it" })]);
  v.update(pane({ tool: "codex" })); v.open(); await settle();
  v.update(pane({ tool: "codex" }));
  assert.match(v.body(), /Can't tell: neither its title/);
  assert.equal(v.asked.length, 1);
});

test("a new conversation in the same pane starts folded, without the last one's report", async () => {
  const v = view([report()]);
  v.update(pane()); v.open(); await settle();
  v.update(pane(), true); // /clear: fresh, the pane and its shell the same
  v.update(pane({ state_since: 9 }));
  assert.equal(v.body(), "");
});

test("another pane starts folded, and one with no report shows none", async () => {
  const v = view([report()]);
  v.update(pane()); v.open(); await settle();
  v.update(pane({ pane_id: "%5" }));
  assert.equal(v.body(), "");
  for (const [p, fresh] of [[pane({ tool: "shell" }), false], [pane(), true], [null, false]]) {
    v.update(p, fresh);
    assert.equal(v.mount.hidden, true);
  }
});

test("a reopening keeps its own answer, though the first one's arrives later", async () => {
  let first;
  const v = view([new Promise((r) => { first = r; }), report({ stepped_in: 4 })]);
  v.update(pane());
  v.open(); v.open(); v.open(); // open, fold, open again: both ask the same
  await settle();
  first(report({ stepped_in: 1 }));
  await settle();
  assert.match(v.body(), /4 messages/);
});

test("the button renames the pane on screen, and stays when nothing went out or it may not", async () => {
  const went = []; let why = "You are offline.", sent = false;
  const v = view([titled({ session_id: "s1" }), titled({ session_id: "s2" })], { blocked: () => why, rename: async (p, title, sid) => { went.push([p.pane_id, title, sid]); return sent; } });
  v.update(pane()); v.open(); await settle();
  await v.tap("[data-retitle]");
  assert.deepEqual(went, []);
  why = ""; v.update(pane());
  await v.tap("[data-retitle]");
  assert.match(v.body(), /data-retitle[^>]*aria-disabled="false"/);
  sent = true; await v.tap("[data-retitle]");
  assert.deepEqual(went, Array(2).fill(["%4", "Garden bed plan", "s1"]));
  assert.match(v.body(), /Sent/);
  v.update(pane({ state_since: 2 })); await settle(); // another conversation resumed there, with the same suggestion
  assert.match(v.body(), /data-retitle/);
  v.update(pane({ title: "Garden bed plan" }));
  assert.match(v.body(), /Already its name/);
});

test("under a question the title waits for it to end, past a visit elsewhere, and a refusal leaves the button", async () => {
  const went = [], asking = pane({ activity: "waiting", waiting_on: "user", parsed_at: 1 }), byHand = { name: "my beds" };
  let ok = false; // the first /rename finds a draft in the box
  const later = report({ left: { asked: "Plan the beds.", left: "Planted.", state: "done", title: "Watering rota" }, session_id: "s1" });
  const v = view([titled({ session_id: "s1" }), later], { rename: async (...a) => { went.push(a); return ok; } });
  v.update({ ...asking, ...byHand }); v.open(); await settle();
  await v.tap("[data-retitle]");
  assert.deepEqual(went, []); // typed now, it would land in the question's menu
  assert.match(v.body(), /Garden bed plan.*Sent when the question is answered/s);
  v.update(pane({ pane_id: "%9" })); // another pane meanwhile
  for (const unsure of [{ unconfirmed: "Which bed?" }, { activity: "unknown" }]) v.update(pane({ ...byHand, ...unsure })); // back: a next question not yet confirmed, or no read since a restart
  v.update(pane({ ...byHand, parsed_at: 1 })); await settle(); // the card cleared before a newer reading (an answer's drop_question)
  assert.deepEqual(went, []);
  v.update(pane({ ...byHand, parsed_at: 2 })); await settle(); // a newer reading: the question is gone
  assert.deepEqual(went.map(([p, ...a]) => [p.pane_id, p.name, ...a]), [["%4", "my beds", "Garden bed plan", "s1"]]); // the name set by hand untouched
  v.open(); await settle(); // a newer suggestion came
  assert.match(v.body(), /Watering rota<\/b><button[^>]*data-retitle/); // the refused one does not stand in its way
  ok = true; await v.tap("[data-retitle]"); await settle();
  assert.deepEqual(went[1].slice(1), ["Watering rota", "s1"]);
  assert.match(v.body(), /Watering rota.*Sent/s);
});

test("only the daemon's question hold queues a refused title again, whatever pane is on screen", async () => {
  let answer = false; // refused for another reason, while a question shows on screen
  const v = view([titled({ session_id: "s1" })], { rename: async () => { v.update(pane({ activity: "waiting", waiting_on: "user" })); return answer; } });
  v.update(pane()); v.open(); await settle();
  await v.tap("[data-retitle]"); await settle();
  assert.doesNotMatch(v.body(), /Sent when the question is answered/);
  let sends = 0; answer = "held";
  v.update(pane({ parsed_at: 5 })); await v.tap("[data-retitle]"); await settle();
  assert.match(v.body(), /Garden bed plan.*Sent when the question is answered/s);
  const counted = view([titled({ session_id: "s1" })], { rename: async () => (++sends, "held") });
  counted.update(pane({ parsed_at: 5 })); counted.open(); await settle();
  await counted.tap("[data-retitle]"); await settle();
  for (let i = 0; i < 3; i++) { counted.update(pane({ parsed_at: 5 })); await settle(); } // repaints of the read it was held on
  assert.equal(sends, 1);
  counted.update(pane({ parsed_at: 6 })); await settle(); // a newer reading says it is free
  assert.equal(sends, 2);
  let held; // the next hold answers only after a free reading came in
  const late = view([titled({ session_id: "s1" })], { rename: () => (++sends, new Promise((r) => { held = r; })) });
  late.update(pane({ parsed_at: 5 })); late.open(); await settle();
  await late.tap("[data-retitle]");
  late.update(pane({ parsed_at: 7 })); held("held"); await settle();
  assert.equal(sends, 4); // sent again on that reading, with no other update
});

const spins = (v) => /acct-spin/.test(v.head());

test("the arrow is a spinner while the report loads, and back when it came or failed", async () => {
  const v = view([report(), Object.assign(new Error("Request failed (504)"), { status: 504 }), report({ stepped_in: 4 })]);
  v.update(pane());
  assert.ok(!spins(v));
  v.open();
  assert.ok(spins(v));
  await settle();
  assert.ok(!spins(v));
  v.update(pane({ state_since: 3 })); // quiet again after more work: read again, the old one on show
  assert.ok(spins(v));
  assert.match(v.body(), /3 messages/);
  await settle();
  assert.ok(!spins(v));
  assert.match(v.body(), /3 messages.*Can't tell: the report didn't arrive\..*Try again/s);
  assert.doesNotMatch(v.body(), /504/);
  v.tap("[data-retry]");
  assert.ok(spins(v));
  await settle();
  assert.ok(!spins(v));
  assert.match(v.body(), /4 messages/);
  assert.doesNotMatch(v.body(), /Try again/);
});

test("a tap folds the report while it loads", async () => {
  const v = view([report()]);
  v.update(pane()); v.open();
  assert.ok(spins(v));
  v.open();
  assert.ok(!spins(v));
  assert.equal(v.body(), "");
  await settle();
  assert.equal(v.body(), ""); // and stays folded when it comes
});
