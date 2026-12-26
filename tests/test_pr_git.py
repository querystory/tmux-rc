"""What local git says of a pull request (openbus/pr_git.py), over real repositories."""
import io
import os
import subprocess
import time
from threading import Event

import pytest
from PIL import Image

from openbus import pr_git, pr_lines
from openbus.pr_git import Clones, kind
from openbus.pr_lines import DIFF, WIDE, patch

REPO = "example-org/garden"


@pytest.mark.parametrize(("path", "is_"), [
    ("src/latest.py", "code"), ("tests/plan.py", "tests"), ("web/app.test.js", "tests"),
    ("src/test_plan.py", "tests"), ("docs/a.html", "docs"), ("README.md", "docs"),
    ("web/package-lock.json", "unread"), ("docs/img/bed.png", "unread")])
def test_a_changed_files_kind(path, is_):
    assert kind(path) == is_


@pytest.fixture
def clone(tmp_path):
    copy = tmp_path / "src" / "garden"
    copy.mkdir(parents=True)

    def git(*args, date="2026-01-01T00:00:00Z"):
        return subprocess.run(
            ["git", "-C", str(copy), "-c", "user.name=a", "-c", "user.email=a@b", *args],
            check=True, capture_output=True, text=True, env={
                "PATH": "/usr/bin:/bin", "GIT_COMMITTER_DATE": date, "HOME": str(tmp_path)},
        ).stdout.strip()

    def commit(branch, files, date="2026-01-01T00:00:00Z"):
        for path, text in files.items():
            (copy / path).parent.mkdir(parents=True, exist_ok=True)
            (copy / path).write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", branch, date=date)
        git("update-ref", f"refs/remotes/origin/{branch}", "HEAD")

    git("init", "-q", "-b", "main")
    git("config", "http.proxy", "http://127.0.0.1:9")  # no test reaches GitHub
    git("remote", "add", "origin", f"https://github.com/{REPO}.git")
    commit("main", {"a.py": "1\n2\n3\n"})
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    git.commit, git.copy = commit, copy
    return git


def _facts(clone, branch="bed", base="main"):
    clones = Clones(clone.copy.parent / "fetched.json")
    clones.find([{"key": str(clone.copy / ".git"), "path": str(clone.copy)}], {REPO})
    if clone("for-each-ref", f"refs/remotes/origin/{branch}"):  # GitHub's ref of PR 1, as fetched
        clone("update-ref", f"{pr_lines.REFS}1/head", f"refs/remotes/origin/{branch}")
    clones.look(REPO)
    return clones, clones.facts(REPO, base, 1)


def test_what_a_branch_changes(clone):
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"a.py": "1\n2\n", "tests/t.py": "t\n", "uv.lock": "l\n" * 900})
    clones, got = _facts(clone)
    assert got["size"] == {"code": [0, 1], "tests": [1, 0], "unread": [900, 0]}
    assert [path for path, *_ in got["files"]] == ["a.py", "tests/t.py", "uv.lock"]
    assert got["flags"] == ["Dependencies changed"] and got["areas"] == ["the top folder", "tests"]
    assert not got["conflicts"] and not got["stacked"]
    assert clones.facts(REPO, "main", 2) is None  # no head of it fetched: nothing is known


def test_a_conflict_a_stack_and_whose_commit_was_last(clone):
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"b.py": "b\n"}, date="2026-01-02T00:00:00Z")
    clone("checkout", "-q", "main")
    clone.commit("main", {"a.py": "9\n2\n3\n"}, date="2026-01-03T00:00:00Z")
    clone("checkout", "-q", "bed")
    clone("merge", "-q", "--no-edit", "main", date="2026-01-04T00:00:00Z")
    clone("update-ref", "refs/remotes/origin/bed", "HEAD")
    _, got = _facts(clone)
    # Merging its base in writes nothing of its own.
    assert got["own"] == [1767312000.0] == [got["wrote_at"]]
    (clone.copy / "b.py").write_text("changed in the merge\n")
    clone("commit", "-q", "-a", "--amend", "--no-edit", date="2026-01-05T00:00:00Z")
    clone("update-ref", "refs/remotes/origin/bed", "HEAD")
    own = [1767571200.0, 1767312000.0]
    assert _facts(clone)[1]["own"] == own  # but a merge that changes it does
    clone("checkout", "-q", "main")
    clone.commit("main", {"c.py": "c\n"})
    clone("checkout", "-q", "bed")
    clone("merge", "-q", "--no-edit", "main", date="2026-01-05T12:00:00Z")
    clone("update-ref", "refs/remotes/origin/bed", "HEAD")
    assert _facts(clone)[1]["own"] == own  # and a second clean one of its base still nothing
    clone("checkout", "-q", "-b", "topic", "main")
    clone.commit("topic", {"t.py": "t\n"}, date="2026-01-06T00:00:00Z")
    clone("checkout", "-q", "bed")
    clone("merge", "-q", "--no-edit", "topic", date="2026-01-07T00:00:00Z")
    clone("update-ref", "refs/remotes/origin/bed", "HEAD")
    assert _facts(clone)[1]["own"] == [1767744000.0, *own]  # a clean one of another does
    clone.commit("top", {"a.py": "8\n2\n3\n"})
    assert _facts(clone, "top", "bed")[1]["stacked"]
    clone("checkout", "-q", "main")
    clone.commit("main", {"a.py": "7\n2\n3\n"})
    assert _facts(clone, "top")[1]["conflicts"]


