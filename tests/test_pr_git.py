"""What local git says of a pull request (openbus/pr_git.py), over real repositories."""
import io
import subprocess

import pytest
from PIL import Image

from openbus import pr_git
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
    clones = Clones()
    clones.find([{"key": str(clone.copy / ".git"), "path": str(clone.copy)}], {REPO})
    clones.look(REPO, set())
    return clones, clones.facts(REPO, base, branch)


def test_what_a_branch_changes(clone):
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"a.py": "1\n2\n", "tests/t.py": "t\n", "uv.lock": "l\n" * 900})
    clones, got = _facts(clone)
    assert got["size"] == {"code": [0, 1], "tests": [1, 0], "unread": [900, 0]}
    assert [path for path, *_ in got["files"]] == ["a.py", "tests/t.py", "uv.lock"]
    assert got["flags"] == ["Dependencies changed"] and got["areas"] == ["the top folder", "tests"]
    assert not got["conflicts"] and not got["stacked"]
    assert clones.facts(REPO, "main", "nowhere") is None


def test_a_conflict_a_stack_and_whose_commit_was_last(clone):
    clone("checkout", "-q", "-b", "bed")
    clone.commit("bed", {"b.py": "b\n"}, date="2026-01-02T00:00:00Z")
    clone("checkout", "-q", "main")
    clone.commit("main", {"a.py": "9\n2\n3\n"}, date="2026-01-03T00:00:00Z")
    clone("checkout", "-q", "bed")
    clone("merge", "-q", "--no-edit", "main", date="2026-01-04T00:00:00Z")
    clone("update-ref", "refs/remotes/origin/bed", "HEAD")
    _, got = _facts(clone)
    assert got["wrote_at"] == 1767312000.0  # merging its base in writes nothing of its own
    clone.commit("top", {"a.py": "8\n2\n3\n"})
    assert _facts(clone, "top", "bed")[1]["stacked"]
    clone("checkout", "-q", "main")
    clone.commit("main", {"a.py": "7\n2\n3\n"})
    assert _facts(clone, "top")[1]["conflicts"]


def test_a_clone_is_found_beside_one_a_pane_is_in(clone, tmp_path):
    other = tmp_path / "src" / "shed"
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "remote", "add", "origin",
                    "https://github.com/example-org/shed.git"], check=True)
    clones = Clones()
    clones.find([{"key": str(clone.copy / ".git"), "path": str(clone.copy)}],
                {REPO, "example-org/shed", "someone-else/shed"})
    assert clones._at["example-org/shed"] == str(other / ".git")
    assert clones._at["someone-else/shed"] is None  # the same name, another repository


def test_what_runs_is_known_only_on_an_integration_branch(clone):
    assert pr_git.running(clone.copy) is None
    clone("checkout", "-q", "-b", "integration")
    clone("commit", "-q", "--allow-empty", "-m", "x")
    repo, commits = pr_git.running(clone.copy)
    assert repo == REPO and commits == {clone("rev-parse", "HEAD")}


def test_the_fetch_brings_the_shots_of_the_prs_asked_for(clone, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(clone.copy), str(remote)], check=True)
    Image.new("RGB", (300, 600), "white").save(clone.copy / "beds.png")
    for side in ("base", "head"):
        (clone.copy / side).mkdir()
        (clone.copy / side / "beds.png").write_bytes((clone.copy / "beds.png").read_bytes())
    clone("add", "base", "head")
    clone("commit", "-q", "-m", "shots")
    for n in (7, 8):
        clone("push", "-q", str(remote), f"HEAD:refs/screenshots/pr-{n}")
    clone("push", "-q", str(remote), "HEAD:refs/heads/pushed-since")
    clone("reset", "-q", "--hard", "HEAD~1")
    clones, _ = _facts(clone)
    clone("remote", "set-url", "origin", str(remote))
    clones._fetched.clear()
    clones.look(REPO, {7, 9})  # CI's refs go once a PR closes: 9's is not there
    assert clone("for-each-ref", "--format=%(refname)", "refs/screenshots") == (
        "refs/screenshots/pr-7")
    assert clone("rev-parse", "origin/pushed-since")
    assert clones.shots(REPO, 7) == {"beds": ["base", "head"]} and not clones.shots(REPO, 9)
    with Image.open(io.BytesIO(clones.shot(REPO, 7, "head", "beds", 120))) as small:
        assert small.format == "WEBP" and small.size == (120, 240)
    for asked in ((REPO, 7, "diff", "beds"), (REPO, 7, "head", "../beds"), ("else/where", 7,
                                                                            "head", "beds")):
        assert clones.shot(*asked, 120) is None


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
