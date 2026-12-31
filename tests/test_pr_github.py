"""The Pull requests page with no export set: asked of GitHub through the user's gh
(openbus/pr_github.py), over the page's real routes and a real clone. gh itself is a fake here,
and everything it says is invented."""
import json
import re
from threading import Event, Thread

import pytest

from openbus import merge_nudge, pr_export, pr_github, pr_titles, server
from openbus.pr_github import FULL, LOOK, MISSING, SIGNED_OUT, GitHub
from openbus.pull_requests import facts, status
from tests.test_pull_requests import REPO, ROUND_TEXT, template, world  # noqa: F401 - fixtures

SAM, QS = {"__typename": "User", "login": "sam"}, {"__typename": "Bot", "login": "qs-review"}
KEY = (REPO, 1)


def pull(number, **over):
    return {"title": f"Bed {number}", "url": f"https://github.com/{REPO}/pull/{number}",
            "state": "OPEN", "isDraft": False, "createdAt": "2020-01-01T00:00:00Z",
            "updatedAt": "2020-01-02T00:00:00Z", "headRefOid": "", "headRefName": f"bed-{number}",
            "baseRefName": "main",
            "baseRepository": {"defaultBranchRef": {"name": "main"}}, "additions": 5,
            "deletions": 1, "reviewDecision": None, "author": SAM, "mergeable": "MERGEABLE",
            "asked": [], "wrote": "2020-01-02T00:00:00Z", "ci": "SUCCESS", "threads": [],
            "body": "", "reviews": [said(ROUND_TEXT)], "found": [], **over}


def said(body, who=QS, state="COMMENTED", at="2036-01-01T00:00:00Z", node="R1"):
    return {"id": node, "state": state, "submittedAt": at, "body": body, "author": who}


def paged(nodes, part):
    """A hundred of `nodes`, from where the query `part` asks."""
    at = int((re.search(r'after: "(\d+)"', part) or [0, 0])[1])
    return {"nodes": nodes and nodes[at:at + 100],
            "pageInfo": {"hasNextPage": len(nodes or []) > at + 100, "endCursor": str(at + 100)}}


class Fake:
    """gh, answering for `prs` as GitHub does, a hundred of a list to a page."""

    def __init__(self):
        self.prs, self.queries, self.signed_in = {}, [], True
        self.remaining, self.wrong, self.reply = 4000, {}, None

    def __call__(self, args, _timeout, _stopping=None):
        if args[:2] == ["auth", "token"]:
            return "invented\n" if self.signed_in else ""
        query = args[-1]
        self.queries.append(query)
        if self.reply is not None or not self.signed_in:
            return self.reply
        data, errors = {}, []
        data["rateLimit"] = {"remaining": self.remaining, "resetAt": "2030-01-01T00:00:00Z"}
        for name, part in re.findall(r"(p\d+): (.*?)(?= p\d+: | rateLimit )", query, re.DOTALL):
            if part.startswith("node("):
                body = {"comments": paged(self.prs[1]["found"], part)}
            else:
                number = int(re.search(r"number: (\d+)", part)[1])
                kind, path = self.wrong.get(number, (None, []))
                if kind:
                    errors.append({"type": kind, "path": [name, *path]})
                pr = self.prs.get(number)
                if pr is None:
                    body = {"pullRequest": None} if len(path) == 1 else None
                else:
                    body = {"pullRequest": self.whole(pr, part)}
            data[name] = body
        return json.dumps({"data": data, **({"errors": errors} if errors else {})})

    def whole(self, pr, part):
        return {**pr, "reviews": paged(pr["reviews"], part),
                "reviewThreads": paged([{"isResolved": r} for r in pr["threads"]], part),
                "reviewRequests": {"nodes": [{"requestedReviewer": a} for a in pr["asked"]]},
                "commits": {"nodes": [{"commit": {"committedDate": pr["wrote"],
                    "statusCheckRollup": pr["ci"] and {"state": pr["ci"]}}}]}}


@pytest.fixture
def gh(monkeypatch):
    fake = Fake()
    fake.now, fake.there = 1.8e9, True
    monkeypatch.setattr(pr_titles, "run_gh", fake)
    monkeypatch.setattr(pr_github, "run_gh", fake)
    monkeypatch.setattr(pr_github.shutil, "which", lambda _: "/bin/gh" if fake.there else None)
    monkeypatch.setattr(pr_github.time, "time", lambda: fake.now)
    return fake


@pytest.fixture
def page(world, gh, monkeypatch):  # noqa: F811 - the fixture
    """The daemon with no export set, as anyone's first run is."""
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "")
    monkeypatch.setattr(pr_export, "Export", lambda *_, **__: GitHub())
    world.start()
    world.gh = gh
    tip = world.git("rev-parse", "bed-1")
    gh.prs[1] = pull(1, headRefOid=getattr(tip, "stdout", tip).strip())
    world.pane(1)

    def again():
        world.board.export._due.clear()
        return world.look()[1]
    world.again = again
    return world


