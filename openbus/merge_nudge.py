"""The merge nudge: Ready pull requests that nobody merges ask the user, once and as one batch,
to merge them or say why not; and the holds the user answers with instead.

A finished PR used to sit Ready for days because nothing told anyone: it merged only when the
user happened to open the PR view. So once a PR in the view's Ready list has gone
TMUXRC_MERGE_NUDGE_HOURS (12) since it was opened, last committed to or last reviewed, whichever
came last (the view's `since`: nothing dates a thread resolved), one push and one Needs-you item
name the whole batch. It tells again only
when the batch gains a PR, or a PR's head moves: the set told is kept on disk, so a restart is
silent for the same set (restarts re-notifying old asks was a standing complaint).

A hold is the user's "not yet" on one PR: "held" with a reason (the board then tries to send the
reason, to fix and to turn into a rule, to its own session), kept through pushes until the user
releases it, since what it waits on may be outside the code; or "later" until a time, kept while
its head stays put. A held record names no head (None), so a daemon from before releases,
rolled back to, ignores it, and one it saved still ends on a push; a release names its head
but ends any hold, and reads to that daemon as a Later already over. A held PR leaves the batch
and the cap's count; a later one joins it when its time comes, however new its review, which
re-tells, since the batch grew; a released one is back under the usual twelve hours. The store
keeps each PR's latest hold, which the view shows while it stands, and the last KEEP superseded
ones as a short record of the user's past noes, newest last; older ones are dropped."""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from .scratch import load, save

logger = logging.getLogger(__name__)


def _number(name: str, default: float) -> float:
    said = os.environ.get(name) or str(default)
    try:
        number = float(said)
    except ValueError:
        number = math.nan
    if not math.isfinite(number) or number < 0:
        logger.warning("%s=%r is no number: %s it is", name, said, default)
        return default
    return number


HOURS = _number("TMUXRC_MERGE_NUDGE_HOURS", 12)
CAP = _number("TMUXRC_WORK_CAP", 10)  # over this many in the batch, new work waits (work-cap.json)
FRESH = 3600  # seconds a list counts toward the cap; agents treat an older work-cap.json as none
EVERY = 300  # seconds between two looks
KEEP = 500  # superseded holds kept in the record, besides each PR's latest, which may still stand


def _key(p: dict) -> str:
    return f"{p['repo'].lower()}#{p['number']}"


def _kept(holds: list[dict]) -> list[dict]:
    latest = {h["pr"]: i for i, h in enumerate(holds)}
    older = [i for i, h in enumerate(holds) if latest[h["pr"]] != i][-KEEP:]
    return [holds[i] for i in sorted([*latest.values(), *older])]


def _last(holds: list[dict], p: dict) -> dict | None:
    """The PR's latest hold, over or not, if it applies: a release or one on no head (held) on
    any head, else one on the PR's own."""
    h = next((h for h in reversed(holds) if h["pr"] == _key(p)), None)
    return h if h and (h["kind"] == "released" or h["head"] in (None, p["head"])) else None


def _stands(h: dict | None, now: float) -> bool:
    return bool(h) and h["kind"] != "released" and (h["until"] or now + 1) > now


