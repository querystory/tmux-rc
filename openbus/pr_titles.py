"""Bounded, asynchronous GitHub lookups: the titles and states of the PRs on panes, and the
status of every open PR the user has. Never block pane classification."""

from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from threading import Event, Lock

from . import agent_history

FINISHED = ("MERGED", "CLOSED")

# Reading a few hundred open PRs takes GitHub over a minute, in pages of 15 as it refuses a
# query past ten seconds. So that is a sweep's; the reads between ask for what changed.
SWEEP, CHANGES, PAGE = 900, 25, 15
DIFF_LINES = 400  # shown of one file's diff
LATE = 120  # seconds of updates asked for again: GitHub's search index lags the PRs
LANDED = 48 * 3600  # how long a merged PR is still news
STATUS = """number title url state isDraft createdAt updatedAt mergedAt viewerDidAuthor body
isInMergeQueue headRefName headRefOid baseRefName changedFiles
repository { nameWithOwner } author { login } mergeable mergeStateStatus reviewDecision
files(first: 100) { nodes { path additions deletions } }
reviewRequests(first: 10) { nodes { requestedReviewer {
  __typename ... on User { login } ... on Team { name } ... on Bot { login } } } }
reviewThreads(last: 100) { totalCount nodes { isResolved } }
older: reviewThreads(first: 100) { nodes { isResolved } }
reviews(last: 100) { nodes { author { __typename login } state submittedAt body commit { oid } } }
recent: commits(last: 4) { nodes { commit { oid parents(first: 1) { totalCount } } } }
commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state
  contexts(first: 60) { nodes { ... on CheckRun { name conclusion } ... on StatusContext {
    context state } } } } } } }"""
_OPEN_QUERY = ("query($q:String!,$after:String){rateLimit{remaining limit}"
               f"search(query:$q,type:ISSUE,first:{PAGE},after:$after){{"
               f"pageInfo{{hasNextPage endCursor}} nodes{{...on PullRequest{{{STATUS}}}}}}}}}")
# Who opened each thread and who spoke last: a connection per thread, so read only for a PR
# with some unresolved, and again only once it changes.
_THREAD = """nodes { isResolved opener: comments(first: 1) { totalCount nodes {
  author { __typename login } } } last: comments(last: 1) { nodes { author { login } } } }"""
THREADS = (f"reviewThreads(last: 100) {{ totalCount {_THREAD} }} "
           f"older: reviewThreads(first: 100) {{ {_THREAD} }}")
CAP = 3  # qs-review's last round: its findings are fixed and answered, not reviewed again
# What a qs-review says a change does beyond its code: the block its summary ends with, a line
# each of "<name> | <word> | <reason> | <path:line>", after one that says IMPACT.
IMPACT = {"Complexity": ("lower", "same", "higher", "unclear"),
          "Irreversible": ("none", "yes", "unclear"),
          "LLM": ("none", "cheaper", "costlier", "same", "mixed", "unclear"),
          "Performance": ("none", "better", "worse", "mixed", "unclear")}
QS_REVIEW = "<!-- qs-review -->"  # heads each round qs-review posts, as its app or as the user
COPILOT = "copilot-pull-request-reviewer"
BOTS = {COPILOT: "Copilot"}  # a reviewer's login, as the page names it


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


def read_files(repo: str, number: int) -> list[dict] | None:
    """A PR's changed files, a hundred at most, each with its diff's first lines; None when
    GitHub doesn't answer. One nobody reads line by line has no diff."""
    try:
        files = json.loads(run_gh(["api", f"repos/{repo}/pulls/{number}/files?per_page=100"], 20)
                           or "")
        return [{"path": f["filename"], "added": f["additions"], "removed": f["deletions"],
                 "diff": "\n".join(lines[:DIFF_LINES]), "more": max(0, len(lines) - DIFF_LINES)}
                for f in files for lines in [(f.get("patch") or "").splitlines()
                                             if kind(f["filename"]) != "unread" else []]]
    except (ValueError, LookupError, TypeError):
        return None


def _when(stamp: str | None) -> float:
    return datetime.fromisoformat(stamp).timestamp() if stamp else 0.0


LOCKS = ("*.lock", "*-lock.json", "*-lock.yaml", "go.sum")
# Nobody wrote or reads these lines: they are no measure of a change.
UNREAD = (*LOCKS, "*.png", "*.jpg", "*.jpeg", "*.gif", "*.webp", "*.svg", "*.ico", "*.pdf",
          "*.woff*", "*.min.js", "*.min.css", "*.map", "*.snap", "*.pb.go", "*_pb2.py", "*.gen.*",
          "*generated*")
