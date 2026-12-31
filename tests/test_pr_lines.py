"""The lines a pull request changes (openbus/pr_lines.py), over a real clone and its origin."""
import shutil
import subprocess
import time
from functools import partial
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from openbus import pr_lines, server
from openbus.pr_lines import PrLines
from tests import helpers

REPO = "example-org/garden"
LINK = f"https://github.com/{REPO}/pull/"


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    """An origin with PR 7 into main, PR 8 stacked on it, PR 9, whose test merge is of an older
    commit, and PR 6, which moves a file and makes another a folder; and a clone of its main.
    Built once: each test gets its own copy."""
    top = tmp_path_factory.mktemp("garden")
    origin, clone = top / "origin", top / "clone"
    origin.mkdir()
    git = partial(helpers.git, origin)

    def pr(number, base, files):
        git("checkout", "-q", "-B", f"pr{number}", base)
        for path, text in files.items():
            (origin / path).parent.mkdir(exist_ok=True)
            (origin / path).write_bytes(text) if text else (origin / path).unlink()
        git("add", "-A")
        git("commit", "-q", "-m", "x")
        git("update-ref", f"refs/pull/{number}/head", "HEAD")
        git("checkout", "-q", "--detach", base)
        git("merge", "-q", "--no-ff", "-m", "test merge", f"pr{number}")
        git("update-ref", f"refs/pull/{number}/merge", "HEAD")

    git("init", "-q", "-b", "main")
    (origin / "bed.py").write_text("one\ntwo\n")
    (origin / "old.py").write_text("row\n" * 20)
    (origin / "pot").write_text("clay\n")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    git("clone", "-q", ".", clone)
    pr(7, "main", {"bed.py": b"one\n2\n", "é [a].py": b"x\n" * 500, "leaf.png": b"\0\1",
                   "min.js": b"y" * 600, "vast.js": b"z" * 3_000_000})
    pr(8, "pr7", {"top.py": b"top\n"})
    pr(9, "main", {"late.py": b"late\n"})
    pr(6, "main", {"old.py": None, "new.py": b"row\n" * 20, "pot": None, "pot/a.py": b"a\n"})
    git("checkout", "-q", "pr9")
    git("commit", "-q", "--allow-empty", "-m", "newer")
    git("update-ref", "refs/pull/9/head", "HEAD")
    return top


@pytest.fixture
def garden(template, tmp_path, monkeypatch):
    """A copy of the template for one test: its origin, and the clone that fetches from it."""
    shutil.copytree(template, tmp_path, symlinks=True, dirs_exist_ok=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "-C", str(clone), "remote", "set-url", "origin",
                    str(tmp_path / "origin")], check=True)
    monkeypatch.setattr(pr_lines, "github_repository", lambda _path: REPO)
    return [{"key": str(clone / ".git"), "path": str(clone)}]


def _diff(held, rows, number, path):
    return held.diff(REPO, number, held.read([{"repo": REPO, "number": number}], rows)["prs"].get(
        f"{LINK}{number}", {}).get("at"), path)


def _read(held, rows, *numbers):
    prs = [{"repo": REPO, "number": n} for n in numbers]
    held.read(prs, rows)
    for _ in range(500):
        if not (got := held.read(prs, rows))["pending"]:
            return got["prs"]
        time.sleep(0.02)
    raise AssertionError("still pending")


def test_each_pr_against_the_branch_it_goes_into(garden, monkeypatch):
    held, mine = PrLines(), ["git", "--git-dir", garden[0]["key"], "config", "--add"]
    subprocess.run([*mine, "remote.origin.fetch", "+refs/pull/*:refs/mine/*"], check=True)
    gate = Event()
    monkeypatch.setattr(pr_lines, "github_repository", lambda _path: gate.wait(10) and REPO)
    first = held.read([{"repo": REPO, "number": 7}], garden)
    assert first == {"pending": True, "prs": {}}  # it waits for nothing
    gate.set()
    got = _read(held, garden, 7, 8, 9, 10)
    assert not (Path(garden[0]["key"]) / "refs/mine").exists()  # the clone's own refs are left be
    # Not one whose base isn't known, nor one that isn't there.
    assert got.keys() == {LINK + "7", LINK + "8"}
    assert got[LINK + "7"]["files"] == [["bed.py", 1, 1], ["leaf.png", 0, 0],
                                        ["min.js", 1, 0], ["vast.js", 1, 0], ["é [a].py", 500, 0]]
    assert got[LINK + "8"]["files"] == [["top.py", 1, 0]]
    assert _diff(held, garden, 7, "bed.py") == {
        "lines": ["@@ -1,2 +1,2 @@", " one", "-two", "+2"], "more": 0}
    long = _diff(held, garden, 7, "é [a].py")
    assert (len(long["lines"]), long["more"]) == (400, 101)
    assert _diff(held, garden, 7, "leaf.png") == {"lines": [], "more": 0}
    assert _diff(held, garden, 7, "min.js")["lines"][1] == "+" + "y" * 499 + "…"  # cut, and says so
    assert _diff(held, garden, 7, "vast.js") == {"lines": [], "more": 0}  # counted, never read
    assert _diff(held, garden, 7, "top.py") is _diff(held, garden, 9, "late.py") is None
    assert held.diff(REPO, 7, "other...commits", "bed.py") is None


