"""Bounded, asynchronous GitHub title/state lookup; never block pane classification."""

from __future__ import annotations

import json
import math
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

from . import pr_export

FINISHED = ("MERGED", "CLOSED")


def run_gh(args: list[str], timeout: float, stopping: Event | None = None) -> str | None:
    """gh's stdout whatever its exit status (a GraphQL reply with partial errors still
    carries data); None when gh is missing, times out, or ``stopping`` is set."""
    try:
        with subprocess.Popen(["gh", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as process:
            deadline = time.monotonic() + timeout
            while True:
                if (stopping is not None and stopping.is_set()) or time.monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    return None
                try:
                    return process.communicate(timeout=0.1)[0]
                except subprocess.TimeoutExpired:
                    continue
    except (OSError, subprocess.SubprocessError):
        return None


_PR_QUERY = ("query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name)"
             "{pullRequest(number:$number){title state isDraft}}}")


def fetch_pr(repo: str, number: int, stopping: Event | None = None) -> dict | None:
    """The PR's title and state, or None for every failure that proves nothing: network,
    auth, rate limit, a repository this login cannot see. State MISSING (a bare #N about
    another repo lands on the pane's own) comes two ways. With an export of GitHub configured
    (pr_export.py), read instead at no API cost for each repository it covers, from a bucket
    export that has passed the number: no PR, whenever named. Else from GitHub itself answering
    that there is no such PR, with `at`, when it was asked: a number may be a PR's later, so it
    disproves only what was named before."""
    if pr_export.configured() and ((found := pr_export.shared().title(repo, number))
                                   or pr_export.shared().covers(repo)):
        return found or ({"title": None, "state": "MISSING"}
                         if pr_export.shared().disowns(repo, number) else None)
    owner, _, name = repo.partition("/")
    asked = time.time()  # what was named before the question was put
    stdout = run_gh(["api", "graphql", "-f", f"query={_PR_QUERY}", "-f", f"owner={owner}",
                     "-f", f"name={name}", "-F", f"number={number}"], 8, stopping)
    try:
        reply = json.loads(stdout or "")
        pr = reply["data"]["repository"]["pullRequest"]
        if pr is None:
            where = ["repository", "pullRequest"]
            missing = any(e.get("type") == "NOT_FOUND" and e.get("path") == where
                          for e in reply["errors"])
            return {"title": None, "state": "MISSING", "at": asked} if missing else None
        title, state = pr.get("title"), pr.get("state")
        return {
            "title": title.strip()[:300] if isinstance(title, str) and title.strip() else None,
            "state": state if state in ("OPEN", "MERGED", "CLOSED") else None,
            "draft": pr.get("isDraft") is True,
        }
    except (ValueError, AttributeError, LookupError, TypeError):
        return None


def named(repo: str, number: int, fields: str) -> str:
    """The part of a query that reads `fields` of a PR."""
    owner, _, name = repo.partition("/")
    return (f"repository(owner: {json.dumps(owner)}, name: {json.dumps(name)}) "
            f"{{ pullRequest(number: {number}) {{ {fields} }} }}")


def ask(parts: list[str], also: str = "", stopping: Event | None = None) -> dict:
    """GitHub's reply to one query of `parts`, whose answers it names p0, p1 and so on; {} for
    none."""
    body = " ".join([*(f"p{i}: {part}" for i, part in enumerate(parts)), also])
    try:
        reply = json.loads(run_gh(["api", "graphql", "-f", f"query={{ {body} }}"], 20, stopping)
                           or "")
    except ValueError:
        return {}
    return reply if isinstance(reply, dict) else {}


def read_prs(refs: list[tuple[str, int]], fields: str) -> dict[tuple[str, int], dict]:
    """`fields` of many PRs, fifty a request; one GitHub can't answer for is left out."""
    found = {}
    for at in range(0, len(refs), 50):
        asked = refs[at:at + 50]
        data = ask([named(*ref, fields) for ref in asked]).get("data") or {}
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
            if (not self._closed and expires <= now and key not in self._pending
                    and len(self._pending) < 2):
                try:
                    self._pending[key] = self._pool.submit(fetch_pr, *key, self._stopping)
                except RuntimeError:
                    # stop() runs on the event loop while enrich() runs in a worker.
                    if not self._closed:
                        raise
            if (info or {}).get("state") == "MISSING":
                if (pr.get("seen") or 0) <= info.get("at", math.inf):
                    continue  # never there when named: no link worth showing
                info = None  # named since GitHub said so: shown, and checked again when due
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