# What the changed files alone prove, by their paths: a lock file moves only with what it
# locks, where a manifest may have changed in any other way.
FLAGS = {
    "Prompt or model changed": ("*prompt*",),
    "Dependencies changed": (*LOCKS, "go.mod", "requirements*.txt"),
    "Workflow changed": (".github/workflows/*", ".github/actions/*", ".gitlab-ci.yml",
                         ".circleci/*", "cloudbuild*.yaml", "jenkinsfile")}


def _like(path: str, globs: tuple[str, ...]) -> bool:
    """Whether a path, or its file name, matches one of the globs (which are lowercase)."""
    path = path.lower()
    return any(fnmatchcase(path, g) or fnmatchcase(path.rpartition("/")[2], g) for g in globs)


def kind(path: str) -> str:
    """Whether a changed file is tests, docs, code, or one nobody reads line by line."""
    *dirs, name = path.lower().split("/")
    if _like(path, UNREAD):
        return "unread"
    if {"test", "tests", "e2e", "__tests__"} & set(dirs) or name.startswith("test_") \
            or any(mark in name for mark in ("_test.", ".test.", ".spec.")):
        return "tests"
    return "docs" if {"doc", "docs"} & set(dirs) \
        or (name.endswith((".md", ".mdx", ".rst", ".txt")) and not _like(path, FLAGS[
            "Prompt or model changed"])) else "code"


def flags(paths: list[str]) -> list[str]:
    """The FLAGS these changed files raise. A test or a document about a prompt is no prompt."""
    return [flag for flag, globs in FLAGS.items() if any(
        _like(p, globs) and kind(p) not in ("tests", "docs") for p in paths)]


def _all_threads(pr: dict) -> list[dict]:
    """The threads one read covers, the newest 100 and the oldest, each once."""
    newest = pr["reviewThreads"]
    return pr["older"]["nodes"][:max(0, newest["totalCount"] - 100)] + newest["nodes"]


def unanswered(pr: dict, author: str | None) -> dict[str, dict[str, int]]:
    """The unresolved threads (THREADS) the author has not answered, by who opened them:
    {"bots": {name: how many}, "people": {login: how many}}. qs-review may post as the author,
    so a thread of one comment waits for an answer whoever wrote it."""
    out = {"bots": {}, "people": {}}
    for t in _all_threads(pr):
        opener = (t["opener"]["nodes"] or [{}])[0].get("author") or {}
        last = (t["last"]["nodes"] or [{}])[0].get("author") or {}
        if t["isResolved"] or (last.get("login") == author and t["opener"]["totalCount"] > 1):
            continue
        login = opener.get("login") or "someone"
        mine = login == author
        side = out["bots" if mine or opener.get("__typename") == "Bot" else "people"]
        name = "qs-review" if mine else BOTS.get(login, login)
        side[name] = side.get(name, 0) + 1
    return out


def _current(pr: dict) -> set[str]:
    """The commits a review of which still stands: the head, and behind a head that only
    merged another branch in (two parents), the commit it did that to. GitHub gives no
    cheaper word on what such a merge changed, so one that resolved a conflict passes too."""
    out = set()
    for n in reversed(pr["recent"]["nodes"]):
        out.add(n["commit"]["oid"])
        if n["commit"]["parents"]["totalCount"] < 2:
            break
    return out


def impact(summary: str) -> list[dict] | None:
    """The IMPACT lines of a review's summary, None where its shape is not exact: a model
    wrote it, so a word outside the list, or a line missing, is no answer."""
    _, found, block = summary.replace("\r", "").rpartition("\nIMPACT\n")
    rows = [[c.strip() for c in line.split("|")]
            for line in block.strip().split("\n")[:len(IMPACT)]]
    if not found or [r[0] for r in rows] != list(IMPACT) \
            or any(len(r) != 4 or r[1] not in IMPACT[r[0]] for r in rows):
        return None
    return [{"name": name, "word": word, "why": why[:300] if why != "-" else "",
             "where": where[:200] if where != "-" else ""} for name, word, why, where in rows]


