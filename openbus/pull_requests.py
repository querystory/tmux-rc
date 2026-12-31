"""The Pull requests page's data (GET /api/prs): the pull requests that come from the panes, each
one's state and why, how much it changes, and the session to go back to.

The panes say which: those a pane works on, and those a session open in one opened. Each is
kept after its pane closes, until it merges or closes, so the work isn't lost; which of them
are listed and which folded is place()'s. What GitHub says of a PR is looked up in an export
(pr_export.py) or asked of GitHub (pr_github.py), and what it changes in local git (pr_git.py)."""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from threading import Event

from . import agent_history, tmux
from .agents import AGENTS
from .pr_export import COPILOT, Export, bot, decided, sections, summary
from .pr_git import Clones, live, running
from .pr_github import GitHub
from .pr_lines import patch
from .scratch import load, save
from .worktrees import holding

logger = logging.getLogger(__name__)
EVERY = 25  # seconds between two looks at the export and the branches, while the page is open
INDEX = 300  # and at what the open sessions opened
# One word per state, everywhere.
STATES = {"call": "Your call", "ready": "Ready", "notlive": "Not live", "fix": "Needs a fix",
          "wait": "Waiting", "merging": "Merging"}
# How long a merge sent to a session shows as Merging: a merge queue's run, CI included, and the
# fetch after it. One the session couldn't do comes back as it was.
MERGING = 1200
SHOTS = 6  # screenshots shown of one, the largest changes
FINDINGS = 5  # seconds between a review and its inline comments in the export
DECIDE = ("call", "ready")  # the user's move


def place(state: str, on_pane: bool) -> str:
    """The group a PR is in: its state's, for one the user can decide on that a pane is working
    on; every other is in "more", one folded line."""
    return state if on_pane and state in DECIDE else "more"


def facts(row: dict, git: dict | None) -> dict:
    """A PR's row of the export with what its reviews and its branch come to. `git` is what its
    clone says (Clones.facts), None without one: then nothing is known of its commits, so no
    review is taken to stand for them; nor when its history couldn't be read."""
    reviews, author = row["reviews"], row["author"]
    known = bool(git) and git["wrote_at"] is not None
    def covers(r: dict) -> bool: return known and r["at"] >= git["wrote_at"]
    def behind(r: dict) -> int | None:  # the branch's own commits since, None when unknown
        return sum(at > r["at"] for at in git["own"]) if known else None
    decisive = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
    last_said = {}  # each reviewer's last decisive review, else last comment, as GitHub lists them
    for r in reviews:
        if r["who"] != author and (r["said"] in decisive
                                   or last_said.get(r["who"], {}).get("said") not in decisive):
            last_said[r["who"]] = r
    people = {who: r["said"] for who, r in last_said.items() if not bot(who)}
    stands = {who for who in people if covers(last_said[who])}  # whose came after the last commit
    # Anyone can write the marker: a round is its app's, or the author's own run of it.
    rounds = [r for r in reviews if r["round"] and (bot(r["who"]) or r["who"] == author)]
    last = rounds[-1] if rounds else {"impact": None}
    wrote_at = git["wrote_at"] if known else row.get("wrote_at", 0)
    copilot = [r for r in reviews if r["who"] == COPILOT]
    fix = bool(rounds) and covers(last) and last["fix"]  # the latest round, on these commits
    return {
        # Off the export's lock, open ones only: each body is rendered once per edit (cached)
        "summary": summary(body := row.get("body", "") if row["state"] == "OPEN" else ""),
        "decided": decided(body), **row,
        "impact": last["impact"] and {"lines": last["impact"], "older": not covers(last)},
        # GitHub's reviewer list, bots too: each one's last review, and whether they are asked
        # (again). `older`: whether a commit is dated after it, None when unknown. The export has
        # no reviewed commit, and a commit written before an approval may be pushed after it.
        "reviewers": [{"login": "Copilot" if who == COPILOT else who, "state": r["said"],
                       "older": None if not known else not covers(r), "asked": who in row["asked"]}
                      for who, r in last_said.items()]
                     + [{"login": who, "state": "REQUESTED", "older": None, "asked": True}
                        for who in row["asked"] if who not in last_said],
        "people": people, "stands": stands, "reviewed": bool(rounds or copilot),
        # Where qs-review runs, only its latest round on these commits makes it clean: a Copilot
        # review of a fix the round never saw doesn't.
        "fix": fix, "clean": not fix and any(covers(r) for r in ([last] if rounds else copilot)),
        # What the merge button shows is outstanding: the latest round's findings (the export
        # says which threads are open only as a count) and how many commits each bot hasn't seen.
        "review": {"qs": {"behind": behind(last), "fix": last["fix"], "findings": [
            {k: c[k] for k in ("level", "title", "text", "path", "url")}
            for c in row.get("findings", ()) if c["who"] == last["who"]
            and abs(c["at"] - last["at"]) <= FINDINGS]} if rounds else None,
            "copilot": {"behind": behind(copilot[-1])} if copilot else None},
        # How long the user has been waited on: since anyone wrote or reviewed.
        "since": max([row["opened_at"], wrote_at] + [r["at"] for r in reviews]),
        # GitHub and the clone are on two commits: what one says is not of the other's.
        "pushed": bool(git) and row.get("tip", git["head"]) != git["head"],
        # With no clone to count by kind, GitHub's totals, and the rest where it says.
        **(git or {"at": "", "head": row.get("tip", ""), "size": {"all": row["lines"]},
                   "files": [], "areas": [], "flags": []}), "local": bool(git),
        "stacked": row.get("stacked", bool(git and git["stacked"])),  # a clone's default can be old
        # Either may know of a newer base than the other.
        "conflicts": bool(git and git["conflicts"]) or row.get("conflicts", False)}


