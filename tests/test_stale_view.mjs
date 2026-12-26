import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";

// stale.js imports by its served path; point that at the file and load it as a module.
const model = new URL("../web/m/pane-model.js", import.meta.url).href;
const markdown = new URL("../web/chat-markdown.js", import.meta.url).href;
const source = readFileSync(new URL("../web/m/stale.js", import.meta.url), "utf8").replace("/m/pane-model.js", model).replace('"/chat-markdown.js"', `"${markdown}"`);

// Just enough DOM for render(): each node keeps its markup, the card its parts, and the card
// remembers its focused control and finds it again.
const focused = [], scrolled = [], bar = { clientWidth: 250, scrollLeft: 0 }; // the action bar, a control 300px along it
const node = () => ({ dataset: {}, listeners: {}, kids: [], html: "", addEventListener(t, fn) { this.listeners[t] = fn; }, append(...k) { this.kids = k; },
  contains: (el) => !!el && el === document.activeElement, set innerHTML(html) { this.html = html; },
  // focus is recorded only when it scrolls nothing itself; the bar's top is at 750
  querySelector: (sel) => ({ focus: (how) => focused.push(how?.preventScroll && sel), scrollIntoView: (how) => scrolled.push([sel, how]), getBoundingClientRect: () => ({ top: 750 }),
    closest: () => sel.startsWith("[data-act") && bar, offsetLeft: 300, offsetWidth: sel.includes("stop") ? 400 : 100 }),
  querySelectorAll() { return [...this.html.matchAll(/data-go="([^"]*)"/g)].map(([, go]) => ({ dataset: { go } })); } });
globalThis.document = { createElement: node, activeElement: null, getElementById: () => ({ getBoundingClientRect: () => ({ top: 60, bottom: innerHeight }) }) }; // the scroller, under a 60px header
globalThis.CSS = { escape: (s) => s };
globalThis.innerHeight = 800;
const { setupStale, ranked } = await import(`data:text/javascript,${encodeURIComponent(source)}`);

const pane = (birth, id = "%4", verdict) => ({ pane_id: id, birth, tool: "claude", activity: "idle", title: "Tidy docs", headline: `ended ${id}`,
  stale: { session_id: id === "%4" ? "s-1" : id, since: 0, rss: 3e8, cwd: "/work/docs", ...(verdict && { verdict: { verdict, reason: `why ${id}` } }) } });
const gone = { session_id: "s-9", cwd: "/work/notes", title: "Reading list", stopped_at: 0, headline: "Saved the list.",
  verdict: { verdict: "done", reason: "List saved", about: "Sorting saved articles." }, prs: [] };

function view(answer = { stopped: [], refused: [] }) {
  const sent = [], asked = [], linked = [], notices = [];
  let failing = false;
  const request = async (url, init) => {
    if (!init && failing) throw Object.assign(new Error("Request failed"), { detail: "its transcript isn't indexed" });
    if (!init) { asked.push(url); return { turns: [["user", "Sort **these**."], ["assistant", "> Write list.md\n\nSorted **2** into `list.md`:\n- one\n- two"]], more: true }; }
    sent.push([url, JSON.parse(init.body)]); return answer;
  };
  const v = setupStale({ mount: node(), warning: node(), request, licon: () => "", logos: {}, notice: (m) => notices.push(m), open() {}, link: (a, id) => linked.push(id) });
  const html = () => v.card.kids.map((k) => k.html).join("");
  return { ...v, html, sent, asked, linked, notices, fail: () => { failing = true; } };
}

const tick = (card, id) => card.listeners.change({ target: { dataset: { pane: id }, checked: true } });
const tap = (card, dataset) => card.listeners.click({ target: { closest: (s) => (s === "button" ? { dataset } : null) } });
const settle = () => new Promise((r) => setTimeout(r));

test("a pick is dropped when its pane is replaced under it", () => {
  const { card, update, sent } = view();
  update({ panes: [pane("100")] });
  tick(card, "%4 100 s-1");
  update({ panes: [pane("200")] }); // the same %4, another process
  tap(card, { act: "stop" });
  assert.deepEqual(sent, [["/api/stale/stop", { panes: [] }]]);
});

test("a redraw keeps the ticked checkbox focused", () => {
  const { card, update } = view();
  update({ panes: [pane("100")] });
  const at = (top, dataset = { pane: "%4 100 s-1" }) => ({ dataset, getBoundingClientRect: () => ({ top, bottom: top + 20 }) });
  const near = { block: "nearest" };
  document.activeElement = at(700);
  focused.length = scrolled.length = 0;
  tick(card, "%4 100 s-1");
  assert.deepEqual(focused, ['[data-pane="%4 100 s-1"]']);
  // in sight, so kept in sight (a taller bar could cover it)
  assert.deepEqual(scrolled, [['[data-pane="%4 100 s-1"]', near]]);
  // scrolled away, under the header, behind the bar, or below a short window's fold with the bar further down:
  // a background update leaves the list still
  for (const [top, id, h] of [[-500, "%5", 800], [30, "%8", 800], [760, "%6", 800], [650, "%7", 600]]) {
    globalThis.innerHeight = h; document.activeElement = at(top); update({ panes: [pane("100"), pane("200", id)] });
  }
  assert.equal(scrolled.length, 1);
  globalThis.innerHeight = 800;
  // a control in the bar is kept in sight along it, the list left still: Select all becomes Select none under the finger
  document.activeElement = at(770, { act: "all" });
  tap(card, { act: "all" });
  assert.deepEqual([focused.at(-1), scrolled.length, bar.scrollLeft], ['[data-act="all"]', 1, 150]);
  // one wider than the bar keeps its start, where its label begins
  document.activeElement = at(770, { act: "stop" });
  update({ panes: [pane("100"), pane("200", "%9")] });
  assert.deepEqual([focused.at(-1), bar.scrollLeft], ['[data-act="stop"]', 300]);
  assert.ok(focused.every(Boolean), "focus never scrolls by itself");
  document.activeElement = null;
});

test("a Stop that leaves some running names each and says why", async () => {
  const { card, update, notices } = view({ stopped: ["%7"], refused: [["%4", "the pane changed"]] });
  update({ panes: [pane("100"), pane("100", "%7")] });
  tick(card, "%4 100 s-1");
  tick(card, "%7 100 %7");
  tap(card, { act: "stop" });
  await settle();
  assert.deepEqual(notices, ["Stopped 1. Not Tidy docs: the pane changed."]);
});

const fleet = [pane("1", "%1", "loose"), pane("1", "%2"), pane("1", "%3", "done"), pane("1", "%5", "unclear"), pane("1", "%6", "done")];

test("rows run Done, then Unclear with those still being judged, then Loose end", () => {
  assert.deepEqual(ranked(fleet).map((p) => p.pane_id), ["%3", "%6", "%2", "%5", "%1"]);
});

test("Select them ticks only the Done rows, and Clear unticks just those", () => {
  const { card, update, html } = view();
  update({ panes: fleet });
  const ticked = () => [...html().matchAll(/data-pane="([^"]+)"[^>]*checked/g)].map((m) => m[1].split(" ")[0]).sort(); // a pick is "pane birth session"
  assert.match(html(), /2 look done/);
  tick(card, "%1 1 %1"); // one ticked by hand
  tap(card, { act: "done" });
  assert.deepEqual(ticked(), ["%1", "%3", "%6"]);
  assert.match(html(), />Clear</);
  tap(card, { act: "done" });
  assert.deepEqual(ticked(), ["%1"]);
  assert.doesNotMatch(html(), /data-act="stop" disabled/); // Stop waits for its own tap
});

test("an idle row opens the reader, which links its pane and stops just it", async () => {
  const { card, update, html, asked, linked, sent } = view();
  update({ panes: [pane("100")] });
  assert.doesNotMatch(html(), /<label/); // a label would tick the box from a tap on the row
  tap(card, { read: "s-1" });
  await settle();
  assert.deepEqual(asked, ["/api/stale/turns?session_id=s-1&n=6"]);
  assert.equal(linked.at(-1), "%4");
  assert.match(html(), /Open pane.*Stop and keep resumable/s);
  // Claude's words read as Markdown, the person's as typed.
  assert.match(html(), /<b>You<\/b>Sort \*\*these\*\*.<\/div>/);
  assert.match(html(), /<b>Claude<\/b><div class="chat-markdown"><blockquote>\n<p>Write list.md<\/p>\n<\/blockquote>\n<p>Sorted <strong>2<\/strong> into <code>list.md<\/code>:<\/p>\n<ul>\n<li>one<\/li>/);
  tap(card, { act: "stop1" });
  assert.deepEqual(sent, [["/api/stale/stop", { panes: [["%4", "100", "s-1"]] }]]);
});

test("a stopped one reads with Resume and Forget, and shows earlier turns on a tap", async () => {
  const { card, update, html, asked } = view();
  update({ panes: [pane("100")], stopped: [gone] });
  tap(card, { tab: "stopped" });
  assert.match(html(), /Stopped <span>1<\/span>.*Reading list.*List saved/s);
  tap(card, { read: "s-9" });
  await settle();
  assert.match(html(), /data-resume="s-9".*data-forget="s-9"/s);
  assert.match(html(), /Sorting saved articles.*Saved the list/s);
  tap(card, { act: "more" });
  assert.equal(asked.at(-1), "/api/stale/turns?session_id=s-9&n=26");
  update({ panes: [pane("100")], stopped: [] }); // forgotten: back to the list
  assert.match(html(), /No stopped sessions/);
});

test("one search narrows both tabs", () => {
  const { card, update, html } = view();
  update({ panes: [pane("100")], stopped: [gone] });
  card.listeners.input({ target: { type: "search", value: "notes" } });
  assert.match(html(), /Idle <span>0<\/span>/);
  card.listeners.input({ target: { type: "search", value: "dusting" } }); // the About of one not yet judged
  assert.match(html(), /Idle <span>0<\/span>/);
  update({ panes: [{ ...pane("100"), session_summary: "Dusting the docs." }], stopped: [gone] });
  assert.match(html(), /Idle <span>1<\/span>/);
  card.listeners.input({ target: { type: "search", value: "notes" } });
  assert.match(html(), /Idle <span>0<\/span>.*Stopped <span>1<\/span>.*No idle sessions match/s);
});

test("a failed read of earlier turns keeps the ones shown and says why", async () => {
  const { card, update, html, fail } = view();
  update({ panes: [pane("100")] });
  tap(card, { read: "s-1" });
  await settle();
  fail();
  tap(card, { act: "more" });
  await settle();
  assert.match(html(), /its transcript isn't indexed.*Sort \*\*these\*\*\./s);
});

test("a copy of one session in two accounts reads and stops as its own row", async () => {
  const { card, update, html, asked, sent } = view();
  const copy = (id, path) => ({ ...pane("100", id), stale: { ...pane("100", id).stale, session_id: "s-1", transcript: path } });
  update({ panes: [copy("%4", "/a/s-1.jsonl"), copy("%7", "/b/s-1.jsonl")] });
  tap(card, { read: "/b/s-1.jsonl" });
  await settle();
  assert.equal(asked.at(-1), "/api/stale/turns?session_id=s-1&n=6&transcript=%2Fb%2Fs-1.jsonl");
  assert.match(html(), /data-go="%7"/);
  tap(card, { act: "stop1" });
  assert.deepEqual(sent.at(-1), ["/api/stale/stop", { panes: [["%7", "100", "s-1"]] }]);
});

test("an answer overtaken by a later ask is dropped", async () => {
  const { card, update, html } = view();
  update({ panes: [pane("100")] });
  tap(card, { read: "s-1" }); // its first answer is still on the way
  tap(card, { act: "back" });
  tap(card, { read: "s-1" });
  await settle();
  assert.match(html(), /Sort \*\*these\*\*\./);
});

test("Select all and Stop leave a pick the search hides", () => {
  const { card, update, sent } = view();
  update({ panes: [pane("100"), { ...pane("100", "%7"), title: "Queue notes" }] });
  tick(card, "%7 100 %7");
  card.listeners.input({ target: { type: "search", value: "tidy" } });
  tap(card, { act: "all" });
  tap(card, { act: "stop" });
  assert.deepEqual(sent.at(-1), ["/api/stale/stop", { panes: [["%4", "100", "s-1"]] }]);
  card.listeners.input({ target: { type: "search", value: "" } });
  tap(card, { act: "stop" });
  assert.deepEqual(sent.at(-1)[1].panes.map(([id]) => id), ["%7"]);
});

test("focus goes into the reader and back to the row it was opened from", () => {
  const { card, update } = view();
  update({ panes: [pane("100")] });
  focused.length = 0;
  tap(card, { read: "s-1" });
  tap(card, { act: "back" });
  assert.deepEqual(focused, ['[data-act="back"]', '[data-read="s-1"]']);
});

test("an idle row with a PR whose state is unread says so, in the list and the reader, and no other does", () => {
  const { card, update, html } = view(), pr = { repo: "example-org/docs", number: 7 };
  const withPrs = (prs, verdict) => { const p = pane("100", "%4", verdict); p.stale.prs = prs; update({ panes: [p] }); return html(); };
  const why = /Can't tell: no state from GitHub yet for 1 pull request\./;
  assert.match(withPrs([pr, { ...pr, number: 8, state: "MERGED" }]), why);
  tap(card, { read: "s-1" });
  assert.match(html(), why);
  tap(card, { act: "back" });
  for (const quiet of [withPrs([]), withPrs([{ ...pr, state: "OPEN" }]), withPrs([pr], "done")]) assert.doesNotMatch(quiet, /Can't tell/);
  update({ stopped: [{ ...gone, verdict: null, prs: [pr] }] }); // never judged or looked up again: no "yet"
  tap(card, { tab: "stopped" });
  assert.match(html(), /Reading list/);
  assert.doesNotMatch(html(), /Can't tell/);
});
