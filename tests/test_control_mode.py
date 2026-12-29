"""Control mode on a private tmux server: which panes printed, focus moves, and that the
watchers are nobody at a terminal and change nothing about a session."""

import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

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
        with monkeypatch.context() as m:  # output its client sent and nobody read yet
            real = control._pending  # the reader's own wait stays real
            m.setattr(control, "_pending", lambda f, t=None: t == 0 or real(f, t))
            assert c.silent_since("new", sibling, at) is None

        moved.clear()
        tmux.run("select-pane", "-t", sibling)
        until(moved.is_set, lambda: "no focus move reported")
    finally:
        c.close()
    until(lambda: tmux.run("list-clients") == "", lambda: "a control client outlived close()")


def test_a_slow_reader_never_moves_a_shared_pane_back(monkeypatch):
    """Grouped sessions report the same pane: a reader held up after it took the time must
    not overwrite the later time another one stored."""
    c = control.Control(lambda: None)
    held, passed = threading.Event(), threading.Event()

    def now():
        if held.is_set():
            return 2.0
        held.set()
        passed.wait(0.3)  # the other reader gets by only if nothing makes it wait
        return 1.0

    monkeypatch.setattr(control, "time", SimpleNamespace(time=now))

    def read():
        out, into = os.pipe()
        os.write(into, b"%output %1 x\n")
        os.close(into)
        with os.fdopen(out, "rb") as f:
            c._read(SimpleNamespace(proc=SimpleNamespace(stdout=f, wait=lambda: None), rest=b"",
                                    live=None, settled=threading.Event()))

    slow = threading.Thread(target=read)
    slow.start()
    try:
        assert held.wait(5)
        read()
        passed.set()
        slow.join(5)
        assert c._printed == {"%1": 2.0}
    finally:
        c.close()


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


def _terminal(session):
    """Someone at a terminal on `session`: a control-mode client that sizes windows."""
    return subprocess.Popen(["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "-C", "attach",
                             "-t", session], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)


def _clients():
    return len(tmux.run("list-clients").splitlines())


@pytest.mark.parametrize("option", [("-t", "old", "destroy-unattached", "on"),
                                    ("-t", "old", "detach-on-destroy", "off"),
                                    ("-s", "exit-unattached", "on")])
def test_watches_nothing_while_leaving_would_change_anything(private_tmux, option):
    """A session that dies with its last client or sends its clients elsewhere when it ends
    (not tmux's pick), or a server that exits with its last client, keeps all unwatched."""
    private_tmux("-s", "old", "cat")
    private_tmux("-s", "new", "cat")
    terminals = [_terminal("old")]
    until(lambda: _clients() == 1)
    terminals.append(_terminal("new"))  # the most recent: tmux's pick
    c = control.Control(lambda: None)
    try:
        until(lambda: _clients() == 2)
        assert tmux.run("display-message", "-p", "#{session_name}") == "new"
        tmux.run("set-option", *option)
        c.watch(tmux.list_panes())
        assert _clients() == 2
        tmux.run("set-option", "-u", *option[:-1])  # and back: both watched
        c.watch(tmux.list_panes())
        assert _clients() == 4
        tmux.run("set-option", *option)
        c.watch(tmux.list_panes())  # one turns: all are let go
        until(lambda: _clients() == 2)
        tmux.run("set-option", "-u", *option[:-1])
        c.watch([])  # nothing to read: nothing watched
        assert _clients() == 2
    finally:
        c.close()
        for t in terminals:
            t.terminate()
            t.wait()


@pytest.mark.parametrize("refused", ["b", "c", "c hangs"])
def test_a_failed_attach_lets_every_client_go_and_tmux_keeps_its_pick(private_tmux, monkeypatch,
                                                                     refused):
    """Refused: one attached after another, or tmux's pick itself (once), or a client of the
    pick's that never attaches in time."""
    for name in ("a", "b", "c"):
        private_tmux("-s", name, "cat")
        time.sleep(0.01)
    real = tmux.control_client
    sid = tmux.run("display-message", "-p", "-t", refused[0], "#{session_id}")
    tries, hung = [], []
    monkeypatch.setattr(control, "ATTACH_SECONDS", 1.0)

    def refuse_once(s):
        tries.append(s)
        if s != sid or tries.count(s) > 1:
            return real(s)
        if refused.endswith("hangs"):  # says nothing, and ignores its stdin closing
            hung.append(subprocess.Popen(["sleep", "30"], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE))
            return hung[0]
        return real("$999")

    monkeypatch.setattr(tmux, "control_client", refuse_once)
    c = control.Control(lambda: None)
    try:
        c.watch(tmux.list_panes())
        until(lambda: _clients() == 0)
        assert not c.live
        assert tmux.run("display-message", "-p", "#{session_name}") == "c"
        assert tries.count(sid) == (1 if refused == "b" else 2)  # the pick: again, after
        for h in hung:  # let go: killed, as it never left
            h.wait(5)
        monkeypatch.setattr(tmux, "control_client", real)
        c.watch(tmux.list_panes())  # tried again only after RETRY_SECONDS
        assert _clients() == 0
    finally:
        c.close()


