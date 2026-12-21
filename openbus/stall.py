"""Names what froze the daemon, in one log line. A blocked event loop stops every request and a
voice call's audio at once, and otherwise leaves nothing in the log but a silence.

A Python thread reads the stacks, holding the interpreter as any Python code does. faulthandler's
timed dump read them without it, so a thread moving meanwhile crashed the whole daemon. The cost:
one C call that holds the interpreter (a regex, a big encode) stops this thread too, so the line
may name no one for it."""
from __future__ import annotations

import asyncio
import gc
import logging
import sys
import threading
import time
import traceback
from pathlib import Path

logger = logging.getLogger(__name__)
LIMIT = 1.0  # seconds
# Where a thread with nothing to do sits: its innermost frame.
_IDLE = {("thread.py", "_worker"), ("threading.py", "wait"), ("selectors.py", "select"),
         ("base_events.py", "_run_once"), ("queue.py", "get"), ("worker.py", "run")}


def _busy() -> str:
    """The threads that were doing something, innermost frame first. Code only: no values."""
    out, me = [], threading.get_ident()
    for thread, frame in sys._current_frames().items():  # noqa: SLF001 - the one way to see them
        if thread == me:
            continue
        frames = traceback.StackSummary.extract(traceback.walk_stack(frame), limit=6,
                                                lookup_lines=False)
        if (Path(frames[0].filename).name, frames[0].name) not in _IDLE:
            out.append(" < ".join(f"{f.name} ({Path(f.filename).name}:{f.lineno})" for f in frames))
    return " | ".join(out)


def _collecting(limit: float):
    """A gc callback that logs a collection this long: it stops every thread, and the stacks
    above would only show whoever happened to set it off."""
    began = [0.0]

    def note(phase: str, info: dict) -> None:
        if phase == "start":
            began[0] = time.monotonic()
        elif (took := time.monotonic() - began[0]) >= limit:
            logger.warning("garbage collection stopped every thread for %.2fs (generation %s)",
                           took, info["generation"])
    return note


async def watch(limit: float = LIMIT) -> None:
    """Run on the event loop, which logs a turn this late once it is free, with what a thread
    of its own saw running while it waited: a sample, which may be a callback queued behind the
    one that blocked. Only a diagnostic: one that fails says so and ends, and nothing
    else notices."""
    gc.callbacks.append(note := _collecting(limit / 5))
    turned, seen = [time.monotonic()], [None, ""]  # the last turn; a turn and its stacks
    late = limit / 4 + limit  # a turn this long after the last: its sleep, then the limit
    done = threading.Event()

    def look() -> None:
        while not done.wait(limit / 8):
            if time.monotonic() - (since := turned[0]) >= late and seen[0] != since:
                stacks = _busy()
                if turned[0] == since:  # taken before the loop turned again
                    seen[:] = since, stacks
    try:
        threading.Thread(target=look, name="stall-watch", daemon=True).start()
        while True:
            since = turned[0]
            await asyncio.sleep(limit / 4)
            turned[0] = time.monotonic()  # what the thread sees from here is not this turn's
            if (took := turned[0] - since) >= late:
                logger.warning("event loop blocked for %.1fs; running meanwhile: %s",
                               took - limit / 4, seen[1] if seen[0] == since else "nothing caught")
    except Exception:  # no thread to be had, say
        logger.warning("the event loop is not watched for stalls", exc_info=True)
    finally:
        done.set()
        gc.callbacks.remove(note)
