"""GET /api/prs: whose turn each open PR is, the session it belongs to, and how little of
GitHub a refresh reads. Every PR here is invented."""
import json
from types import SimpleNamespace

import pytest

from openbus import agent_history, pr_titles, pull_requests, server
from openbus.pr_titles import PRTitles, facts

REPO = "example-org/garden"
PERSON, APP = {"__typename": "User", "login": "ana"}, {"__typename": "Bot", "login": "ci-app"}
COPILOT = {"__typename": "Bot", "login": pr_titles.COPILOT}
ROUND = {"author": COPILOT, "state": "COMMENTED", "submittedAt": "2026-06-02T00:00:00Z",
         "body": "Looks fine."}


def review(state, author=PERSON, day=2, body=""):
    return {"author": author, "state": state, "submittedAt": f"2026-06-0{day}T00:00:00Z",
            "body": body}


def node(number=1, ci="SUCCESS", unresolved=0, resolved=0, reviews=(ROUND,), **over):
    threads = [{"isResolved": True}] * resolved + [{"isResolved": False}] * unresolved
    return {"number": number, "title": f"Bed {number}", "state": "OPEN", "isDraft": False,
            "url": f"https://github.com/{REPO}/pull/{number}", "viewerDidAuthor": True,
            "headRefName": f"bed-{number}", "baseRefName": "main",
            "updatedAt": f"2026-06-03T00:00:{number:02}Z", "isInMergeQueue": False,
            "repository": {"nameWithOwner": REPO}, "author": {"login": "me"},
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": None,
            "reviewRequests": {"totalCount": 0}, "reviews": {"nodes": list(reviews)},
            "reviewThreads": {"totalCount": len(threads), "nodes": threads[-100:]},
            "older": {"nodes": threads[:100]},
            "commits": {"nodes": [{"commit": {
                "committedDate": "2026-06-01T00:00:00Z",
                "statusCheckRollup": ci and {"state": ci}}}]}, **over}


@pytest.mark.parametrize(("pr", "expected"), [
    (node(), ("you", "reviewed and green")),
    (node(reviews=[review("APPROVED")]), ("you", "approved and green")),
    (node(ci=None), ("you", "reviewed and green")),  # a repository without checks
    (node(mergeStateStatus="BLOCKED"), ("you", "a branch rule blocks the merge")),
    (node(reviews=[]), ("agent", "not reviewed yet")),
    (node(unresolved=1), ("agent", "1 unresolved thread")),
    (node(resolved=116), ("you", "reviewed and green")),  # more threads than a page
    (node(resolved=110, unresolved=3), ("agent", "3 unresolved threads")),
    (node(unresolved=230, ci="FAILURE"), ("agent", "checks failing, 230 unresolved threads")),
    (node(mergeable="CONFLICTING", ci="PENDING"), ("agent", "conflicts with its base")),
    (node(ci="PENDING"), ("ci", "checks running")),
    (node(mergeStateStatus="UNKNOWN"), ("ci", "GitHub is still testing the merge")),
    (node(isInMergeQueue=True), ("ci", "in the merge queue")),
    (node(reviewDecision="REVIEW_REQUIRED"), ("reviewer", "approval missing, nobody asked")),
    (node(reviewDecision="REVIEW_REQUIRED", reviewRequests={"totalCount": 1}),
     ("reviewer", "approval missing")),
    (node(reviewDecision="CHANGES_REQUESTED", reviews=[review("CHANGES_REQUESTED")]),
     ("agent", "changes requested by ana")),
    (node(reviewDecision="CHANGES_REQUESTED", reviews=[{
        **review("CHANGES_REQUESTED"), "submittedAt": "2026-05-30T00:00:00Z"}]),
     ("reviewer", "changes made, ana to look again")),
    # Held on purpose: whatever else is wrong with a draft, nobody owes it a move.
    (node(isDraft=True, ci="FAILURE", unresolved=2), ("none", "draft")),
])
def test_turn(pr, expected):
    assert pull_requests.turn(facts(pr)) == expected


