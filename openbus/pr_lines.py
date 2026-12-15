"""The lines a pane's pull requests change, by file, out of the clone a pane already sits in
(docs/design/pr-lines.md). A PR that can't be read this way is absent, and stays a plain link."""
from __future__ import annotations

import os
import subprocess
import time
from threading import Thread

from .repository import github_repository

EVERY = 300  # seconds between two fetches of one pull request
DIFF, WIDE = 400, 500  # changed lines shown of a file, and the characters of each
# No program a clone's config or attributes name is run on a file, and a path is no pattern.
_DIFF = ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
         "--no-color")


def _git(clone: str, *args: str, timeout: float = 30) -> str | None:
    """git's output; None when it fails. It never asks for a password, and takes no optional
    lock an agent working in the same clone could hit."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=10"}
    try:
        return subprocess.run(["git", "--git-dir", clone, *args], capture_output=True, env=env,
                              timeout=timeout, check=True, text=True, errors="replace").stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _changes(clone: str, number: int) -> dict | None:
    """GitHub's test merge of a PR names the branch it goes into, main or another PR's. One made
    of older commits (they conflict now) would count the wrong lines, so it counts none."""
    at = f"refs/pull/{number}/"
    base, merged, head = (_git(clone, "rev-parse", f"{at}merge^1", f"{at}merge^2", f"{at}head")
                          or "- - -").split()
    if head == "-" or merged != head:
        return None
    files = [line.split("\t", 2) for line in (
        _git(clone, *_DIFF, "--numstat", "-z", f"{base}...{head}") or "").split("\0") if line]
    return {"clone": clone, "base": base, "head": head, "files": [  # "-" for a binary file
        [path, *(int(n) if n.isdigit() else 0 for n in lines)] for *lines, path in files]}


class PrLines:
    def __init__(self):
        self._found: dict[tuple[str, int], dict | None] = {}
        self._due: dict[tuple[str, int], float] = {}
        self._looking: set[tuple[str, int]] = set()

    def read(self, prs: list[dict], worktrees: list[dict]) -> dict:
        """What is known now of a pane's `prs`, by link. Those due are fetched on a thread, and
        `pending` says to ask again soon. `worktrees` (worktrees.scan) says where the clones are."""
        refs = {(pr["repo"].lower(), pr["number"]): pr for pr in prs}
        if worktrees and (due := {r for r in refs if time.time() >= self._due.get(r, 0)}):
            self._due |= dict.fromkeys(due, time.time() + EVERY)
            self._looking |= due
            Thread(target=self._look, args=(due, worktrees), daemon=True).start()
        return {"pending": not self._looking.isdisjoint(refs), "prs": {
            f"https://github.com/{pr['repo']}/pull/{pr['number']}":
                {"head": f["head"], "files": f["files"]}
            for ref, pr in refs.items() if (f := self._found.get(ref)) and f["files"]}}

    def _look(self, due: set[tuple[str, int]], worktrees: list[dict]) -> None:
        try:
            paths = {w["key"]: w["path"] for w in worktrees}
            clones = {(github_repository(path) or "").lower(): key for key, path in paths.items()}
            for repo in {repo for repo, _ in due} & clones.keys():
                numbers = [n for r, n in due if r == repo]
                # As patterns: a ref named outright that isn't there fails them all.
                refs = [f"+refs/pull/{n}/*:refs/pull/{n}/*" for n in numbers]
                if _git(clones[repo], "-c", "gc.auto=0", "fetch", "--quiet", "--no-tags",
                        "--no-write-fetch-head", "--no-recurse-submodules", "origin", *refs,
                        timeout=120) is not None:
                    self._found |= {(repo, n): _changes(clones[repo], n) for n in numbers}
        finally:
            self._looking -= due

    def diff(self, repo: str, number: int, path: str) -> dict | None:
        """One file's changed lines: the first DIFF, and how many more. None for one the pull
        request doesn't change."""
        f = self._found.get((repo.lower(), number))
        if not f or path not in (name for name, *_ in f["files"]):
            return None
        text = _git(f["clone"], *_DIFF, f"{f['base']}...{f['head']}", "--", path) or ""
        _, at, hunks = text.partition("\n@@")
        lines = (at + hunks).strip("\n").split("\n") if at else []
        return {"lines": [line[:WIDE] for line in lines[:DIFF]], "more": max(0, len(lines) - DIFF)}
