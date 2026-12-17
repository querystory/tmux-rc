"""The gate for live: moves the daemon's checkout to a new version, and back to the last good
one. Why each check is there: docs/design/live-gate.md.

    uv run python -m scripts.live_gate move origin/integration [--allow 12@<commit>]
    uv run python -m scripts.live_gate back
    uv run python -m scripts.live_gate status

It imports as little of the app as it can: it has to run while the app is broken."""
import argparse
import csv
import fcntl
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from contextlib import closing, suppress
from datetime import datetime
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from openbus.config import dotenv_path
from openbus.history import default_path
from scripts.agent_guard import live_root

IN_UNIT = "TMUXRC_LIVE_GATE_UNIT"  # set once this runs in a systemd unit of its own
# GOOD passed check 3 last. PREVIOUS did before it: the way back from a GOOD one that is
# broken in a way no check sees. MOVING is there while a move is unfinished, and LEFT is the
# version that can take the history back for it: `to` is checked out first, and can't.
GOOD, PREVIOUS, MOVING, LEFT = (
    f"refs/live-gate/{n}" for n in ("good", "previous", "moving", "left"))
CHECK_S = 180  # how long a version has to show that it works: history beats once a minute
GIT_S = 300  # for a git command, as a stalled fetch would hold the lock
MIGRATE_S = 600  # and a migration to run, before it counts as stuck
CHAT_S = 600  # how long a step back waits for an open voice or chat session
KEEP_HISTORY, KEEP_FILES = 2, 10
GOING = "Going back."  # the app waits for this line: the step back has started
# Where a change can reach outside, for a pull request whose review doesn't say.
OUTSIDE = ("openbus/push.py", "web/push.js", "web/sw.js", "openbus/scratch.py",
           "openbus/scratch_publish.py", "openbus/browser_security.py",
           "openbus/host_security.py", "openbus/accounts.py", "openbus/export.py",
           "openbus/expunge.py", "deploy/")
OPEN = ("import sys; from pathlib import Path; from openbus.history import History; "
        "History(Path(sys.argv[1]))")
UNDO = "import sys; from openbus.history import undo; undo(sys.argv[1], int(sys.argv[2]))"
TELL = "import sys; from openbus.push import tell; tell(*sys.argv[1:])"


class Stop(Exception):  # noqa: N818 - an answer, not an error
    """Why live does not move."""


FAILED = (Stop, OSError, sqlite3.Error, subprocess.SubprocessError)


def say(text: str) -> None:
    with suppress(OSError):  # whoever asked may be gone, and the move goes on
        print(text, flush=True)


def python(tree: Path, code: str, *args, env: dict | None = None) -> str:
    """Run `code` with the openbus of `tree`: why it failed, or nothing. By default it gets
    no environment, so the app's own code finds no settings to act on. Not a sandbox."""
    try:
        r = subprocess.run([sys.executable, "-c", code, *map(str, args)], cwd=tree, check=False,
                           env={**(env or {}), "PYTHONPATH": str(tree)}, capture_output=True,
                           text=True, timeout=MIGRATE_S)
    except subprocess.TimeoutExpired:
        return f"it was still running after {MIGRATE_S} seconds"
    return (r.stderr.strip() or "it failed").splitlines()[-1] if r.returncode else ""