def test_a_stacked_pr_waits_for_the_one_under_it(monkeypatch):
    monkeypatch.setattr(agent_history, "openers", lambda _urls: {})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {})
    def turns(*prs):
        got = pull_requests.report({"prs": [facts(p) for p in prs]}, [], None)["prs"]
        return {p["number"]: (p["turn"], p["reason"]) for p in got}
    stacked = node(2, baseRefName="bed-1")
    assert turns(node(1), stacked) == {1: ("you", "reviewed and green"),
                                       2: ("none", "waits for #1 to merge")}
    assert turns(stacked)[2][0] == "you"  # a release branch, or the one under it merged
    assert turns(node(1), node(2, baseRefName="bed-1", unresolved=1))[2][0] == "agent"


def test_only_a_persons_last_word_approves():
    reviews = [review("APPROVED"), review("CHANGES_REQUESTED", day=3), review("APPROVED", APP, 4)]
    assert not facts(node(reviews=reviews))["approved"]
    assert facts(node(reviews=[*reviews, review("APPROVED", day=5)]))["approved"]


def test_rounds_are_qs_reviews_and_copilots():
    mine = review("COMMENTED", {"__typename": "User", "login": "me"},
                  body=f"{pr_titles.QS_REVIEW}\n### round 1")
    reply = {**mine, "body": ""}
    assert facts(node(reviews=[mine, reply, reply, ROUND, review("COMMENTED", APP)]))["rounds"] == 2


class GitHub:
    """Answers the search from `prs` a page at a time, and a lookup by name from `named`."""

    def __init__(self, prs):
        self.prs, self.named, self.searched, self.looked_up = prs, {}, [], []
        self.remaining, self.down = 5000, False

    def __call__(self, args, *_):
        if self.down:
            return None
        fields = dict(a.split("=", 1) for a in args if "=" in a)
        if "q" not in fields:
            aliases = {f"p{i}": n for i, n in enumerate(sorted(self.named))}
            self.looked_up.append(fields["query"].count("pullRequest("))
            return json.dumps({"data": {a: {"pullRequest": self.named[n]}
                                        for a, n in aliases.items()}})
        self.searched.append(fields["q"])
        at = int(fields.get("after", 0))
        return json.dumps({"data": {
            "rateLimit": {"remaining": self.remaining, "limit": 5000},
            "search": {"nodes": self.prs[at:at + 2], "pageInfo": {
                "hasNextPage": at + 2 < len(self.prs), "endCursor": str(at + 2)}}}})


@pytest.fixture
def world(monkeypatch):
    """A PRTitles over a fake GitHub and clock; world.read(after=<seconds>) is one refresh."""
    class World:
        github, prs, now = GitHub([node(n) for n in range(1, 6)]), PRTitles(), 10_000.0

        def read(self, refs=(), after=30):
            self.now += after
            self.prs.open_prs(set(refs))
            if self.prs._reading:
                self.prs._reading.result()
            got = self.prs.open_prs(set(refs))
            return {p["number"] for p in got["prs"]}, got

    w = World()
    monkeypatch.setattr(pr_titles, "run_gh", w.github)
    monkeypatch.setattr(pr_titles.time, "time", lambda: w.now)
    yield w
    w.prs.close()


def test_a_sweep_reads_every_page_and_the_reads_between_only_what_changed(world):
    numbers, got = world.read()
    assert numbers == {1, 2, 3, 4, 5} and got["complete"]
    assert len(world.github.searched) == 3 and "is:open" in world.github.searched[0]
    world.github.prs = [node(2, state="MERGED"), node(6)]
    assert world.read()[0] == {1, 3, 4, 5, 6}  # the merged one left, a new one came
    assert len(world.github.searched) == 4 and "updated:>=" in world.github.searched[3]
    assert not world.github.looked_up  # nothing was running
    world.read(after=5)
    assert len(world.github.searched) == 4  # too soon


