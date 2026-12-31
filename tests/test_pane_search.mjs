import assert from "node:assert/strict";
import { test } from "node:test";
import { matchesSearch, matchesFilter, noteSessions, sessionOf, paneName, paneActivity } from "../web/m/pane-model.js";
import { paneLinks, linkGroups, askLink } from "../web/pr-links.js";

test("PR titles are primary, with the repository and number beneath", () => {
  const [link] = paneLinks({ prs: [{ repo: "querystory/tmux-rc", number: 245,
    title: "Track PR associations" }] });
  assert.equal(link.text, "Track PR associations");
  assert.equal(link.detail, "querystory/tmux-rc#245");
  assert.equal(link.href, "https://github.com/querystory/tmux-rc/pull/245");
});

const pane = {
  pane_id: "%7", session: "work", title: "Address review", activity: "idle",
  window_index: "2", tool: "codex", model: "GPT-6.1", prs: [{ repo: "example-org/example-app", number: 4955 }],
};

test("transient link metadata cannot spoof the destination host", () => {
  assert.deepEqual(paneLinks({ links: [{ href: "https://evil.example/", text: "Preview",
    detail: "github.com", extra: "untrusted" }] }),
  [{ href: "https://evil.example/", text: "Preview" }]);
});

test("tracked PRs stay tappable without a current-frame link and preserve other links", () => {
  const pr = { href: "https://github.com/example-org/example-app/pull/4955", text: "example-org/example-app#4955" }; // state unknown: no chip
  assert.deepEqual(paneLinks(pane), [pr]);
  const preview = { href: "https://example.com/preview", text: "Preview" };
  assert.deepEqual(paneLinks({ ...pane, prs: [...pane.prs, ...pane.prs], links: [
    { href: pr.href + "/", text: "Open PR" }, preview,
  ] }), [pr, preview]);
  const other = { repo: "other/example-app", number: 4955 };
  assert.equal(paneLinks({ prs: [...pane.prs, other] }).length, 2);
});

test("PR destinations reject malformed metadata and unsafe links", () => {
  assert.deepEqual(paneLinks(null), []);
  assert.deepEqual(paneLinks({ prs: "invalid", links: "invalid" }), []);
  assert.deepEqual(paneLinks({ prs: [null, {}, { repo: "../bad", number: 1 },
    { repo: "evil.test/@foo/bar", number: 1 }, { repo: "a/b", number: -1 },
    { repo: "a/b", number: "1" }, { repo: "a/b", number: Number.MAX_SAFE_INTEGER + 1 }],
    links: [null, {}, { href: "javascript:alert(1)" }] }), []);
});

test("transient links keep their own cap without hiding tracked PRs", () => {
  const prs = Array.from({ length: 8 }, (_, i) => ({ repo: "org/repo", number: i + 1 }));
  const links = [null, { href: "javascript:bad" },
    { href: "https://github.com/org/repo/pull/1" },
    ...Array.from({ length: 20 }, (_, i) => ({ href: `https://example.com/${i}` }))];
  const result = paneLinks({ prs, links });
  assert.equal(result.length, 11);
  assert.equal(result[7].href, "https://github.com/org/repo/pull/8");
  assert.equal(result[10].href, "https://example.com/2");
});

test("sidebar finds accumulated PRs after the number disappears from visible text", () => {
  for (const query of ["4955", "#4955", "PR 4955", "PR #4955", "example-app#4955",
    "example-app 4955", "example-app #4955", "example-app pr 4955", "EXAMPLE-ORG/EXAMPLE-APP#4955",
    "example-org/example-app PR #4955", "  example-app   PR 4955  ",
    "https://github.com/example-org/example-app/pull/4955"]) {
    assert.equal(matchesSearch(pane, query), true, query);
  }
  assert.equal(matchesSearch(pane, "4956"), false);
  assert.equal(matchesSearch({ ...pane, stale: { cwd: "/work/docs", verdict: { about: "Tidying links" } } }, "links docs"), true); // an old one, by folder and what it did
  assert.equal(matchesSearch({ ...pane, prs: [] }, "4955"), false);
});

test("all sessions for a PR remain searchable, including idle panes in All", () => {
  const other = { ...pane, pane_id: "%8", prs: [...pane.prs, { repo: "org/other", number: 42 }] };
  assert.deepEqual([pane, other].filter((p) => matchesFilter(p, []) && matchesSearch(p, "4955")), [pane, other]);
  assert.equal(matchesSearch(other, "other#42"), true);
  assert.equal(matchesSearch(pane, "other#42"), false);
});

test("existing text searches and panes without PR metadata still work", () => {
  for (const prs of [undefined, null, [], "invalid", [null, {}, { repo: 1, number: 2 }]]) {
    for (const query of ["", "address review", "work", "%7", "codex", "gpt-6.1", "Window 2"]) {
      assert.equal(matchesSearch({ ...pane, prs }, query), true, query);
    }
    assert.equal(matchesSearch({ ...pane, prs }, "4955"), false);
  }
});

test("a question's widget context is searchable, as the rows show it", () => {
  const asking = { ...pane, question: { prompt: "Do you want to proceed?", context: "Bash command — npm install react@20" } };
  assert.ok(matchesSearch(asking, "npm install"));
  const rows = { ...pane, question: { prompt: "Proceed?", context: "kill $(ss  -ltnp\n  | grep 4100)" } };
  assert.ok(matchesSearch(rows, "ss -ltnp | grep"));
  const named = { ...pane, question: { prompt: "Do 1 now?", items: ["1. Prune container images."] } };
  assert.ok(matchesSearch(named, "prune container images"));
});