def test_a_moved_file_and_one_that_became_a_folder(garden):
    held = PrLines()
    assert _read(held, garden, 6)[LINK + "6"]["files"] == [
        ["new.py", 0, 0, "old.py"], ["pot", 0, 1], ["pot/a.py", 1, 0]]
    assert _diff(held, garden, 6, "new.py") == {"lines": [], "more": 0}
    assert _diff(held, garden, 6, "pot")["lines"] == ["@@ -1 +0,0 @@", "-clay"]


@pytest.mark.parametrize("gone", ["a withdrawn test merge", "a failed fetch", "no clone"])
def test_numbers_go_when_they_can_no_longer_be_known(garden, gone):
    held, origin = PrLines(), Path(garden[0]["path"]).with_name("origin")
    assert _read(held, garden, 7)
    if gone == "a failed fetch":
        origin.rename(origin.with_name("away"))
    elif gone == "no clone":
        garden[0]["key"], pr_lines.github_repository = "", lambda _path: "example-org/other"
    else:
        subprocess.run(["git", "-C", origin, "update-ref", "-d", "refs/pull/7/merge"], check=True)
    held._due.clear()
    assert held.read([{"repo": REPO, "number": 7}], [])["prs"] == {}  # the last clone left
    assert _read(held, garden, 7) == {}


def test_no_clone_or_no_fetch_leaves_a_plain_link(garden, monkeypatch):
    assert PrLines().read([{"repo": REPO, "number": 7}], []) == {"pending": False, "prs": {}}
    monkeypatch.setattr(pr_lines, "git", lambda *_a, **_k: None)
    assert _read(PrLines(), garden, 7) == {}


def test_a_clones_own_diff_programs_never_run(garden, tmp_path):
    ran, git_dir = tmp_path / "ran", garden[0]["key"]
    for name, value in {"diff.external": f"touch {ran};", "diff.x.command": f"touch {ran};",
                        "diff.x.textconv": f"touch {ran};"}.items():
        subprocess.run(["git", "--git-dir", git_dir, "config", name, value], check=True)
    (tmp_path / "clone/.git/info/attributes").write_text("* diff=x\n")
    held = PrLines()
    _read(held, garden, 7)
    assert _diff(held, garden, 7, "bed.py")["lines"]
    assert not ran.exists()


def test_the_route_serves_only_what_a_pr_of_the_pane_changes(garden, monkeypatch):
    watcher = SimpleNamespace(states=[
        {"pane_id": "%1", "prs": [{"repo": REPO, "number": 7}]}, {"pane_id": "%2"}])
    held = PrLines()
    _read(held, garden, 7, 8)
    monkeypatch.setattr(server.app.state, "watcher", watcher, raising=False)
    monkeypatch.setattr(server.app.state, "pr_lines", held, raising=False)
    prs = held.read([{"repo": REPO, "number": n} for n in (7, 8)], garden)["prs"]
    at = {n: prs[f"{LINK}{n}"]["at"] for n in (7, 8)}
    assert server.pane_pr_diff("%1", REPO, 7, at[7], "bed.py")["lines"]
    for asked in [("%1", REPO, 7, "top.py"), ("%1", REPO, 7, "../../etc/passwd"),
                  ("%1", REPO, 8, "top.py"), ("%2", REPO, 7, "bed.py"), ("%3", REPO, 7, "bed.py")]:
        with pytest.raises(HTTPException) as refused:
            server.pane_pr_diff(*asked[:3], at[asked[2]], asked[3])
        assert refused.value.status_code == 404


def test_a_program_a_clone_names_gets_none_of_the_daemons_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")
    helpers.git(tmp_path, "init", "-q")
    helpers.git(tmp_path, "config", "alias.keys", "!env")
    seen = pr_lines.git(str(tmp_path / ".git"), "keys")
    assert "GIT_TERMINAL_PROMPT=0" in seen
    assert "sk-secret" not in seen