def test_a_sweep_drops_what_the_search_no_longer_lists(world):
    world.read()
    world.github.prs = [node(1)]
    assert world.read(after=1000)[0] == {1}


def test_running_checks_and_others_prs_are_read_again_by_name(world):
    world.github.prs = [node(1, ci="PENDING")]
    world.github.named = {9: node(9, viewerDidAuthor=False)}
    assert world.read([(REPO, 9)])[0] == {1, 9}  # a pane's PR that someone else opened
    world.github.prs = []  # checks finishing is no update the search would list
    world.github.named = {1: node(1), 9: node(9, viewerDidAuthor=False, state="CLOSED")}
    numbers, got = world.read([(REPO, 9)])
    assert numbers == {1} and got["prs"][0]["ci"] == "pass"
    world.read([(REPO, 9)])
    assert world.github.looked_up == [1, 2]  # nothing left to ask


def test_a_failure_keeps_the_last_good_values_and_their_time(world):
    good = world.read()[1]["read_at"]
    world.github.down = True
    numbers, got = world.read()
    assert numbers == {1, 2, 3, 4, 5} and got["failed"] and got["read_at"] == good
    world.github.down = False
    world.github.prs = [None]  # what GitHub sends for a PR past its limits
    assert world.read(after=61)[1]["failed"]
    world.github.prs = [node(1)]
    assert not world.read(after=61)[1]["failed"]


def test_a_low_rate_limit_slows_the_reads(world):
    world.github.remaining = 900
    world.read()
    world.read(after=100)
    assert len(world.github.searched) == 3  # the sweep's pages, and nothing since


def entry(root, sid, **meta):
    path = root / "index" / "claude" / f"{sid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = {"session_id": sid, "harness": "claude", "source": f"/x/{sid}.jsonl", **meta}
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in lines.items())
                    + "---\n")


def test_the_session_a_pr_belongs_to(tmp_path, monkeypatch):
    """Through the real route: a pane's association first, then the session that opened it,
    a subagent's counted as its parent's; an open one before an ended one."""
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    def url(n): return f"https://github.com/Example-Org/garden/pull/{n}"
    entry(tmp_path, "open", prs=[url(2), url(4)], last_active="2026-06-01T00:00:00Z")
    entry(tmp_path, "gone", title="Plan the beds", last_active="2026-06-02T00:00:00Z",
          prs=[url(4)])
    entry(tmp_path, "child", prs=[url(3)], parent_session="gone")
    entry(tmp_path, "moved-on")
    # `open` runs in %2; %1 now runs another conversation than the one tagged on its PR 5.
    monkeypatch.setattr(agent_history, "get_many", lambda ids: agent_history.indexed(ids))
    monkeypatch.setattr(server.live, "running_pane",
                        lambda e, _w: {"open": "%2"}.get(e["session_id"]))

    read = {"prs": [facts(node(n)) for n in range(1, 7)], "read_at": 1.0}
    states = [{"pane_id": "%1", "prs": [{"repo": REPO, "number": 1},
                                        {"repo": REPO, "number": 5, "session": "moved-on"}]},
              {"pane_id": "%2", "prs": []}]
    monkeypatch.setattr(server.app.state, "watcher",
                        SimpleNamespace(states=states, open_prs=lambda: read), raising=False)
    got = server.get_prs()
    assert [p["number"] for p in got["prs"]] == [6, 5, 4, 3, 2, 1] and got["read_at"] == 1.0
    link = {p["number"]: p["session"] for p in got["prs"]}
    assert {n: (s["state"], s.get("pane"), s.get("session_id")) for n, s in link.items()} == {
        1: ("live", "%1", None), 2: ("live", "%2", "open"), 3: ("ended", None, "gone"),
        4: ("live", "%2", "open"), 5: ("ended", None, "moved-on"), 6: ("unknown", None, None)}
    assert link[3]["title"] == "Plan the beds" and link[3]["via"] == "opened"
