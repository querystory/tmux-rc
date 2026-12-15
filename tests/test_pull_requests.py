"""GET /api/prs: each open PR's state and next move, the session that touched it last, and how
little of GitHub a refresh reads. Every PR here is invented."""
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import agent_history, pr_titles, pull_requests, server
from openbus.pr_titles import PRTitles, facts, unanswered

REPO = "example-org/garden"
PERSON, APP = {"__typename": "User", "login": "ana"}, {"__typename": "Bot", "login": "ci-app"}
ME = {"__typename": "User", "login": "me"}
COPILOT = {"__typename": "Bot", "login": pr_titles.COPILOT}


def review(state, author=PERSON, body="", of="c1"):
    return {"author": author, "state": state, "submittedAt": "2026-06-02T00:00:00Z", "body": body,
            "commit": {"oid": of}}


ROUND = review("COMMENTED", ME, f"{pr_titles.QS_REVIEW}\n### round 1")


def thread(opener=COPILOT, last=None, comments=1, resolved=False):
    return {"isResolved": resolved,
            "opener": {"totalCount": comments, "nodes": [{"author": opener}]},
            "last": {"nodes": [{"author": last or opener}]}}


def node(number=1, ci="SUCCESS", threads=(), reviews=(ROUND,), asked=(), failed=(),
         commits=("c1",), **over):
    return {"number": number, "title": f"Bed {number}", "state": "OPEN", "isDraft": False,
            "body": "", "url": f"https://github.com/{REPO}/pull/{number}", "viewerDidAuthor": True,
            "headRefName": f"bed-{number}", "baseRefName": "main", "mergedAt": None,
            "createdAt": "2026-06-01T00:00:00Z", "updatedAt": f"2026-06-03T00:00:{number:02}Z",
            "isInMergeQueue": False, "headRefOid": commits[-1], "changedFiles": 2,
            "repository": {"nameWithOwner": REPO}, "author": ME,
            "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": None,
            "files": {"nodes": [{"path": "beds/plan.py", "additions": 5, "deletions": 2},
                                {"path": "tests/test_plan.py", "additions": 2, "deletions": 0}]},
            "reviewRequests": {"nodes": [{"requestedReviewer": a} for a in asked]},
            "reviews": {"nodes": list(reviews)},
            "reviewThreads": {"totalCount": len(threads), "nodes": list(threads)[-100:]},
            "older": {"nodes": list(threads)[:100]},
            "recent": {"nodes": [{"commit": {"oid": oid, "parents": {
                "totalCount": 2 if oid.startswith("merge") else 1}}} for oid in commits]},
            "commits": {"nodes": [{"commit": {
                "committedDate": "2026-06-01T00:00:00Z",
                "statusCheckRollup": ci and {"state": ci, "contexts": {"nodes": [
                    {"name": n, "conclusion": "FAILURE"} for n in failed]}}}}]}, **over}


def read(pr):
    """A PR's facts with its threads read, as PRTitles keeps them."""
    return {**facts(pr), "open": unanswered(pr, pr["author"]["login"])}


REQUIRED = {"reviewDecision": "REVIEW_REQUIRED"}


