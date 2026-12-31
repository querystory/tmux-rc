"""GET /api/prs: the pull requests that come from the panes, what each waits for, and the session
to go back to. Looked up in an export and in local git, never asked of GitHub. All invented."""
import csv
import json
import os
import shutil
import subprocess
import time
from functools import partial
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from openbus import (
    accounts,
    agent_history,
    explain,
    pr_export,
    pr_git,
    pr_lines,
    pull_requests,
    report,
    server,
    stale,
    tmux,
)
from openbus.pull_requests import Board, facts, place, status
from tests import helpers

REPO = "example-org/garden"
DAY = 86400
ROUND = {"who": "qs-review", "said": "COMMENTED", "at": 200.0, "round": True, "impact": None,
         "fix": False}


def review(said, who="ana", at=200.0):
    return {"who": who, "said": said, "at": at, "round": False}


def row(reviews=(ROUND,), **over):
    return {"title": "Bed 1", "state": "OPEN", "url": f"https://github.com/{REPO}/pull/1",
            "author": "sam", "draft": False, "base": "main", "opened_at": 50.0, "lines": [9, 2],
            "threads": 0, "asked": [], "decision": None, "reviews": list(reviews), "moved": None,
            **over}


def clone(wrote_at=100.0, **over):  # one commit of its own
    return {"head": "c1", "wrote_at": wrote_at, "own": [wrote_at], "size": {"code": [9, 2]},
            "files": [], "areas": ["beds"], "flags": [], "conflicts": False, "stacked": False,
            **over}


REQUIRED = {"decision": "REVIEW_REQUIRED"}


@pytest.mark.parametrize(("pr", "git", "state", "why"), [
    (row(draft=True), clone(), "wait", "draft"),
    (row(), clone(conflicts=True), "fix", "conflicts with main"),
    (row(conflicts=True), clone(), "fix", "conflicts with main"),  # GitHub has a newer base
    (row(stacked=True), clone(), "wait", "goes into main, which merges first"),
    (row(threads=3), clone(), "fix", "3 unresolved threads"),
    (row(reviews=[review("CHANGES_REQUESTED")]), clone(), "fix", "changes requested by ana"),
    (row(reviews=[review("CHANGES_REQUESTED")], asked=["ana"]), clone(), "wait", "review by ana"),
    (row(), clone(stacked=True), "wait", "goes into main, which merges first"),
    (row(reviews=[review("APPROVED")], decision="APPROVED"), clone(), "ready", "approved by ana"),
    (row(), clone(), "ready", "no approval needed"),
    # A round that found something, with no thread open on it: its count says so.
    (row(reviews=[{**ROUND, "fix": True}]), clone(), "fix", "latest review isn't clean"),
    (row(reviews=[{**ROUND, "fix": True}, {**ROUND, "at": 250.0}]), clone(),
     "ready", "no approval needed"),
    (row(reviews=[{**ROUND, "fix": True}, {**ROUND, "at": 250.0, "fix": pr_export.to_fix(
        f"<sub>Codex review, round 2: P0 0</sub>\n{pr_export.QS_REVIEW}")}]), clone(),
     "fix", "latest review isn't clean"),  # nor does one whose count can't be read
    # A review stands only for commits written before it, whatever GitHub still counts.
    (row(), clone(wrote_at=300.0), "wait", "new commits have not been reviewed"),
    (row(reviews=[review("APPROVED")]), clone(wrote_at=300.0), "call", "ana reviewed an earlier"),
    (row(reviews=[review("APPROVED")], decision="APPROVED"), clone(wrote_at=300.0),
     "call", "ana reviewed an earlier"),  # GitHub kept it past a push: the new head would merge
    (row(reviews=[review("APPROVED")], decision="APPROVED"), None,
     "call", "ana approved, version unchecked"),
    # Its history unread: no commits known, not none.
    (row(reviews=[review("APPROVED")], decision="APPROVED"), clone(wrote_at=None, own=None),
     "call", "ana approved, version unchecked"),
    # However many rounds it had: the newest commits are what would merge.
    (row(reviews=[ROUND] * 3), clone(wrote_at=300.0), "wait", "new commits have not been reviewed"),
    (row(), None, "wait", "commits can't be read here"),
    (row(), clone(wrote_at=None, own=None), "wait", "commits can't be read here"),
    # Too many threads to have been counted: no fault, and not clean either.
    (row(threads=None), clone(), "call", "can't tell if all are resolved"),
    (row(threads=None, draft=True), clone(), "wait", "draft"),
    (row(threads=None), clone(wrote_at=300.0), "wait", "new commits have not been reviewed"),
    (row(reviews=[review("COMMENTED")], **REQUIRED), clone(), "call", "ana reviewed an earlier"),
    (row(**REQUIRED), clone(), "wait", "not sent for human review"),
    (row(reviews=[]), clone(), "wait", "no review yet"),
    # Where qs-review runs, a Copilot review of commits its last round never saw isn't clean.
    (row(reviews=[ROUND, review("COMMENTED", pr_export.COPILOT, 400.0)]), clone(wrote_at=300.0),
     "wait", "new commits have not been reviewed"),
    # Anyone can write the marker: a stranger's round is none.
    (row(reviews=[{**ROUND, "who": "ana"}]), clone(), "call", "ana reviewed an earlier"),
])
def test_what_a_pr_waits_for(pr, git, state, why):
    got = status(facts(pr, git))
    assert got[0] == state and why in got[1]


