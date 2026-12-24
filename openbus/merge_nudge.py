"""The merge nudge: Ready pull requests that nobody merges ask the user, once and as one batch,
to merge them or say why not; and the holds the user answers with instead.

A finished PR used to sit Ready for days because nothing told anyone: it merged only when the
user happened to open the PR view. So once a PR in the view's Ready list has gone
TMUXRC_MERGE_NUDGE_HOURS (12) since it was opened, last committed to or last reviewed, whichever
came last (the view's `since`: nothing dates a thread resolved), one push and one Needs-you item
name the whole batch. It tells again only
when the batch gains a PR, or a PR's head moves: the set told is kept on disk, so a restart is
silent for the same set (restarts re-notifying old asks was a standing complaint).

A hold is the user's "not yet" on one PR, kept while its head stays put: "held" with a reason
(its session was sent the reason to fix, and to turn into a rule), or "later" until a time. A
held PR leaves the batch; a later one rejoins it when its time comes, which re-tells, since the
batch grew. The holds are also the record of every no, newest last, so the view can show it."""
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


def _hours(said: str) -> float:
    try:
        hours = float(said)
    except ValueError:
        hours = math.nan
    if not math.isfinite(hours) or hours < 0:
        logger.warning("TMUXRC_MERGE_NUDGE_HOURS=%r is no number of hours: 12 it is", said)
        return 12
    return hours


HOURS = _hours(os.environ.get("TMUXRC_MERGE_NUDGE_HOURS") or "12")
EVERY = 300  # seconds between two looks
KEEP = 500  # holds kept in the record


def _key(p: dict) -> str:
    return f"{p['repo'].lower()}#{p['number']}"


class Nudge:
    def __init__(self, store: Path, send, wake, clock=time.time):
        self.store, self.send, self.wake, self.clock = store, send, wake, clock
        self.shown: dict | None = None  # what /api/state carries: the batch, while there is one
        self._last: dict | None = None  # the list it was drawn from
        self._lock = threading.RLock()  # each change to the store reads and writes it whole

    def _change(self, change) -> None:
        with self._lock:
            save(self.store, change(load(self.store, {})))

    def hold(self, repo: str, number: int, head: str, reason: str, until: float | None) -> dict:
        """Record the user's hold on a PR at `head`: "later" until `until`, else "held"."""
        pr = f"{repo.lower()}#{number}"
        held = {"pr": pr, "head": head, "reason": reason.strip(),
                "at": self.clock(), "until": until, "kind": "later" if until else "held"}
        # Out of what was told, too: back, however soon, it is news again.
        self._change(lambda data: {**data, "holds": [*data.get("holds", []), held][-KEEP:],
                                   "told": [t for t in data.get("told", [])
                                            if t != f"{pr}@{head}"]})
        if self._last:  # the Needs-you item drops it now; a smaller batch sends nothing
            self.check(self._last)
        return held

    def annotate(self, report: dict) -> dict:
        """Each PR of GET /api/prs with the hold that stands on it, if one does: the latest made
        on its head, until its time comes."""
        now, holds = self.clock(), load(self.store, {}).get("holds", [])
        for p in report["prs"]:
            h = next((h for h in reversed(holds) if h["pr"] == _key(p) and h["head"] == p["head"]),
                     None)
            p["held"] = h if h and (h["until"] or now + 1) > now else None
        return report

    def check(self, report: dict) -> None:
        """Tell the user of the Ready batch in `report` (GET /api/prs), if it grew since told."""
        # A half-read list would shrink the batch, then regrow it; one that failed may be old.
        if not report["complete"] or report["failed"]:
            return
        with self._lock:  # the holds read, the push and what was told, as one: a hold waits
            self._last = report
            self._check(self.annotate(report))

    def _check(self, report: dict) -> None:
        now, data = self.clock(), load(self.store, {})
        due = [p for p in report["prs"] if p["group"] == p["state"] == "ready" and not p["held"]
               and now - p["since"] >= HOURS * 3600]
        batch = sorted(f"{_key(p)}@{p['head']}" for p in due)
        are = f"{len(due)} PRs are" if len(due) > 1 else "1 PR is"
        shown = {"title": f"{are} ready: merge or say why not",
                 "titles": [f"#{p['number']} {p['title']}" for p in due]} if due else None
        if shown != self.shown:
            self.shown = shown
            self.wake()
        if batch == data.get("told"):
            return
        if set(batch) - set(data.get("told", [])) and not self.send({
                "title": shown["title"], "body": "\n".join(shown["titles"])[:400],
                "tag": "merge-nudge",
                "url": "/m#" + urlencode({"view": "prs"}), "actions": []}):
            return  # no device, or a full queue: told on the next look
        self._change(lambda data: {**data, "told": batch})