def test_a_pr_has_landed_when_its_squash_or_its_head_is_on_the_base(clone):
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"b.py": "b\n"}, date="2026-01-02T00:00:00Z")
    clone("checkout", "-q", "main")
    clone.commit("main", {"c.py": "c\n"}, date="2026-01-03T00:00:00Z")  # another PR's squash
    clone("commit", "-q", "--amend", "-m", "Water the beans (#7)", date="2026-01-03T00:00:00Z")
    clone("update-ref", "refs/remotes/origin/main", "HEAD")
    clones, _ = _facts(clone)
    since = 1767225600  # 2026-01-01
    assert not clones.landed(REPO, "main", 8, since)
    clone("merge", "-q", "--squash", "bed")
    clone("commit", "-q", "-m", "Plant the bed (#8)", date="2026-01-04T00:00:00Z")
    clone("update-ref", "refs/remotes/origin/main", "HEAD")
    clones.look(REPO)
    assert clones.landed(REPO, "main", 8, since)
    assert not clones.landed(REPO, "main", 8, since + 86400 * 5)  # older than the PR
    assert not clones.landed(REPO, "main", 9, since)
    clone("checkout", "-q", "-b", "row", "HEAD~1")
    clone.commit("row", {"d.py": "d\n"}, date="2026-01-05T00:00:00Z")
    clone("checkout", "-q", "main")
    clone("merge", "-q", "--no-edit", "row", date="2026-01-06T00:00:00Z")  # a merge commit
    clone("update-ref", "refs/remotes/origin/main", "HEAD")
    clone("update-ref", f"{pr_lines.REFS}10/head", "row")
    clone("update-ref", f"{pr_lines.REFS}11/head", "bed")  # a fork's PR from a branch named row
    clones.look(REPO)
    assert clones.landed(REPO, "main", 10, since)
    assert not clones.landed(REPO, "main", 11, since)  # by its own head, not the name it shares


def test_a_clone_is_found_beside_one_a_pane_is_in(clone, tmp_path):
    other = tmp_path / "src" / "shed"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin",
                    "https://github.com/example-org/shed.git"], check=True)
    clones = Clones(clone.copy.parent / "fetched.json")
    clones.find([{"key": str(clone.copy / ".git"), "path": str(clone.copy)}],
                {REPO, "example-org/shed", "someone-else/shed"})
    assert clones._at["example-org/shed"] == str(other / ".git")
    assert clones._at["someone-else/shed"] is None  # the same name, another repository


def test_what_runs_and_since_when_is_known_only_on_an_integration_branch(clone):
    assert pr_git.running(clone.copy) is None
    main = clone("rev-parse", "HEAD")
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"b.py": "b\n"})
    bed = clone("rev-parse", "HEAD")
    clone("checkout", "-q", "main")

    def runs(at, *parents):  # integration built anew elsewhere, and checked out here
        tip = clone("commit-tree", f"{parents[-1]}^{{tree}}", *(
            x for p in parents for x in ("-p", p)), "-m", "integration", date=at)
        clone("checkout", "-q", "--detach", tip, date=at)
        return tip
    runs("2026-02-01T00:00:00Z", main, bed)
    tip = runs("2026-02-02T00:00:00Z", main, bed)
    repo, since = pr_git.running(clone.copy)  # in since the first of an unbroken run
    assert repo == REPO and since == {bed: 1769904000.0, tip: 1769990400.0}
    runs("2026-02-03T00:00:00Z", main)
    tip = runs("2026-02-04T00:00:00Z", main, bed)
    assert pr_git.running(clone.copy)[1] == {bed: 1770163200.0, tip: 1770163200.0}


