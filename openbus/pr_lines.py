"""The lines a pane's pull requests change, by file, out of the clone a pane already sits in
(docs/design/pr-lines.md). A PR that can't be read this way is absent, and stays a plain link."""
from __future__ import annotations

import os
import subprocess
import time
from threading import Lock, Thread

from .repository import github_repository

EVERY = 300  # seconds between two fetches of one pull request
DIFF, WIDE = 400, 500  # changed lines shown of a file, and the characters of each
HUGE = 100_000  # a file that changes more lines than this is only counted
REFS = "refs/tmux-rc/pull/"  # the app's own, so pruning them touches no one else's
# No program a clone's config or attributes name is run on a file, and a path is no pattern.
_DIFF = ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "-M",
         "--no-color")


def _git(clone: str, *args: str, timeout: float = 30) -> str | None:
    """git's output; None when it fails. It never asks for a password (a session of its own has
    no terminal for ssh to ask on), and takes no optional lock an agent in the clone could hit."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_ASKPASS": "false", "SSH_ASKPASS_REQUIRE": "never"}
    try:
        return subprocess.run(["git", "--git-dir", clone, *args], capture_output=True, env=env,
                              timeout=timeout, check=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, start_new_session=True).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _changes(clone: str, number: int) -> dict | None:
    """GitHub's test merge of a PR names the branch it goes into, main or another PR's. One made
    of older commits (they conflict now) would count the wrong lines, so it counts none."""
    at = f"{REFS}{number}/"
    base, merged, head = (_git(clone, "rev-parse", f"{at}merge^1", f"{at}merge^2", f"{at}head")
                          or "- - -").split()
    if head == "-" or merged != head:
        return None
    files, fields = [], iter((
        _git(clone, *_DIFF, "--numstat", "-z", f"{base}...{head}") or "").split("\0"))
    for field in fields:
        if field:
            *lines, path = field.split("\t", 2)
            old = [] if path else [next(fields)]  # a moved file's two names follow its counts
            files.append([path or next(fields), *(  # "-" for a binary file
                int(n) if n.isdigit() else 0 for n in lines), *old])
    return {"clone": clone, "at": f"{base}...{head}", "files": files}


class PrLines:
    def __init__(self):
        self._found: dict[tuple[str, int], dict | None] = {}
        self._due: dict[tuple[str, int], float] = {}
        self._looking: set[tuple[str, int]] = set()
        self._lock = Lock()  # two viewers start one fetch

    def read(self, prs: list[dict], worktrees: list[dict]) -> dict:
        """What is known now of a pane's `prs`, by link. Those due are fetched on a thread, and
        `pending` says to ask again soon. `worktrees` (worktrees.scan) says where the clones are."""
        refs = {(pr["repo"].lower(), pr["number"]): pr for pr in prs}
        with self._lock:
            due = {r for r in refs if worktrees and time.time() >= self._due.get(r, 0)}
            due -= self._looking
            self._due |= dict.fromkeys(due, time.time() + EVERY)
            self._looking |= due
        if due:
            Thread(target=self._look, args=(due, worktrees), daemon=True).start()
        return {"pending": not self._looking.isdisjoint(refs), "prs": {
            f"https://github.com/{pr['repo']}/pull/{pr['number']}":
                {"at": f["at"], "files": f["files"]}
            for ref, pr in refs.items()
            if worktrees and (f := self._found.get(ref)) and f["files"]}}

    def _look(self, due: set[tuple[str, int]], worktrees: list[dict]) -> None:
        try:
            paths = {w["key"]: w["path"] for w in worktrees}
            clones = {(github_repository(path) or "").lower(): key for key, path in paths.items()}
            self._found |= {ref: None for ref in due if ref[0] not in clones}
            for repo in {repo for repo, _ in due} & clones.keys():
                numbers = [n for r, n in due if r == repo]
                # As patterns: a ref named outright that isn't there fails them all.
                # Pruned, as GitHub withdraws the test merge of a PR that comes to conflict.
                refs = [f"+refs/pull/{n}/*:{REFS}{n}/*" for n in numbers]
                got = _git(clones[repo], "-c", "gc.auto=0", "-c", "fetch.pruneTags=false",
                           "-c", "remote.origin.pruneTags=false", "fetch", "--quiet", "--prune",
                           "--refmap=", "--no-tags", "--no-write-fetch-head",
                           "--no-recurse-submodules", "origin", *refs, timeout=120) is not None
                self._found |= {(repo, n): _changes(clones[repo], n) if got else None
                                for n in numbers}
        finally:
            with self._lock:
                self._looking -= due

    def diff(self, repo: str, number: int, at: str, path: str) -> dict | None:
        """One file's changed lines: the first DIFF, and how many more. None for one the pull
        request doesn't change, commits (`at`) no longer its own, or a git that fails."""
        f = self._found.get((repo.lower(), number))
        file = next((x for x in f["files"] if x[0] == path), None) if f and f["at"] == at else None
        if not file:
            return None
        if (count := file[1] + file[2]) > HUGE:
            return {"lines": [], "more": count}
        if (text := _git(f["clone"], *_DIFF, at, "--", path, *file[3:])) is None:
            return None
        # The first file only: a path that was a file and is now a folder names both.
        _, at, hunks = text.partition("\ndiff --git ")[0].partition("\n@@")
        lines = (at + hunks).strip("\n").split("\n") if at else []
        return {"lines": [line[:WIDE] for line in lines[:DIFF]], "more": max(0, len(lines) - DIFF)}