def unlisted(repo: str, number: int, title: str | None, why: str) -> dict:
    """The facts of a pane's PR the export doesn't hold, or that has not been looked up yet:
    that there is one, and why no more is known."""
    return {"repo": repo, "number": number, "title": title or f"{repo}#{number}", "state": "OPEN",
            "url": f"https://github.com/{repo}/pull/{number}", "size": {}, "files": [], "areas": [],
            "flags": [], "impact": None, "moved": None,
            "at": "", "head": "", "since": 0, "people": {}, "reviewers": [], "live": None,
            "fields": [],
            "unlisted": why}


def changes(f: dict, *, asked: bool = False) -> list[str]:
    """Who asked for changes and, unless `asked`, hasn't been asked to review again: asking again
    hands the state to them, but their request stands on the page until they review."""
    return [who for who, said in f["people"].items()
            if said == "CHANGES_REQUESTED" and (asked or who not in f.get("asked", ()))]


def status(f: dict) -> tuple[str, str]:
    """(state, why) of a PR (facts): the one open question is the user's to settle."""
    state, why = _status(f)
    if state == "ready" and f["threads"] is None:
        return "call", "over 100 review threads; can't tell if all are resolved"
    if state in DECIDE and f.get("pushed"):
        return "wait", "just pushed to; its new commits are still being read"
    if state in DECIDE and f.get("ci") == "running":
        return "wait", "CI is still running"
    return state, why