@pytest.mark.parametrize(("over", "state", "why"), [
    ({}, "ready", "reviewed and clean"),
    ({"ci": None}, "ready", "reviewed and clean"),
    ({"ci": "FAILURE"}, "fix", "a CI check failed"),
    ({"ci": "PENDING"}, "wait", "CI is still running"),
    ({"threads": [True] * 100 + [False]}, "fix", "1 unresolved thread"),
    ({"threads": [True] * 250}, "ready", "reviewed and clean"),
    ({"asked": [{"__typename": "Team"}]}, "wait", "review by a team"),
    ({"isDraft": True}, "wait", "draft"),
    ({"reviews": []}, "call", "CI passed, no review"),  # someone who works alone
    ({"reviews": [], "ci": None}, "call", "no review, no CI checks"),
    ({"reviews": [], "ci": "PENDING"}, "wait", "no review yet"),
    ({"reviews": [], "ci": "FAILURE"}, "fix", "a CI check failed"),
    ({"reviews": [], "ci": "NEW_WORD"}, "wait", "no review yet"),
    ({"reviews": [], "threads": [False]}, "fix", "1 unresolved thread"),
    ({"reviews": [], "isDraft": True}, "wait", "draft"),
    ({"reviews": [], "asked": [{"__typename": "User", "login": "ana"}]}, "wait", "review by ana"),
    ({"reviews": [], "reviewDecision": "REVIEW_REQUIRED"}, "wait", "no review yet"),
    ({"reviews": [], "headRefOid": "f" * 40}, "wait", "just pushed to"),
    ({"reviews": [said("", node=f"C{n}") for n in range(100)] + [said(
        ROUND_TEXT.replace("P1 0", "P1 1"))]}, "fix", "isn't clean"),
    ({"reviewDecision": "APPROVED", "reviews": [said("", {**SAM, "login": "ana"}, "APPROVED")]},
     "ready", "approved by ana"),
    ({"headRefOid": "f" * 40}, "wait", "just pushed to"),
    ({"headRefOid": "f" * 40, "reviewDecision": "APPROVED", "reviews": [
        said("", {**SAM, "login": "ana"}, "APPROVED")]}, "wait", "just pushed to"),
    ({"ci": "PENDING", "reviews": [said("", {**SAM, "login": "ana"}, at="2020-01-01T00:00:00Z")]},
     "wait", "CI is still running")])
def test_the_page_works_with_gh_alone(page, over, state, why):
    page.gh.prs[1].update(over)
    page.board.clones.stale = dict  # its remote reached
    card = page.look()[1]
    assert (card["title"], card["state"]) == ("Bed 1", state) and why in card["why"]
    assert card["pushed"] is ("headRefOid" in over)  # then no merge is offered
    if over.get("reviewDecision") == "APPROVED":  # nor is it said which commit was approved
        assert card["approved"] == {"ana": None if card["pushed"] else False}
    answer = page.client.get("/api/prs").json()
    assert answer["failed"] == "" and answer["read_at"] == page.gh.now


@pytest.mark.parametrize("unread", [
    [None], None, [{"body": "", "path": "", "url": ""}] * 100 + [None]])
def test_the_latest_rounds_findings_come_with_their_threads(page, unread):
    page.gh.prs[1] |= {"found": [*[{"body": "Agreed.", "path": "beds.py", "url": "v"}] * 100,
        {"body": "**[P2] Water the bed**\n\nIt dries.", "path": "beds.py", "url": "u"}]}
    assert page.look()[1]["review"]["qs"]["findings"] == [
        {"level": "P2", "title": "Water the bed", "text": "It dries.", "path": "beds.py",
         "url": "u"}]
    page.gh.prs[1] |= {"found": unread, "updatedAt": "2030-02-01T00:00:00Z", "ci": "FAILURE"}
    page.gh.prs[2] = pull(2, ci="FAILURE", reviews=[])
    page.pane(1, 2)
    page.gh.now += LOOK
    got = page.look()  # one finding GitHub can't give holds up that pull request alone
    assert [got[n]["ci"] for n in (1, 2)] == ["passed", "failed"]


@pytest.mark.parametrize(("there", "signed_in", "says"), [
    (False, False, MISSING), (True, False, SIGNED_OUT)])