def test_live_is_when_its_head_or_an_earlier_one_came_in():
    here = (REPO, {"h2": 9.0, "h1": 5.0})
    assert pr_git.live(None, REPO, {"head": "h2"}) == {"live": None}
    assert pr_git.live(here, "example-org/shed", {"head": "h2"}) == {"live": None}
    assert pr_git.live(here, REPO, {"head": "h2", "commits": ["h2", "h1"]}) == {
        "live": 9.0, "older": 9.0}
    assert pr_git.live(here, REPO, {"head": "h3", "commits": ["h3", "h1"]}) == {
        "live": 0, "older": 5.0}
    assert pr_git.live(here, REPO, {"head": "h4"}) == {"live": 0, "older": 0}


def test_the_fields_are_the_headings_of_the_repositorys_template(clone):
    clones, _ = _facts(clone)
    assert clones.fields(REPO) == ()
    clone.commit("main", {".github/PULL_REQUEST_TEMPLATE.md":
                          "Say what changes.\n\n## How to test\n\n### Steps\n## Risks\n"})
    clones.look(REPO)
    assert clones.fields(REPO) == ("How to test", "Risks")


def test_the_fetch_brings_the_shots_of_the_prs_asked_for(clone, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(clone.copy), str(remote)], check=True)
    Image.new("RGB", (300, 600), "white").save(clone.copy / "beds.png")
    for side in ("base", "head"):
        (clone.copy / side).mkdir()
        (clone.copy / side / "beds.png").write_bytes((clone.copy / "beds.png").read_bytes())
    clone("add", "base", "head")
    clone("commit", "-q", "-m", "shots")
    for n in (7, 8, 70):  # 70's shots are not 7's
        clone("push", "-q", str(remote), f"HEAD:refs/screenshots/pr-{n}")
        clone("push", "-q", str(remote), f"HEAD:refs/pull/{n}/head")
    clone("push", "-q", str(remote), "HEAD:refs/heads/pushed-since")
    clone("reset", "-q", "--hard", "HEAD~1")
    clones, _ = _facts(clone)
    clone("remote", "set-url", "origin", str(remote))
    # CI's refs go once a PR closes: 9's is not there
    assert list(clones.refresh({REPO: {7, 9}}, Event(), {REPO: {7, 9}})) == [None]
    assert clone("for-each-ref", "--format=%(refname)", pr_lines.REFS) == f"{pr_lines.REFS}7/head"
    assert list(clones.refresh({REPO: set()}, Event(), {REPO: {7}})) == []  # fetched not long ago
    clone("push", "-q", str(remote), "HEAD:refs/pull/10/head")
    assert list(clones.refresh({REPO: set()}, Event(), {REPO: {7, 10}})) == [None]  # but 10 is new
    assert clone("rev-parse", f"{pr_lines.REFS}10/head")
    assert list(clones.refresh({REPO: {7, 70}}, Event(), {REPO: {70}})) == [None]  # both asked
    assert clone("for-each-ref", "--format=%(refname)", "refs/screenshots/pr-70") == (
        "refs/screenshots/pr-70")
    clone("update-ref", "-d", "refs/screenshots/pr-70")
    assert clone("for-each-ref", "--format=%(refname)", "refs/screenshots") == (
        "refs/screenshots/pr-7")
    assert clone("rev-parse", "origin/pushed-since")
    assert clones.shots(REPO, 7) == {"beds": ["base", "head"]} and not clones.shots(REPO, 9)
    with Image.open(io.BytesIO(clones.shot(REPO, 7, "head", "beds", 120))) as small:
        assert small.format == "WEBP" and small.size == (120, 240)
    for asked in ((REPO, 7, "diff", "beds"), (REPO, 7, "head", "../beds"), ("else/where", 7,
                                                                            "head", "beds")):
        assert clones.shot(*asked, 120) is None


