// What the Pull requests view says in few words (web/m/prs.js).
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const inline = (code) => `data:text/javascript,${encodeURIComponent(code)}`;
const read = (name) => readFileSync(new URL(`../web/${name}`, import.meta.url), "utf8").replace('"/m/pane-model.js"', '"data:text/javascript,export const esc = (s) => String(s).replaceAll(`<`, `%26lt;`);"');
const entry = inline(read("m/pr-entry.js"));
const { span, footprint, chips, diffLines, total, setupPrEntries, outstanding, issues } = await import(entry);
const { find, SORTS, stale, within, bySession, later, task } = await import(inline(read("m/prs.js").replace('"/m/pr-entry.js"', JSON.stringify(entry))));
const { askPrs } = await import("../web/pr-links.js");
const { sendIntent } = await import("../web/m/pane-model.js");

test("the folded line counts what it holds, finished work first", () => {
  const prs = ["wait", "ready", "notlive", "fix", "ready", "wait"].map((state) => ({ state }));
  assert.equal(within(prs), "2 ready, 1 not live, 3 in progress");
  assert.equal(within([{ state: "call" }]), "1 your call");
});

test("the footprint says where in words, and a wait in one unit", () => {
  assert.equal(footprint({ files: 1, areas: ["web"] }), "1 file in web");
  assert.equal(footprint({ files: 140, areas: ["web", "docs", "tests", "a", "b"] }), "140 files in web, docs, tests, 2 more");
  assert.deepEqual([20, 600, 7200, 259200].map(span), ["1 min", "10 min", "2 h", "3 d"]);
});

test("a line counts every kind of change, so one of docs alone is not nothing", () => {
  assert.deepEqual(total({ code: [10, 2], tests: [5, 0], docs: [1, 1], unread: [900, 0] }), [16, 3]);
  assert.deepEqual([total({ docs: [152, 51] }), total({ unread: [4, 4] }), total({})], [[152, 51], [4, 4], null]);
});

test("the line shows only what there is to weigh", () => {
  const lines = [["Complexity", "higher"], ["Irreversible", "yes"], ["LLM", "mixed"], ["Performance", "mixed"]].map(([name, word]) => ({ name, word }));
  assert.deepEqual(chips({ impact: { lines }, flags: ["Prompt changed"] }), ["More complex", "Can't be undone", "Prompt changed"]);
  assert.deepEqual(chips({ impact: null, flags: [] }), []);
  assert.deepEqual(chips({ impact: null, flags: [], approved: { ana: false, bo: true, cy: null } }), ["Approved by ana", "bo approved an earlier version", "cy approved, version unchecked"]);
});

test("a diff is text, and says what it leaves out", () => {
  const html = diffLines({ lines: ["@@ -1 +1 @@", "-<b>a", "+b"], more: 7 });
  assert.match(html, /<span class="diff-del">-&lt;b>a<\/span><span class="diff-add">\+b<\/span>/);
  assert.match(html, /7 more lines/);
  assert.match(diffLines({ lines: [], more: 0 }), /No lines to show/);
});

test("a repository that can't be fetched is named once, with when it last was", () => {
  const now = Date.now() / 1000, prs = [["o/pond", now - 10800], ["o/pond", now - 10800], ["o/shed", 0], ["o/shop", null], ["o/old"]].map(([repo, stale]) => ({ repo, stale }));
  assert.equal(stale(prs), "Lines may be old. Can't update from GitHub: o/pond (last 3 h ago), o/shed (last time unknown).");
  assert.equal(stale(prs.slice(3)), "");
});

test("a search is by number, or by words in what the line says", () => {
  const prs = [[682, "Drop 82 lines"], [820, "Scratch publish"], [82, "Old one"]].map(([number, title]) => ({ number, title, repo: "example-org/shop-api", url: `https://github.com/example-org/shop-api/pull/${number}` }));
  const found = (query) => find(prs, query, (p) => p.number === 820 ? "hosted pages" : "").map((p) => p.number);
  assert.deepEqual(found("82"), [82, 820]);
  assert.deepEqual(found("#820"), [820]);
  assert.deepEqual(found(prs[0].url), [682]);
  assert.deepEqual(found(" PUBLISH hosted "), [820]);
  assert.deepEqual(found("nothing"), []);
  assert.deepEqual(found(" "), [682, 820, 82]);
});

test("the list is ordered by what was touched, waited or is to be read, not by number", () => {
  const prs = [[5, 10, { code: [1, 1], tests: [50, 0] }], [93, 30, { code: [9, 9] }], [7, 20, {}]].map(([number, since, size]) => ({ number, since, size }));
  const order = (key) => prs.toSorted(SORTS[key][1]).map((p) => p.number);
  assert.deepEqual([order("latest"), order("waiting"), order("smallest")], [[93, 7, 5], [5, 7, 93], [93, 5, 7]]);
});