@pytest.mark.parametrize(("pr", "state", "why", "group"), [
    (node(isDraft=True, ci="FAILURE"), "wait", "draft", "drafts"),
    (node(mergeable="CONFLICTING", ci="PENDING"), "fix", "conflicts with main", "fix"),
    (node(ci="FAILURE", failed=["unit", "lint", "e2e"]), "fix", "CI red: unit, lint", "fix"),
    (node(threads=[thread(), thread(PERSON)]), "fix", "findings: 1 from ana", "fix"),
    (node(threads=[thread(), thread()]), "fix", "findings: 2 from Copilot", "fix"),
    # qs-review may post as the author: a thread nobody answered still waits for an answer.
    (node(threads=[thread(ME)]), "fix", "findings: 1 from qs-review", "fix"),
    (node(reviews=[review("CHANGES_REQUESTED")], reviewDecision="CHANGES_REQUESTED"),
     "fix", "changes requested by ana", "fix"),
    (node(reviews=[review("CHANGES_REQUESTED")], asked=[PERSON], **REQUIRED),  # asked again
     "wait", "review by ana", "wait"),
    (node(ci="PENDING"), "wait", "CI running", "wait"),
    (node(asked=[COPILOT]), "wait", "Copilot reviewing", "wait"),
    (node(isInMergeQueue=True), "wait", "in the merge queue", "wait"),
    (node(mergeStateStatus="UNKNOWN"), "wait", "testing the merge", "wait"),
    (node(reviews=[review("APPROVED")], reviewDecision="APPROVED"),
     "ready", "approved by ana", "ready"),
    (node(reviews=[review("APPROVED")], reviewDecision="APPROVED", mergeStateStatus="BEHIND"),
     "ready", "behind main", "ready"),
    (node(reviews=[review("APPROVED")], reviewDecision="APPROVED", mergeStateStatus="BLOCKED"),
     "call", "a branch rule blocks", "call"),
    (node(), "ready", "no approval needed", "ready"),
    (node(threads=[thread(resolved=True)] * 130), "ready", "no approval needed", "ready"),
    (node(threads=[thread(last=ME, comments=2)]), "ready", "no approval needed", "ready"),
    (node(reviews=[ROUND, review("APPROVED")], **REQUIRED), "call", "approved by ana", "call"),
    (node(reviews=[ROUND, review("COMMENTED")], **REQUIRED), "call", "reviewed by ana", "call"),
    # Asking for a review is no decision: these buried the real ones.
    (node(**REQUIRED), "wait", "not sent for human review", "unsent"),
    (node(reviews=[]), "wait", "no review yet", "unsent"),
])
def test_a_prs_state_and_next_move(pr, state, why, group):
    got = pull_requests.status(read(pr))
    assert (got[0], got[3]) == (state, group) and why in got[1]


@pytest.mark.parametrize(("commits", "reviews", "state", "why"), [
    (["c0", "c1"], [ROUND], "ready", "reviewed and clean"),
    (["c1", "c2"], [ROUND], "wait", "new commits have not been reviewed"),
    (["c1", "c2"], [review("COMMENTED", COPILOT)], "wait", "new commits have not been reviewed"),
    (["c1", "c2"], [ROUND, review("COMMENTED", COPILOT, of="c2")], "ready", "reviewed and clean"),
    # A head that only merged main in has nothing new of the PR's own.
    (["c1", "merge1", "merge2"], [ROUND], "ready", "reviewed and clean"),
    (["c1", "c2", "merge1"], [ROUND], "wait", "new commits have not been reviewed"),
    # At its cap the loop ends with the last findings fixed and not read again, by design.
    (["c1", "c2"], [ROUND] * 3, "ready", "reviewed and clean"),
    (["c9"], [ROUND], "wait", "new commits have not been reviewed"),  # rewritten history
    (["c1"], [review("APPROVED")], "ready", "approved by ana"),
    (["c1", "c2"], [review("APPROVED")], "call", "approved by ana in an earlier round"),
])
def test_clean_means_the_commits_that_would_merge(commits, reviews, state, why):
    got = pull_requests.status(read(node(commits=commits, reviews=reviews)))
    assert got[0] == state and why in got[1]


def test_github_settles_an_approval_where_it_decides():
    approved = node(commits=["c1", "c2"], reviews=[review("APPROVED")], reviewDecision="APPROVED")
    assert pull_requests.status(read(approved))[0] == "ready"


def test_the_card_says_whose_review_is_of_an_older_commit():
    card = pull_requests._cells(read(node(commits=["c1", "c2"], reviews=[
        ROUND, review("COMMENTED", COPILOT, of="c2")])))
    assert card["copilot"] == "clean" and card["qs"] == "none" and card["stale"] == ["qs"]


BLOCK = """IMPACT
Complexity | higher | Two queues do one job. | src/a.py:4
Irreversible | none | - | -
LLM | costlier | One more call a refund. | src/b.py:9, src/c.py:2
Performance | none | - | -"""


def test_a_reviews_word_on_the_impact():
    said = {**ROUND, "body": f"{ROUND['body']}\n\n3 findings.\n\n{BLOCK}\n\n_footer_"}
    plain = review("COMMENTED", ME, ROUND["body"], of="c2")
    got = facts(node(commits=["c1", "c2"], reviews=[said, plain]))["impact"]
    assert got["older"] and [(x["name"], x["word"]) for x in got["lines"]] == [
        ("Complexity", "higher"), ("Irreversible", "none"), ("LLM", "costlier"),
        ("Performance", "none")]
    assert got["lines"][0]["why"] == "Two queues do one job." and got["lines"][1]["why"] == ""
    assert not facts(node(reviews=[said]))["impact"]["older"]
    assert facts(node())["impact"] is None
    stranger = {**said, "author": PERSON}  # anyone can write the marker
    assert facts(node(reviews=[stranger]))["impact"] is None
    assert facts(node(reviews=[stranger]))["rounds"] == 0


