"""The lines pull requests change, by file, out of a clone some pane sits in
(docs/design/pr-lines.md): how git is asked, for pr_git.py too, and PrLines, a pane's own PRs where
nothing more is known of them. One that can't be read this way is absent, and stays a plain link."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from contextlib import suppress
from threading import Lock, Thread

from . import tmux
from .repository import github_repository

EVERY = 300  # seconds between two fetches of one pull request
FETCH_LIMIT = 60  # and that one may take
DIFF, WIDE = 400, 500  # changed lines shown of a file, and the characters of each
LARGE = "core.bigFileThreshold=2m"  # git reads no lines of a file past this, so a patch stays small
REFS = "refs/tmux-rc/pull/"  # the app's own, so pruning them touches no one else's
# No program a clone's config or attributes name is run on a file, and a path is no pattern.
_DIFF = ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "-M",
         "--no-color")


def git(clone: str, *args: str, timeout: float = 30, text: bool = True) -> str | bytes | None:
    """git's output; None when it fails. It never asks for a password (a session of its own has
    no terminal for ssh to ask on), and takes no optional lock an agent in the clone could hit.
    A clone's config names programs a fetch runs, so they get none of the daemon's keys.
    Out of time, all it started ends with it: a login's helper can wait for ever on a keyring."""
    env = {**tmux.safe_env(), "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0",
           "GIT_ASKPASS": "false", "SSH_ASKPASS_REQUIRE": "never"}
    try:
        with subprocess.Popen(["git", "--git-dir", clone, *args], stdout=subprocess.PIPE, env=env,
                              stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                              start_new_session=True, **(
                                  {"text": True, "errors": "replace"} if text else {})) as child:
            try:
                out = child.communicate(timeout=timeout)[0]
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                return None
            return None if child.returncode else out
    except (OSError, subprocess.SubprocessError):
        return None


def fetch(clone: str, *refs: str, prune: bool = False) -> bool:
    """Fetch `refs`, and nothing a clone's own configuration would add."""
    return git(clone, "-c", "gc.auto=0", "-c", "fetch.pruneTags=false",
               "-c", "remote.origin.pruneTags=false", "fetch", "--quiet", "--no-tags",
               "--no-write-fetch-head", "--no-recurse-submodules", "--refmap=", *(
                   ["--prune"] if prune else []), "origin", *refs,
               timeout=FETCH_LIMIT) is not None


def changes(clone: str, at: str) -> dict:
    """What the commits `at` ("base...head") change: each file's lines added and removed."""
    files, fields = [], iter((git(clone, *_DIFF, "--numstat", "-z", at) or "").split("\0"))
    for field in fields:
        if field:
            *lines, path = field.split("\t", 2)
            old = [] if path else [next(fields)]  # a moved file's two names follow its counts
            files.append([path or next(fields), *(  # "-" for a binary file
                int(n) if n.isdigit() else 0 for n in lines), *old])
    return {"clone": clone, "at": at, "files": files}


def patch(f: dict | None, at: str, path: str) -> dict | None:
    """One file's changed lines, of what changes() gave: the first DIFF, and how many more. None
    for one it doesn't change, commits (`at`) no longer its own, or a git that fails."""
    file = next((x for x in f["files"] if x[0] == path), None) if f and f["at"] == at else None
    text = git(f["clone"], "-c", LARGE, *_DIFF, at, "--", path, *file[3:]) if file else None
    if text is None:
        return None
    # The first file only: a path that was a file and is now a folder names both.
    _, start, hunks = text.partition("\ndiff --git ")[0].partition("\n@@")
    lines = (start + hunks).strip("\n").split("\n") if start else []
    return {"lines": [x if len(x) <= WIDE else x[:WIDE] + "…" for x in lines[:DIFF]],
            "more": max(0, len(lines) - DIFF)}


def _test_merge(clone: str, number: int) -> dict | None:
    """GitHub's test merge of a PR names the branch it goes into, main or another PR's. One made
    of older commits (they conflict now) would count the wrong lines, so it counts none."""
    at = f"{REFS}{number}/"
    base, merged, head = (git(clone, "rev-parse", f"{at}merge^1", f"{at}merge^2", f"{at}head")
                          or "- - -").split()
    if head == "-" or merged != head:
        return None
    return changes(clone, f"{base}...{head}")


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
                got = fetch(clones[repo], *refs, prune=True)
                self._found |= {(repo, n): _test_merge(clones[repo], n) if got else None
                                for n in numbers}
        finally:
            with self._lock:
                self._looking -= due

    def diff(self, repo: str, number: int, at: str, path: str) -> dict | None:
        """One file's changed lines (patch)."""
        return patch(self._found.get((repo.lower(), number)), at, path)