test("picks to merge are grouped by the session each goes to, those with none open last", () => {
  const prs = [[1, "a"], [2, null], [3, "b"], [4, "a"]].map(([number, to]) => ({ number, to }));
  assert.deepEqual(bySession(prs, (p) => p.to).map(([to, list]) => [to, list.map((p) => p.number)]), [["a", [1, 4]], ["b", [3]], [null, [2]]]);
});

test("a question is about the PR it links and those it names by number", () => {
  const prs = [41, 413, 414].map((number) => ({ repo: "example-org/shop-api", number })), href = (n) => `https://github.com/example-org/shop-api/pull/${n}`;
  const about = (question, links = []) => askPrs({ prs, question, links }).map((l) => l.href);
  assert.deepEqual(about({ prompt: "Merge #413 and #414?" }), [href(413), href(414)]); // not #41
  assert.deepEqual(about({ prompt: "Merge it?", link: href(41) }, [{ href: href(41), text: "PR" }]), [href(41)]);
  assert.deepEqual(about({ prompt: "Approve #41 and #413, then merge #414", link: href(414) }, [{ href: href(414), text: "PR" }]), [href(414), href(41), href(413)]); // the linked one first
  assert.deepEqual(about({ prompt: "Which colour?" }), []);
});

test("a paint's PR links are asked 64 at a time, the most GET /api/prs takes", async () => {
  globalThis.document ??= { hidden: false, addEventListener() {} };
  const asked = [], { at } = setupPrEntries({ request: async (url) => { asked.push(new URL(url, "http://x").searchParams.getAll("of").length); return { prs: [], complete: true }; }, repaint() {} });
  for (let n = 1; n <= 130; n++) at(`https://github.com/example-org/shop-api/pull/${n}`);
  await new Promise((done) => setTimeout(done, 10));
  assert.deepEqual(asked, [64, 64, 2]);
});

test("a pane's PR row shows its lines once a failed ask is asked again on its own, and a lookup that keeps failing backs off", async (t) => {
  globalThis.document ??= { hidden: false, addEventListener() {} };
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1798000000000 });
  const link = "https://github.com/example-org/shop-api/pull/7", node = { classList: { add() {} }, querySelectorAll: () => [], querySelector: () => null };
  const pr = { repo: "example-org/shop-api", number: 7, url: link, title: "Retry a payment", state: "wait", size: { code: [12, 3], tests: [40, 0] }, flags: [], shots: [], files: 2, changed: [], areas: [] };
  const tick = async (ms) => { t.mock.timers.tick(ms); await new Promise(setImmediate); }; // and let its asks settle
  // A pane whose asks fail `failing` times; its repaint reads the row again, as the app's does.
  const pane = (failing, refused = () => { throw new Error("timed out"); }) => {
    const seen = { waits: [], asked: [], markup: "", shown: undefined, also: [] };
    const entries = setupPrEntries({ html: (_, said) => { seen.markup = said; }, text() {},
      repaint: () => { seen.shown = entries.at(link); seen.also.forEach(entries.at); if (seen.shown) entries.paint(node, seen.shown, "list"); },
      request: async (url, __, wait) => { seen.waits.push(wait); seen.asked.push(new URL(url, "http://x").searchParams.getAll("of").map((l) => l.split("/").pop()).join()); if (failing-- > 0) return refused(); return { prs: [pr], states: { wait: "In progress" }, complete: true }; } });
    entries.at(link);
    return { entries, seen };
  };
  const slow = pane(1);
  await tick(0);
  assert.equal(slow.seen.shown, null); // a slow machine's answer timed out: a plain row for now
  await tick(5000 - 1); slow.entries.at(link); await tick(0);
  assert.equal(slow.seen.waits.length, 1);
  await tick(1); await tick(0); // the scheduled repaint asks again by itself
  assert.equal(slow.seen.shown, pr);
  assert.match(slow.seen.markup, /pr-all"><b class="pr-add">\+52<\/b> <b class="pr-del">−3<\/b>/);
  assert.ok(slow.seen.waits.every((w) => w > 8000)); // longer than an ordinary request's wait
  slow.entries.paint(node, { ...pr, size: {} }, "list");
  assert.doesNotMatch(slow.seen.markup, /pr-add|pr-del/);
  const down = pane(Infinity);
  await tick(0); await tick(5000);
  assert.equal(down.seen.waits.length, 2); // one fast retry, then once a minute
  await tick(60000 - 1); down.entries.at(link); await tick(0);
  assert.equal(down.seen.waits.length, 2);
  down.seen.also = ["https://github.com/example-org/shop-api/pull/8"]; // asked first in the same ask
  await tick(1); await tick(0); // the repaint due a minute on asks by itself
  assert.equal(down.seen.waits.length, 3);
  await tick(5000); await tick(0); // #8's quick retry
  await tick(55000); await tick(0); // and #7's a minute on, though #8's came between
  assert.deepEqual(down.seen.asked, ["7", "7", "7,8", "8", "7"]);
  const gathering = pane(1, () => ({ prs: [], states: {}, complete: false })); // an answer still being gathered
  await tick(0); await tick(5000); await tick(0);
  assert.equal(gathering.seen.shown, pr);
  let calls = 0;
  const late = pane(2, () => { if (!calls++) throw new Error("timed out"); return { prs: [], states: {}, complete: false }; });
  await tick(0); await tick(5000); await tick(0);
  assert.equal(late.seen.shown, null); // still its clone's lines while the rest is gathered
  for (const complete of [false, true]) { // a failure the server reports, on a first read or a later one, backs off the same
    const unread = pane(Infinity, () => ({ prs: [], states: {}, complete, failed: "the pull requests can't be read" }));
    await tick(0);
    assert.equal(unread.seen.shown, null); // its clone's lines meanwhile
    for (let i = 0; i < 4; i++) await tick(5000);
    assert.equal(unread.seen.waits.length, 2);
    await tick(45000); await tick(0);
    assert.equal(unread.seen.waits.length, 3, complete);
  }
});