test("one tmux session drops its name; two keep it", () => {
  const shell = { pane_id: "%4", session: "misc-0", label: "misc-0:4", window_index: "4" };
  const named = { ...shell, pane_id: "%2", label: "Resolve PR 38", window_index: "2" };
  noteSessions([shell, named]);
  assert.equal(sessionOf(shell), "");
  assert.equal(paneName(shell), "Window 4");
  assert.equal(paneName(named), "Resolve PR 38");
  noteSessions([shell, { ...named, session: "work" }]);
  assert.equal(sessionOf(shell), "misc-0");
  assert.equal(paneName(shell), "misc-0:4");
  noteSessions([]);
});

test("a question leads with the screen link the parser names as its own, and no other", () => {
  const login = { href: "https://accounts.example/device", text: "Sign-in approval" };
  const pr = { href: "https://github.com/example-org/example-app/pull/7", text: "#7" };
  const ask = (link) => ({ ...pane, question: { prompt: "Open the link, then paste the code here", link }, links: [pr, login] });
  assert.deepEqual(askLink(ask(login.href)), login);
  assert.deepEqual(askLink(ask(pr.href)), pr);
  assert.equal(askLink(ask(undefined)), null);  // names none: a PR merely mentioned never leads the card
  assert.equal(askLink({ ...ask("javascript:alert(1)"), links: [{ href: "javascript:alert(1)" }] }), null);
  assert.equal(askLink(ask("https://elsewhere.example/")), null);  // not among the screen's links
  const newer = [1, 2, 3].map((n) => ({ href: `https://docs.example/${n}`, seen: 2 }));
  assert.deepEqual(askLink({ ...ask(pr.href), links: [pr, ...newer] }), pr);  // though three newer ones fill Links
  assert.equal(askLink({ ...ask(pr.href), links: pr }), null);  // links not a list: none
});

test("a row falls back to the headline until a summary exists", () => {
  assert.equal(paneActivity({ headline: "Fixing the parser" }), "Fixing the parser");
  assert.equal(paneActivity({ headline: "h", session_summary: "s" }), "s");
  assert.equal(paneActivity({}), "");
});

test("a session's scratch pages stay in Links after their URL leaves the screen", () => {
  const page = { href: "https://deck.example/scratch/status/", text: "Status", detail: "Scratch" };
  assert.deepEqual(paneLinks({ links: [] }, [page]), [page]);
  assert.deepEqual(paneLinks({ links: [{ href: page.href, text: "status" }] }, [page]), [page]);
  const many = Array.from({ length: 64 }, (_, i) => ({ repo: "a/b", number: i + 1 }));
  assert.deepEqual(paneLinks({ prs: many }, [page]).at(-1), page); // its own cap, not the PRs'
});

test("Links group by kind: the screen's own first, then PRs and pages, each led by what the screen links", () => {
  const page = (n, pending = false) => ({ href: `https://deck.example/scratch/p${n}/`, text: `p${n}`, pending });
  const pages = [page(1), page(2, true), page(3), page(4, true)];
  const prs = [1, 2, 3].map((number) => ({ repo: "a/b", number, state: "OPEN", draft: number === 2 })), pr = (n) => `https://github.com/a/b/pull/${n}`;
  const links = linkGroups({ prs, links: [{ href: "https://screen.example/", text: "now" }] }, pages);
  assert.deepEqual(links.screen.map((l) => l.href), ["https://screen.example/"]);
  assert.deepEqual(links.pages.map((l) => l.text), ["p2", "p4", "p1", "p3"]); // In progress, then newest
  assert.deepEqual(links.prs.map((l) => l.href), [pr(3), pr(2), pr(1)]); // newest first
  assert.deepEqual(links.prs.map((l) => l.state), ["Open", "Draft", "Open"]);
  // A page or PR the screen links now leads its own kind, titled, and is not repeated.
  const shown = linkGroups({ prs, links: [{ href: pr(1), text: "raw" }, { href: pages[2].href }] }, pages);
  assert.deepEqual(shown.screen, []);
  assert.deepEqual(shown.prs.map((l) => l.href), [pr(1), pr(3), pr(2)]);
  assert.deepEqual(shown.pages.map((l) => l.text), ["p3", "p2", "p4", "p1"]);
});

test("A PR the latest read works on leads the PRs, a merged one marked so", () => {
  const prs = [{ repo: "example-org/example-app", number: 41, state: "MERGED" }, { repo: "example-org/example-app", number: 42 }];
  const links = linkGroups({ prs, working_prs: [{ repo: "Example-Org/example-app", number: 41 }] });
  assert.deepEqual(links.prs.map((l) => [l.detail || l.text, l.state]), [["example-org/example-app#41", "Merged"], ["example-org/example-app#42", undefined]]); // no state known: no chip
});

test("On screen leads with the link that showed last", () => {
  const links = [{ href: "https://old.example/", seen: 100 }, { href: "https://new.example/", seen: 200 }, { href: "https://plain.example/" }];
  assert.deepEqual(linkGroups({ links }).screen.map((l) => l.href), ["https://new.example/", "https://old.example/", "https://plain.example/"]);
});