def _status(f: dict) -> tuple[str, str]:
    """status(), but for threads that can't be counted. What its session can fix comes first:
    no one else's move helps until then. One whose only next step is to ask for a review is no
    decision, so it waits: counted as one, it buried the real ones."""
    people = f["people"]
    if f.get("unlisted"):
        return "wait", f["unlisted"]
    approved = [who for who, said in people.items() if said == "APPROVED"]
    blocked = changes(f)
    if f["draft"]:
        return "wait", "draft: its session is still building it"
    if f["conflicts"]:
        return "fix", f"conflicts with {f['base']}"
    if (f["threads"] or 0) > 0:
        return "fix", f"{f['threads']} unresolved thread{'s' * (f['threads'] != 1)}"
    if blocked:
        return "fix", f"changes requested by {', '.join(blocked)}"
    if f.get("ci") == "failed":
        return "fix", "a CI check failed"
    if f["fix"]:
        return "fix", "its latest review isn't clean"  # or can't be read as clean
    if f["stacked"]:  # GitHub asks no approval to merge there, so it looks ready
        return "wait", f"goes into {f['base']}, which merges first"
    # An approval stands only for the commits written before it: GitHub may keep one past a push.
    # With GitHub's word it is enough; with none, so is no review asked for.
    if f["stands"] & set(approved) and (
            f["decision"] == "APPROVED" or (f["decision"] is None and not f["asked"])):
        return "ready", f"approved by {', '.join(approved) or 'review'}"
    if f["asked"]:
        return "wait", f"review by {', '.join(f['asked'])}"
    if f["decision"] is None and f["clean"] and not approved:
        return "ready", "reviewed and clean, no approval needed"
    if people:
        return "call", f"{', '.join(approved or people)} " + (
            "reviewed an earlier version" if f.get("wrote_at") is not None
            else f"{'approved' if approved else 'reviewed'}, version unchecked")  # as its tag says
    if not f["reviewed"]:
        # Someone who works alone has no reviewer to wait for: with CI done, it is up to them.
        alone = {"passed": "CI passed, no review", "none": "no review, no CI checks"}
        if f["decision"] is None and (why := alone.get(f.get("ci"))):
            return "call", why
        return "wait", "no review yet"
    if f["decision"] is None:
        return "wait", "new commits have not been reviewed" if f.get("wrote_at") is not None else \
            "its commits can't be read here, so newer ones can't be ruled out"
    return "wait", "not sent for human review"


def _refs(states: list[dict]) -> dict[tuple[str, int], dict]:
    """{PR: its entry} of the panes' own lists."""
    return {(q["repo"].lower(), q["number"]): q for s in states for q in s.get("prs") or []}


def key_of(link: str) -> tuple[str, int] | None:
    """The PR a GitHub link is to."""
    repo, _, number = link.removeprefix("https://github.com/").partition("/pull/")
    return (repo.lower(), int(number)) if repo.count("/") == 1 and number.isdecimal() \
        and len(number) < 10 else None