def test_merge_shows_the_latest_findings_and_the_commits_no_review_saw():
    found = {"who": "qs-review", "at": 202.0, "level": "P2", "title": "Keep the bed watered",
             "text": "It dries out.", "path": "beds.py", "url": "https://example.org/r1"}
    pr = row(reviews=[{**ROUND, "fix": True}, review("COMMENTED", pr_export.COPILOT, 270.0)],
             findings=[found, {**found, "at": 100.0}, {**found, "who": "ana"}])
    shown = {k: found[k] for k in ("level", "title", "text", "path", "url")}
    assert facts(pr, clone(wrote_at=300.0, own=[300.0, 260.0, 150.0]))["review"] == {
        "qs": {"behind": 2, "fix": True, "findings": [shown]}, "copilot": {"behind": 1}}
    assert facts(row(reviews=[]), None)["review"] == {"qs": None, "copilot": None}
    assert facts(row(), None)["review"]["qs"]["behind"] is None  # no clone: unknown, not zero
    assert facts(row(), clone(wrote_at=None, own=None))["review"]["qs"]["behind"] is None
    alone = facts(row(reviews=[], tip="c9", ci="passed"), None)  # the head CI passed on
    assert (alone["head"], *status(alone)) == ("c9", "call", "CI passed, no review")


def test_the_page_lists_what_a_pane_works_on_and_the_user_can_decide():
    assert [place(s, on_pane=True) for s in pull_requests.STATES] == [
        "call", "ready", "more", "more", "more", "more"]
    assert {place(s, on_pane=False) for s in pull_requests.STATES} == {"more"}


# ---- the whole path, over real CSV files and real git


COLUMNS = {
    "github_prs.csv": [*(f"pr_{c}" for c in (
        "number", "url", "title", "state", "author", "created_at", "is_draft",
        "base_branch", "head_branch", "additions", "deletions", "review_thread_count",
        "resolved_thread_count", "requested_reviewers", "review_decision")), "repo_name"],
    "activity.csv": ["event_id", "repo_name", "parent_type", "parent_number", "event_type",
                     "actor", "event_at", "detail", "url", "text"]}


def exported(number, repo=REPO, **over):
    return {"repo_name": repo.split("/")[1], "pr_number": number,
            "pr_url": f"https://github.com/{repo}/pull/{number}", "pr_title": f"Bed {number}",
            "pr_state": "OPEN", "pr_author": "sam", "pr_created_at": "2020-01-01T00:00:00Z",
            "pr_is_draft": "False", "pr_base_branch": "main", "pr_head_branch": f"bed-{number}",
            "pr_additions": 5, "pr_deletions": 1, "pr_requested_reviewers": "[]", **over}


ROUND_TEXT = ("### Round 1: clean\n\n<sub>Codex review, round 1: P0 0, P1 0, P2 0</sub>\n"
              f"{pr_export.QS_REVIEW}")


def event(number, actor="qs-review", text=ROUND_TEXT, at="2036-01-01T00:00:00Z", **over):
    return {"repo_name": "garden", "parent_type": "pr", "parent_number": number,
            "event_type": "reviewed", "actor": actor, "event_at": at, "detail": "COMMENTED",
            "text": text, **over}


