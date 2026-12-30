import assert from "node:assert/strict";
import { test } from "node:test";
import { FILTERS } from "../web/m/pane-model.js";
import { dropOneShots, formatHash, historyMode, linkDraft, parseHash, scratchUrl, scratchWhere } from "../web/m/url-state.js";

test("every addressable state round-trips", () => {
  for (const state of [
    { pane: "%12", view: "terminal", filter: ["attention"] },
    { pane: "%12", filter: ["working"], acct: ["claude-work"] },
    { filter: ["attention", "working", "blocked", "finished", "stale", "idle"], acct: ["claude-work", "claude-personal"] },
    { dashboard: true, acct: ["side-project"] },
    { pane: "%12", acct: ["claude-work"], q: "api fix & more" },
    { pane: "%3", view: "summary", filter: ["working"] },
    { dashboard: true, filter: ["finished"] },
    { dashboard: true, page: "usage" },
    { dashboard: true, page: "graph" },
    {},
  ]) {
    const hash = formatHash(state);
    assert.equal(formatHash(parseHash(hash)), hash);
  }
  assert.equal(formatHash({ pane: "%12", view: "terminal" }), "pane=%2512&view=terminal");
  assert.equal(formatHash({}), "");
  assert.equal(parseHash("#pane=%2512").pane, "%12");
});

test("unknown fields and bad values are ignored", () => {
  const state = parseHash("#from=push&pane=%254&filter=bogus&view=nope&x=1");
  assert.deepEqual(state, { pane: "%4", view: "summary", dashboard: false, page: null, filter: [], acct: [], agent: [], q: "", compose: false, open: null, draft: null });
  assert.equal(parseHash("#pane=%254&compose=1").compose, true);
  assert.equal(formatHash(parseHash("#pane=%254&from=push&compose=1")), "pane=%254");
  assert.equal(dropOneShots("#pane=%254&view=summary&compose=1&draft=hi&acct=a,b"), "pane=%254&view=summary&acct=a,b"); // a view stays as written
  assert.equal(dropOneShots("#pane=%254&%63ompose=1&%64raft=hi"), "pane=%254");
  // The viewer's page (app.js checks it with scratchUrl), a push's encoded link too, kept with
  // its query and fragment so the URL bar links it; Back from it is the gallery.
  assert.equal(parseHash("#view=scratch&open=%2Fscratch%2Fwip%2F").open, "/scratch/wip/");
  assert.equal(formatHash(parseHash("#view=scratch&open=%2Fscratch%2Fwip%2F")), "view=scratch&open=/scratch/wip/");
  assert.equal(parseHash("#" + formatHash({ dashboard: true, page: "scratch", open: "/scratch/.archive/a b/x.html?k=1&j=2#s" })).open, "/scratch/.archive/a b/x.html?k=1&j=2#s");
  assert.equal(formatHash({ dashboard: true, page: "usage", open: "/scratch/wip/" }), "view=usage");
  assert.equal(historyMode("#view=scratch", "#view=scratch&open=/scratch/wip/"), "push");
  assert.equal(historyMode("#view=scratch&open=%2Fscratch%2Fwip%2F", "#view=scratch&open=/scratch/wip/"), "replace");
  assert.equal(parseHash("").pane, null);
  assert.deepEqual(parseHash(undefined).filter, []);
});

test("the filters are comma lists: a union within each, old single values still parse", () => {
  assert.equal(formatHash({ filter: ["working", "finished"], acct: ["claude-work", "claude-personal"] }), "filter=working,finished&acct=claude-work,claude-personal");
  assert.deepEqual(parseHash("#filter=finished,working&acct=claude-work,claude-personal"), { ...parseHash(""), filter: ["working", "finished"], acct: ["claude-work", "claude-personal"] });
  assert.deepEqual(parseHash("#filter=working,bogus,working,").filter, ["working"]);
  // Every section the list can filter by survives the address bar.
  const all = { ...parseHash(""), filter: Object.keys(FILTERS) };
  assert.deepEqual(parseHash(`#${formatHash(all)}`).filter, all.filter);
  assert.deepEqual(parseHash("#filter=attention&acct=work"), { ...parseHash(""), filter: ["attention"], acct: ["work"] });
  assert.deepEqual(parseHash("#acct=work,work").acct, ["work"]);
  // A key with its own comma (or %) is one item, however the list is joined.
  const odd = { acct: ["team,west", "100%", "/x/.claude"] };
  assert.deepEqual(parseHash(formatHash(odd)).acct, odd.acct);
  assert.equal(formatHash({ acct: ["a", "b"] }), "acct=a,b");
  // An old single-value link, as URLSearchParams wrote it: its escaped comma is not a divider.
  assert.deepEqual(parseHash("#acct=team%2Cwest").acct, ["team,west"]);
  assert.deepEqual(parseHash("#acct=my+work&filter=running").acct, ["my work"]);
});