@pytest.mark.parametrize(("was", "now"), [
    ("| higher |", "| great |"), ("LLM |", "Model |"), ("\nPerformance | none | - | -", ""),
    ("| src/a.py:4", ""), ("IMPACT", "Impact")])
def test_an_inexact_impact_block_is_no_answer(was, now):
    assert pr_titles.impact(f"x\n{BLOCK}") and not pr_titles.impact(f"x\n{BLOCK}".replace(was, now))


def test_an_impacts_text_is_cut():
    long = pr_titles.impact(f"x\n{BLOCK}".replace("Two queues", "Two queues " * 99))
    assert len(long[0]["why"]) == 300


def test_a_stacked_pr_waits_for_the_one_under_it():
    """GitHub asks no approval to merge into a feature branch, so it would look ready."""
    assert pull_requests.status(read(node()), 7)[:2] == (
        "wait", "stacked on #7: that one merges first")
    assert pull_requests.status(read(node(threads=[thread()])), 7)[0] == "fix"


def test_a_persons_last_decisive_review_counts():
    later = [review("APPROVED"), review("COMMENTED"), review("APPROVED", APP)]
    assert facts(node(reviews=later))["people"] == {"ana": "APPROVED"}
    assert facts(node(reviews=[*later, review("DISMISSED")]))["people"] == {"ana": "DISMISSED"}


@pytest.mark.parametrize(("path", "kind"), [
    ("src/beds.py", "code"), ("src/latest.py", "code"), ("tests/plan.py", "tests"),
    ("web/app.test.js", "tests"), ("src/test_plan.py", "tests"), ("docs/a.html", "docs"),
    ("README.md", "docs"), ("src/plan_prompt.txt", "code"), ("uv.lock", "unread"),
    ("web/package-lock.json", "unread"), ("docs/img/bed.png", "unread"),
    ("api/beds_pb2.py", "unread")])
def test_a_changed_files_kind(path, kind):
    assert pr_titles.kind(path) == kind


def test_flags_are_what_the_files_prove():
    flags = pr_titles.flags
    assert flags(["src/Prompts/bed.txt", "uv.lock", ".github/workflows/ci.yml"]) == [
        "Prompt or model changed", "Dependencies changed", "Workflow changed"]
    # A manifest may change in any other way; a test of a prompt is none; nor is a path a cost.
    assert flags(["pyproject.toml", "package.json", "tests/test_prompt.py", "docs/prompts.md",
                  "migrations/001_drop.sql"]) == []


def test_size_is_by_kind_and_areas_by_lines():
    files = [("web/a.js", 5, 40), ("openbus/b.py", 3, 0), ("uv.lock", 900, 900), ("Makefile", 1, 0)]
    f = facts(node(files={"nodes": [{"path": p, "additions": a, "deletions": d}
                                    for p, a, d in files]}))
    assert f["size"] == {"code": [9, 40], "unread": [900, 900]}
    assert f["areas"] == ["the top folder", "web", "openbus"] and f["counted"] == 4


class GitHub:
    """Answers the open search from `prs`, two to a page, the merged one from `merged`, and a
    lookup by name from `named`."""

    def __init__(self, prs):
        self.prs, self.merged, self.reviews, self.named = prs, [], [], {}
        self.searched, self.looked_up = [], []
        self.remaining, self.down = 5000, False

    def __call__(self, args, *_):
        if self.down:
            return None
        fields = dict(a.split("=", 1) for a in args if "=" in a)
        if "q" not in fields:
            asked = [int(x.split(")")[0])
                     for x in fields["query"].split("pullRequest(number: ")[1:]]
            self.looked_up.append(("threads" if "opener" in fields["query"] else "status", asked))
            return json.dumps({"data": {f"p{i}": {"pullRequest": self.named.get(n)}
                                        for i, n in enumerate(asked)}})
        self.searched.append(fields["q"])
        at, prs = int(fields.get("after", 0)), self.prs
        if "is:merged" in fields["q"]:
            prs = self.merged
        if "review-requested" in fields["q"]:
            prs = self.reviews
        return json.dumps({"data": {
            "rateLimit": {"remaining": self.remaining, "limit": 5000},
            "search": {"nodes": prs[at:at + 2], "pageInfo": {
                "hasNextPage": at + 2 < len(prs), "endCursor": str(at + 2)}}}})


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
    monkeypatch.setattr(agent_history, "reconcile", lambda: None)
    yield w
    w.prs.close()


