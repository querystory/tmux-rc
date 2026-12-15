"""What local git says of a pull request's branch: how much it changes, where, whether it merges
cleanly, and when it was last written to."""
from __future__ import annotations

import io
import os
import subprocess
import time
from pathlib import Path

from PIL import Image

from .repository import github_repository

LOCKS = (".lock", "-lock.json", "-lock.yaml", "go.sum")
# What a changed file alone proves, by its path: a lock file moves only with what it locks,
# where a manifest may have changed in any other way.
FLAGS = {"Prompt changed": lambda p: kind(p) == "code" and "prompt" in p.rpartition("/")[2],
         "Dependencies changed": lambda p: p.endswith(LOCKS),
         "Workflow changed": lambda p: p.startswith(".github/workflows/")}
SIDES = ("base", "head", "diff")  # CI's folders of a PR's screenshots
DIFF = 400  # changed lines of one file that are shown, and the characters of each
WIDE = 500
FETCH = 300  # seconds between two fetches of one clone, while the page is open


def _git(folder: str, *args: str, timeout: float = 30, text: bool = True) -> str | bytes | None:
    """git's output; None when it fails. It never asks for a password, and takes no lock an
    agent working in the same clone could be waiting for."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10"}
    try:
        return subprocess.run(["git", "--git-dir", folder, *args], capture_output=True, env=env,
                              timeout=timeout, check=True, **(
                                  {"text": True, "errors": "replace"} if text else {})).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def kind(path: str) -> str:
    """Whether a changed file is tests, docs, code, or one nobody reads line by line."""
    *dirs, name = path.lower().split("/")
    if name.endswith((*LOCKS, ".png", ".jpg", ".gif", ".webp",
                      ".svg", ".pdf", ".min.js", ".min.css", ".snap")):
        return "unread"
    if {"test", "tests", "e2e", "__tests__"} & set(dirs) or name.startswith("test_") \
            or any(mark in name for mark in ("_test.", ".test.", ".spec.")):
        return "tests"
    return "docs" if "docs" in dirs or name.endswith((".md", ".mdx", ".rst")) else "code"


def running(root: Path) -> tuple[str, frozenset[str]] | None:
    """The repository the daemon runs from and the commits its checkout holds beyond main, where
    that is an integration branch (open work merged together for testing); None on plain main or
    an installed package, where no pull request is live before it lands."""
    repo = github_repository(str(root))
    listed = _git(str(root / ".git"), "rev-list", "origin/main..HEAD") if repo else None
    return (repo.lower(), frozenset(listed.split())) if listed else None


class Clones:
    def __init__(self):
        self._at: dict[str, str | None] = {}  # repository, lowercase -> its clone's git dir
        self._fetched: dict[str, float] = {}
        self._heads: dict[str, dict[str, str]] = {}
        self._facts: dict[tuple[str, str, str], dict] = {}

    def find(self, rows: list[dict], repos: set[str]) -> None:
        """Place each of `repos` in a clone: one a pane is in (worktrees.scan's `rows`), else the
        folder of its name beside one of those."""
        clones = {r["key"]: r["path"] for r in rows}
        for key, path in clones.items():
            if (repo := (github_repository(path) or "").lower()) and not self._at.get(repo):
                self._at[repo] = key
        beside = {Path(key).parent.parent for key in clones if Path(key).name == ".git"}
        for repo in repos - {r for r, at in self._at.items() if at}:
            tried = (folder / repo.rpartition("/")[2] for folder in sorted(beside))
            self._at[repo] = next((str(at / ".git") for at in tried if (at / ".git").is_dir()
                                   and (github_repository(str(at)) or "").lower() == repo), None)

    def look(self, repo: str, shots: set[int]) -> str | None:
        """Read the clone's branches afresh, for the facts() that follow, after an ordinary fetch
        when the last is old, with the screenshots CI pushed for the PRs of `shots`. Returns
        the clone's git folder, if it has one here."""
        self._heads[repo] = {}
        if not (at := self._at.get(repo)):
            return None
        if time.time() - self._fetched.get(at, 0) >= FETCH:
            self._fetched[at] = time.time()
            _git(at, "-c", "gc.auto=0", "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                 "origin", "+refs/heads/*:refs/remotes/origin/*",
                 # As patterns: a ref named outright that isn't there fails the whole fetch.
                 *(f"+refs/screenshots/pr-{n}*:refs/screenshots/pr-{n}*" for n in shots),
                 timeout=120)
        for line in (_git(at, "for-each-ref", "--format=%(objectname) %(refname:lstrip=3) "
                          "%(symref:lstrip=3)", "refs/remotes/origin") or "").splitlines():
            oid, name, main = line.split(" ")
            self._heads[repo][name] = main or oid  # origin/HEAD names the default branch
        return at

    def facts(self, repo: str, base: str, branch: str) -> dict | None:
        """What the branch changes over its base; None where no clone has both."""
        heads = self._heads.get(repo) or {}
        ours, head = heads.get(base), heads.get(branch)
        if not (ours and head):
            return None
        if (key := (repo, ours, head)) not in self._facts:
            self._facts[key] = self._measure(self._at[repo], ours, head)
        # GitHub asks for no approval to merge into a branch that is no main one.
        return {**self._facts[key], "stacked": base != heads.get("HEAD", base)}

    def shots(self, repo: str, number: int) -> dict[str, list[str]]:
        """{screenshot: the sides there are of it} CI pushed for a PR."""
        out = {}
        for path in (_git(self._at.get(repo) or "", "ls-tree", "-r", "--name-only",
                          f"refs/screenshots/pr-{number}") or "").splitlines():
            side, _, name = path.rpartition("/")
            if side in SIDES:
                out.setdefault(name.removesuffix(".png"), []).append(side)
        return out

    def shot(self, repo: str, number: int, side: str, name: str, width: int) -> bytes | None:
        """One of them, as WebP no wider than `width`."""
        if not (name.replace("-", "").isalnum() and side in SIDES):
            return None
        png = _git(self._at.get(repo) or "", "cat-file", "blob",
                   f"refs/screenshots/pr-{number}:{side}/{name}.png", text=False)
        if not png:
            return None
        with Image.open(io.BytesIO(png)) as image:
            image.thumbnail((width, 20 * width))
            image.save(out := io.BytesIO(), "WEBP", quality=80)
        return out.getvalue()

    def diff(self, repo: str, base: str, head: str, path: str) -> dict:
        """One file's changed lines between two commits: the first DIFF, and how many more."""
        # No program a clone's config or attributes name is run on it, and a path is no pattern.
        text = _git(self._at.get(repo) or "", "--literal-pathspecs", "diff", "--no-renames",
                    "--no-ext-diff", "--no-textconv", "--no-color", f"{base}...{head}", "--", path)
        _, at, hunks = (text or "").partition("\n@@")
        lines = (at + hunks).strip("\n").split("\n") if at else []
        return {"lines": [x if len(x) <= WIDE else x[:WIDE] + "…" for x in lines[:DIFF]],
                "more": max(0, len(lines) - DIFF)}

    @staticmethod
    def _measure(at: str, base: str, head: str) -> dict:
        size, areas, files = {}, {}, []
        for line in (_git(at, "-c", "core.quotePath=false", "diff", "--no-renames",
                          "--numstat", f"{base}...{head}") or "").splitlines():
            added, removed, path = line.split("\t", 2)
            lines = [int(n) if n.isdigit() else 0 for n in (added, removed)]  # "-" for a binary
            was = size.setdefault(kind(path), [0, 0])
            size[kind(path)] = [was[0] + lines[0], was[1] + lines[1]]
            area = path.partition("/")[0] if "/" in path else "the top folder"
            areas[area] = areas.get(area, 0) + sum(lines)
            files.append([path, *lines])
        # The last commit that is the branch's own: merging its base in changes nothing of it.
        wrote = _git(at, "log", "-1", "--no-merges", "--first-parent", "--format=%ct",
                     f"{base}..{head}") or ""
        return {"base_at": base, "head": head, "wrote_at": float(wrote.strip() or 0),
                "size": size, "files": files,
                "flags": [flag for flag, has in FLAGS.items() if any(
                    has(path.lower()) for path, *_ in files)],
                "areas": sorted(areas, key=areas.get, reverse=True),
                # It prints a tree either way, and fails when that tree has conflicts in it.
                "conflicts": _git(at, "merge-tree", "--write-tree", "--no-messages",
                                  base, head) is None}