test("old filter names still land: running is Working, recent is Just finished", () => {
  assert.deepEqual(parseHash("#filter=running").filter, ["working"]);
  assert.deepEqual(parseHash("#filter=recent").filter, ["finished"]);
  assert.deepEqual(parseHash("#filter=recent,running,attention").filter, ["attention", "working", "finished"]);
  assert.equal(formatHash(parseHash("#filter=running,recent")), "filter=working,finished");
});

test("a pane hash without a view opens on the chosen tab; an explicit one wins", () => {
  assert.equal(parseHash("#pane=%251", "terminal").view, "terminal");
  assert.equal(parseHash("#pane=%251&view=terminal").view, "terminal");
  assert.equal(parseHash("#pane=%251&view=summary", "terminal").view, "summary");
  assert.equal(parseHash("#pane=%251").view, "summary");
});

test("a dashboard view only exists without a pane", () => {
  assert.equal(parseHash("#view=dashboard").dashboard, true);
  assert.equal(parseHash("#pane=%251&view=dashboard").dashboard, false);
  assert.equal(formatHash({ pane: "%1", dashboard: true }), "pane=%251");
  // A card's own view is a page of the dashboard, and a screen of its own for Back.
  assert.equal(parseHash("#view=heat").dashboard, true);
  assert.equal(parseHash("#view=usage").page, "usage");
  assert.equal(parseHash("#pane=%251&view=heat").page, null);
  assert.equal(historyMode("view=dashboard", "view=heat"), "push");
  assert.equal(historyMode("view=heat", "view=usage"), "push");
});

test("old desktop hashes still land", () => {
  assert.equal(parseHash("#/pane/%251").pane, "%1");
  assert.equal(parseHash("#/pane/%").pane, "%");
  assert.deepEqual(parseHash("#/list/waiting").filter, ["attention"]);
  assert.deepEqual(parseHash("#/list/running").filter, ["working"]);
  assert.deepEqual(parseHash("#/list/nonsense").filter, []);
});

test("the account filter rides along: in the URL only when set, and a change replaces", () => {
  assert.equal(formatHash({ filter: ["working"], acct: ["claude-work"] }), "filter=working&acct=claude-work");
  assert.equal(formatHash({ acct: [] }), "");
  assert.deepEqual(parseHash("#acct=work").acct, ["work"]);
  assert.deepEqual(parseHash("#acct=").acct, []);
  assert.equal(historyMode("filter=running", "filter=running&acct=claude-work"), "replace");
  assert.equal(historyMode("pane=%251&acct=work", "pane=%251"), "replace");
});

test("the agent filter rides along: a list, in the URL only when set, and a change replaces", () => {
  assert.equal(formatHash({ filter: ["working"], agent: ["claude", "codex"] }), "filter=working&agent=claude,codex");
  assert.equal(formatHash({ agent: [] }), "");
  assert.deepEqual(parseHash("#agent=codex,codex,shell").agent, ["codex", "shell"]);
  assert.equal(historyMode("view=dashboard", "view=dashboard&agent=claude"), "replace");
});

test("the search rides along too: trimmed, absent when blank, and a change replaces", () => {
  assert.equal(formatHash({ acct: ["claude-work"], q: " api " }), "acct=claude-work&q=api");
  assert.equal(formatHash({ q: "   " }), "");
  assert.equal(parseHash("#q=a%26b%20c").q, "a&b c");
  assert.equal(parseHash("#q=%20").q, "");
  assert.equal(historyMode("q=ap", "q=api"), "replace");
  assert.equal(historyMode("pane=%251&q=api", "pane=%251"), "replace");
});