def _branch(copy, name, files, base="main"):
    """Push a branch: origin's copy of it is what the page reads."""
    helpers.git(copy, "checkout", "-q", "-B", name, base)
    for path, text in files.items():
        (copy / path).parent.mkdir(parents=True, exist_ok=True)
        (copy / path).write_text(text)
    helpers.git(copy, "add", "-A")
    helpers.git(copy, "commit", "-q", "--allow-empty", "-m", name)
    helpers.git(copy, "update-ref", f"refs/remotes/origin/{name}", "HEAD")
    if name.startswith("bed-"):  # bed-N is PR N's branch: GitHub's ref of it follows
        helpers.git(copy, "update-ref", f"{pr_lines.REFS}{name[4:]}/head", "HEAD")
    return helpers.git(copy, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """The clone every world starts from, built once: each test works on its own copy."""
    copy = tmp_path_factory.mktemp("clone")
    helpers.git(copy, "init", "-q", "-b", "main")
    helpers.git(copy, "config", "http.proxy", "http://127.0.0.1:9")  # no test reaches GitHub
    helpers.git(copy, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    helpers.git(copy, "commit", "-q", "--allow-empty", "-m", "first")
    _branch(copy, "main", {"beds/plan.py": "a\nb\nc\n"}, base="HEAD")
    helpers.git(copy, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    for n in (1, 2, 3):
        _branch(copy, f"bed-{n}", {"beds/plan.py": "a\nb\nc\n" + "d\n" * n,
                                   "tests/test_plan.py": "t\n"})
    helpers.git(copy, "checkout", "-q", "main")
    return copy


@pytest.fixture
def world(tmp_path, monkeypatch, template):
    """The real routes over an export, a clone and an index. Starting gh fails the test."""
    started = []
    real = subprocess.Popen.__init__

    def popen(self, args, *a, **k):
        started.append((args if isinstance(args, str) else args[0]).rpartition("/")[2])
        assert not started[-1].startswith("gh"), "the pull requests page asked GitHub"
        real(self, args, *a, **k)
    monkeypatch.setattr(subprocess.Popen, "__init__", popen)
    copy = tmp_path / "src" / "garden"
    shutil.copytree(template, copy, symlinks=True)
    git = partial(helpers.git, copy)

    class World:
        states, prs, events = [], [exported(n) for n in (1, 2, 3)], [event(n) for n in (1, 2, 3)]
        live, client = {}, TestClient(server.app, base_url="http://127.0.0.1")
        folder = tmp_path / "export"

        def branch(self, name, files, base="main"):
            return _branch(copy, name, files, base)

        def write(self):
            self.folder.mkdir(exist_ok=True)
            for name, rows in (("github_prs.csv", self.prs), ("activity.csv", self.events)):
                with (self.folder / name).open("w", newline="") as out:
                    w = csv.DictWriter(out, COLUMNS[name])
                    w.writeheader()
                    w.writerows(rows)

        def start(self):
            """The daemon starting, on this clone."""
            self.board = Board(tmp_path / "state" / "pr-tracked.json", copy,
                               pr_export.Export(tmp_path / "state" / "pr-export"))
            server.app.state.pr_board = self.board

        def look(self):
            self.board._looked = self.board._indexed = 0.0
            self.client.get("/api/prs")
            self.board._looking.result()
            return {p["number"]: p for p in self.client.get("/api/prs").json()["prs"]}

        def pane(self, *numbers, pane="%1", **over):
            self.states.append({"pane_id": pane, "prs": [
                {"repo": REPO, "number": n} for n in numbers], **over})

    w = World()
    w.states, w.live, w.git, w.copy, w.started = [], {}, git, copy, started
    w.write()
    monkeypatch.setenv("TMUXRC_PR_EXPORT", str(w.folder))
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "history"))
    monkeypatch.setattr(agent_history, "reconcile", lambda: None)
    monkeypatch.setattr(agent_history, "live", lambda: {"sessions": w.live})
    monkeypatch.setattr(tmux, "rows", lambda *_: [])
    monkeypatch.setattr(tmux, "running_pane", lambda run, _birth: run["tmux_pane"])
    monkeypatch.setattr(server.app.state, "pr_board", None, raising=False)
    monkeypatch.setattr(server.app.state, "watcher", w, raising=False)
    monkeypatch.setattr(server.app.state, "worktrees", SimpleNamespace(scanned=True, rows=[
        {"key": str(copy / ".git"), "repo": "garden", "path": str(copy), "branch": "main"}]),
        raising=False)
    w.start()
    yield w
    w.board.close()
    assert not [cmd for cmd in started if cmd.startswith("gh")]  # raised on a worker, unseen


def index(tmp_path, sid, **meta):
    path = tmp_path / "history" / "index" / "claude" / f"{sid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = {"session_id": sid, "harness": "claude", "source": f"/x/{sid}.jsonl",
             **meta}
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in lines.items())
                    + "---\n")


def link(number):
    return f"https://github.com/{REPO}/pull/{number}"


def test_the_panes_prs_are_there_at_once_then_filled_in(world):
    world.pane(1)
    world.board._pool.submit(time.sleep, 0.2)  # the look has yet to start
    (card,) = world.client.get("/api/prs").json()["prs"]
    assert (card["title"], card["state"]) == (f"{REPO}#1", "wait")
    card = world.look()[1]
    assert (card["title"], card["state"], card["group"]) == ("Bed 1", "ready", "ready")
    assert card["size"] == {"code": [1, 0], "tests": [1, 0]} and card["pane"] == "%1"


def test_a_round_cut_short_takes_it_out_of_ready(world):
    world.pane(1)
    world.events = [event(1, at="2036-01-01T00:00:00Z")]
    world.write()
    assert world.look()[1]["state"] == "ready"
    world.events.append(event(1, at="2036-01-03T00:00:00Z", text=(
        "### Codex review, round 2\n\n<sub>Codex review, round 2: P0 0, P1 0, P2 0\n"
        + pr_export.QS_REVIEW)))
    world.write()
    assert world.look()[1]["state"] == "fix"


def test_the_latest_rounds_findings_reach_the_page_with_their_threads(world):
    world.pane(1)
    world.events = [event(1, at="2036-01-01T00:00:00Z", text=(
        "<sub>Codex review, round 1: P0 0, P1 0, P2 1</sub>\n" + pr_export.QS_REVIEW)),
        event(1, at="2036-01-01T00:00:01Z", event_type="review_commented", detail="beds/plan.py",
              url=f"{link(1)}#discussion_r7", text="**[P2] Water the bed**\r\n\r\nIt dries.")]
    world.write()
    card = world.look()[1]
    assert card["state"] == "fix"
    assert card["review"]["qs"] == {"behind": 0, "fix": True, "findings": [
        {"level": "P2", "title": "Water the bed", "text": "It dries.", "path": "beds/plan.py",
         "url": f"{link(1)}#discussion_r7"}]}


@pytest.mark.parametrize("rest", ["", " once CI is green\n"])  # a note the user typed after it
def test_a_merge_sent_shows_merging_until_its_squash_is_on_the_base(world, rest):
    """No GitHub call: the export still says open, git says it landed."""
    world.pane(1, 2)
    assert world.look()[1]["state"] == "ready"
    world.board.merging(f"merge {link(1)}{rest}")
    world.board.merging(f"merge it, {link(2)}")  # no merge line: nothing is noted
    world.board.merging(f"merge {link(2)}{'9' * 5000}")  # a pasted mess sent: no error after
    got = world.look()
    assert (got[1]["state"], got[1]["group"], got[2]["state"]) == ("merging", "ready", "ready")
    world.git("merge", "-q", "--squash", "bed-1")
    world.git("commit", "-q", "-m", "Bed 1 (#1)")
    world.git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert sorted(world.look()) == [2]
    assert world.board.read(world.states, None)["merging"] == {}


