"""Control mode on a private tmux server: which panes printed, focus moves, and that the
watchers are nobody at a terminal."""

import threading
import time

from openbus import control, fit, tmux
from tests.helpers import until


def test_reports_output_and_focus_and_is_no_terminal(private_tmux):
    old = private_tmux("-s", "old", "-x", "200", "-y", "50", "cat")
    time.sleep(1.05)  # a later session_activity (whole seconds) than old's
    new = private_tmux("-s", "new", "-x", "200", "-y", "50", "cat")
    tmux.run("split-window", "-d", "-t", new, "cat")
    focused = tmux.active_pane_id()
    moved = threading.Event()
    c = control.Control(moved.set)
    try:
        c.watch(["new", "old"])
        until(lambda: c.live and all(c.silent_since(s, p, time.time()) is not None
                                     for s, p in (("old", old), ("new", new))))
        # Attached oldest first, and an ignore-size client is no terminal: focus stays put,
        # nothing reads as attached, and a fit goes ahead.
        assert tmux.active_pane_id() == focused
        assert not any(p.is_attached for p in tmux.list_panes())
        assert fit.view(old, 60) is False
        assert tmux.run("display-message", "-p", "-t", old, "#{window_width}") == "60"

        at = time.time()
        assert c.silent_since("new", new, at) and c.silent_since("old", old, at)
        tmux.run("send-keys", "-t", new, "hello", "Enter")
        until(lambda: c.silent_since("new", new, at) is False)
        assert c.silent_since("old", old, at)  # another session's pane, or a sibling, did not
        assert c.silent_since("nope", old, at) is None  # a session it does not watch

        moved.clear()
        tmux.run("select-pane", "-t", f"{new}")
        tmux.run("select-pane", "-t", "new:0.1")
        until(moved.is_set, lambda: "no focus move reported")

        c.watch(["old"])  # a session no longer wanted is let go
        until(lambda: c.silent_since("new", new, time.time()) is None)
        assert c.silent_since("old", old, at)
    finally:
        c.close()
    until(lambda: tmux.run("list-clients") == "", lambda: "a control client outlived close()")