def test_a_sweep_reads_every_page_and_the_reads_between_only_what_changed(world):
    numbers, got = world.read()
    assert numbers == {1, 2, 3, 4, 5} and got["complete"]
    assert len(world.github.searched) == 5 and "is:open" in world.github.searched[0]
    world.github.prs = [node(2, state="MERGED", mergedAt="1970-01-01T02:47:00Z"), node(6)]
    numbers, got = world.read()
    assert numbers == {1, 3, 4, 5, 6}  # the merged one left, a new one came
    assert [p["number"] for p in got["landed"]] == [2]
    assert len(world.github.searched) == 7 and "updated:>=" in world.github.searched[5]
    assert not world.github.looked_up  # nothing was running
    world.read(after=5)
    assert len(world.github.searched) == 7  # too soon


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
    assert numbers == {1} and got["prs"][0]["ci"] == "green"
    world.read([(REPO, 9)])
    assert world.github.looked_up == [("status", [9]), ("status", [1, 9])]  # nothing left to ask


def test_threads_are_read_only_where_some_are_open_and_again_once_they_change(world):
    open_ = node(2, threads=[thread()])
    world.github.prs = [node(1), open_]
    world.github.named = {2: open_}
    got = world.read()[1]
    assert world.github.looked_up == [("threads", [2])]
    assert {p["number"]: p["open"]["bots"] for p in got["prs"]} == {1: {}, 2: {"Copilot": 1}}
    world.read()  # listed again, unchanged
    assert len(world.github.looked_up) == 1
    world.github.prs = [{**open_, "updatedAt": "2026-06-04T00:00:00Z"}]
    world.read()
    assert len(world.github.looked_up) == 2


def test_a_review_asked_of_the_user_is_theirs_to_give(world, monkeypatch):
    """Whatever else the PR waits for; it leaves once the request does."""
    monkeypatch.setattr(agent_history, "on_prs", lambda *_: {})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {})
    world.now = facts(node())["touched_at"]
    theirs = node(9, viewerDidAuthor=False, author=PERSON, ci="PENDING")
    world.github.reviews, world.github.named = [theirs], {9: theirs}
    def groups():
        got = world.read()[1]
        return {p["number"]: (p["group"], p["why"])
                for p in pull_requests.report(got, [], None)["prs"]}
    assert groups()[9] == ("reviews", "review asked by ana")
    world.github.reviews = []
    assert 9 not in groups()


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


def test_one_failed_page_is_asked_for_again(world, monkeypatch):
    answers, asked = world.github, []
    def flaky(args, *_):
        asked.append(args)
        return None if len(asked) == 2 else answers(args)
    monkeypatch.setattr(pr_titles, "run_gh", flaky)
    numbers, got = world.read()
    assert numbers == {1, 2, 3, 4, 5} and not got["failed"] and asked[1] == asked[2]


def test_a_low_rate_limit_slows_the_reads(world):
    world.github.remaining = 900
    world.read()
    world.read(after=100)
    assert len(world.github.searched) == 5  # the sweep's pages, and nothing since


def entry(root, sid, **meta):
    path = root / "index" / "claude" / f"{sid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = {"session_id": sid, "harness": "claude", "source": f"/x/{sid}.jsonl",
             "resume_argv": ["claude"], **meta}
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in lines.items())
                    + "---\n")


def at(hour):
    return f"2026-06-02T{hour:02}:00:00Z"


