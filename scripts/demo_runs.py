"""The demo server's run dirs: tmux-rc-demo-<pid>-* in the temp root, <pid> the process
that owns one (scripts/demo_server.py, or scripts/demo_browser.mjs for a server it starts).
A server is SIGKILLed, and so can be its owner, so no run can count on clearing itself:
each server start clears the dirs whose owner is gone, and thousands once filled /tmp.

    uv run python -m scripts.demo_runs     # list them: make test fails if it left one
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path


def roots() -> set[Path]:
    """Every temp root a run may be in, by name: TMPDIR, TEMP, TMP (Python and Node each take
    the first set, in their own orders) and /tmp. Not asked of gettempdir(): its write probe
    passes a full root over for a fallback, the very root that most needs clearing."""
    return {Path(p) for p in (*map(os.environ.get, ("TMPDIR", "TEMP", "TMP")), "/tmp") if p}


def gone(*tmps: Path) -> list[Path]:
    """The run dirs in `tmps` (every root, by default) whose owner has exited."""
    found = []
    for run in (run for tmp in tmps or roots() for run in tmp.glob("tmux-rc-demo-*-*")):
        try:
            os.kill(int(run.name.split("-")[3]), 0)
        except ProcessLookupError:
            found.append(run)
        except (OSError, ValueError, OverflowError):  # alive (as another user), or not a run
            pass
    return found


def prune(*tmps: Path) -> None:
    for run in gone(*tmps):
        shutil.rmtree(run, ignore_errors=True)


if __name__ == "__main__":  # and wherever tempfile fell back to
    print(*sorted(gone(*roots() | {Path(tempfile.gettempdir())})), sep="\n")
