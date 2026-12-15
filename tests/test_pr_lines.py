"""The lines a pull request changes (openbus/pr_lines.py), over a real clone and its origin."""
import subprocess
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from openbus import pr_lines, server
from openbus.pr_lines import PrLines

REPO = "example-org/garden"
LINK = f"https://github.com/{REPO}/pull/"


@pytest.fixture
def garden(tmp_path, monkeypatch):
    """An origin with PR 7 into main, PR 8 stacked on it, and PR 9, whose test merge is of an
    older commit; and a clone of its main."""
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", "-C", str(origin), "-c", "user.name=a", "-c", "user.email=a@b", *args],
            check=True, capture_output=True, text=True).stdout.strip()

    def pr(number, base, files):
        git("checkout", "-q", "-B", f"pr{number}", base)
        for path, text in files.items():
            (origin / path).write_bytes(text)
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        git("update-ref", f"refs/pull/{number}/head", "HEAD")
        git("checkout", "-q", "--detach", base)
        git("merge", "-q", "--no-ff", "-m", "test merge", f"pr{number}")
        git("update-ref", f"refs/pull/{number}/merge", "HEAD")

    git("init", "-q", "-b", "main")
    (origin / "bed.py").write_text("one\ntwo\n")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    pr(7, "main", {"bed.py": b"one\n2\n", "é [a].py": b"x\n" * 500, "leaf.png": b"\0\1"})
    pr(8, "pr7", {"top.py": b"top\n"})
    pr(9, "main", {"late.py": b"late\n"})
    git("commit", "-q", "--allow-empty", "-m", "newer")
    git("update-ref", "refs/pull/9/head", "HEAD")
    monkeypatch.setattr(pr_lines, "github_repository", lambda _path: REPO)
    return [{"key": str(clone / ".git"), "path": str(clone)}]


def _read(held, rows, *numbers):
    prs = [{"repo": REPO, "number": n} for n in numbers]
    assert held.read(prs, rows)["prs"] == {}  # it waits for nothing
    for _ in range(500):
        if not (got := held.read(prs, rows))["pending"]:
            return got["prs"]
        time.sleep(0.02)
    raise AssertionError("still pending")


def test_each_pr_against_the_branch_it_goes_into(garden):
    held = PrLines()
    got = _read(held, garden, 7, 8, 9, 10)
    # Not one whose base isn't known, nor one that isn't there.
    assert got.keys() == {LINK + "7", LINK + "8"}
    assert got[LINK + "7"]["files"] == [["bed.py", 1, 1], ["leaf.png", 0, 0], ["é [a].py", 500, 0]]
    assert got[LINK + "8"]["files"] == [["top.py", 1, 0]]
    assert held.diff(REPO, 7, "bed.py") == {
        "lines": ["@@ -1,2 +1,2 @@", " one", "-two", "+2"], "more": 0}
    long = held.diff(REPO, 7, "é [a].py")
    assert (len(long["lines"]), long["more"]) == (400, 101)
    assert held.diff(REPO, 7, "leaf.png") == {"lines": [], "more": 0}
    assert held.diff(REPO, 7, "top.py") is held.diff(REPO, 9, "late.py") is None


def test_no_clone_or_no_fetch_leaves_a_plain_link(garden, monkeypatch):
    assert PrLines().read([{"repo": REPO, "number": 7}], []) == {"pending": False, "prs": {}}
    monkeypatch.setattr(pr_lines, "_git", lambda *_a, **_k: None)
    assert _read(PrLines(), garden, 7) == {}


def test_a_clones_own_diff_programs_never_run(garden, tmp_path):
    ran, git_dir = tmp_path / "ran", garden[0]["key"]
    for name, value in {"diff.external": f"touch {ran};", "diff.x.command": f"touch {ran};",
                        "diff.x.textconv": f"touch {ran};"}.items():
        subprocess.run(["git", "--git-dir", git_dir, "config", name, value], check=True)
    (tmp_path / "clone/.git/info/attributes").write_text("* diff=x\n")
    held = PrLines()
    _read(held, garden, 7)
    assert held.diff(REPO, 7, "bed.py")["lines"]
    assert not ran.exists()


def test_the_route_serves_only_what_a_pr_of_the_pane_changes(garden, monkeypatch):
    watcher = SimpleNamespace(states=[
        {"pane_id": "%1", "prs": [{"repo": REPO, "number": 7}]}, {"pane_id": "%2"}])
    held = PrLines()
    _read(held, garden, 7, 8)
    monkeypatch.setattr(server.app.state, "watcher", watcher, raising=False)
    monkeypatch.setattr(server.app.state, "pr_lines", held, raising=False)
    assert server.pane_pr_diff("%1", REPO, 7, "bed.py")["lines"]
    for asked in [("%1", REPO, 7, "top.py"), ("%1", REPO, 7, "../../etc/passwd"),
                  ("%1", REPO, 8, "top.py"), ("%2", REPO, 7, "bed.py"), ("%3", REPO, 7, "bed.py")]:
        with pytest.raises(HTTPException) as refused:
            server.pane_pr_diff(*asked)
        assert refused.value.status_code == 404