def rows(db: Path) -> tuple[dict[str, int], int]:
    """How many rows each table holds, and the format's number."""
    with closing(sqlite3.connect(db)) as c:
        names = [n for (n,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name NOT LIKE 'sqlite_%'")]
        return ({n: c.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0] for n in names},
                c.execute("PRAGMA user_version").fetchone()[0])


def columns(db: Path) -> set[str]:
    with closing(sqlite3.connect(db)) as c:
        return {f"{t}.{name}" for t in rows(db)[0]
                for _, name, *_ in c.execute(f'PRAGMA table_info("{t}")')}


def fits(tree: Path, db: Path) -> str:
    """Open `db` with that version, bringing it to its format: why it can't, or nothing. The
    format's number is not enough: two changes can each bring their own "14"."""
    if why := python(tree, OPEN, db):
        return why
    if missing := columns(blank(tree, db)) - columns(db):
        return f"the history has no {', '.join(sorted(missing))}"
    return ""


def blank(tree: Path, db: Path) -> Path:
    """What that version makes of no history: its tables and its format."""
    made = db.with_name(f"{tree.name}.sqlite3")
    if why := python(tree, OPEN, made):
        raise Stop(f"that version can't open any history: {why}")
    return made


def lost(before: dict[str, int], after: dict[str, int]) -> str:
    return ", ".join(f"{t} {n} -> {after.get(t, 0)}" for t, n in before.items()
                     if after.get(t, 0) < n)


def history() -> closing:
    """The live history, to read only."""
    return closing(sqlite3.connect(f"{default_path().absolute().as_uri()}?mode=ro", uri=True))


def backup(dst: Path) -> None:
    """Copy the live history, which the app keeps writing to."""
    need, free = 2 * default_path().stat().st_size, shutil.disk_usage(dst.parent).free
    if need > free:
        raise Stop(f"no room to copy the history. {dst.parent} has {free >> 20} MB free "
                   f"and a copy needs {need >> 20} MB.")
    with history() as live, closing(sqlite3.connect(dst)) as out:
        live.backup(out)


def way_back(db: Path, newer: Path, older: Path) -> int | None:
    """Prove on the copy `db` that `older` can take over from `newer`. Returns the format to
    undo it to first, or None when `older` opens it as it is."""
    if not fits(older, db):
        return None
    tables, version = rows(blank(older, db))
    before = {t: n for t, n in rows(db)[0].items() if t in tables}
    if why := python(newer, UNDO, db, version):
        raise Stop(f"needs a way back: the older version can't read the new format. {why}")
    if gone := lost(before, rows(db)[0]):
        raise Stop(f"the user decides: the way back loses rows: {gone}")
    if why := fits(older, db):
        raise Stop(f"needs a way back: the one there is doesn't work: {why}")
    return version


def when(stamp: str) -> float:
    return datetime.fromisoformat(stamp).timestamp()


def reviews() -> dict[int, list[dict]]:
    """Each pull request's reviews that have an Impact table, from the export (no API calls)."""
    source = os.environ.get("TMUXRC_PR_EXPORT", "").strip() or "~/.local/share/pr-export"
    folder = (default_path().with_name("pr-export") if source.startswith("gs://")  # the app's copy
              else Path(source).expanduser())
    csv.field_size_limit(16_000_000)
    found = {}
    try:
        with (folder / "activity.csv").open(newline="", encoding="utf-8") as lines:
            for r in csv.DictReader(lines, strict=True):
                if r["repo_name"] == "tmux-rc" and r["parent_type"] == "pr" and (
                        r["event_type"] == "reviewed" and "### Impact" in r["text"]):
                    found.setdefault(int(r["parent_number"]), []).append(
                        {**r, "actor": r["actor"], "at": when(r["event_at"])})
    except (OSError, ValueError, LookupError, TypeError, csv.Error) as e:  # or cut off half way
        say(f"The pull request export can't be read ({e!r}), so the file list decides.")
        return {}
    return found


def outside(said: list[dict], since: float) -> tuple[str, str]:
    """(yes, none or "", why) from the last review with an Outside row that counts. A yes
    stands until a later none. A none is only for commits older than it: `since`, when they
    were made."""
    for review in sorted(said, key=lambda r: r["at"], reverse=True):
        for line in review["text"].partition("### Impact")[2].splitlines():
            name, word, why, *_ = [*(c.strip() for c in line.strip("| ").split("|")), "", "", ""]
            # Anyone can post a review on a public repository: only the bot's "none" counts.
            if name == "Outside" and (word == "yes" or (
                    word == "none" and review["actor"] == "qs-review" and review["at"] >= since)):
                return word, why
    return "", ("its review doesn't say" if any(r["at"] >= since for r in said)
                else "the export has no review of its latest commits")


class Live:
    """The checkout the daemon runs from."""

    def __init__(self, root: Path):
        self.root = root
        self.pulls: dict[int, str] = {}  # the heads looked up so far
        self.started = True  # what systemd said of the last start
        self.last = Path(self.git("rev-parse", "--absolute-git-dir")) / "live-gate.last"

    def git(self, *args: str, ok=(0,), stdin: str | None = None) -> str:
        try:
            r = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True,
                               text=True, check=False, input=stdin, errors="surrogateescape",
                               timeout=GIT_S)
        except subprocess.TimeoutExpired:
            raise Stop(f"git {args[0]} took over {GIT_S} seconds.") from None
        if r.returncode not in ok:
            raise Stop(f"git {' '.join(args)}: {r.stderr.strip()}")
        return r.stdout.strip()

    def sha(self, ref: str) -> str:
        return self.git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", ok=(0, 1, 128))

    def label(self, sha: str) -> str:
        return self.git("show", "-s", "--date=format:%b %-d %H:%M", "--format=%h of %cd", sha)

    def has(self, commit: str, tip: str) -> bool:
        return not self.git("rev-list", "-1", commit, f"^{tip}")

    def files(self, *old_new: str) -> set[str]:
        return set(self.git("diff", "-z", "--name-only", "--no-renames", *old_new)
                   .rstrip("\0").split("\0")) - {""}

    def last_good(self) -> str:
        """The good version to go back to from what is checked out, or nothing. After a move
        that was cut off it can be the one checked out: the app may not run it yet."""
        head, good, moving = map(self.sha, ("HEAD", GOOD, MOVING))
        if moving and moving != head:  # cut off before its checkout: nothing replaced GOOD
            return good
        return next((s for s in (good, self.sha(PREVIOUS)) if s and s != head),
                    good if moving else "")

    def mark(self, sha: str) -> None:
        """Good, and the move there finished, in one go."""
        good = self.sha(GOOD)
        self.git("update-ref", "--stdin", stdin=(
            f"update {PREVIOUS} {good}\n" if good and good != sha else "")
            + f"update {GOOD} {sha}\n" + (
            f"delete {MOVING}\n" if self.sha(MOVING) else ""))

    def tree(self, sha: str, tmp: Path) -> Path:
        """That version's openbus, unpacked in a directory named after it."""
        tar = subprocess.run(["git", "-C", str(self.root), "archive", sha, "openbus"],
                             capture_output=True, check=True).stdout
        with tarfile.open(fileobj=io.BytesIO(tar)) as t:
            t.extractall(tmp / sha, filter="data")
        return tmp / sha

    def writer(self, db: Path, tmp: Path) -> Path:
        """The version that knows the format `db` has, unpacked: what is checked out, unless a
        move was cut off between its checkout and the history's way back."""
        here = self.tree(self.sha("HEAD"), tmp)
        left = self.sha(LEFT)
        return self.tree(left, tmp) if left and python(here, OPEN, db) else here

    def state(self) -> dict | None:
        """What the app says of itself, or None when it doesn't answer."""
        host, port = (os.environ.get(f"TMUXRC_{k}") for k in ("HOST", "PORT"))
        host = {None: "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        host = f"[{host}]" if ":" in host else host
        url = f"http://{host}:{port or 18030}/api/state?bg=1"
        try:
            with urllib.request.urlopen(url, timeout=20) as r:
                s = json.load(r)
            read(s)  # raises unless it is what the app answers when it works
        except Exception:  # noqa: BLE001 - however a broken version fails, live must go back
            return None
        return s if isinstance(s["panes"], list) else None

    def broken(self, before: set[str], since: float) -> str:
        """What doesn't work, or nothing. `before`: the sessions that were read before the
        move. Some stay unread after a restart for reasons of their own; not all of them."""
        s = self.state()
        if s is None:
            return "the app doesn't answer"
        if not s.get("booted") or s.get("stale"):
            return "the app doesn't update its sessions"
        still = before & {p["pane_id"] for p in s["panes"]}  # some may have closed since
        if before and (not s["panes"] or (still and not still & read(s))):
            return f"none of the {len(before)} sessions read before can be read now"
        with suppress(sqlite3.Error), history() as db:
            seen = db.execute("SELECT max(last_seen) FROM snapshot_intervals").fetchone()[0]
            if (seen or 0) > since:
                return ""
        return "the app doesn't save history"

    def works(self, before: set[str], since: float) -> str:
        """`broken`, once the app has had its time."""
        if not self.started:
            return "systemd didn't start the app"
        end = time.monotonic() + CHECK_S
        while (why := self.broken(before, since)) and time.monotonic() < end:
            time.sleep(1)
        return why

    def restarts(self, to: str) -> bool:
        """The daemon reads web/ on each request and open pages reload themselves, while a
        restart can send old notifications again: so only for a change outside web/."""
        return bool(self.sha(MOVING)) or not all(
            f.startswith("web/") for f in self.files("HEAD", to))

    def wait_for_chat(self, seconds: float) -> None:
        """A restart cuts an open voice or chat session off. An app that doesn't answer has
        none; one that can't say may have."""
        end = time.monotonic() + seconds
        while (s := self.state()) is not None and s.get("live_open") != 0:
            if time.monotonic() >= end:
                raise Stop(("a voice or chat session is open" if s.get("live_open")
                           else "the running version can't say if a voice or chat session is open")
                           + ", and a restart would cut it off. Try again once it has ended.")
            time.sleep(1)

    def switch(self, to: str, undo: int | None, newer: Path, chat_s: float) -> float:
        """Check `to` out and restart the app on it; when that was done. The one place that
        moves live, and only to these: integration as fetched, or a version marked good."""
        if to not in map(self.sha, ("refs/remotes/origin/integration", GOOD, PREVIOUS)):
            raise Stop(f"{to} is neither origin/integration nor a version marked good.")
        if not self.restarts(to):
            self.git("checkout", "-q", "--detach", to)
            return time.time()
        self.wait_for_chat(chat_s)
        head = self.sha("HEAD")
        self.git("read-tree", "-n", "-m", "-u", head, to)  # would the checkout work?
        if undo is not None:
            self.git("update-ref", LEFT, newer.name)
        self.git("update-ref", MOVING, to)
        if systemctl("stop"):
            raise Stop("systemd didn't stop the app, so nothing was changed.")
        try:  # the history last, as a checkout can be taken back; nothing may write meanwhile
            self.git("checkout", "-q", "--detach", to)
            if undo is not None and (why := python(newer, UNDO, default_path(), undo)):
                self.git("checkout", "-q", "--detach", head)
                raise Stop(f"the way back failed on the live history: {why}")
        finally:
            systemctl("reset-failed")  # a version that kept crashing used up the unit's starts
            self.started = not systemctl("start")
        return time.time()

    def go_back(self, to: str, before: set[str], tmp: Path) -> str:
        """Put the last good version back and check it. Once: what fails here is reported."""
        head, undo, newer = self.sha("HEAD"), None, tmp
        if self.restarts(to) and default_path().exists():
            # Against the history as it is now, not as it was when `to` was marked.
            db = tmp / "back.sqlite3"
            backup(db)
            newer = self.writer(db, tmp)
            undo = way_back(db, newer, self.tree(to, tmp))
            db.unlink()
        if undo is not None:  # what only the newer version keeps goes: leave a person a copy
            try:
                self.keep(history=True)
            except FAILED as e:  # going back matters more
                say(f"Going back without a new copy of the history: {e}")
        self.git("update-ref", GOOD, to)  # first: if this is cut off, the next finishes it
        if head != to:
            self.git("update-ref", "-d", PREVIOUS)
        since = self.switch(to, undo, newer, CHAT_S)
        if why := self.works(before, since):  # MOVING stays, so `back` can try it again
            raise Stop(f"Went back to {self.label(to)}, and it doesn't work either: {why}.")
        self.git("update-ref", "-d", MOVING)
        return f"Went back to {self.label(to)}, and it works"

    def line(self, tip: str) -> list[tuple[str, str, list[str], list[int]]]:
        """What `tip` adds to live along its first parents: each commit, the one before it, the
        heads it merges, and the pull requests it names."""
        found = []
        for row in self.git("log", "--first-parent", "--format=%H %P\t%s", tip,
                            "^HEAD").splitlines():
            commits, _, subject = row.partition("\t")
            sha, parent, *merged = commits.split()
            names = re.findall(r"#(\d+)" if merged else r"\(#(\d+)\)$", subject)
            found.append((sha, parent, merged, sorted(set(map(int, names)))))
        return found

    def pull(self, number: int) -> str:
        """The head of a pull request on GitHub now, by git, or nothing."""
        if number not in self.pulls:
            ref = f"refs/remotes/pr/{number}"
            self.git("fetch", "-q", "origin", f"+refs/pull/{number}/head:{ref}", ok=(0, 128))
            self.pulls[number] = self.sha(ref)
        return self.pulls[number]

    def brings(self, new: str) -> tuple[dict[tuple[int, str], set[str]], set[str]]:
        """The pull requests that `new` adds to live, {(number, its head): the files it
        changes}, and the changed files that none of them accounts for. One rewritten between
        two merges has two heads, each with its own answer."""
        changed, found, certain, loose = self.files("HEAD", new), {}, set(), set()
        on_main = partial(self.has, tip="refs/remotes/origin/main")

        def add(n: int, head: str, files: set[str]) -> None:
            for same in [h for number, h in found if number == n]:
                if self.has(same, head):
                    files = files | found.pop((n, same))
                elif self.has(head, same):
                    head = same
            if files and not self.has(head, "HEAD"):
                found[n, head] = found.get((n, head), set()) | files

        tips = {new: False}  # a line to walk: whether the pull request it belongs to is known
        several = []  # merges that name more than one
        for tip in (todo := [new]):
            for sha, parent, merged, names in self.line(tip):
                files = self.files(parent, sha) & changed
                news = any(map(on_main, merged))
                sole = len(names) == 1 and len(merged) < 2 and not news
                if sole:  # a squash's own commits are the ones that were reviewed
                    head = merged[0] if merged else self.pull(names[0]) or sha
                    certain.add((merged[0] if merged else sha, not merged))
                    add(names[0], head, files)
                # A merge can bring many: main's news, or a batch put together elsewhere.
                batches = {m for m in merged if on_main(m) or any(
                    n and not any(map(on_main, ms)) for _, _, ms, n in self.line(m))}
                if not names and not (merged and set(merged) == batches) and not tips[tip]:
                    loose |= files
                elif names and not sole and not news:
                    several.append((sha, parent, merged, names, files))
                for m in batches.difference(tips):
                    tips[m] = sole
                    todo.append(m)

        # People word these merges by hand. A pull request counts as the commit it is at only
        # when this merge brought that commit, or as the merged head it grew from since; as the
        # whole merge if it grew from more than one. If commits are left that no pull request owns,
        # each other one named answers for the whole merge; if not, it was only mentioned.
        for sha, parent, merged, names, files in several:
            def came(commit: str, sha=sha, parent=parent) -> bool:
                return self.has(commit, sha) and not self.has(commit, parent)
            at = {}
            for n in names:
                if now := self.pull(n):
                    grew = [now] if came(now) else [m for m in merged if self.has(m, now)]
                    at |= {n: grew[0] if len(grew) == 1 else sha} if grew else {}
            for n, head in at.items():
                add(n, head, files if head == sha else files & self.files(f"{parent}...{head}"))
            owned = [*(head for head in at.values() if head != sha), *(c for c, squash in certain if not squash and came(c))]
            left = self.git("rev-list", "--no-merges", sha, f"^{parent}", *(
                f"^{c}" for c in ("refs/remotes/origin/main", *owned))).splitlines()
            if set(left) - {c for c, squash in certain if squash}:
                for n in set(names) - set(at):
                    add(n, sha, files)
        return found, loose | changed.difference(*found.values())

    def reach(self, new: str, allow: list[str]) -> None:
        """Check 2: stop for a change to what is sent, what is public or who can sign in."""
        prs, other = self.brings(new)
        said, stops = reviews() if prs else {}, []
        for (n, head), files in [*prs.items(), (("other", new), other)]:
            word, why = ("", "no pull request accounts for it") if n == "other" else outside(
                said.get(n, []), float(self.git("show", "-s", "--format=%ct", head)))
            risky = sorted(f for f in files if f.startswith(OUTSIDE))
            if word == "yes" or (not word and risky):
                name = n if n == "other" else f"#{n}"
                allowed = passed(allow, n, head)
                say(f"{name} reaches outside: {why}" + (
                    "" if word else f", and it changes {', '.join(risky)}")
                    + (". Allowed." if allowed else "."))
                stops += [] if allowed else [f"--allow {n}@{head[:12]}"]
        if stops:
            raise Stop("the user decides. Leave these out, or after their yes add: "
                       + " ".join(stops))

    def keep(self, *, history: bool) -> None:
        """Copies for a person to recover from; nothing here reads them back."""
        state, stamp = default_path().parent, time.strftime("%Y%m%d-%H%M%S")
        home = state / "live-gate"
        home.mkdir(mode=0o700, exist_ok=True)
        files = home / f"files-{stamp}"
        files.mkdir(exist_ok=True)
        for f in [*state.glob("*.json"), *state.glob("side-by-side/runs.json")]:
            with suppress(FileNotFoundError):  # replaced or removed as we look
                shutil.copy(f, files)
        if history:
            part = home / "unfinished"
            part.unlink(missing_ok=True)
            backup(part)
            part.rename(home / f"history-{stamp}.sqlite3")
        for old in sorted(home.glob("files-*"))[:-KEEP_FILES]:
            shutil.rmtree(old)
        for old in sorted(home.glob("history-*"))[:-KEEP_HISTORY]:
            old.unlink()

    def move(self, commit: str, allow: list[str], tmp: Path) -> str:
        self.git("fetch", "-q", "origin", *(f"+refs/heads/{b}:refs/remotes/origin/{b}"
                                            for b in ("integration", "main")))
        new, head = self.sha(commit), self.sha("HEAD")
        if not new or new != self.sha("refs/remotes/origin/integration"):
            raise Stop(f"{commit} is not what origin/integration is now.")
        unfinished = self.sha(MOVING)  # a move that was cut off: nothing vouches for HEAD
        if new == head and not unfinished:
            return f"{self.label(new)} is live already"
        if self.git("status", "--porcelain", "-uno"):
            raise Stop(f"files in {self.root} were edited by hand.")
        pth = list(self.root.glob(".venv/lib/python*/site-packages/_editable_impl_tmux_rc.pth"))
        if [p.read_text().strip() for p in pth] != [str(self.root)]:
            raise Stop(f"{self.root}/.venv doesn't run the code in {self.root}.")
        state = self.state()
        before = read(state) if state else set()
        why = "its last move was cut off" if unfinished else self.broken(
            before, time.time() - 120)
        if not why:
            self.mark(head)  # seen to work just now, whoever put it there
        elif not self.sha(GOOD):
            raise Stop(f"there would be no way back: {why}, and no version is marked good. "
                       "Move live by hand this once.")
        if restarts := self.restarts(new):
            self.wait_for_chat(0)
        self.reach(new, allow)
        new_format, down, current = False, None, tmp
        if restarts and default_path().exists():
            newer, db = self.tree(new, tmp), tmp / "copy.sqlite3"
            backup(db)
            had, was = rows(db)
            if fits(newer, db):  # a migration left integration: its way back runs
                current = self.writer(db, tmp)
                down = way_back(db, current, newer)
            if (gone := lost(had, rows(db)[0])) and not passed(allow, "history", new):
                raise Stop(f"the user decides: the new version loses rows: {gone}. After their "
                           f"yes add: --allow history@{new[:12]}")
            new_format = rows(db)[1] != was
            # What a step back would put there: the version live has now, if that one works.
            undo = way_back(db, newer, self.tree(self.sha(GOOD) or head, tmp))
            if undo is not None and (why := fits(newer, db)):
                raise Stop(f"needs a way back: after the one there is, the new version can't "
                           f"open the history: {why}")
            db.unlink()
        self.keep(history=new_format)
        since = self.switch(new, down, current, 0)
        why = self.works(before, since)
        if not why:
            self.mark(new)
            self.last.unlink(missing_ok=True)
            return f"{self.label(new)} is live, and it works"
        say(f"{self.label(new)} doesn't work: {why}. Going back.")
        try:
            end = self.go_back(self.last_good(), before, tmp)
        except FAILED as e:
            end = str(e)
        self.tell(f"The update of {self.label(new)} didn't work: {why}. {end}")
        raise Stop(f"{end}.")

    def back(self, to: str | None, tmp: Path) -> str:
        if not (good := self.last_good()):
            raise Stop("there is no other version marked good.")
        if to and to != good:
            raise Stop(f"the last good version is {self.label(good)} now.")
        say(GOING)
        state = self.state()
        try:
            end = self.go_back(good, read(state) if state else set(), tmp)
        except FAILED as e:
            self.tell(str(e))
            raise
        self.tell(end)
        return end

    def tell(self, text: str) -> None:
        self.last.write_text(text)
        if why := python(self.root, TELL, "tmux-rc", text, env=os.environ):
            say(f"Couldn't send a notification: {why}")

    def status(self) -> str:
        """For the app's button: what is checked out and where `back` goes, with their dates.
        Nothing to a daemon run from another checkout, whose button would move this one."""
        if Path(__file__).resolve().parents[1] != self.root:
            return "{}"
        good, head = self.last_good(), self.sha("HEAD")
        said = {}
        with suppress(FileNotFoundError):
            said["said"] = self.last.read_text()
        return json.dumps(said | {
            k: {"sha": s, "at": int(self.git("show", "-s", "--format=%ct", s))}
            for k, s in (("running", head), ("good", good)) if s})


def read(state: dict) -> set[str]:
    """The sessions of this machine whose screen has been read."""
    return {p["pane_id"] for p in state["panes"] if p["pane_id"].startswith("%") and p.get("read")}


def passed(allow: list[str], what: object, commit: str) -> bool:
    """Whether the user said yes to `what`, at this commit."""
    given = (a.partition("@") for a in allow)
    return any(w == str(what) and len(sha) >= 7 and commit.startswith(sha) for w, _, sha in given)


def systemctl(verb: str) -> int:
    return subprocess.run(["systemctl", "--user", verb, "tmux-rc"], check=False).returncode


def main() -> None:
    ap = argparse.ArgumentParser(description="Move live to a new version, or back.")
    sub = ap.add_subparsers(dest="do", required=True)
    move = sub.add_parser("move")
    move.add_argument("commit")
    move.add_argument("--allow", action="append", default=[], metavar="NUMBER@COMMIT",
                      help="pass a pull request the user said yes to, as this stop printed it")
    sub.add_parser("back").add_argument("--to", help="only if this is the last good version")
    sub.add_parser("status")
    args = ap.parse_args()
    if not (root := live_root()):
        sys.exit("STOP: no tmux-rc unit is installed here.")
    live = Live(root)
    if args.do == "status":
        print(live.status())
        return
    if not os.environ.get(IN_UNIT):
        # In a unit of its own: the restart ends the daemon's children, and the pane or the
        # command that asked may end first.
        os.execvp("systemd-run", [
            "systemd-run", "--user", "--quiet", "--collect", "--wait", "--pipe",
            f"--working-directory={Path(__file__).parents[1]}", f"--setenv={IN_UNIT}=1",
            f"--setenv=TMUXRC_LIVE_ROOT={root}", f"--setenv=PATH={os.environ['PATH']}",
            sys.executable, "-m", "scripts.live_gate", *sys.argv[1:]])
    load_dotenv(dotenv_path(root))  # the port, the history and the export, as the daemon has them
    if db := os.environ.get("TMUXRC_HISTORY_DB"):
        os.environ["TMUXRC_HISTORY_DB"] = str(root / db)  # it runs there
    with live.last.with_suffix(".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit("STOP: another move is running.")
        try:
            with tempfile.TemporaryDirectory(prefix="tmux-rc-live-gate-") as tmp:  # 0700
                say(live.move(args.commit, args.allow, Path(tmp)) if args.do == "move"
                    else live.back(args.to, Path(tmp)))
        except Stop as e:
            say(f"STOP: {e}")
            sys.exit(1)


if __name__ == "__main__":
    main()