@pytest.mark.parametrize("refused", [False, True])
def test_a_reattach_keeps_tmux_pick_or_a_failed_one_lets_every_client_go(private_tmux,
                                                                         monkeypatch, refused):
    for name in ("a", "b", "c"):
        private_tmux("-s", name, "cat")
    c = control.Control(lambda: None)
    try:
        c.watch(tmux.list_panes())
        assert _clients() == 3
        real, a = tmux.control_client, tmux.run("display-message", "-p", "-t", "a", "#{session_id}")
        ours = tmux.run("list-clients", "-F", "#{client_name}", "-f", "#{==:#{client_session},a}")
        tmux.run("detach-client", "-t", ours)
        until(lambda: c._clients[a].proc.poll() is not None)
        if refused:
            monkeypatch.setattr(tmux, "control_client", lambda s: real("$999" if s == a else s))
        c.watch(tmux.list_panes())  # all again in their order, or "a" refused: all go
        until(lambda: _clients() == (0 if refused else 3))
        if not refused:  # tmux's pick, and the one after it once it closes
            assert tmux.run("display-message", "-p", "#{session_name}") == "c"
            gone = c._clients[tmux.run("display-message", "-p", "-t", "c", "#{session_id}")]
            tmux.run("kill-window", "-t", "c")  # its only window: the session ends
            assert tmux.run("display-message", "-p", "#{session_name}") == "b"
            kept = tmux.run("list-clients", "-F", "#{client_name}")
            gone.proc.wait(5)
            c.watch(tmux.list_panes())  # its client's end costs the others nothing
            assert tmux.run("list-clients", "-F", "#{client_name}") == kept
    finally:
        c.close()


def test_no_pane_to_read_lets_go_even_when_tmux_does_not_answer(private_tmux, monkeypatch):
    private_tmux("-s", "s", "cat")
    c = control.Control(lambda: None)
    try:
        c.watch(tmux.list_panes())
        assert _clients() == 1
        monkeypatch.setattr(tmux, "run", lambda *a: (_ for _ in ()).throw(
            subprocess.CalledProcessError(124, "tmux")))
        c.watch([])
        until(lambda: tmux._run(["list-clients"]) == "")
    finally:
        c.close()


@pytest.mark.parametrize("target", [None, "%0"])
def test_terminals_on_two_sessions_keep_focus_polled(monkeypatch, target):
    """Whoever typed last takes focus, which nothing reports: still polled with control mode,
    also when the deck shows one of the two (a group member it dedupes, or one pane watched)."""
    rows = [tmux.Pane(session=s, window_index="0", window_name="w", pane_index="0", id="%0",
                      current_command="node", title="t", cwd="/x", pid="1",
                      session_attached="1") for s in ("gtm-0", "gtm-1")]
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: rows)
    monkeypatch.setattr(W.tmux, "find_pane", lambda _t: rows[0])
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%0")
    w = Watcher(target, use_llm=False)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w, "_publish_states", lambda states, **_kw: None)
    w._control = SimpleNamespace(watch=lambda rows: None, live=True,
                                 silent_since=lambda *a: None)
    w._tick()
    assert w._competing


def test_terminals_used_in_the_same_second_follow_tmuxs_pick(monkeypatch):
    """Client activity is in whole seconds: a tie goes to tmux's own pick, if it is one."""
    clients = "5\t0\t%1\n5\t0\t%2\n9\t1\t%3\n"
    monkeypatch.setattr(tmux, "_run", lambda _a: clients + "%2\n")
    assert tmux.active_pane_id() == "%2"
    monkeypatch.setattr(tmux, "_run", lambda _a: clients + "%3\n")  # a watcher's: not theirs
    assert tmux.active_pane_id() == "%1"
