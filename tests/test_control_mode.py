"""Control mode on a private tmux server: which panes printed, focus moves, and that the
watchers are nobody at a terminal and change nothing about a session."""

import os
import subprocess
import threading
import time

import openbus.watcher as W
from openbus import control, fit, tmux
from openbus.watcher import Watcher
from tests.helpers import until


def test_reports_output_and_focus_and_is_no_terminal(private_tmux, monkeypatch):
    old = private_tmux("-s", "old", "-x", "200", "-y", "50", "cat")
    new = private_tmux("-s", "new", "-x", "200", "-y", "50", "cat")  # likely the same second
    sibling = tmux.run("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", new, "cat")
    # Attaching applies update-environment from the attaching process unless told not to.
    tmux.run("set-environment", "-t", "old", "SSH_AUTH_SOCK", "/run/agent.sock")
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    focused = tmux.active_pane_id()
    moved = threading.Event()
    c = control.Control(moved.set)
    try:
        c.watch(tmux.dedupe_grouped(tmux.list_panes()))
        until(lambda: c.live and all(c.silent_since(s, p, time.time()) is not None
                                     for s, p in (("old", old), ("new", new))))
        # Attached in tmux's own order, and an ignore-size client is no terminal: focus
        # stays put, nothing reads as attached, a fit goes ahead, the environment stands.
        assert tmux.active_pane_id() == focused
        assert not any(p.is_attached for p in tmux.list_panes())
        assert fit.view(old, 60) is False
        assert tmux.run("display-message", "-p", "-t", old, "#{window_width}") == "60"
        assert tmux.run("show-environment", "-t", "old", "SSH_AUTH_SOCK") \
            == "SSH_AUTH_SOCK=/run/agent.sock"

        at = time.time()
        assert c.silent_since("new", new, at) and c.silent_since("old", old, at)
        tmux.run("send-keys", "-t", new, "hello", "Enter")
        until(lambda: c.silent_since("new", new, at) is False)
        assert c.silent_since("new", sibling, at)  # its window's other pane did not print
        assert c.silent_since("old", old, at)
        assert c.silent_since("nope", old, at) is None  # a session it does not watch

        moved.clear()
        tmux.run("select-pane", "-t", sibling)
        until(moved.is_set, lambda: "no focus move reported")

        c.watch([p for p in tmux.list_panes() if p.session == "old"])  # "new" is let go
        assert c.silent_since("new", new, time.time()) is None
        assert c.silent_since("old", old, at)
    finally:
        c.close()
    until(lambda: tmux.run("list-clients") == "", lambda: "a control client outlived close()")


def test_a_publish_marks_the_latest_focus_read(monkeypatch):
    """A tick that read focus before a switch the focus check has since shown publishes the
    switch, not its own read."""
    w = Watcher(target=None, use_llm=False)
    reads = iter(["%1", "%2"])
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: next(reads))
    ticked = w._read_focus()
    w.states = [{"pane_id": "%1", "tmux_active": True}, {"pane_id": "%2"}]
    w._check_active_fast()
    w._publish_states([{"pane_id": p, "tmux_active": p == ticked} for p in ("%1", "%2")],
                      record_history=False)
    assert [s["tmux_active"] for s in w.states] == [False, True]


def test_never_attaches_where_leaving_would_kill_or_reorder(private_tmux):
    """While tmux's own pick has no card, attaching anything would put a session ahead of it;
    and a destroy-unattached session would die when our client, its last, leaves."""
    private_tmux("-s", "old", "cat")
    private_tmux("-s", "new", "cat")  # tmux's pick
    c = control.Control(lambda: None)
    terminal = None
    try:
        c.watch([p for p in tmux.list_panes() if p.session == "old"])
        assert tmux.run("list-clients") == ""
        terminal = subprocess.Popen(  # someone at a terminal on "new", which they set to go
            ["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "-C", "attach", "-t", "new"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        until(lambda: tmux.run("list-clients") != "")
        tmux.run("set-option", "-t", "new", "destroy-unattached", "on")
        c._retry.clear()
        c.watch(tmux.list_panes())
        assert len(tmux.run("list-clients").splitlines()) == 1
    finally:
        c.close()
        if terminal:
            terminal.terminate()
            terminal.wait()
    until(lambda: tmux.run("list-sessions", "-F", "#{session_name}") == "old")  # theirs went