def test_a_pr_leads_to_the_session_that_touched_it_last(tmp_path, monkeypatch):
    """Through the real route: the newest of a push to its branch, a link to it and a pane
    working on it now, a subagent's counted as its parent's; then whoever opened it."""
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path))
    def url(n): return f"https://github.com/Example-Org/garden/pull/{n}"
    def links(**on): return {url(int(k[1:])): [at(a), at(b)] for k, (a, b) in on.items()}
    entry(tmp_path, "opener", title="Plan the beds", started=at(1), prs=[url(6)],
          pr_links=links(p1=(1, 2), p2=(1, 9), p4=(1, 2), p5=(1, 2)))
    entry(tmp_path, "pusher", pushes={"bed-1": [at(3), at(5)], "bed-2": [at(3), at(5)]})
    entry(tmp_path, "child", parent_session="pusher", pushes={"bed-3": [at(3), at(5)]})
    entry(tmp_path, "parked", source_missing=True, pr_links=links(p4=(3, 4)))
    entry(tmp_path, "root", pr_links=links(p5=(3, 8)))
    monkeypatch.setattr(agent_history, "get_many", agent_history.indexed)
    monkeypatch.setattr(server.live, "running_pane",
                        lambda e, _w: {"pusher": "%2"}.get(e["session_id"]))
    prs = {"prs": [read(node(n)) for n in range(1, 8)], "landed": [], "reviews": set(),
           "read_at": 1.0, "complete": True, "failed": False}
    work = [{"repo": REPO, "number": 2}]
    states = [{"pane_id": "%1", "last_activity_at": time.time(), "prs": work, "working_prs": work},
              {"pane_id": "%2"}]
    monkeypatch.setattr(server.app.state, "watcher",
                        SimpleNamespace(states=states, open_prs=lambda: prs), raising=False)
    rows = [{"key": "/r/garden/.git", "repo": "garden", "path": "/r/garden", "branch": "bed-5"},
            {"key": "/r/garden/.git", "repo": "garden", "path": "/r/wt", "branch": "bed-2"}]
    monkeypatch.setattr(server.app.state, "worktrees", SimpleNamespace(rows=rows), raising=False)
    got = server.get_prs()
    card = {p["number"]: p for p in got["prs"]}
    who = {n: p["session"] and (p["session"]["pane"], p["session"]["session_id"])
           for n, p in card.items()}
    assert who == {1: ("%2", "pusher"), 2: ("%1", None), 3: ("%2", "pusher"),
                   4: (None, "parked"), 7: None, 6: (None, "opener"),
                   # Every session started where bed-5 is checked out links it: no touch.
                   5: (None, "opener")}
    assert card[1]["opener"]["title"] == "Plan the beds" and card[6]["opener"] is None
    assert not card[4]["session"]["resumable"] and card[6]["session"]["resumable"]
    assert card[1]["touched_at"] > card[4]["touched_at"]
    again = server.get_prs(v=got["version"])  # unchanged: its state, without the list
    assert "prs" not in again and again["read_at"] == 1.0


def test_an_untouched_pr_is_parked_but_never_a_ready_one(monkeypatch):
    monkeypatch.setattr(agent_history, "on_prs", lambda *_: {})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {})
    fresh = "2026-07-01T00:00:00Z"
    newer = {"createdAt": fresh}
    prs = [node(1, **newer), node(2), node(3, isDraft=True), node(4, isDraft=True, **newer)]
    monkeypatch.setattr(pull_requests.time, "time", lambda: pr_titles._when(fresh) + 60)
    got = pull_requests.report({
        "prs": [read(p) for p in prs], "landed": [], "reviews": set(), "read_at": 1,
        "complete": True, "failed": False}, [], None)["prs"]
    # Ready first, the one that has waited longest at the top; the rest newest first.
    assert [(p["number"], p["group"]) for p in got] == [
        (2, "ready"), (1, "ready"), (4, "drafts"), (3, "parked")]


def test_resume_opens_the_session_or_says_why_not(monkeypatch):
    async def resume(sid, _watcher, _rec):
        return {"status": "opened", "pane_id": "%9"} if sid == "gone" else {
            "status": "rejected", "reason": "session directory is gone"}
    monkeypatch.setattr(server.live, "resume", resume)
    monkeypatch.setattr(server.app.state, "watcher", None, raising=False)
    client = TestClient(server.app, base_url="http://127.0.0.1")
    assert client.post("/api/prs/resume", json={"session_id": "gone"}).json()["pane_id"] == "%9"
    refused = client.post("/api/prs/resume", json={"session_id": "lost"})
    assert refused.status_code == 409 and refused.json()["detail"] == "session directory is gone"
