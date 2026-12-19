"""Bounded, asynchronous GitHub title/state lookup; never block pane classification."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Event, Lock

from . import pr_export

FINISHED = ("MERGED", "CLOSED")


def run_gh(args: list[str], timeout: float, stopping: Event | None = None) -> str | None:
    """gh's stdout whatever its exit status (a GraphQL reply with partial errors still
    carries data); None when gh is missing, times out, or ``stopping`` is set."""
    try:
        with subprocess.Popen(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as process:
            deadline = time.monotonic() + timeout
            while True:
                if (stopping is not None and stopping.is_set()) or time.monotonic() >= deadline:
                    os.killpg(process.pid, signal.SIGKILL)  # its helpers too: they hold the pipes
                    with suppress(subprocess.TimeoutExpired):
                        process.communicate(timeout=1)
                    return None
                try:
                    return process.communicate(timeout=0.1)[0]
                except subprocess.TimeoutExpired:
                    continue
    except (OSError, subprocess.SubprocessError):
        return None


_PR_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
             "{pullRequest(number:$number){title state isDraft}}}")


def fetch_pr(repo: str, number: int, stopping: Event | None = None,
             seen: float | None = None) -> dict | None:
    """The PR's title and state; state MISSING only when GitHub itself answers that the
    repository has no such PR (a bare #N about another repo lands on the pane's own).
    None for every failure that proves nothing: network, auth, rate limit, a repository
    this login cannot see. With an export of GitHub configured (pr_export.py) it is read
    there instead, at no API cost, and `seen` (when the pane first named it) lets the
    export disprove it."""
    if pr_export.configured():
        return pr_export.shared().title(repo, number, seen)
    owner, _, name = repo.partition("/")
    stdout = run_gh(["api", "graphql", "-f", f"query={_PR_QUERY}", "-f", f"owner={owner}",
                     "-f", f"name={name}", "-F", f"number={number}"], 8, stopping)
    try:
        reply = json.loads(stdout or "")
        pr = reply["data"]["repository"]["pullRequest"]
        if pr is None:
            where = ["repository", "pullRequest"]
            missing = any(e.get("type") == "NOT_FOUND" and e.get("path") == where
                          for e in reply["errors"])
            return {"title": None, "state": "MISSING"} if missing else None
        title, state = pr.get("title"), pr.get("state")
        return {
            "title": title.strip()[:300] if isinstance(title, str) and title.strip() else None,
            "state": state if state in ("OPEN", "MERGED", "CLOSED") else None,
            "draft": pr.get("isDraft") is True,
        }
    except (ValueError, AttributeError, LookupError, TypeError):
        return None


def _lookup(repo: str, number: int, stopping: Event, seen: float | None) -> dict | None:
    """fetch_pr's answer, an absence stamped with the mention it was proven for."""
    info = fetch_pr(repo, number, stopping, seen)
    return {**info, "seen": seen} if (info or {}).get("state") == "MISSING" else info


def read_prs(refs: list[tuple[str, int]], fields: str,
             until: float = float("inf")) -> dict[tuple[str, int], dict]:
    """`fields` of many PRs, fifty a request; one GitHub can't answer for, or hasn't `until`
    then (time.monotonic), is left out."""
    found = {}
    for at in range(0, len(refs), 50):
        if (left := min(20, until - time.monotonic())) <= 0:
            break
        asked = refs[at:at + 50]
        body = " ".join(
            f"p{i}: repository(owner: {json.dumps(repo.partition('/')[0])}, "
            f"name: {json.dumps(repo.partition('/')[2])}) "
            f"{{ pullRequest(number: {number}) {{ {fields} }} }}"
            for i, (repo, number) in enumerate(asked))
        try:
            data = json.loads(run_gh(["api", "graphql", "-f", f"query={{ {body} }}"], left) or "")
            data = data.get("data") or {}
        except (ValueError, AttributeError):
            continue
        for i, ref in enumerate(asked):
            if pr := (data.get(f"p{i}") or {}).get("pullRequest"):
                found[ref] = pr
    return found


class PRTitles:
    """Shared by the watcher's full pass and its input-driven reads, which take turns on
    _lock; workers only return results, never mutate state."""

    def __init__(self):
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pr-title")
        self._pending = {}
        self._cache = {}
        self._closed = False
        self._stopping = Event()
        self._lock = Lock()

    def close(self):
        self._closed = True
        self._stopping.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def enrich(self, prs: list[dict]) -> list[dict]:
        """Titled copies of the PRs, each with its state once read and saying which are
        drafts; nonexistent ones are dropped. A merged or closed one keeps its state, a merged
        one never looked up again: the Links hide them (shown), the Stale view's verdict reads
        them (stale.py)."""
        with self._lock:
            return self._enrich(prs)

    def _enrich(self, prs: list[dict]) -> list[dict]:
        now = time.monotonic()
        for key, future in list(self._pending.items()):
            if future.done():
                info = None if future.cancelled() else future.result()
                old = self._cache.get(key, (0, None))[1]
                self._cache.pop(key, None)
                self._cache[key] = (now + (900 if info else 60), info or old)
                del self._pending[key]
        while len(self._cache) > 512:
            del self._cache[next(iter(self._cache))]
        out = []
        for pr in prs:
            if pr.get("state") == "MERGED":  # final; a closed PR can be reopened
                out.append(pr)
                continue
            key = (pr["repo"].lower(), pr["number"])
            expires, info = self._cache.get(key, (0, None))
            # An absence proven for a mention is final for it, never looked up again (its
            # number is no PR); one named since shows, unknown, and is checked when due.
            missing = (info or {}).get("state") == "MISSING"
            proven = missing and (pr.get("seen") or 0) <= (info.get("seen") or 0)
            if missing and not proven:
                info = None
            if (not self._closed and not proven and expires <= now
                    and key not in self._pending and len(self._pending) < 2):
                try:
                    self._pending[key] = self._pool.submit(_lookup, *key, self._stopping,
                                                          pr.get("seen"))
                except RuntimeError:
                    # stop() runs on the event loop while enrich() runs in a worker.
                    if not self._closed:
                        raise
            if proven:
                continue  # never there: no link worth showing
            title = (info or {}).get("title")  # a draft marked ready stops being one
            out.append({**pr, **({"title": title} if title else {}),
                        **({"draft": info.get("draft", False)} if info else {}),
                        **({"state": info["state"]} if (info or {}).get("state") else {})})
        return out


def shown(prs: list[dict], current: list[dict] | None = None) -> list[dict]:
    """The PRs still worth a link: those finished upstream are not, unless the latest read
    still works on one (`current`, its working PRs): an ask about a PR merged meanwhile."""
    now = {(pr["repo"].lower(), pr["number"]) for pr in current or ()}
    return [pr for pr in prs
            if pr.get("state") not in FINISHED or (pr["repo"].lower(), pr["number"]) in now]
