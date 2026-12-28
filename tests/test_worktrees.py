"""The worktree scan behind the Fleet graph's Repo and Worktree lenses."""
import subprocess
from threading import Event

from openbus import worktrees
from openbus.worktrees import by_path, holding, scan


def _git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=cwd, check=True, capture_output=True)


def test_scan_finds_every_worktree_of_a_panes_repository(tmp_path):
    repo, bare = tmp_path / "repo", tmp_path / "tool.git"
    _git("init", "-b", "main", str(repo), cwd=tmp_path)
    _git("remote", "add", "origin", "git@github.com:example-org/shop-api.git", cwd=repo)
    _git("commit", "--allow-empty", "-m", "base", cwd=repo)
    _git("worktree", "add", "-b", "spike", str(tmp_path / "spike"), cwd=repo)
    _git("worktree", "add", "--detach", str(tmp_path / "scratch"), cwd=repo)
    _git("clone", "--bare", str(repo), str(bare), cwd=tmp_path)
    _git("remote", "remove", "origin", cwd=bare)
    _git("worktree", "add", str(tmp_path / "local"), "main", cwd=bare)

    found = {w["path"].rsplit("/", 1)[1]: w for w in scan(
        [str(repo), str(repo), str(tmp_path / "local"), str(tmp_path)], Event())}
    assert set(found) == {"repo", "spike", "scratch", "local"}
    assert found["spike"] == {"key": str(repo / ".git"), "repo": "shop-api",
                              "path": str(tmp_path / "spike"), "branch": "spike"}
    assert found["scratch"]["branch"] == ""  # detached
    assert found["local"]["repo"] == "tool"  # no GitHub origin: the common dir's own name
    stop = Event()
    stop.set()
    assert scan([str(repo)], stop) == []  # shutdown: the scan stops at once


def test_a_failed_git_listing_keeps_the_previous_rows(monkeypatch):
    monkeypatch.setattr(worktrees, "_git", lambda *a: "/c/.git\n" if "rev-parse" in a else None)
    before = [{"key": "/c/.git", "repo": "c", "path": "/wt/drift", "branch": "spike"},
              {"key": "/d/.git", "repo": "d", "path": "/elsewhere", "branch": "x"}]
    assert scan(["/wt/drift"], Event(), before) == before[:1]
    monkeypatch.setattr(worktrees, "_git", lambda *a: None)  # discovery fails too
    assert scan(["/wt/drift/src"], Event(), before) == before[:1]


def test_a_path_listed_now_is_not_also_kept_from_a_failed_listing(monkeypatch, tmp_path):
    path = str(tmp_path)  # moved from repository a, whose listing fails, to c

    def git(*a):
        if "rev-parse" in a:
            return "/c/.git\n" if a[1] == path else None
        return f"worktree {path}\nbranch refs/heads/new\n" if a[1] == "/c/.git" else None
    monkeypatch.setattr(worktrees, "_git", git)
    old = [{"key": "/a/.git", "repo": "a", "path": path, "branch": "old"},
           {"key": "/a/.git", "repo": "a", "path": "/gone", "branch": "x"}]
    rows = scan([path, "/gone/src"], Event(), old)
    assert [(w["key"], w["path"]) for w in rows] == [("/c/.git", path), ("/a/.git", "/gone")]


def test_holding_names_the_innermost_worktree():
    app, fix = ({"path": p} for p in ("/w/app", "/w/app/.worktrees/fix"))
    places = by_path([app, fix, {"path": "/w/app"}])  # of two at one path, the first
    assert holding(places, "/w/app/src") is app
    assert holding(places, "/w/app/.worktrees/fix/a") is fix
    assert holding(places, "/w/apple") is None
    assert holding(places, None) is None
