"""Bounded, asynchronous GitHub lookups: the titles and states of the PRs on panes, and the
status of every open PR the user has. Never block pane classification."""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Event, Lock

FINISHED = ("MERGED", "CLOSED")

# Reading a few hundred open PRs takes GitHub over a minute, in pages of 15 as it refuses a
# query past ten seconds. So that is a sweep's; the reads between ask for what changed.
SWEEP, CHANGES, PAGE = 900, 25, 15
LATE = 120  # seconds of updates asked for again: GitHub's search index lags the PRs
STATUS = """number title url state isDraft updatedAt viewerDidAuthor isInMergeQueue
headRefName baseRefName repository { nameWithOwner } author { login }
mergeable mergeStateStatus reviewDecision
reviewRequests(first: 1) { totalCount }
reviewThreads(last: 100) { totalCount nodes { isResolved } }
older: reviewThreads(first: 100) { nodes { isResolved } }
reviews(last: 100) { nodes { author { __typename login } state submittedAt body } }
commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } }"""
_OPEN_QUERY = ("query($q:String!,$after:String){rateLimit{remaining limit}"
               f"search(query:$q,type:ISSUE,first:{PAGE},after:$after){{"
               f"pageInfo{{hasNextPage endCursor}} nodes{{...on PullRequest{{{STATUS}}}}}}}}}")
QS_REVIEW = "<!-- qs-review -->"  # heads each round qs-review posts, as its app or as the user
COPILOT = "copilot-pull-request-reviewer"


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
    """The PR's title and state; state MISSING only when GitHub itself answers that the
    repository has no such PR (a bare #N about another repo lands on the pane's own).
    None for every failure that proves nothing: network, auth, rate limit, a repository
    this login cannot see."""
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


def read_prs(refs: list[tuple[str, int]], fields: str, size: int = 50,
             stopping: Event | None = None) -> dict[tuple[str, int], dict]:
    """`fields` of many PRs, `size` a request; one GitHub can't answer for is left out."""
    found = {}
    for at in range(0, len(refs), size):
        asked = refs[at:at + size]
        body = " ".join(
            f"p{i}: repository(owner: {json.dumps(repo.partition('/')[0])}, "
            f"name: {json.dumps(repo.partition('/')[2])}) "
            f"{{ pullRequest(number: {number}) {{ {fields} }} }}"
            for i, (repo, number) in enumerate(asked))
        try:
            data = json.loads(run_gh(["api", "graphql", "-f", f"query={{ {body} }}"], 20,
                                     stopping) or "")
            data = data.get("data") or {}
        except (ValueError, AttributeError):
            continue
        for i, ref in enumerate(asked):
            if pr := (data.get(f"p{i}") or {}).get("pullRequest"):
                found[ref] = pr
    return found


