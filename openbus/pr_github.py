"""What GitHub says of the pull requests the page tracks, asked through the user's own GitHub CLI:
the source where no export is set (pr_export.py), with the same rows, so the page works as soon
as `gh` is signed in.

It reads only the PRs it is asked for, when someone looks or, twice an hour, for the merge nudge:
each open one about every LOOK seconds, its reviews again only once GitHub says it changed. A
PR is kept whole or not at all: while a page of its threads or reviews can't be read, what was
read before stands and `failed` says why, so an unread thread never passes for a resolved one."""
from __future__ import annotations

import json
import logging
import math
import shutil
import time
from threading import Event

from . import pr_export
from .pr_export import CI_SHOTS, bot, finding, moved, reviewed, when
from .pr_titles import ask, named, run_gh

logger = logging.getLogger(__name__)
LOOK = 120  # seconds between two reads of an open PR
ENDED = 3600  # and of a closed one, or a number that is no PR: either could still change
SPARE = 500  # points of the hourly allowance (5,000) left for the user and their agents
MISSING = ("GitHub CLI isn't installed. Install it from cli.github.com on the machine tmux-rc runs "
           "on, then run: gh auth login")
FULL = "GitHub's hourly allowance is nearly used up, so this waits for the next"
SIGNED_OUT = "GitHub CLI isn't signed in. On the machine tmux-rc runs on, run: gh auth login"

# Read every time: resolving a thread or finishing a check may not count as an update.
_NOW = """title url state isDraft createdAt updatedAt headRefOid headRefName baseRefName additions
 deletions reviewDecision mergeable author { __typename login }
 baseRepository { defaultBranchRef { name } } reviewRequests(first: 100) { nodes {
 requestedReviewer { __typename ... on User { login } ... on Bot { login } } } }
 commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } }"""
_THREADS = "reviewThreads(first: 100%s) { pageInfo { hasNextPage endCursor } nodes { isResolved } }"
# Read when the PR has changed; the comments, for CI's screenshots alone, once the rest is shown.
_COMMENTS = """comments(first: 100%s) { pageInfo { hasNextPage endCursor } nodes {
 body author { __typename login } } }"""
_REVIEWS = """reviews(first: 100%s) { pageInfo { hasNextPage endCursor } nodes {
 id state submittedAt body author { __typename login } } }"""
_FOUND = """node(id: %s) { ... on PullRequestReview { comments(first: 100) { nodes {
 body path url } } } }"""
CI = {"SUCCESS": "passed", "FAILURE": "failed", "ERROR": "failed", "PENDING": "running",
      "EXPECTED": "running", None: "none"}


class _UnreadError(Exception):
    """Why GitHub can't be read, in the page's words."""


def _login(who: dict | None) -> str:
    """An app's login as the export's readers know it: "[bot]" marks one they have no name for."""
    login = (who or {}).get("login") or "ghost"
    return f"{login}[bot]" if (who or {}).get("__typename") == "Bot" and not bot(login) else login