class Board:
    """What the page shows, kept by one thread: read() answers with the last of it and starts
    the next look when one is due, so nothing is read unless someone asks."""

    def __init__(self, store: Path, root: Path, export: Export | GitHub):
        self.store = store  # {"owner/name#8": the session to go back to}, of the PRs tracked
        self.export, self.clones = export, Clones(store.with_name("pr-fetched.json"))
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pr-board")
        self._stopping = export.stopping = Event()
        # Now, as the daemon starts: what the checkout moves to later is not what runs.
        self._running = self._pool.submit(running, root)
        self._looking, self._looked, self._indexed = None, 0.0, 0.0
        self._found: dict[tuple[str, int], dict] = {}
        self._read_at: float | None = None  # when the export _found came from was written
        self._panes: dict[str, str] = {}  # session -> the pane it is open in
        self._openers: dict[tuple[str, int], tuple[str, float]] = {}  # agent_history.opened's
        self._failed, self._complete, self._finished = "", False, set()
        self._merging: dict[tuple[str, int], float] = {}  # replaced whole, never changed: no lock

    def _pending(self) -> dict[tuple[str, int], float]:
        """The merges sent that have neither landed nor run out of time. Only merging() writes
        the whole, so a send between two reads is never lost."""
        return {k: at for k, at in self._merging.items()
                if time.time() - at < MERGING and k not in self._finished}

    def merging(self, line: str) -> None:
        """Note a draft sent to a session: "merge <link>", and whatever follows, is a merge on its
        way."""
        verb, link = [*line.split(maxsplit=2), "", ""][:2]
        if verb == "merge" and (key := key_of(link)):
            self._merging = {**self._merging, key: time.time()}

    def close(self) -> None:
        self._stopping.set()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def read(self, states: list[dict], rows: list[dict] | None, every: float = EVERY) -> dict:
        """The tracked PRs, from the panes' `states`; `rows` is the worktree scan's. The panes'
        own are there at once, by name, but for those the export was asked for and rules out, and
        filled in as they are looked up. `failed` is why the export can't be read, if it can't:
        what was found last stands. The next look is due `every` seconds after the last: a place
        that shows a PR or two can wait longer. With
        `rows` None, as the scan has yet to finish, none starts: without its clone, a PR's commits
        are unknown and its state comes out wrong."""
        every = min(every, EVERY) if self._pending() else every  # to see a merge land
        if rows is not None and time.time() >= self._looked + every \
                and not self._stopping.is_set() \
                and (self._looking is None or self._looking.done()):
            self._looking = self._pool.submit(self._look, states, rows)
        named = {} if self._complete else {
            key: unlisted(q["repo"], q["number"], q.get("title"), self.export.unread)
            for key, q in _refs(states).items()
            if key not in self._finished and (key not in self.export.asked or key in self.export.prs
                                              or not self.export.ruled_out(*key))}
        # `stale` first: a look that ends between the two leaves one too many, not too few.
        # `read_at` before `prs`, too: a list may look older than it is, never newer. And
        # `complete` before both, so a whole list always has its date.
        return {"complete": self._complete, "merging": self._pending(), "read_at": self._read_at,
                "stale": self.clones.stale(),
                "prs": {**named, **self._found}, "panes": self._panes,
                "openers": self._openers, "failed": self._failed}

    def _look(self, states: list[dict], rows: list[dict]) -> None:
        try:
            tracked = {(key.partition("#")[0], int(key.partition("#")[2])): sid
                       for key, sid in load(self.store, {}).items()}
            for key, q in _refs(states).items():
                tracked[key] = q.get("session") or tracked.get(key)
            self._fill(tracked, rows, states)
            # Last, as it takes longest and only fills the folded line.
            if time.time() - self._indexed >= INDEX:
                self._index()
                self._indexed = time.time()
                if opened := {k: sid for k, (sid, _) in self._openers.items()
                              if sid in self._panes and k not in tracked}:
                    tracked = {**opened, **tracked}
                    self._fill(tracked, rows, states)
            self._complete = True
            # The network after all of that, so nothing known here waits for it.
            for _ in self._fetched(states):
                self._fill(tracked, rows, states)
        except Exception:
            logger.warning("pull requests: can't be read", exc_info=True)
            self._failed = "the pull requests can't be read"
        self._looked = time.time()

    def settle(self) -> None:
        """Wait for the look under way, if any: result() also wakes when close() cancels it."""
        if self._looking:
            with suppress(CancelledError):
                self._looking.result()

    def found(self, repo: str, number: int) -> dict | None:
        """A PR kept here, with what its clone says of it (facts)."""
        return self._found.get((repo.lower(), number))

    def diff(self, repo: str, number: int, at: str, path: str) -> dict | None:
        """A file's changed lines (patch): only of a PR kept here, and a file it changes."""
        return patch(self.found(repo, number), at, path)

    def _index(self) -> None:
        """Which session opened each PR, and which are open in a pane."""
        agent_history.reconcile()  # who opened what since: Codex has no hook for it
        live = (agent_history.live() or {}).get("sessions") or {}
        pids = dict(tmux.rows("list-panes", "#{pane_id}\t#{pane_pid}"))
        self._panes = {sid: pane for sid, run in live.items()
                       if (pane := tmux.running_pane(run, pids.get(run.get("tmux_pane"))))}
        out = {}
        for link, opener in agent_history.opened().items():
            if key := key_of(link):
                out[key] = opener
        self._openers = out

    def _shown(self, repo: str, states: list[dict]) -> set[int]:
        """The repository's PRs whose screenshots are shown: open, on a pane, with some moved."""
        on_panes = _refs(states)
        return {k[1] for k, row in self.export.prs.items() if k[0] == repo and k in on_panes
                and row["moved"] and row["state"] == "OPEN"}

    def _fetched(self, states: list[dict]) -> Iterator[None]:
        """Fetch for the open PRs shown: a tracked one the export doesn't list yet waits."""
        shown = set(self._found)
        repos = {repo for repo, _ in shown} if self.export.at else set()  # none read: no states
        return self.clones.refresh({repo: self._shown(repo, states) for repo in repos},
                                   self._stopping, {repo: {n for r, n in shown if r == repo}
                                                    for repo in repos},
                                   frozenset(repo for repo, _ in self._pending()))

    def _fill(self, tracked: dict[tuple[str, int], str | None], rows: list[dict],
              states: list[dict]) -> None:
        """Look the `tracked` PRs up in the export and in local git, and keep those still open."""
        try:
            self.export.look_up(set(tracked))
        except (OSError, ValueError, LookupError, TypeError) as e:  # gone, or changed
            if not self.export.failed:  # it has said so
                logger.warning("pull request export: %s", e)
            self._failed = self.export.failed or "the export can't be read"
        else:
            self._failed = self.export.failed
        on_panes, found, here = _refs(states), {}, self._running.result()
        self.clones.find(rows, {repo for repo, _ in tracked})
        places = {w["path"]: w for w in rows}
        on_branch = {(at["key"], at["branch"]): s["pane_id"] for s in sorted(
                         states, key=lambda s: float(s.get("last_activity_at") or 0))
                     if s.get("tool") in AGENTS and (at := holding(places, s.get("cwd")))}
        for repo in sorted({repo for repo, _ in tracked}):
            if self._stopping.is_set():
                return
            shot = self._shown(repo, states)
            clone = self.clones.look(repo)
            names = self.clones.fields(repo) if clone else ()
            for key in (k for k in tracked if k[0] == repo):
                if row := self.export.prs.get(key):
                    if row["state"] == "OPEN" and self.clones.landed(
                            repo, row["base"], key[1], row["opened_at"]):
                        row = {**row, "state": "MERGED"}  # the export is minutes behind git
                    found[key] = facts(row, self.clones.facts(repo, row["base"], key[1])
                                       if row["state"] == "OPEN" else None)
                elif (q := on_panes.get(key)) and not self.export.ruled_out(*key):
                    found[key] = unlisted(
                        q["repo"], key[1], q.get("title"), "gh's login can't see this repository"
                        if key in self.export.hidden else self.export.unread)
                if key in found:
                    has = self.clones.shots(*key) if key[1] in shot else {}
                    found[key]["shots"] = [[name, has[name]] for name in found[key]["moved"] or ()
                                           if name in has][:SHOTS]
                    found[key] |= {
                        "kept": tracked[key],
                        "on_branch": on_branch.get((clone, found[key].get("branch"))),
                        "fields": sections(found[key].get("body", ""), names),
                        **live(here, repo, found[key])}
            if not self._complete:  # a first look shows as it goes
                self._finished |= {k for k, f in found.items() if f["state"] != "OPEN"}
                self._found |= {k: f for k, f in found.items() if f["state"] == "OPEN"}
        self._finished = {k for k, f in found.items() if f["state"] != "OPEN"}
        self._found = {k: f for k, f in found.items() if f["state"] == "OPEN"}
        self._read_at = self.export.at
        # One on no pane that the export doesn't list is forgotten once the export has passed its
        # number: before, it may be too new for the export.
        # Kept, it is neither shown nor fetched for.
        gone = self._finished | (set() if self._failed else {
            k for k in tracked.keys() - found.keys() - on_panes.keys()
            if self.export.ruled_out(*k)})
        keep = {f"{k[0]}#{k[1]}": sid for k, sid in tracked.items() if k not in gone}
        if keep != load(self.store, {}):
            save(self.store, keep)