class Nudge:
    def __init__(self, store: Path, send, wake, clock=time.time):
        self.store, self.send, self.wake, self.clock = store, send, wake, clock
        self.shown: dict | None = None  # what /api/state carries: the batch, or the cap's word
        self._due: list[dict] = []  # the PRs it names
        self._ready: list[dict] = []  # the whole Ready list, less holds: what the cap counts
        self._at: float | None = None  # when the batch's list was read; None until a look
        self._report: tuple[dict, float] | None = None  # the last complete list, when looked at
        self._lock = threading.RLock()  # each change to the store reads and writes it whole

    def _change(self, change) -> None:
        with self._lock:
            save(self.store, change(load(self.store, {})))

    def hold(self, repo: str, number: int, head: str, reason: str, until: float | None) -> dict:
        """Record the user's hold on a PR at `head`: "later" until `until`, "held" with a reason,
        or, with neither, its release."""
        pr = f"{repo.lower()}#{number}"
        with self._lock:  # out of what was told, too: back, however soon, it is news again
            if until is not None and until <= self.clock():
                raise ValueError("that time has passed")
            kind = "later" if until else "held" if reason.strip() else "released"
            # A daemon from before releases reads each head's latest hold alone, so a release is
            # also saved on each other head where that one still stands, the page's head last.
            old = {h["head"]: h for h in load(self.store, {}).get("holds", []) if h["pr"] == pr}
            heads = [None] if kind == "held" else [head] if kind == "later" else [
                *(at for at, h in old.items() if at not in (None, head)
                  and (h["until"] or self.clock() + 1) > self.clock()), head]
            saved = [{"pr": pr, "head": at, "reason": reason.strip(), "at": self.clock(),
                      "until": self.clock() if kind == "released" else until, "kind": kind}
                     for at in heads]  # stamped in the order saved
            held = saved[-1]
            told = f"{pr}@{head}" if until else f"{pr}@"  # a Later is its head's; the rest, all
            self._change(lambda data: {**data, "holds": _kept([*data.get("holds", []), *saved]),
                                       "told": [t for t in data.get("told", [])
                                                if not t.startswith(told)]})
            if self._report:  # recounted now, as of the last look; the push is the next check's
                self._show(*self._lists(*self._report))
        return held

    def annotate(self, report: dict, now: float | None = None) -> dict:
        """Each PR of GET /api/prs with the hold that stands on it, if one does (_last), until
        its time comes or the user releases it."""
        now, holds = self.clock() if now is None else now, load(self.store, {}).get("holds", [])
        for p in report["prs"]:
            h = _last(holds, p)
            p["held"] = h if _stands(h, now) else None
        return report

    def _lists(self, report: dict, now: float) -> tuple[list[dict], list[dict]]:
        """The batch `report` names (not held, and Ready 12 hours, or a Later over, from any
        group, as More offers Later too) and the Ready list the cap counts, as of `now`."""
        holds = load(self.store, {}).get("holds", [])
        self.annotate(report, now)
        due = [p for p in report["prs"] if p["state"] == "ready" and not p["held"]
               and ((p["group"] == "ready" and now - p["since"] >= HOURS * 3600)
                    or (_last(holds, p) or {}).get("kind") == "later")]
        return due, [p for p in report["prs"]
                     if p["state"] == "ready" and p["group"] == "ready" and not p["held"]]

    def check(self, report: dict) -> None:
        """Tell the user of the Ready batch in `report` (GET /api/prs), if it grew since told."""
        # A half-read list would shrink the batch, then regrow it; one that failed may be old.
        if not report["complete"] or report["failed"]:
            with self._lock:  # the same batch, but the cap's word ages out even so
                self._show(self._due, self._ready)
            return
        with self._lock:  # the holds read, the push and what was told, as one: a hold waits
            self._check(report)

    def _show(self, due: list[dict], ready: list[dict]) -> None:
        """Name `due` in the Needs-you item (/api/state); count `ready` against the cap. Over it
        with none due, the item names `ready`: the user sees why agents wait, with no push."""
        fresh = self._at is not None and self.clock() - self._at < FRESH
        waits = ["new work waits"] if len(ready) > CAP and fresh else []
        named = due or (ready if waits else [])
        are = f"{len(named)} PRs are" if len(named) > 1 else "1 PR is"
        says = "; ".join([*(["merge or say why not"] if due else []), *waits])
        shown = {"title": f"{are} ready: {says}", "url": named[0]["url"],  # a tap: its Not yet
                 "titles": [f"#{p['number']} {p['title']}" for p in named]} if named else None
        self._due, self._ready = due, ready
        try:  # for the agents, who read it, as tmux-rc cannot reach into them: no file, no cap
            if self._at is not None:  # a hold before a look keeps the last run's file
                save(self.store.with_name("work-cap.json"), {
                    "ready": len(ready), "cap": CAP, "at": self._at,
                    "prs": [{"pr": _key(p), "url": p["url"], "pane": p["pane"]} for p in ready]})
        except OSError:  # the push goes on without it
            logger.exception("work-cap.json not written")
        if shown != self.shown:
            self.shown = shown
            self.wake()

    def _check(self, report: dict) -> None:
        now, data = self.clock(), load(self.store, {})
        self._report = report, now
        due, ready = self._lists(report, now)
        batch = sorted(f"{_key(p)}@{p['head']}" for p in due)
        # The list's age, not this look's: a stale export ages out.
        self._at = now if report["read_at"] is None else report["read_at"]
        self._show(due, ready)
        if batch == data.get("told"):
            return
        if set(batch) - set(data.get("told", [])) and not self.send({
                "title": self.shown["title"], "body": "\n".join(self.shown["titles"])[:400],
                "tag": "merge-nudge",
                "url": "/m#" + urlencode({"view": "prs"}), "actions": []}):
            return  # no device, or a full queue: told on the next look
        self._change(lambda data: {**data, "told": batch})