class GitHub:
    """An Export (pr_export.py) by another route: `prs`, `asked`, `at`, `failed`, `ruled_out`."""

    nudge = 1800  # seconds between the merge nudge's own looks: nobody asked for those

    def __init__(self):
        self.prs, self.asked, self.at, self.failed = {}, set(), None, ""
        self.hidden = frozenset()  # those of a repository this login can't see
        self.stopping = Event()
        self._due: dict[tuple[str, int], float] = {}  # when to read each again
        self._none: set[tuple[str, int]] = set()  # numbers GitHub says are no pull request
        self._said: dict[tuple[str, int], tuple] = {}  # (what it was read at, reviews and body)
        self._moved: dict[tuple[str, int], tuple] = {}  # (as in _said, its head, what moved)
        self._unshot: set[tuple[str, int]] = set()  # those pictures() is to read
        self._left: set[tuple[str, int]] = set()  # GitHub didn't answer for these
        self._wait, self._tries, self._full = 0.0, 0, 0.0

    def ruled_out(self, repo: str, number: int) -> bool:
        """Whether it is no PR, or one that merged: neither is ever listed again."""
        key = (repo.lower(), number)
        return key in self._none or self._due.get(key) == math.inf

    def look_up(self, refs: set[tuple[str, int]]) -> None:
        """Read those of `refs` that are due. It raises nothing: `failed` says what went wrong."""
        now, self.asked = time.time(), refs
        self.prs = {k: row for k, row in self.prs.items() if k in refs}
        self._said = {k: said for k, said in self._said.items() if k in refs}
        self._moved = {k: at for k, at in self._moved.items() if k in refs}
        # One that returns is read anew, but for one that is over. A number too large for GitHub's
        # integers is none, and would fail the whole request.
        self._due = {k: at for k, at in self._due.items() if k in refs or at == math.inf} | {
            k: math.inf for k in refs if k[1] >= 2 ** 31}
        self._left &= refs
        if not refs:
            self.failed = ""
        # Those nearly due go along, so the open ones stay in one request.
        due = sorted((k for k in refs if self._due.get(k, 0) <= now + LOOK / 4),
                     key=lambda k: (k in self._left, k))
        if not any(self._due.get(k, 0) <= now for k in due):
            return
        if now < self._wait:
            self.failed = FULL if self._full else self.failed
            return
        was, self._full = self.failed, 0.0
        try:
            self._read(due, now)
            self._tries, self._wait = 0, self._full
            self.failed = f"GitHub didn't answer for {len(self._left)} of them; trying again" \
                if self._left else ""
        except _UnreadError as e:
            self.failed, self._tries = str(e), self._tries + 1
            self._wait = self._full or now + (60 if self.failed in (MISSING, SIGNED_OUT)
                                else min(30 * 2 ** self._tries, 1800))
        if self.failed and self.failed != was:  # once, not at each look while it lasts
            logger.warning("pull requests: %s", self.failed)
        self.at = min((r["read"] for r in self.prs.values() if r["state"] == "OPEN"),
                      default=self.at if self.failed else now)

    def _read(self, due: list[tuple[str, int]], now: float) -> None:
        got = self._whole(due, _NOW, _THREADS, 25)
        # A second change within the second an update is dated by would go unseen, so what was
        # read of a fresh one is read again at the next look (its stamp is None).
        stamps = {k: (pr["updatedAt"], pr["headRefOid"]) for k, pr in got.items()}
        changed = {k for k, pr in got.items() if pr["state"] == "OPEN"
                   and self._said.get(k, ("",))[0] != stamps[k]}
        heard = self._heard(self._whole(sorted(changed), "body", _REVIEWS, 10), got)
        for key, said in heard.items():
            fresh = when(got[key]["updatedAt"]) > now - 60
            self._said[key] = (None if fresh else stamps[key], said)
        for key in due:
            self._left.discard(key)
            if key in self._none or key in self.hidden:
                self.prs = {k: row for k, row in self.prs.items() if k != key}
                self._due[key] = now + (ENDED if key in self._none else LOOK)
            elif key not in got or key in changed - heard.keys():
                self._left.add(key)
                self._due[key] = now + 5 * LOOK  # one that never answers holds up no other
            else:
                self.prs = {**self.prs, key: {**self._row(key, got[key]), "read": now}}
                self._due[key] = {"MERGED": math.inf, "CLOSED": now + ENDED}.get(
                    got[key]["state"], now + LOOK)
                stamp = self._said.get(key, (None,))[0]
                if got[key]["state"] == "OPEN" and (
                        stamp is None or stamp != self._moved.get(key, (None,))[0]):
                    self._unshot.add(key)

    def pictures(self) -> None:
        """Read which screenshots CI says the PRs just read moved, for the next look to show.
        Apart from look_up(), as they are extra: one that fails is tried at the next read."""
        keys, self._unshot, left = sorted(self._unshot & self.prs.keys()), set(), set(self._left)
        try:
            got = self._whole(keys, "", _COMMENTS, 10)
        except _UnreadError:
            got, self._left = {}, left
        self._wait = self._full or self._wait
        for key, pr in got.items():
            shots = [c["body"] for c in pr["comments"]["nodes"]
                     if c["body"].startswith(CI_SHOTS) and bot(_login(c["author"]))]
            row = {**self.prs[key], "moved": moved(shots[-1]) if shots else None}
            self._moved[key] = (self._said[key][0], row["tip"], row["moved"])
            self.prs = {**self.prs, key: row}

    def _whole(self, keys: list[tuple[str, int]], fields: str, pages: str, batch: int) -> dict:
        """{PR: `fields` and every page of the list `pages`} of those that could be read whole."""
        got, more, name = {}, dict.fromkeys(keys, ""), pages.partition("(")[0]
        hidden = set(self.hidden)
        while more:
            some = list(more)[:batch]
            data, errors = self._ask([named(*k, f"{'' if more[k] else fields} "
                                                f"{pages % more[k]}") for k in some])
            if not data and batch > 1:  # too much for one reply, maybe
                batch = max(batch // 5, 1)
                continue
            if not data and not got:  # nor for the least: GitHub is out of reach
                self._left.update(some)  # last in line next time, if it was only this one
                raise _UnreadError("GitHub didn't answer; trying again")
            for i, key in enumerate(some):
                del more[key]
                wrong = [e for e in errors if (e.get("path") or [None])[0] == f"p{i}"]
                pr = (data.get(f"p{i}") or {}).get("pullRequest")
                if pr is None:
                    got.pop(key, None)
                    at = [(e.get("type"), len(e["path"])) for e in wrong]
                    (self._none.add if ("NOT_FOUND", 2) in at else self._none.discard)(key)
                    (hidden.add if {("NOT_FOUND", 1), ("FORBIDDEN", 1)} & set(at)
                     else hidden.discard)(key)
                    continue
                self._none.discard(key)
                hidden.discard(key)
                # A login that may not read checks still reads the rest: only CI is unknown.
                pr["blind"] = any("statusCheckRollup" in e["path"] for e in wrong)
                if any("statusCheckRollup" not in e["path"] for e in wrong):
                    got.pop(key, None)
                    continue
                page = pr[name]
                if key in got:
                    got[key][name]["nodes"] += page["nodes"]
                else:
                    got[key] = pr
                if page["pageInfo"]["hasNextPage"]:
                    more[key] = f", after: {json.dumps(page['pageInfo']['endCursor'])}"
        self.hidden = frozenset(hidden)
        return got

    def _heard(self, prs: dict, got: dict) -> dict[tuple[str, int], dict]:
        """What the reviews and comments of each come to, less those whose latest round's
        findings, the only ones shown, can't be read."""
        out, last = {}, []
        for key, pr in prs.items():
            author = _login(got[key]["author"])
            reviews = sorted(({"id": r["id"], **reviewed(
                _login(r["author"]), r["state"], r["submittedAt"], r["body"])}
                for r in pr["reviews"]["nodes"] if r["state"] != "PENDING"),  # the user's draft
                key=lambda r: r["at"])
            out[key] = {"body": pr["body"], "reviews": reviews, "findings": []}
            last += [(key, r) for r in reviews
                     if r["round"] and (bot(r["who"]) or r["who"] == author)][-1:]
        for at in range(0, len(last), 10):
            some = last[at:at + 10]
            data, _ = self._ask([_FOUND % json.dumps(r["id"]) for _, r in some])
            for i, (key, r) in enumerate(some):
                if not (found := data.get(f"p{i}")):
                    del out[key]
                    continue
                out[key]["findings"] = [
                    {**said, "who": r["who"], "at": r["at"], "path": c["path"], "url": c["url"]}
                    for c in found["comments"]["nodes"] if (said := finding(c["body"]))]
        return out

    def _row(self, key: tuple[str, int], pr: dict) -> dict:
        tip = ([c["commit"] for c in pr["commits"]["nodes"]] or [{}])[-1]
        main = ((pr["baseRepository"] or {}).get("defaultBranchRef") or {}).get("name")
        asked = [r["requestedReviewer"] or {} for r in pr["reviewRequests"]["nodes"]]
        _, tip_shot, shown = self._moved.get(key, (None, None, None))
        said = self._said.get(key, (None, {"body": "", "reviews": [], "findings": []}))[1]
        return {
            "repo": "/".join(pr["url"].split("/")[3:5]), "number": key[1], "title": pr["title"],
            "url": pr["url"], "state": pr["state"], "author": _login(pr["author"]),
            "draft": pr["isDraft"], "branch": pr["headRefName"], "base": pr["baseRefName"],
            "opened_at": when(pr["createdAt"]), "lines": [pr["additions"], pr["deletions"]],
            "threads": sum(not t["isResolved"] for t in pr["reviewThreads"]["nodes"]),
            # A team's name takes a permission of its own to read, that it was asked doesn't.
            "asked": [_login(r) if r.get("login") else "a team" for r in asked],
            "decision": pr["reviewDecision"], "tip": pr["headRefOid"],
            "moved": shown if tip_shot == pr["headRefOid"] else None,
            "wrote_at": when(tip.get("committedDate")),
            "conflicts": pr["mergeable"] == "CONFLICTING",
            "stacked": bool(main) and pr["baseRefName"] != main,
            "ci": "unread" if pr["blind"] else CI.get(
                (tip.get("statusCheckRollup") or {}).get("state"), "unread"), **said}

    def _ask(self, parts: list[str]) -> tuple[dict, list[dict]]:
        """GitHub's answers to `parts` and its errors: none of either when it didn't answer these,
        as it may still answer others. _UnreadError when it would answer nothing, or little is
        left of the allowance."""
        if self._full:
            raise _UnreadError(FULL)
        if self.stopping.is_set():
            raise _UnreadError("stopping")
        reply = ask(parts, "rateLimit { remaining resetAt }", self.stopping)
        if data := reply.get("data"):
            rate = data.get("rateLimit") or {}
            if rate.get("remaining", SPARE) < SPARE:
                self._full = when(rate["resetAt"])
            return data, reply.get("errors") or []
        said = json.dumps(reply).lower()
        if not shutil.which("gh"):
            raise _UnreadError(MISSING)
        if "bad credentials" in said or not (run_gh(["auth", "token"], 5) or "").strip():
            raise _UnreadError(SIGNED_OUT)
        if "rate limit" in said or "rate_limit" in said:
            raise _UnreadError("GitHub's allowance is used up; trying again later")
        return {}, []


def source() -> pr_export.Export | GitHub:
    """Where the page reads GitHub: the export where one is set, and then never GitHub itself."""
    return pr_export.shared() if pr_export.configured() else GitHub()