test("a slow answer within the ask's wait is drawn without asking again, the clone's lines meanwhile", async (t) => {
  globalThis.document ??= { hidden: false, addEventListener() {} };
  t.mock.timers.enable({ apis: ["setTimeout", "Date"], now: 1798000000000 });
  const link = "https://github.com/example-org/shop-api/pull/7", pr = { url: link, size: { code: [1, 0] } };
  let asks = 0, shown;
  const entries = setupPrEntries({ repaint: () => { shown = entries.at(link); }, request: (_, __, wait) => { asks++; // answers at 15s, or times out at its wait
    return new Promise((done, fail) => { setTimeout(() => (wait > 15000 ? done({ prs: [pr], states: {}, complete: true }) : fail(new Error("timed out"))), Math.min(wait ?? 8000, 15000)); }); } });
  const tick = async (ms) => { t.mock.timers.tick(ms); await new Promise(setImmediate); };
  entries.at(link); await tick(0); await tick(8000);
  assert.equal(shown, null); // past the usual wait: the clone's lines
  await tick(7000);
  assert.deepEqual([shown, asks], [pr, 1]);
});

test("an answer to an ask made before a forget doesn't overwrite the newer one", async () => {
  globalThis.document ??= { hidden: false, addEventListener() {} };
  const link = "https://github.com/example-org/shop-api/pull/7", pending = [];
  const pr = (state) => ({ repo: "example-org/shop-api", number: 7, url: link, title: "Retry a payment", state, size: { code: [1, 0] } });
  const entries = setupPrEntries({ repaint() {}, request: () => new Promise((done) => pending.push(done)) });
  const settle = () => new Promise((done) => setTimeout(done, 10));
  const answer = (i, state) => { pending[i]({ prs: [pr(state)], states: {}, complete: true }); return settle(); };
  entries.at(link); await settle();
  entries.forget(); // a merge sent, and the old answer comes before anything asks again
  await answer(0, "ready");
  assert.equal(entries.at(link), undefined); await settle();
  await answer(1, "merging");
  assert.equal(entries.at(link).state, "merging");
  entries.forget(); entries.at(link); await settle(); // and one that comes after the newer answer
  entries.forget(); entries.at(link); await settle();
  await answer(3, "merging"); await answer(2, "ready");
  assert.equal(entries.at(link).state, "merging");
});

test("a Later reads the simple times people type, and anything else as the next 10pm", () => {
  const now = new Date(2026, 11, 24, 15, 0), at = (said) => new Date(later(said, now) * 1000), hm = (d) => [d.getDate(), d.getHours(), d.getMinutes()];
  assert.deepEqual(hm(at("tonight")), [24, 22, 0]);
  assert.deepEqual(hm(at("whenever it's quiet")), [24, 22, 0]);
  assert.deepEqual(hm(at("after 10:30pm")), [24, 22, 30]);
  assert.deepEqual(hm(at("9am")), [25, 9, 0]); // passed today: tomorrow's
  assert.deepEqual(hm(at("tomorrow")), [25, 9, 0]);
  assert.deepEqual(hm(at("Saturday")), [26, 9, 0]); // the 24th is a Thursday
  assert.equal(later("in 3h", now), now / 1000 + 3 * 3600);
  assert.equal(later("in 2 days", now), now / 1000 + 2 * 86400);
  for (const vague of ["in 1.5h", "after release 2", "25:00", "in 3 months", "10:30:45", "0pm", "10:30p", "10:30 p", "10:30 pmish", "10:30 pm on", "tomorrow at 9am on friday", "Monday at 9am on Thursday", "tonight at 9am on Friday", "tonight, tomorrow at 9am", "Thursday/Friday at 9am"]) assert.deepEqual(hm(at(vague)), [24, 22, 0], vague);
  assert.deepEqual(hm(at("22:15")), [24, 22, 15]);
  assert.deepEqual(hm(at("saturday at 10 pm")), [26, 22, 0]);
  assert.deepEqual(hm(at("tomorrow, at 9am.")), [25, 9, 0]);
  assert.deepEqual(hm(at("this Thursday at 10pm")), [24, 22, 0]); // today, still ahead
  assert.deepEqual(hm(at("next Thursday at 10pm")), [31, 22, 0]);
  assert.deepEqual(hm(at("Thursday at 9am")), [31, 9, 0]); // passed today
});