def test_only_what_comes_from_the_panes_is_shown(world, tmp_path):
    """The export lists three open PRs; the third was opened by a session in no pane."""
    world.pane(1)
    world.live = {"opener": {"tmux_pane": "%2"}}
    world.states.append({"pane_id": "%2"})
    index(tmp_path, "gone", started="2019-01-01T00:00:00Z", prs=[link(3)])
    index(tmp_path, "opener", started="2019-01-02T00:00:00Z", prs=[link(2), link(3)])
    got = world.look()
    assert {n: p["group"] for n, p in got.items()} == {1: "ready", 2: "more"}
    assert got[2]["state"] == "ready"  # folded, and still said to be ready
    assert got[2]["pane"] == "%2"


def test_a_line_leads_to_who_opened_it_not_to_a_pane_that_lists_it(world, tmp_path):
    """Whoever surveys pull requests has them all on screen."""
    def who(): return tuple(world.look()[1][k] for k in ("pane", "session_id", "listed"))
    world.pane(1, pane="%9", cwd=str(world.copy))
    world.states[0]["prs"][0]["session"] = "survey"
    index(tmp_path, "survey", started="2021-01-01T00:00:00Z", prs=[link(1)])
    assert who() == ("%9", "survey", True)  # it began after the PR was opened
    index(tmp_path, "top", started="2018-01-01T00:00:00Z")
    index(tmp_path, "sub", started="2019-01-01T00:00:00Z", prs=[link(1)], parent_session="top")
    assert who() == (None, "top", False)  # ended: to be resumed, not swapped for the lister
    tree = tmp_path / "tree"
    world.git("worktree", "add", "-q", str(tree), "bed-1")
    server.app.state.worktrees.rows.append(
        {"key": str(world.copy / ".git"), "repo": "garden", "path": str(tree), "branch": "bed-1"})
    world.states += [{"pane_id": "%3", "cwd": str(tree), "tool": "shell"}]
    assert who()[0] is None  # a shell takes no message
    world.states += [{"pane_id": "%4", "cwd": str(tree / "beds"), "tool": "codex"}]
    assert who() == ("%4", "top", False)
    world.live = {"top": {"tmux_pane": "%2"}}
    world.states += [{"pane_id": "%2"}]
    assert who() == ("%4", "top", False)  # on its branch: at work on it since
    world.states[-2]["cwd"] = str(world.copy)
    assert who() == ("%2", "top", False)


def test_no_session_is_named_before_it_is_known_what_runs(world, monkeypatch):
    def fails(*_): raise subprocess.CalledProcessError(1, "tmux")
    world.pane(1)
    monkeypatch.setattr(tmux, "rows", fails)
    card = world.look()[1]
    assert (card["pane"], card["session_id"], card["listed"]) == (None, None, False)
    monkeypatch.setattr(tmux, "rows", lambda *_: [])
    assert world.look()[1]["pane"] == "%1"


def test_a_line_whose_opener_is_unknown_leads_to_the_pane_at_work_on_it(world):
    world.pane(1, pane="%1", last_activity_at=10)
    world.pane(1, pane="%2", last_activity_at=30)
    assert world.look()[1]["pane"] == "%2"  # the last to be active
    world.states[0]["working_prs"] = [{"repo": REPO, "number": 1}]
    assert world.look()[1]["pane"] == "%1"  # unless another is on it now


def test_a_tracked_pr_outlives_its_pane_and_the_daemon_until_it_ends(world):
    world.pane(1)
    world.states[0]["prs"][0]["session"] = "worker"
    world.look()
    world.states = []
    world.start()
    card = world.look()[1]
    assert (card["group"], card["pane"], card["session_id"]) == ("more", None, "worker")
    assert len(card["changed"]) == card["files"]  # opened, its files are still there to open
    world.prs[0]["pr_state"] = "MERGED"
    world.write()
    assert world.look() == {}
    world.prs[0]["pr_state"] = "OPEN"
    world.write()
    assert world.look() == {}  # forgotten: nothing here works on it


def test_one_the_export_does_not_have_shows_while_a_pane_has_it(world, monkeypatch, tmp_path):
    """Kept after its pane closes, unseen and unfetched, until the export lists it: also the
    first PR of a repository the export has nothing of yet, in a clone beside the other."""
    shed, fetched = "example-org/shed", []
    clone = tmp_path / "src" / "shed"
    clone.mkdir()
    helpers.git(clone, "init", "-q")
    helpers.git(clone, "remote", "add", "origin", f"https://github.com/{shed}.git")
    monkeypatch.setattr(pr_git, "fetch", lambda at, *refs: (fetched.append(at), True)[1])
    world.pane(8)
    world.states[0]["prs"].append({"repo": shed, "number": 1})
    card = world.look()[8]
    assert (card["title"], card["why"]) == (f"{REPO}#8", "not in the export yet")
    assert (card["review"], card["reviewers"]) == (None, [])  # nothing known of its reviews
    assert str(clone / ".git") in fetched  # found beside the other, and fetched while shown
    world.states, fetched[:] = [], []
    world.board.clones._fetched.clear()  # past the five minutes
    assert world.look() == {}
    assert fetched == []  # kept, but neither shown nor fetched
    world.prs += [exported(8), exported(1, repo=shed)]  # the export catches up
    world.write()
    listed = world.look()
    assert sorted(p["repo"] for p in listed.values()) == [REPO, shed]
    assert all(p["review"] and p["reviewers"] == [] for p in listed.values())  # read, and none yet
    assert str(clone / ".git") in fetched