def whose(f: dict, opener: tuple[str, float] | None, panes: dict[str, str],
          lister: str | None) -> dict:
    """Who a PR leads to: the pane on its branch, as who last worked on it, else the session that
    opened it; one that ended can be resumed. Only with no opener known is it a pane that lists it,
    and the page says so: a coordinator's screen is full of PRs it never worked on."""
    sid = opener[0] if opener and opener[1] <= f.get("opened_at", opener[1]) else None
    if (pane := f.get("on_branch") or panes.get(sid)) or sid:
        return {"pane": pane, "session_id": sid, "listed": False}
    return {"pane": lister or panes.get(f.get("kept")), "session_id": f.get("kept"), "listed": True}


def report(read: dict, states: list[dict], of: set[tuple[str, int]] | None = None) -> dict:
    """What GET /api/prs answers, from `read` (Board.read) and the panes' `states`: those the
    user can decide on first, by how long they have waited. `of` is the PRs wanted, if not all."""
    on_panes, here = {}, {s["pane_id"] for s in states}
    panes = {sid: pane for sid, pane in read["panes"].items() if pane in here}
    for s in sorted(states, key=lambda s: float(s.get("last_activity_at") or 0)):
        now = _refs([{"prs": s.get("working_prs")}])
        for key in _refs([s]):  # the pane on it now, else the last to be active
            if key in now or key not in on_panes or not on_panes[key][1]:
                on_panes[key] = (s["pane_id"], key in now)
    out = []
    for key, f in read["prs"].items():
        if of is not None and key not in of:
            continue
        state, why = status(f)
        if state == "ready" and f["live"] == 0:
            state, why = "notlive", "ready, but its latest commit is not in the running copy"
        group = place(state, key in on_panes)  # where it was: Merging leaves it there
        if key in read["merging"]:
            state, why = "merging", "merge sent to its session, not on its base yet"
        out.append({**{k: f[k] for k in ("repo", "number", "title", "url", "size", "areas", "since",
                                         "flags", "impact", "at", "head", "live")},
                    "older": f.get("older", 0), "fields": f["fields"],
                    "summary": f.get("summary", ""), "decided": f.get("decided", []),
                    "files": len(f["files"]), "shots": f.get("shots", []),
                    "moved": None if f["moved"] is None else len(f["moved"]),
                    "changed": f["files"][:60],
                    "state": state, "why": why, "group": group,
                    "stale": read["stale"].get(key[0]),  # its clone can't be fetched (Clones.stale)
                    "people": list(f["people"]), "threads": f.get("threads", 0),
                    # A clone that can't be fetched may lack a push since.
                    "reviewers": f["reviewers"] if read["stale"].get(key[0]) is None
                    else [{**r, "older": None} for r in f["reviewers"]],
                    "review": f.get("review"), "changes": changes(f, asked=True), "ci": f.get("ci"),
                    "pushed": f.get("pushed", False),
                    **{k: f.get(k, False) for k in ("draft", "conflicts")},
                    # Not before the index was read: a lister would pass for its session.
                    **(whose(f, read["openers"].get(key), panes, on_panes.get(key, (None,))[0])
                       if read["complete"] else {"pane": None, "session_id": None,
                                                 "listed": False})})
    # The longest wait first where the user decides; then what moved last.
    out.sort(key=lambda p: (p["group"] == "more", p["state"] not in DECIDE,
                            p["since"] if p["state"] in DECIDE else -p["since"]))
    return {"prs": out, "states": STATES, **{k: read[k] for k in (
        "read_at", "complete", "failed")}}
