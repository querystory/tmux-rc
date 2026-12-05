"""The demo server's run dirs: tmux-rc-demo-<pid>-* in the temp root, <pid> the process
that owns one (scripts/demo_server.py, or scripts/demo_browser.mjs for a server it starts).
A server is SIGKILLed, and so can be its owner, so no run can count on clearing itself:
each server start clears the dirs whose owner is gone, and thousands once filled /tmp.

    uv run python -m scripts.demo_runs     # list them: make test fails if it left one
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path


def root() -> Path:
    """The temp root as tempfile names it, not as gettempdir() picks it: its write probe
    passes a full one over for a fallback, the very root that most needs clearing."""
    return Path(next(filter(None, map(os.environ.get, ("TMPDIR", "TEMP", "TMP"))), "/tmp"))


def gone(tmp: Path) -> list[Path]:
    """The run dirs in `tmp` whose owner has exited."""
    found = []
    for run in tmp.glob("tmux-rc-demo-*-*"):
        try:
            os.kill(int(run.name.split("-")[3]), 0)
        except ProcessLookupError:
            found.append(run)
        except (OSError, ValueError, OverflowError):  # alive (as another user), or not a run
            pass
    return found


def prune(tmp: Path) -> None:
    for run in gone(tmp):
        shutil.rmtree(run, ignore_errors=True)


if __name__ == "__main__":
    print(*sorted(gone(root())), sep="\n")