def test_a_number_the_export_rules_out_for_the_panes_repository_is_not_shown(world):
    """#4 is below the newest the export has, so an issue. #2000 may follow many issues, and a
    link to it may be too new for the export, even where another repository is near it."""
    world.prs += [exported(3), exported(5), exported(2001, repo="example-org/orchard")]
    world.write()
    world.pane(4, 5, 8, 2000)
    world.states[0]["prs"][0]["session"] = "worker"
    assert sorted(world.look()) == [5, 8, 2000]
    world.board._complete, world.board._found = False, {}  # nor in a first look, once it is read
    world.states[0]["prs"].append({"repo": REPO, "number": 3})  # one named since: not yet asked
    named = world.client.get("/api/prs").json()["prs"]
    assert sorted(p["number"] for p in named) == [3, 5, 8, 2000]
    # Hidden, not forgotten while a pane lists it: an export read half written loses nothing.
    assert json.loads(world.board.store.read_text())[f"{REPO}#4"] == "worker"
    world.states = []
    assert list(world.look()) == [5]  # the export's own open one stays


def test_an_export_that_is_gone_keeps_the_last_and_a_lapsed_login_says_so(world, monkeypatch):
    world.pane(1)
    world.look()
    (world.folder / "activity.csv").unlink()
    (world.folder / "github_prs.csv").unlink()
    assert world.look()[1]["title"] == "Bed 1"
    assert world.client.get("/api/prs").json()["failed"] == "the export can't be read"
    # A bucket with a lapsed login: whether its copy from before is there to show, or not.
    monkeypatch.setattr(pr_export.Export, "failed", "the Google sign-in has expired")
    world.start()  # nothing read yet
    assert world.look()[1]["title"] == f"{REPO}#1"
    assert world.client.get("/api/prs").json()["failed"] == "the Google sign-in has expired"
    world.write()
    for _ in range(2):  # once read, and with the copy read before
        assert world.look()[1]["title"] == "Bed 1"
        assert world.client.get("/api/prs").json()["failed"] == "the Google sign-in has expired"


def test_a_list_is_never_dated_by_a_newer_export_than_it_came_from(world, monkeypatch):
    def written(at):
        world.write()
        for file in world.folder.iterdir():
            os.utime(file, (at, at))

    world.pane(1)
    written(1000)
    world.look()
    during, find = [], world.board.clones.find  # by then the export is read, the list yet to be
    monkeypatch.setattr(world.board.clones, "find", lambda *a: during.append(
        world.client.get("/api/prs").json()["read_at"]) or find(*a))
    written(2000)
    world.look()
    assert during[0] == 1000 and world.client.get("/api/prs").json()["read_at"] == 2000


def test_a_first_look_that_ends_during_a_read_leaves_it_incomplete_not_undated(world, monkeypatch):
    board = world.board

    def stale():  # read() asks between the date and the list: the look ends right then
        board._read_at, board._complete = 1000, True
        return {}
    monkeypatch.setattr(board.clones, "stale", stale)
    first, then = board.read([], None), board.read([], None)
    assert (first["read_at"], first["complete"]) == (None, False)
    assert (then["read_at"], then["complete"]) == (1000, True)


def test_the_export_is_read_again_only_when_it_changed(world, monkeypatch):
    reads, read = [], pr_export._read
    monkeypatch.setattr(pr_export, "_read", lambda *a: reads.append(1) or read(*a))
    world.pane(1)
    world.look()
    world.look()
    assert len(reads) == 1
    world.prs[0]["pr_title"] = "A longer bed"
    world.write()
    assert world.look()[1]["title"] == "A longer bed" and len(reads) == 2


def test_a_card_says_its_descriptions_opening_line(world, monkeypatch):
    world.pane(1, 2)
    assert world.look()[1]["summary"] == ""  # an export without the descriptions
    monkeypatch.setitem(COLUMNS, "github_prs.csv", [*COLUMNS["github_prs.csv"], "pr_body"])
    world.prs[0]["pr_body"] = ("## Why\n\nBeds water themselves now.\n\nMore.\n\n"
                               "### Decided without asking\n\n- Watered at dawn: it is cooler")
    world.write()
    cards = world.look()
    assert (cards[1]["summary"], cards[2]["summary"]) == ("Beds water themselves now.", "")
    assert (cards[1]["decided"], cards[2]["decided"]) == (["Watered at dawn: it is cooler"], [])


def test_ready_waits_to_be_live_only_where_open_work_is_merged_together(world):
    world.pane(1, 2)
    assert world.look()[1]["state"] == "ready"  # a checkout of plain main says nothing
    world.git("checkout", "-q", "-B", "integration", "main")
    world.git("merge", "-q", "--no-ff", "-m", "both", "bed-1")
    world.git("checkout", "-q", "--detach")  # as the deploy runs it
    world.start()
    got = world.look()
    assert (got[1]["state"], got[2]["state"], got[2]["group"]) == ("ready", "notlive", "more")
    assert got[1]["live"] > time.time() - 60 and (got[2]["live"], got[2]["older"]) == (0, 0)
    world.git("checkout", "-q", "main")  # what it moves to is not what runs
    assert world.look()[2]["state"] == "notlive"
    world.branch("bed-1", {"beds/new.py": "n\n"}, base="bed-1")  # a new head, the old one runs
    got = world.look()[1]
    assert (got["state"], got["live"], got["older"] > 0) == ("notlive", 0, True)


