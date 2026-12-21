"""The footer of an open terminal (docs/design/live-view.md, "Resting at the input"): how
many status rows an agent draws below the line the user types on. A model reads it off the
screen, for a pane whose terminal someone has open, and nothing ever waits for it."""
from __future__ import annotations

import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import llm
from .classify import _load_prompt
from .tmux import _ANSI, _run

ROWS, WIDTH = 40, 100  # what the model sees: a long footer fits, and a row's start tells it
# Seconds between two reads of one pane: the first while answers change or none of the
# footer read last is left on screen, doubling up to the last while they repeat.
GAP, MAX_GAP = 5.0, 60.0
AWAY = 5.0  # unwatched this long, a footer no longer on screen is not assumed
KEPT = 200  # panes remembered
_LOCK = threading.Lock()
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="footer")


@dataclass
class _Read:
    """What was last read for a pane, and off which rows."""

    rows: list[str] = field(default_factory=list)
    count: int = 0
    last: float = float("-inf")  # when a read last came back
    gap: float = GAP
    seen: float = 0.0
    busy: bool = False


_reads: dict[str, _Read] = {}


def last_rows(text: str) -> list[str]:
    return [row.rstrip() for row in _ANSI.sub("", text).split("\n")[-ROWS:]]


def ask(rows: list[str], command: str) -> str:
    """What the model is given. It reads a number off a row far better than it counts rows,
    and only the process tells a live agent from what one left on the screen as it exited."""
    return f"[foreground process: {command}]\n" + "\n".join(
        f"{len(rows) - i}: {row[:WIDTH]}" for i, row in enumerate(rows))


def read(rows: list[str], command: str, pane_id: str = "") -> int | None:
    """How many rows are under the input, as the model points at it: 0 where the user is not
    typing to an agent, None for an answer that does not add up. It points at the line that
    closes the input and at the first status row; where they differ, the fewer rows count,
    since a row too many below the fold hides what the user came for."""
    out = llm.classify_text(_load_prompt("footer_prompt.txt"), ask(rows, command),
                            pane_uid=pane_id, kind="footer")
    if not isinstance(out, dict) or "keyboard" not in out:
        return None
    if out["keyboard"] != "types":
        return 0
    prompt, border, status = (n if type(n := out.get(k)) is int else 0
                              for k in ("prompt", "border", "status"))
    if not 0 < prompt <= len(rows) or border >= prompt or min(border, status) < 0:
        return None
    if 0 < border < prompt:
        return min(border - 1, status)
    return status if 0 < status < prompt else 0


def _standing(was: _Read, rows: list[str]) -> int | None:
    """The footer read last, as these rows still show it, or None when they don't vouch for
    it: the row above it is still right above, and a row of it is in its old place (a timer
    ticked elsewhere) or its first row is lower down (the list under it shrank). Higher up,
    something new is below it: more status, or the shell the agent exited to."""
    if not was.count:
        return None
    above, *old = was.rows[-was.count - 1:]
    at = was.count
    if not any(a and a == b for a, b in zip(old, rows[-at:], strict=False)):
        at = rows[::-1].index(old[0]) + 1 if old[0] in rows else len(rows)
    return at if at <= was.count and rows[-at - 1:][:1] == [above] else None


def count(pane_id: str, text: str, now: float | None = None) -> int:
    """The footer's rows on a frame just captured for a viewer, from the last read; starts
    the next one if this frame calls for it. Output above the footer never does: with a
    footer its own rows have to change, without one any of the last rows, and either way a
    pane is read at most once per gap. Never blocks: a frame goes out with what is known."""
    now, rows = time.monotonic() if now is None else now, last_rows(text)
    with _LOCK:
        if len(_reads) > KEPT:
            _reads.clear()
        was = _reads.setdefault(pane_id, _Read())
        at = _standing(was, rows)
        gone = was.count and at is None
        if gone and now - was.seen > AWAY:  # back to a new screen: read it at the first gap
            was.count, was.gap, was.rows = 0, GAP, []
        was.seen = now
        same = not gone and (
            rows[-was.count:] == was.rows[-was.count:] if was.count else rows == was.rows)
        if not same and not was.busy and now >= was.last + (GAP if gone else was.gap):
            was.busy = True
            _pool.submit(_refresh, was, pane_id, rows)
        return at or 0  # a footer no longer there is none: a menu in its place shows whole


def _refresh(was: _Read, pane_id: str, rows: list[str]) -> None:
    if time.monotonic() - was.seen > AWAY:  # its viewer left while it waited for a worker:
        with _LOCK:                          # no read made, so none to count against it
            was.busy = False
        return
    new = None
    try:
        command = _run(["display-message", "-p", "-t", pane_id, "#{pane_current_command}"])
        new = read(rows, command.strip(), pane_id)
    except subprocess.CalledProcessError:
        pass  # the pane is gone
    finally:
        with _LOCK:
            kept = _standing(was, rows)
            was.gap = min(was.gap * 2, MAX_GAP) if new in (was.count, None) else GAP
            was.last, was.busy = time.monotonic(), False
            if new is not None:
                was.rows, was.count = rows, new
            elif kept is None:
                was.count, was.rows = 0, []  # unread, the old footer gone: the plain bottom