def test_without_gh_the_page_says_the_command_that_fixes_it(page, there, signed_in, says):
    page.gh.there, page.gh.signed_in = there, signed_in
    card = page.look()[1]
    assert (card["title"], card["why"]) == (f"{REPO}#1", "not read from GitHub yet")
    assert page.client.get("/api/prs").json()["failed"] == says
    assert len(page.gh.queries) == 1 and "gh auth login" in says and "xport" not in says
    page.look()
    assert len(page.gh.queries) == 1  # not at every look
    page.gh.there = page.gh.signed_in = True
    page.gh.now += 61
    assert page.look()[1]["state"] == "ready"  # signed in since: no restart
    assert page.client.get("/api/prs").json()["failed"] == ""


def test_nothing_is_asked_or_said_where_no_pane_has_a_pull_request(page):
    page.gh.there, page.states[:] = False, []
    assert page.look() == {} and page.client.get("/api/prs").json()["failed"] == ""
    assert page.gh.queries == []


@pytest.mark.parametrize("reply", [
    '{"message": "API rate limit exceeded"}', '{"errors": [{"type": "RATE_LIMITED"}]}', "<html>"])
def test_a_failed_read_keeps_the_last_and_waits_longer_each_time(page, reply):
    assert page.look()[1]["state"] == "ready"
    read_at, page.gh.reply = page.gh.now, reply
    tries = []
    for _ in range(40):
        page.gh.now += LOOK
        asked = len(page.gh.queries)
        assert page.look()[1]["state"] == "ready"
        tries.append(len(page.gh.queries) > asked)
    answer = page.client.get("/api/prs").json()
    assert answer["read_at"] == read_at
    assert ("allowance" if reply != "<html>" else "didn't answer") in answer["failed"]
    assert tries[0] and sum(tries) < 9


def test_threads_not_read_to_the_end_are_never_taken_for_resolved(page, monkeypatch):
    page.gh.prs[1]["threads"] = [True] * 100 + [False]
    whole = page.gh.whole
    monkeypatch.setattr(page.gh, "whole", lambda pr, part: whole(pr, part) if "after" not in part
                        else page.gh.wrong.update({1: ("SERVICE_UNAVAILABLE", ["pullRequest"])}))
    card = page.look()[1]
    assert card["state"] == "wait" and card["why"] == "not read from GitHub yet"
    assert "1 of them" in page.client.get("/api/prs").json()["failed"]


def test_a_check_state_github_fails_to_give_or_of_another_commit_is_not_taken(page, monkeypatch):
    page.gh.prs[1]["ci"] = "FAILURE"
    assert page.look()[1]["state"] == "fix"
    page.gh.prs[1] |= {"ci": "SUCCESS", "updatedAt": "2020-01-03T00:00:00Z"}
    page.gh.wrong[1] = ("SERVICE_UNAVAILABLE", ["pullRequest", "commits", "nodes", 0, "commit",
                                                "statusCheckRollup"])
    assert page.again()["state"] == "fix"  # out for a moment: no login that may not read it
    page.gh.wrong, whole = {}, page.gh.whole
    monkeypatch.setattr(page.gh, "whole", lambda pr, part: whole(pr, part) | (
        {"headRefOid": "f" * 40} if "reviews(" in part else {}))  # pushed to between the two reads
    assert page.again()["state"] == "fix"
    monkeypatch.setattr(page.gh, "whole", whole)
    assert page.again()["state"] == "ready"


def test_reviews_are_read_again_only_when_it_changed_and_a_merged_one_never(page):
    page.look()
    assert len(page.gh.queries) == 3  # its state and threads, its reviews, the round's findings
    page.look()
    assert len(page.gh.queries) == 3  # within LOOK
    page.gh.prs[1]["threads"] = [False]  # no update, as far as GitHub promises
    page.gh.now += LOOK
    assert page.look()[1]["state"] == "fix" and len(page.gh.queries) == 4
    page.gh.prs[1] |= {"threads": [], "updatedAt": "2020-01-03T00:00:00Z", "reviews": []}
    page.gh.now += LOOK
    assert page.look()[1]["why"] == "CI passed, no review" and len(page.gh.queries) == 6
    page.gh.prs[1]["state"] = "MERGED"
    page.gh.now += LOOK
    assert page.look() == {}
    page.gh.now += 1e6
    page.look()
    assert len(page.gh.queries) == 7
    states, page.states = page.states, []
    page.board.export.look_up(set())
    page.states, page.gh.reply = states, "<html>"
    assert page.look() == {}  # listed again while GitHub is out of reach: still over
    assert len(page.gh.queries) == 7


def test_the_last_of_the_allowance_is_left_to_the_user(page):
    assert page.look()[1]["state"] == "ready"
    page.gh.prs[1]["updatedAt"] = "2020-01-03T00:00:00Z"
    asked, page.gh.remaining = len(page.gh.queries), 40
    for _ in range(9):
        page.gh.now += LOOK
        assert page.look()[1]["state"] == "ready"  # as last read whole
    assert page.client.get("/api/prs").json()["failed"] == FULL
    assert len(page.gh.queries) == asked + 1  # the reply that said so is the last
    page.gh.now, page.gh.remaining = 1.9e9, 4000  # past its reset
    page.look()
    assert page.client.get("/api/prs").json()["failed"] == ""