test("history: screens push, in-place changes replace", () => {
  assert.equal(historyMode("", "pane=%251"), "push");
  assert.equal(historyMode("pane=%251", "pane=%252"), "push");
  assert.equal(historyMode("pane=%251", ""), "push");
  assert.equal(historyMode("", "view=dashboard"), "push");
  assert.equal(historyMode("pane=%251", "pane=%251&view=terminal"), "replace");
  assert.equal(historyMode("", "filter=running"), "replace");
  assert.equal(historyMode("filter=working", "filter=working,finished"), "replace");
  assert.equal(historyMode("#/pane/%251", "pane=%251"), "replace");
});

test("stillOnPane understands old-format hashes", async () => {
  const { stillOnPane } = await import("../web/m/pane-model.js");
  assert.equal(stillOnPane("#/pane/%251", "%1"), true);
  assert.equal(stillOnPane("#pane=%251", "%1"), true);
  assert.equal(stillOnPane("#pane=%252", "%1"), false);
  assert.equal(stillOnPane("", "%1"), false);
});

test("the gallery opens only a Scratch page on the app's own origin", () => {
  const base = "https://rc.example/m/#view=scratch";
  assert.equal(scratchUrl("https://rc.example/scratch/demo/", base), "https://rc.example/scratch/demo/");
  assert.equal(scratchUrl("/scratch/a/b.html?x=1#y", base), "https://rc.example/scratch/a/b.html?x=1#y");
  assert.equal(scratchUrl("/scratch/a/%2e./b/", base), "https://rc.example/scratch/b/");
  for (const href of ["https://evil.example/scratch/x/", "//evil.example/scratch/", "javascript:alert(1)", "data:text/html,x",
    "/m/", "/api/panes", "/scratch", "/scratch/../m/", "/scratch/%2e%2e/api/x", "/scratch\\..\\m/", "/scratch/..%2fm/", "/scratch/..%5Cm/",
    "/docs/mocks/x/", "", undefined, null, 1, { href: "/scratch/x/" }, "http://[bad"])
    assert.equal(scratchUrl(href, base), null, String(href));
  // A peer's scratch link is its page here, which the hub forwards (peers.py); no other site.
  const machines = [{ name: "rc" }, { name: "bad", scratch: "lab.example/scratch" }, { name: "lab", scratch: "https://lab.example/scratch/" }];
  assert.equal(scratchUrl("/scratch/x/", base, machines), "https://rc.example/scratch/x/"); // a bad address spoils no other link
  assert.equal(scratchUrl("/scratch/x/", base, [{ name: "lab", scratch: "https://rc.example/scratch/" }]), "https://rc.example/scratch/x/"); // ours stays ours
  assert.equal(scratchUrl("https://lab.example/scratch/notes/a.html#b", base, machines), "https://rc.example/scratch/.peer/lab/notes/a.html#b");
  assert.deepEqual(scratchWhere("/scratch/.peer/lab/.archive/notes/"), { machine: "lab", path: "/scratch/.archive/notes/" });
  assert.deepEqual(scratchWhere("/scratch/notes/"), { machine: "", path: "/scratch/notes/" });
  assert.equal(scratchWhere(new URL(scratchUrl("https://lab.example/scratch/x/", base, [{ name: "láb", scratch: "https://lab.example/scratch/" }])).pathname).machine, "láb");
  for (const href of ["https://lab.example/scratch", "/scratch/.peer//notes/", "https://lab.example/m/", "https://lab.example/scratch/..%2fm/", "https://evil.example/scratch/x/"])
    assert.equal(scratchUrl(href, base, machines), null, href);
});

test("a link's draft is read once, cut and cleaned, never written back", () => {
  assert.equal(parseHash("#pane=%2522&draft=merge%20%23534").draft, "merge #534");
  assert.equal(formatHash(parseHash("#pane=%2522&draft=merge%20%23534")), "pane=%2522");
  assert.equal(linkDraft("merge #1\r\n\u001b[2J\u202eok\u0000"), "merge #1   [2J ok");
  assert.equal([...linkDraft("é".repeat(600))].length, 500);
  for (const empty of [null, "", " \n\t "]) assert.equal(linkDraft(empty), null);
});