def test_a_remote_that_never_answers_holds_up_no_other(clone, tmp_path, monkeypatch):
    slow = tmp_path / "src" / "pond"
    subprocess.run(["git", "clone", "-q", str(clone.copy), str(slow)], check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(clone.copy), str(tmp_path / "r.git")],
                   check=True)
    clone("push", "-q", str(tmp_path / "r.git"), "HEAD:refs/heads/pushed-since")
    clone("remote", "set-url", "origin", str(tmp_path / "r.git"))
    # A login's helper waiting on a locked keyring, say: a child of git's that never ends.
    pid = tmp_path / "pid"
    for key, value in (("remote.origin.url", "git@example.invalid:pond.git"),
                       ("core.sshCommand", f"echo $$ > {pid}; sleep 600; :")):
        subprocess.run(["git", "-C", str(slow), "config", key, value], check=True)
    monkeypatch.setattr(pr_lines, "FETCH_LIMIT", 3)
    clones, began = Clones(tmp_path / "fetched.json"), time.monotonic()
    clones._at = {REPO: str(clone.copy / ".git"), "example-org/pond": str(slow / ".git")}
    ready = clones.refresh({REPO: set(), "example-org/pond": set()}, Event())
    next(ready)
    assert clone("rev-parse", "origin/pushed-since") and time.monotonic() - began < 3
    assert list(ready) == [] and time.monotonic() - began < 10
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_a_clone_that_cannot_be_fetched_says_so_and_since_when(clone, tmp_path, monkeypatch,
                                                               caplog):
    store, answers = tmp_path / "fetched.json", []
    monkeypatch.setattr(pr_git, "fetch", lambda *_: answers.pop(0))

    def after(clones, *given):
        answers[:] = given
        for _ in given:
            clones._fetched.clear()
            clones._retry.clear()
            list(clones.refresh({REPO: set()}, Event()))
        return clones.stale()
    clones, began = _facts(clone)[0], time.time()
    clones.store = store
    assert after(clones, 0) == {REPO: 0}  # none is known to have worked
    assert after(clones, 1) == {}
    caplog.clear()
    assert began <= after(clones, 0, 0)[REPO] <= time.time()
    assert [r.getMessage() for r in caplog.records] == [
        f"pull requests: {REPO} can't be fetched, so its lines may be old"]  # once
    again = Clones(store)  # the daemon restarts: known before a fetch is tried
    again._at = clones._at
    assert again.stale() == clones.stale() != {}


def test_the_warning_goes_once_what_the_fetch_brought_is_shown(clone, tmp_path, monkeypatch):
    clones = _facts(clone)[0]
    clones.store = tmp_path / "file" / "fetched.json"
    (tmp_path / "file").write_text("")  # and nothing can be saved there
    clones._went = {str(clone.copy / ".git"): [5, False]}

    # An agent's own fetch got there first: this one brings nothing, yet the rows may be older.
    monkeypatch.setattr(pr_git, "fetch", lambda *_: True)
    ready = clones.refresh({REPO: set()}, Event())
    next(ready)  # its rows are drawn anew while this waits
    assert clones.stale() == {REPO: 5}
    assert list(ready) == [] and clones.stale() == {}


def test_a_fetch_that_brings_some_and_fails_is_kept_before_it_is_shown(clone, tmp_path,
                                                                       monkeypatch):
    clones = _facts(clone)[0]
    clones.store = tmp_path / "fetched.json"

    def fetch(*_):
        clone("update-ref", "refs/remotes/origin/new", "HEAD")
        return False
    monkeypatch.setattr(pr_git, "fetch", fetch)
    next(clones.refresh({REPO: set()}, Event()))  # and the daemon ends while its rows are drawn
    again = Clones(clones.store)
    again._at = clones._at
    assert again.stale() == {REPO: 0}
    clones.store.write_text('{"/x/.git": [5]}')  # cut short by hand: forgotten
    assert Clones(clones.store)._went == {}


def test_a_files_changed_lines(clone, monkeypatch):
    clone("config", "diff.external", "false")  # a clone's own diff program is never run
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"a.py": "1\n2\n3\n4\n", "[a].py": "x\n" * 900, "é b.py": "y" * 900,
                         "pic.bin": "\0"})
    _, got = _facts(clone)
    assert {"[a].py", "é b.py"} <= {path for path, *_ in got["files"]}
    def diff(path): return patch(got, got["at"], path)
    assert diff("a.py") == {"lines": ["@@ -1,3 +1,4 @@", " 1", " 2", " 3", "+4"], "more": 0}
    long = diff("[a].py")  # the file of that name, not a pattern for a.py
    assert len(long["lines"]) == DIFF and long["more"] == 901 - DIFF
    assert diff("é b.py")["lines"][1] == "+" + "y" * (WIDE - 1) + "…"
    assert diff("pic.bin") == {"lines": [], "more": 0}