def facts(pr: dict) -> dict:
    """What a PR's turn (pull_requests.turn) is judged on, from its STATUS fields."""
    reviews, total = pr["reviews"]["nodes"], pr["reviewThreads"]["totalCount"]
    threads = pr["older"]["nodes"][:max(0, total - 100)] + pr["reviewThreads"]["nodes"]
    commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
    author = (pr["author"] or {}).get("login")
    verdicts = {}  # each other person's last decisive review
    for r in reviews:
        who = r["author"] or {}
        if who.get("__typename") == "User" and who["login"] != author and r["state"] in (
                "APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            verdicts[who["login"]] = r
    refused = {who: r for who, r in verdicts.items() if r["state"] == "CHANGES_REQUESTED"}
    return {
        "repo": pr["repository"]["nameWithOwner"], "number": pr["number"], "title": pr["title"],
        "url": pr["url"], "state": pr["state"], "author": author, "mine": pr["viewerDidAuthor"],
        "updated_at": pr["updatedAt"], "draft": pr["isDraft"], "queued": pr["isInMergeQueue"],
        "branch": pr["headRefName"], "base": pr["baseRefName"],
        "conflicts": pr["mergeable"] == "CONFLICTING", "merge": pr["mergeStateStatus"],
        "ci": {None: "none", "SUCCESS": "pass", "FAILURE": "fail", "ERROR": "fail"}.get(
            (commit.get("statusCheckRollup") or {}).get("state"), "running"),
        # Past the 200 one read covers, the rest count as open: never clean unseen.
        "threads": total - sum(t["isResolved"] for t in threads),
        "rounds": sum((r["author"] or {}).get("login") == COPILOT or QS_REVIEW in r["body"]
                      for r in reviews),
        "needs_approval": pr["reviewDecision"] in ("REVIEW_REQUIRED", "CHANGES_REQUESTED"),
        "approved": not refused and any(r["state"] == "APPROVED" for r in verdicts.values()),
        "asked": pr["reviewRequests"]["totalCount"] > 0 or bool(verdicts),
        "refused_by": sorted(refused),
        # Whether the changes a person asked for still wait for a commit.
        "refused": max((r["submittedAt"] for r in refused.values()), default="")
        > (commit.get("committedDate") or ""),
    }


class PRTitles:
    """Shared by the watcher's full pass and its input-driven reads, which take turns on
    _lock; workers only return results, never mutate state."""

    def __init__(self):
        # Two for titles (_enrich submits no more), one for the open PRs.
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="pr-title")
        self._pending = {}
        self._cache = {}
        self._closed = False
        self._stopping = Event()
        self._lock = Lock()
        self._open = {}  # (repo, number) -> facts; replaced whole, by the one read at a time
        self._reading = None
        self._read_at = self._swept_at = self._next = 0.0
        self._failed = False
        self._asked = set()  # panes' PRs looked up by name since the last sweep

    def close(self):
        self._closed = True
        self._stopping.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def open_prs(self, refs: set[tuple[str, int]]) -> dict:
        """The user's open PRs and `refs`, the panes', as last read, starting the next read
        when one is due: nothing is read unless someone asks. `read_at` is when the values
        were last known good, `complete` whether every open PR has been read once."""
        with self._lock:
            if (not self._closed and (self._reading is None or self._reading.done())
                    and time.time() >= self._next):
                self._reading = self._pool.submit(self._refresh, refs)
        return {"prs": list(self._open.values()), "read_at": self._read_at or None,
                "complete": self._swept_at > 0, "failed": self._failed}

    def _refresh(self, refs: set[tuple[str, int]]) -> None:
        now = time.time()
        sweep = now - self._swept_at >= SWEEP
        if sweep:
            which = "is:open archived:false"
        else:  # finished ones too, or a merge would go unseen
            since = datetime.fromtimestamp(self._read_at - LATE, UTC)
            which = f"updated:>={since:%Y-%m-%dT%H:%M:%SZ}"
        try:  # over its limits GitHub answers with null PRs, which raise
            rate = self._read_open(which, sweep, refs)
        except (ValueError, LookupError, TypeError):
            self._failed, self._next = True, time.time() + 60
            return
        self._read_at, self._failed = now, False
        if sweep:
            self._swept_at = now
        # GitHub's hourly points are shared with every agent the user runs.
        self._next = now + (CHANGES if rate["remaining"] >= rate["limit"] / 5 else SWEEP)

    def _read_open(self, which: str, sweep: bool, refs: set[tuple[str, int]]) -> dict:
        """Read the user's PRs the search `which` lists, then by name those it can't; returns
        GitHub's rate limit."""
        found, after, more = {}, None, True
        while more:
            reply = json.loads(run_gh(
                ["api", "graphql", "-f", f"query={_OPEN_QUERY}",
                 "-f", f"q=is:pr author:@me sort:updated-desc {which}",
                 *(["-f", f"after={after}"] if after else [])], 30, self._stopping) or "")
            page = reply["data"]["search"]
            found.update(_by_ref(page["nodes"]))
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"]["endCursor"]
            self._open = _still_open({**self._open, **found})  # a first sweep shows as it goes
        known = self._open
        if sweep:  # one of the user's no longer listed is finished
            known = {k: f for k, f in known.items() if k in found or not f["mine"]}
            self._asked = set()
        # What the search can't say: others' PRs, and checks or a merge test that ended since.
        rest = {k for k, f in known.items()
                if not f["mine"] or f["ci"] == "running" or f["merge"] == "UNKNOWN"}
        rest = (rest | (refs - known.keys() - self._asked)) - found.keys()
        self._asked |= refs
        named = read_prs(sorted(rest), STATUS, PAGE, self._stopping)
        self._open = _still_open({**known, **_by_ref(named.values())})
        return reply["data"]["rateLimit"]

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
                continue  # never there: no link worth showing
            title = (info or {}).get("title")  # a draft marked ready stops being one
            out.append({**pr, **({"title": title} if title else {}),
                        **({"draft": info.get("draft", False)} if info else {}),
                        **({"state": info["state"]} if (info or {}).get("state") else {})})
        return out


def _by_ref(prs) -> dict[tuple[str, int], dict]:
    return {(f["repo"].lower(), f["number"]): f for f in map(facts, prs)}


def _still_open(prs: dict) -> dict:
    return {k: f for k, f in prs.items() if f["state"] == "OPEN"}


def shown(prs: list[dict], current: list[dict] | None = None) -> list[dict]:
    """The PRs still worth a link: those finished upstream are not, unless the latest read
    still works on one (`current`, its working PRs): an ask about a PR merged meanwhile."""
    now = {(pr["repo"].lower(), pr["number"]) for pr in current or ()}
    return [pr for pr in prs
            if pr.get("state") not in FINISHED or (pr["repo"].lower(), pr["number"]) in now]