def test_a_number_that_is_none_goes_and_one_out_of_sight_says_so(page):
    page.gh.wrong = {4: ("NOT_FOUND", ["pullRequest"]), 5: ("NOT_FOUND", []),
                     1: ("FORBIDDEN", ["pullRequest", "commits", "nodes", 0, "commit",
                                       "statusCheckRollup"])}
    page.pane(4, 5)
    got = page.look()
    assert sorted(got) == [1, 5] and "can't see this repository" in got[5]["why"]
    assert (got[1]["state"], got[1]["ci"]) == ("ready", "unread")
    for n in (4, 5):  # an error that says neither leaves both as they were
        page.gh.wrong[n] = ("SERVICE_UNAVAILABLE", ["pullRequest"])
    page.again()
    got = page.look()
    assert sorted(got) == [1, 5] and "can't see this repository" in got[5]["why"]


def test_with_no_clone_github_says_what_git_would(gh):
    gh.prs[1] = pull(1, reviews=[], headRefOid="c9", wrote="2030-01-01T00:00:00Z")
    source = GitHub()
    source.look_up({KEY, (REPO, 2 ** 31)})  # one no query can carry
    assert source.ruled_out(REPO, 2 ** 31) and source.failed == ""
    f = facts(source.prs[KEY], None)
    assert (f["head"], *status(f)) == ("c9", "call", "CI passed, no review")
    assert f["since"] == pr_export.when("2030-01-01T00:00:00Z")
    for over, state in (({"mergeable": "CONFLICTING"}, "fix"), ({"baseRefName": "bed-2"}, "wait")):
        gh.prs[1].update(over)
        gh.now += LOOK
        source.look_up({KEY})
        assert status(facts(source.prs[KEY], None))[0] == state
        gh.prs[1] |= {"mergeable": "MERGEABLE"}


def test_a_nudge_weighs_what_its_own_look_found(page, monkeypatch):
    checked = []
    monkeypatch.setattr(server.app.state.nudge, "check", checked.append)
    assert page.look()[1]["state"] == "ready"
    page.gh.prs[1]["ci"], page.board._looked, page.gh.remaining = "FAILURE", 0.0, 40
    page.gh.now += LOOK
    server._nudge()
    assert [p["state"] for p in checked[0]["prs"]] == ["fix"]
    assert checked[0]["failed"] == ""  # whole, if the last before the allowance renews


def test_a_nudge_waiting_on_a_look_shutdown_cancels_lets_the_daemon_stop(page):
    busy = Event()
    page.board._pool.submit(busy.wait)  # the one worker, so the look stays queued
    page.board._looking = page.board._pool.submit(lambda: None)
    waiting = Thread(target=page.board.settle, daemon=True)
    waiting.start()
    page.board.close()
    waiting.join(5)
    busy.set()
    assert not waiting.is_alive()


def test_what_is_too_much_for_one_reply_is_asked_in_smaller_ones(gh):
    gh.prs = {n: pull(n) for n in range(1, 31)}
    answer, heavy = gh.whole, []

    def whole(pr, part):
        heavy.append(pr["title"])
        return answer(pr, part)
    gh.whole = whole
    real = Fake.__call__

    class Slow(Fake):
        def __call__(self, args, *a):
            return None if args[-1].count("pullRequest(") > 5 else real(gh, args, *a)
    slow = Slow()
    pr_titles.run_gh = slow  # monkeypatched by the fixture, put back with it
    source = GitHub()
    source.look_up({(REPO, n) for n in gh.prs})
    assert len(source.prs) == 30 and source.failed == ""


def test_the_users_own_draft_review_counts_for_nothing(gh):
    gh.prs[1] = pull(1, reviews=[said("", SAM, "PENDING", at=None),
                                 said("x", {"__typename": "Bot", "login": "other-app"}, node="R2")])
    source = GitHub()
    source.look_up({KEY})
    row = source.prs[KEY]
    assert [r["who"] for r in row["reviews"]] == ["other-app[bot]"]
    assert len(gh.queries) == 2  # no round, so no findings to ask for


def test_the_daemon_asks_gh_only_with_no_export_set(world, monkeypatch, gh):  # noqa: F811
    world.pane(1)
    assert world.look()[1]["state"] == "ready" and gh.queries == []
    assert GitHub.nudge > merge_nudge.EVERY == pr_export.Export.nudge
    assert isinstance(pr_github.source(), pr_export.Export)
    monkeypatch.delenv("TMUXRC_PR_EXPORT")
    assert isinstance(pr_github.source(), GitHub)