test("a Later on another day keeps its time over today's clock change", () => {
  const was = process.env.TZ;
  process.env.TZ = "America/New_York";
  try {
    const now = new Date(2026, 2, 8, 11, 0); // 2:30am was skipped this morning
    for (const [said, day] of [["tomorrow at 2:30am", 9], ["2:30am", 9], ["Tuesday at 2:30am", 10]]) assert.equal(later(said, now), new Date(2026, 2, day, 2, 30) / 1000, said);
  } finally { if (was === undefined) delete process.env.TZ; else process.env.TZ = was; }
});

test("a hold's task fixes the PR", () => {
  const p = { url: "https://github.com/example-org/shop/pull/7", number: 7 };
  assert.match(task(p, "too big"), /^The user held .*#7\): too big\. Fix it, push, rerun qs-review\.$/);
  assert.match(task(p, "risky", 1798000000), /left unmerged until .*: risky\.$/);
});

test("a hold's task is one line the app may send, however long the reason; a page may not", () => {
  const p = { url: "https://github.com/example-org/shop/pull/7", number: 7 }, panes = [{ pane_id: "%1", tool: "claude" }, { pane_id: "%2", tool: null }];
  const send = (text, pane, most) => sendIntent({ intent: "send", pane, text }, panes, most);
  for (const until of [null, 1798000000]) {
    const text = task(p, `Split it.\nThen${" again".repeat(330)}`, until);
    assert.match(text, /Split it\. Then again/);
    assert.equal(send(text, "%1", 4000)?.text, text);
    assert.equal(send(text, "%1"), null);
  }
  assert.equal(send("hi", "%2", 4000), null); // still never to a shell
});

test("what is outstanding before a merge: open threads, the latest findings by level, and commits no review saw", () => {
  const finding = (level) => ({ level, title: "t", text: "", path: "a.py", url: "u" });
  const pr = { state: "fix", why: "4 unresolved threads", threads: 4, review: { qs: { behind: 2, fix: true, findings: ["P2", "P2", "P1", "P3"].map(finding) }, copilot: { behind: 1 } } };
  assert.deepEqual(issues(pr, { fix: "Needs a fix" }), ["4 unresolved threads", // its why, said once
    "qs-review found 3 to fix (1 P1, 2 P2), but hasn't seen the last 2 commits"]); // Copilot's lag counts only where qs-review doesn't run
  assert.equal(outstanding(pr).at(-2)[1], "Copilot reviewed, but hasn't seen the latest commit");
  const clean = { state: "ready", why: "reviewed and clean", threads: 0, review: { qs: { behind: 0, fix: false, findings: [] }, copilot: null } };
  assert.deepEqual(issues(clean), []);
  assert.deepEqual(outstanding(clean).map(([, said]) => said), ["ready: reviewed and clean", "No unresolved threads", "qs-review clean on the latest commit", "CI: not in the export"]);
  assert.deepEqual(issues({ ...clean, threads: null, review: { qs: null, copilot: { behind: null } } }), ["Over 100 review threads; can't tell if all are resolved", "Copilot reviewed, on a commit unknown here"]);
  assert.deepEqual(issues({ ...pr, state: "fix", why: "conflicts with main" }, { fix: "Needs a fix" }).slice(0, 2), ["Needs a fix: conflicts with main", "4 unresolved threads"]);
  assert.deepEqual(issues({ ...clean, state: "fix", why: "4 unresolved threads", threads: 4, changes: ["ana"], review: { qs: { behind: 0, fix: true, findings: [] }, copilot: null } }),
    ["4 unresolved threads", "Changes requested by ana", "qs-review's latest round isn't clean on the latest commit"]); // a blocker the why leaves out, and a round that can't be read
  assert.equal(outstanding({ state: "wait" }), null); // nothing known of it: no list
});