def test_a_description_shows_the_sections_its_repositorys_template_asks_for(world, monkeypatch):
    monkeypatch.setitem(COLUMNS, "github_prs.csv", [*COLUMNS["github_prs.csv"], "pr_body"])
    world.prs[0]["pr_body"] = "Beds water themselves.\n\n## How to test\n\nWater one bed."
    world.write()
    world.pane(1)
    assert world.look()[1]["fields"] == []  # no template: no fields
    world.branch("main", {".github/pull_request_template.md": "Say it.\n\n## How to test\n"})
    assert world.look()[1]["fields"] == [["How to test", "Water one bed."]]


def test_the_longest_wait_comes_first(world):
    world.pane(1, 2, 3)
    world.events = [event(1, at="2036-01-03T00:00:00Z"), event(2, at="2036-01-01T00:00:00Z"),
                    event(3, at="2036-01-02T00:00:00Z")]
    world.write()
    assert list(world.look()) == [2, 3, 1]


def test_nothing_on_this_path_starts_gh(world):
    """The world refuses gh in every test above; git, the index and tmux are all it starts."""
    world.pane(1)
    world.look()
    assert set(world.started) == {"git"}
    for module in (pull_requests, pr_export, pr_git):
        with open(module.__file__, encoding="utf-8") as source:
            text = source.read()
        assert '"gh"' not in text and "api.github.com" not in text and "pr_titles" not in text


def test_no_state_is_shown_before_the_clones_are_known(world):
    world.pane(1)
    server.app.state.worktrees.scanned = False  # the daemon just started
    first = world.client.get("/api/prs").json()
    assert not first["complete"] and world.board._looking is None
    server.app.state.worktrees.scanned = True
    assert world.look()[1]["state"] == "ready"


def test_a_pr_whose_clone_cannot_be_fetched_says_so(world):
    world.pane(1)
    assert world.look()[1]["stale"] == 0  # its remote is out of reach here, and always was
    world.board.clones._went.clear()
    assert world.client.get("/api/prs").json()["prs"][0]["stale"] is None


def test_the_rows_are_new_before_the_warning_goes(world, monkeypatch):
    world.pane(1)
    before, clones, seen = world.look()[1], world.board.clones, []
    note = clones._note

    def fetch(*_):
        world.branch("bed-1", {"beds/plan.py": "a\nb\nc\n" + "d\n" * 9})
        return True

    def noted(*args, **how):
        seen.append(world.client.get("/api/prs").json()["prs"][0])
        note(*args, **how)
    monkeypatch.setattr(pr_git, "fetch", fetch)
    monkeypatch.setattr(clones, "_note", noted)
    clones._fetched.clear()
    clones._retry.clear()
    after = world.look()[1]
    assert before["size"]["code"] == [1, 0] and after["size"]["code"] == [9, 0]
    assert [(p["size"]["code"], p["stale"]) for p in seen] == [([9, 0], 0)]
    assert after["stale"] is None