def facts(pr: dict) -> dict:
    """What a PR's card (pull_requests.py) is built from, out of its STATUS fields."""
    reviews, threads = pr["reviews"]["nodes"], _all_threads(pr)
    commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
    roll = commit.get("statusCheckRollup") or {}
    author = (pr["author"] or {}).get("login")
    current = _current(pr)
    def covers(r: dict) -> bool: return (r["commit"] or {}).get("oid") in current
    people, stands = {}, set()  # each other person's last decisive review, else their last
    for r in reviews:
        who = r["author"] or {}
        if who.get("__typename") == "User" and who["login"] != author and (
                r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
                or who["login"] not in people):
            people[who["login"]] = r["state"]  # comment; and whose covers the head
            (stands.add if covers(r) else stands.discard)(who["login"])
    copilot = [r for r in reviews if (r["author"] or {}).get("login") == COPILOT]
    # Anyone can write the marker: a round is its app's, or the author's own run of it.
    rounds = [r for r in reviews if r["body"].startswith(QS_REVIEW) and (
        (r["author"] or {}).get("__typename") == "Bot"
        or (r["author"] or {}).get("login") == author)]
    judged = next(((r, lines) for r in reversed(rounds) if (lines := impact(r["body"]))), None)
    asked = [a for n in pr["reviewRequests"]["nodes"] if (a := n["requestedReviewer"])]
    changed, size, areas = pr["files"]["nodes"], {}, {}
    for f in changed:
        was = size.setdefault(kind(f["path"]), [0, 0])
        was[0] += f["additions"]
        was[1] += f["deletions"]
        area = f["path"].partition("/")[0] if "/" in f["path"] else "the top folder"
        areas[area] = areas.get(area, 0) + f["additions"] + f["deletions"]
    return {
        "repo": pr["repository"]["nameWithOwner"], "number": pr["number"], "title": pr["title"],
        "url": pr["url"], "state": pr["state"], "author": author, "mine": pr["viewerDidAuthor"],
        "body": pr["body"] or "", "branch": pr["headRefName"], "base": pr["baseRefName"],
        "updated_at": pr["updatedAt"], "merged_at": _when(pr["mergedAt"]),
        "opened_at": _when(pr["createdAt"]),
        # What someone did to it: updatedAt also moves when a bot edits a comment.
        "touched_at": max([_when(pr["createdAt"]), _when(commit.get("committedDate"))]
                          + [_when(r["submittedAt"]) for r in reviews]),
        "draft": pr["isDraft"], "queued": pr["isInMergeQueue"],
        "conflicts": pr["mergeable"] == "CONFLICTING", "merge": pr["mergeStateStatus"],
        "ci": {None: "none", "SUCCESS": "green", "FAILURE": "red", "ERROR": "red"}.get(
            roll.get("state"), "running"),
        "failed": [c.get("name") or c.get("context") for c in (roll.get("contexts") or {
            "nodes": []})["nodes"] if (c.get("conclusion") or c.get("state")) in (
                "FAILURE", "ERROR", "TIMED_OUT", "CANCELLED")],
        # Past the 200 one read covers, the rest count as open: never clean unseen.
        "threads": pr["reviewThreads"]["totalCount"] - sum(t["isResolved"] for t in threads),
        "open": None,  # of those, the unanswered ones, once read (unanswered)
        "impact": judged and {"lines": judged[1], "older": not covers(judged[0])},
        "rounds": len(rounds), "copilot": bool(copilot),
        # Whether each one's last review still stands for what would merge.
        "rounds_stand": bool(rounds) and (covers(rounds[-1]) or len(rounds) >= CAP),
        "copilot_stands": bool(copilot) and covers(copilot[-1]),
        "copilot_asked": any(a.get("login") == COPILOT for a in asked),
        "asked": [a.get("login") or a.get("name") for a in asked if a["__typename"] != "Bot"],
        "people": people, "stands": sorted(stands), "decision": pr["reviewDecision"],
        "head": pr["headRefOid"], "size": size, "files": pr["changedFiles"],
        # GitHub lists a hundred of them: past that, size and areas are of those alone.
        "counted": len(changed), "areas": sorted(areas, key=areas.get, reverse=True),
        "flags": flags([f["path"] for f in changed]),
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
        # (repo, number) -> facts; each replaced whole, by the one read at a time
        self._open, self._landed = {}, {}
        self._reviews = set()  # those of _open by someone else, waiting for the user's review
        self._reading = None
        self._read_at = self._swept_at = self._next = 0.0
        self._failed, self._points = False, 1.0  # the share of GitHub's hourly points left
        self._asked = set()  # panes' PRs looked up by name since the last sweep

    def close(self):
        self._closed = True
        self._stopping.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def open_prs(self, refs: set[tuple[str, int]]) -> dict:
        """The user's open PRs and `refs`, the panes', as last read, and those just merged,
        starting the next read when one is due: nothing is read unless someone asks. `read_at`
        is when the values were last known good, `complete` whether every open PR has been
        read once."""
        with self._lock:
            if (not self._closed and (self._reading is None or self._reading.done())
                    and time.time() >= self._next):
                self._reading = self._pool.submit(self._refresh, refs)
        return {"prs": list(self._open.values()), "landed": list(self._landed.values()),
                "reviews": self._reviews,
                "read_at": self._read_at or None, "complete": self._swept_at > 0,
                "failed": self._failed}

    def _refresh(self, refs: set[tuple[str, int]]) -> None:
        now = time.time()
        sweep = now - self._swept_at >= SWEEP
        try:  # over its limits GitHub answers with null PRs, which raise
            if sweep:
                agent_history.reconcile()  # who worked on what since: Codex has no hook for it
                self._sweep(now, refs)
            else:  # finished ones too, or a merge would go unseen
                found = self._search(f"author:@me updated:>={_stamp(self._read_at - LATE)}")
                self._name(self._open, refs, found)
        except (ValueError, LookupError, TypeError):
            self._failed, self._next = True, time.time() + 60
            return
        self._landed = {k: f for k, f in self._landed.items() if f["merged_at"] > now - LANDED}
        self._read_at, self._failed = now, False
        if sweep:
            self._swept_at = now
        # GitHub's hourly points are shared with every agent the user runs.
        self._next = now + (CHANGES if self._points > 0.2 else SWEEP)

    def _sweep(self, now: float, refs: set[tuple[str, int]]) -> None:
        found = self._search("author:@me is:open archived:false")
        self._search(f"author:@me is:merged merged:>={_stamp(now - LANDED)}")
        self._asked = set()
        # One of the user's no longer listed is finished.
        self._name({k: f for k, f in self._open.items() if k in found or not f["mine"]},
                   refs, found)

    def _search(self, which: str) -> dict:
        """The PRs GitHub's search lists, kept page by page: a first sweep shows as
        it goes."""
        found, after, more = {}, None, True
        while more:
            args = ["api", "graphql", "-f", f"query={_OPEN_QUERY}",
                    "-f", f"q=is:pr sort:updated-desc {which}",
                    *(["-f", f"after={after}"] if after else [])]
            for left in (2, 1, 0):  # one slow page of twenty must not start the sweep over
                try:
                    data = json.loads(run_gh(args, 30, self._stopping) or "")["data"]
                    page, read = data["search"], {_ref(f): f for f in map(
                        facts, data["search"]["nodes"])}
                    break
                except (ValueError, LookupError, TypeError):
                    if not left or self._stopping.is_set():
                        raise
            self._points = data["rateLimit"]["remaining"] / data["rateLimit"]["limit"]
            found |= self._keep(read, self._open)
            more, after = page["pageInfo"]["hasNextPage"], page["pageInfo"]["endCursor"]
        return found

    def _name(self, known: dict, refs: set[tuple[str, int]], found: dict) -> None:
        """Read what the search that `found` some of the user's can't say: others' PRs, those
        waiting for the user's review and those on panes, and checks or a merge test that
        ended since."""
        asked = self._search("-author:@me is:open archived:false review-requested:@me")
        self._reviews = set(asked)
        known = {k: f for k, f in {**known, **asked}.items()
                 if f["mine"] or k in refs or k in asked}
        rest = {k for k, f in known.items()
                if not f["mine"] or f["ci"] == "running" or f["merge"] == "UNKNOWN"}
        rest = (rest | (refs - known.keys() - self._asked)) - found.keys() - asked.keys()
        self._asked |= refs
        named = read_prs(sorted(rest), STATUS, PAGE, self._stopping).values()
        self._keep({_ref(f): f for f in map(facts, named)}, known)

    def _keep(self, read: dict, known: dict) -> dict:
        """File what was `read` with the `known`: open, just merged, or gone."""
        asking = []
        for k, f in read.items():
            was = known.get(k) or {}
            if not f["threads"]:
                f["open"] = {"bots": {}, "people": {}}
            elif [was.get(w) for w in ("updated_at", "threads")] == [f["updated_at"], f["threads"]]:
                f["open"] = was["open"]
            if f["open"] is None and f["state"] == "OPEN" and not f["draft"]:
                asking.append(k)
        for k, pr in read_prs(asking, THREADS, PAGE, self._stopping).items():
            read[k]["open"] = unanswered(pr, read[k]["author"])
        self._open = {k: f for k, f in {**known, **read}.items() if f["state"] == "OPEN"}
        self._landed = {**self._landed, **{k: f for k, f in read.items()
                                           if f["state"] == "MERGED" and f["mine"]}}
        return read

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


def _ref(f: dict) -> tuple[str, int]:
    return f["repo"].lower(), f["number"]


def _stamp(at: float) -> str:
    return f"{datetime.fromtimestamp(at, UTC):%Y-%m-%dT%H:%M:%SZ}"


def shown(prs: list[dict], current: list[dict] | None = None) -> list[dict]:
    """The PRs still worth a link: those finished upstream are not, unless the latest read
    still works on one (`current`, its working PRs): an ask about a PR merged meanwhile."""
    now = {(pr["repo"].lower(), pr["number"]) for pr in current or ()}
    return [pr for pr in prs
            if pr.get("state") not in FINISHED or (pr["repo"].lower(), pr["number"]) in now]
