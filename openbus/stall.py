"""Names what froze the daemon, in one log line. A blocked event loop stops every request and a
voice call's audio at once, and otherwise leaves nothing in the log but a silence.

The stacks are read by faulthandler, whose timer is no Python thread: it fires even while one
C call (a regex, a big encode) holds the interpreter and nothing written in Python can run."""
from __future__ import annotations

import asyncio
import faulthandler
import logging
import tempfile
import time

logger = logging.getLogger(__name__)
LIMIT = 1.0  # seconds
# Where a thread with nothing to do sits: its innermost frame.
_IDLE = {("thread.py", "_worker"), ("threading.py", "wait"), ("selectors.py", "select"),
         ("base_events.py", "_run_once"), ("queue.py", "get"), ("worker.py", "run")}


def _busy(dump: str) -> str:
    """The threads that were doing something, innermost frame first. Code only: no values."""
    out = []
    for thread in dump.split("Thread 0x")[1:]:
        # `  File "/a/b.py", line 7 in name`, innermost first
        frames = []
        for line in thread.splitlines():
            if line.startswith('  File "'):
                path, _, rest = line.rpartition('", line ')
                number, _, name = rest.partition(" in ")
                frames.append((path.rpartition("/")[2], number, name))
        if frames and (frames[0][0], frames[0][2]) not in _IDLE:
            out.append(" < ".join(f"{fn} ({file}:{line})" for file, line, fn in frames[:6]))
    return " | ".join(out)


async def watch(limit: float = LIMIT) -> None:
    """Run on the event loop: while it turns, the timer is put off and never fires. Only a
    diagnostic: one that fails says so and ends, and nothing else notices."""
    try:
        with tempfile.TemporaryFile("w+") as dump:
            while True:
                since = time.monotonic()
                faulthandler.dump_traceback_later(limit, file=dump)
                await asyncio.sleep(limit / 4)
                faulthandler.cancel_dump_traceback_later()  # waits out a dump being written
                dump.seek(0)
                if was := dump.read():
                    logger.warning("event loop blocked for %.1fs; running meanwhile: %s",
                                   time.monotonic() - since, _busy(was))
                    dump.seek(0)
                    dump.truncate()
    except Exception:  # no temporary folder to write to, say
        logger.warning("the event loop is not watched for stalls", exc_info=True)
    finally:
        faulthandler.cancel_dump_traceback_later()