def test_a_clone_is_fetched_once_in_a_while_and_never_for_pull_refs(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(pr_git, "git", lambda _at, *args: "c\trefs/screenshots/pr-4\nc\trefs/x/pr-4"
                        if args[0] == "ls-remote" else None)
    monkeypatch.setattr(pr_git, "fetch", lambda _at, *refs: ran.append(refs) or True)
    clones = pr_git.Clones(tmp_path / "fetched.json")
    clones._at[REPO] = "/x/.git"
    list(clones.refresh({REPO: {4}}, Event()))
    list(clones.refresh({REPO: {4}}, Event()))
    (args,) = ran
    assert not any("refs/pull" in a for a in args)
    assert [a for a in args if a.startswith("+refs/screenshots")] == [  # that PR's, not everyone's
        "+refs/screenshots/pr-4:refs/screenshots/pr-4"]


def test_a_failed_screenshot_listing_is_tried_again_in_a_minute(monkeypatch, tmp_path):
    ran, now, listing = [], [1000.0], [None]  # the listing times out
    monkeypatch.setattr(pr_git, "git", lambda *_a: listing[0])
    monkeypatch.setattr(pr_git, "fetch", lambda _at, *refs: ran.append(refs) or True)
    monkeypatch.setattr(pr_git.time, "time", lambda: now[0])
    clones = pr_git.Clones(tmp_path / "fetched.json")
    clones._at[REPO] = "/x/.git"
    # Whether a merge is awaited when it fails or after (polling then each SOON) changes nothing.
    for before, after in ((frozenset(), frozenset({REPO})), (frozenset({REPO}), frozenset())):
        ran.clear()
        list(clones.refresh({REPO: {4}}, Event(), soon=before))
        assert clones.stale() == {REPO: 0}  # the page says so
        now[0] += pr_git.SOON - 1
        list(clones.refresh({REPO: {4}}, Event(), {REPO: {5}}, soon=after))  # a new PR waits too
        assert len(ran) == 1
        now[0] += 1
        list(clones.refresh({REPO: {4}}, Event(), {REPO: {5}}, soon=after))
        assert len(ran) == 2 and any("refs/pull/5/" in ref for ref in ran[-1])
        now[0] += pr_git.SOON
    listing[0] = ""  # it answers: the warning goes
    list(clones.refresh({REPO: {4}}, Event()))
    assert len(ran) == 3 and clones.stale() == {}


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


def test_what_a_review_and_ci_say_of_a_pr_is_on_its_line(world):
    impact = ("### Impact\n\n| | | Why | Where |\n|---|---|---|---|\n"
              "| Complexity | lower | One list. | plan.py:4 |\n| Irreversible | none | - | - |\n"
              "| LLM | none | - | - |\n| Performance | none | - | - |\n")
    world.events = [event(1, text=f"{impact}\n{ROUND_TEXT}")] + [
        event(n, "github-actions", event_type="commented",
              text=f"{pr_export.CI_SHOTS}\n| shot | changed |\n|---|---|\n{moved}")
        for n, moved in ((1, "| wide-beds | 4.00% |\n| gone | 2.00% |"), (2, ""))]
    for side in ("base", "head"):
        (world.copy / side).mkdir()
        Image.new("RGB", (300, 600), "white").save(world.copy / side / "wide-beds.png")
    world.git("add", "-A")
    world.git("commit", "-q", "-m", "shots")
    world.git("update-ref", "refs/screenshots/pr-1", "HEAD")
    world.git("reset", "-q", "--hard", "HEAD~1")
    world.write()
    world.pane(1, 2, 3)
    got = world.look()
    assert got[1]["impact"]["lines"][0] == {"name": "Complexity", "word": "lower",
                                            "why": "One list."}
    assert got[1]["impact"]["older"] is False and got[2]["impact"] is None
    assert got[1]["shots"] == [["wide-beds", ["base", "head"]]]
    # Two moved; CI ran and none did; CI said nothing.
    assert [got[n]["moved"] for n in (1, 2, 3)] == [2, 0, None]
    assert [path for path, *_ in got[1]["changed"]] == ["beds/plan.py", "tests/test_plan.py"]
    asked = {"repo": REPO, "number": 1, "side": "head", "name": "wide-beds"}
    assert world.client.get("/api/prs/shot", params=asked).headers["content-type"] == "image/webp"
    for other in ({"number": 2}, {"repo": "else/where"}, {"side": "../x"}):
        assert world.client.get("/api/prs/shot", params=asked | other).status_code == 404


def approved(card):  # each approver: whether a commit is dated after it, None when unknown
    return {r["login"]: r["older"] for r in card["reviewers"] if r["state"] == "APPROVED"}


def test_asked_again_a_reviewer_holds_the_state_and_their_change_request_still_stands(
        world, monkeypatch):
    world.prs = [exported(1, pr_requested_reviewers='["ana"]'),
                 exported(4, pr_requested_reviewers="null")]  # no ref of it in the clone
    world.events = [event(1), event(1, "ana", detail="CHANGES_REQUESTED", text="Not yet."),
                    event(1, "bo", detail="APPROVED", text=""),  # and cy's, before the commit
                    event(1, "cy", detail="APPROVED", text="", at="2000-01-01T00:00:00Z"),
                    event(4, "bo", detail="APPROVED", text="")]
    world.write()
    world.pane(1, 4)
    world.board.clones.stale = dict  # its remote reached
    card, unchecked = (got := world.look())[1], got[4]
    assert (card["state"], card["why"], card["changes"]) == ("wait", "review by ana", ["ana"])
    assert [(r["login"], r["state"], r["asked"]) for r in card["reviewers"]] == [  # GitHub's list,
        ("cy", "APPROVED", False), ("qs-review", "COMMENTED", False),  # bots too; asked again,
        ("ana", "CHANGES_REQUESTED", True), ("bo", "APPROVED", False)]  # her request still shows
    assert (approved(card), approved(unchecked)) == ({"bo": False, "cy": True}, {"bo": None})
    assert unchecked["why"] == "bo approved, version unchecked"  # as its tag says
    clones = world.board.clones
    clones.stale = lambda: {REPO: 0}  # out of reach: a push since may be missing from the clone
    assert approved(world.look()[1]) == {"bo": None, "cy": None}
    clones.stale = dict
    real = pr_git.git  # its history can't be read: cy's old approval is no more current for that
    for unread in ("log", "rev-list"):
        monkeypatch.setattr(pr_git, "git", lambda at, *a, unread=unread, **k:
                            None if a[0] == unread else real(at, *a, **k))
        clones._facts.clear()
        assert approved(world.look()[1]) == {"bo": None, "cy": None}
    monkeypatch.setattr(pr_git, "git",  # read again once it can be, a while on, and only it
                        lambda at, *a, **k: None if a[0] == "merge-tree" else real(at, *a, **k))
    assert approved(world.look()[1]) == {"bo": None, "cy": None}
    clones._measured = dict.fromkeys(clones._measured, 0.0)
    card = world.look()[1]
    assert (approved(card), card["conflicts"]) == ({"bo": False, "cy": True}, False)


def test_a_resolved_count_left_blank_is_not_none_resolved(world):
    world.prs = [exported(1, pr_review_thread_count=153, pr_resolved_thread_count=""),
                 exported(2, pr_review_thread_count=5, pr_resolved_thread_count=3),
                 exported(3, pr_review_thread_count=0, pr_resolved_thread_count="")]
    world.write()
    world.pane(1, 2, 3)
    got = world.look()
    assert [(got[n]["state"], got[n]["threads"]) for n in (1, 2, 3)] == [
        ("call", None), ("fix", 2), ("ready", 0)]


def test_a_changed_file_opens_and_nothing_else_does(world):
    world.pane(1)
    asked = {"repo": REPO, "number": 1, "at": world.look()[1]["at"], "path": "beds/plan.py"}
    def get(**over): return world.client.get("/api/prs/diff", params=asked | over)
    assert get().json()["lines"][-1] == "+d"
    for other in ({"number": 2}, {"repo": "else/where"}, {"path": "../../etc/hosts"},
                  {"path": "beds"}, {"path": "--output=x"}, {"at": "main...bed-1"}):
        # No PR here, no file of it, or commits no longer its own.
        assert get(**other).status_code == 404


def test_a_pane_asks_for_its_own_prs_without_a_look_each_time(world):
    world.pane(1, 2)
    world.look()
    looked, (card,) = world.board._looking, world.client.get(
        "/api/prs", params={"of": [link(1), link(99), "x"]}).json()["prs"]
    assert card["number"] == 1 and card["changed"]
    world.board._looked = time.time() - pull_requests.EVERY - 1
    world.client.get("/api/prs", params={"of": link(1)})
    assert world.board._looking is looked
    world.client.get("/api/prs")  # the page itself is due one
    assert world.board._looking is not looked


def test_activity_goes_to_the_repository_its_link_names(world):
    """Two owners' garden#1: the link says whose a review is, and one without a link is no one's."""
    other = "other-org/garden"
    world.prs = [exported(1), exported(1, repo=other)]
    world.events = [event(1, actor="ana", text="", detail="APPROVED",
                          url=f"https://github.com/{other}/pull/1#pullrequestreview-1"),
                    event(1, actor="bo", text="", detail="APPROVED")]
    world.write()
    got, _ = pr_export._read(world.folder, {(REPO, 1), (other, 1)})
    assert [r["who"] for r in got[other, 1]["reviews"]] == ["ana"]
    assert got[REPO, 1]["reviews"] == []
    assert pr_export._read(world.folder, {(REPO, 1)})[0][REPO, 1]["reviews"] == []  # untracked


def test_explain_reads_every_file_code_first_and_names_what_it_cuts(world, monkeypatch, tmp_path):
    """Explain (explain.py): the whole diff by file, code before docs before tests; a lock file,
    a binary file and a long test file's tail cut, and said so. Kept until what it reads changes."""
    monkeypatch.setattr(accounts, "store_path", lambda: tmp_path / "state/accounts.json")
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    stale._judged.cache_clear()
    monkeypatch.setitem(COLUMNS, "github_prs.csv", [*COLUMNS["github_prs.csv"], "pr_body"])
    world.prs[0]["pr_body"] = "Beds water themselves."
    world.write()
    world.branch("bed-1", {"beds/plan.py": "a\nb\nc\nwater\n", "docs/beds.md": "How.\n",
                           "art/logo.ico": "\0ico\0",
                           "tests/test_plan.py": "t\n" * 500, "poetry.lock": "pinned\n"})
    world.pane(1, 2)
    world.look()
    asked, answers = [], [{"what": "Beds water themselves.", "how": "`water` runs daily.",
                           "risks": 3}]
    def ask(_s, text, **how):
        asked.append((text, how["kind"]))
        if isinstance(answers[0], Exception):
            raise answers[0]
        return answers[0]
    monkeypatch.setattr(report.llm, "ask", ask)
    def get(n=1, at=None):
        at = at or (world.board.found(REPO, n) or {"at": ""})["at"]
        return world.client.post("/api/prs/explain", params={"repo": REPO, "number": n, "at": at})
    got = get().json()
    assert got == {"at": world.board.found(REPO, 1)["at"], "what": "Beds water themselves.",
                   "how": ["`water` runs daily."], "risks": [],
                   "trimmed": ["art/logo.ico", "tests/test_plan.py", "poetry.lock"]}
    text, kind = asked[0]
    assert kind == "explain" and "Beds water themselves." in text and "+water" in text
    order = [text.index(f"FILE {p}") for p in ("beds/plan.py", "docs/beds.md",
                                                "tests/test_plan.py", "poetry.lock")]
    assert order == sorted(order) and "poetry.lock (+1 -0): not shown" in text
    assert f"... {500 + 6 - explain.FIXTURE} more lines" in text
    assert get().json() == got and len(asked) == 1  # a second tap is free
    explain.build({**world.board.found(REPO, 1), "body": "Edited."})
    assert len(asked) == 2  # what it reads changed
    assert get(at="old...older").status_code == 409  # the page shows an older diff range
    monkeypatch.setenv("TMUXRC_NO_LLM", "1")
    assert get(2).status_code == 503
    monkeypatch.delenv("TMUXRC_NO_LLM")
    answers[0] = ValueError("the model's key has expired")
    assert "key has expired" in get(2).json()["detail"]  # the model's own reason
    for answers[0] in ({"how": []}, {"what": "Beds water.", "how": []}, {"what": " ", "how": "x"},
                       {"what": "Beds water.", "how": 5}, {"what": "Beds water.", "how": [None]},
                       {"what": {"a": 1}, "how": "x"}):  # nothing to show: not kept either
        assert get(2).status_code == 502
    answers[0] = {"what": "Beds water.", "how": "x"}
    assert get(2).status_code == 200 and get(99).status_code == 404
    swap = "diff --git a/run b/run\ndeleted file mode 120000\n@@ -1 +0,0 @@\n-go\n"
    monkeypatch.setattr(explain, "git", lambda *_a: swap + swap.replace("deleted", "new"))
    text, trimmed = explain.evidence({"clone": "", "at": "", "files": [["run", 1, 1]],
                                      "title": "Run", "body": "x" * (explain.ABOUT + 1)})
    assert text.count("diff --git") == 2 and trimmed == ["the description"]  # a type change
    stale._judged.cache_clear()
