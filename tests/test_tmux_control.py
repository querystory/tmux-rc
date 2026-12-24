"""The control-mode client (openbus/tmux_control.py) answers reads as a forked tmux would,
forks what it must not answer, and never counts as a person attached.

Runs a REAL tmux on a private socket, never the developer's server; cleanup kills that
socket's panes and nothing else."""

import shutil
import subprocess
import uuid

import pytest

from openbus import fit, tmux_control
from openbus import tmux as T

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture
def server(monkeypatch):
    name = f"ctl-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "0")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    client = tmux_control.Client()
    monkeypatch.setattr(tmux_control, "client", client)
    pane = T._run(["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "a", "-x", "80", "-y",
                   "20", "printf 'one\\ntwo %end 1 2 1\\n'; sleep 60"]).strip()
    yield name, pane, client
    for p in T._run(["list-panes", "-a", "-F", "#{pane_id}"]).split():  # no kill-server
        subprocess.run(["tmux", "-L", name, "kill-pane", "-t", p], check=False)


def both(monkeypatch, args):
    """(forked, control) answers, or the error each raised."""
    def one(flag):
        monkeypatch.setenv("TMUXRC_TMUX_CONTROL", flag)
        try:
            return T._run(args)
        except subprocess.CalledProcessError as e:
            return ("error", e.returncode)
    return one("0"), one("1")


def test_reads_answer_as_a_fork_does(server, monkeypatch):
    _, pane, client = server
    for args in (["capture-pane", "-p", "-J", "-t", pane],
                 ["display-message", "-p", "-t", pane, "q'uote $HOME ~ ; #{pane_id}"],
                 ["display-message", "-p", "-t", pane, ""],
                 ["list-panes", "-a", "-F", "#{pane_id} #{session_name}"],
                 ["display-message", "-p", "-t", pane, "#{pane_width}", ";",
                  "capture-pane", "-p", "-t", pane, "-S", "0", "-E", "1"],
                 ["display-message", "-p", "-t", pane, "x", ";", "has-session", "-t", "nope",
                  ";", "display-message", "-p", "never"],
                 ["has-session", "-t", "nope"],
                 ["display-message", "-p", "#{pid}"]):
        forked, control = both(monkeypatch, args)
        assert forked == control, args
    assert client.own()[0]  # those went over the client


def test_what_it_must_not_answer_forks(server, monkeypatch):
    _, pane, client = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    assert client.run(["display-message", "-p", "#{pane_id}"]) is None  # whose current pane?
    assert client.run(["send-keys", "-t", pane, "x"]) is None
    assert client.run(["display-message", "-p", "-t", pane, "a\nb"]) is None
    assert client.own() == ("", "")  # nothing started for them


def test_the_client_is_no_person(server, monkeypatch):
    _, pane, client = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    T._run(["new-session", "-d", "-s", "b", "sleep 60"])
    T.list_panes()
    name, session = client.own()
    assert name and session
    assert all(not p.is_attached for p in T.list_panes())
    loop = "#{L:#{client_activity} #{client_name} #{client_session},}"
    clients = T._run(["display-message", "-p", "-t", pane, loop]).strip()
    assert name in clients and fit._in_use(clients) == set()


def test_focus_is_the_session_tmux_calls_current(server, monkeypatch):
    _, pane, _ = server
    asked = T._run(["display-message", "-p", "#{pane_id}"]).strip()
    assert T.active_pane_id() == asked == pane
    T._run(["new-session", "-d", "-s", "b", "sleep 60"])  # likely the same second: a tie
    asked = T._run(["display-message", "-p", "#{pane_id}"]).strip()
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    assert T.active_pane_id() == asked
    assert T.active_pane_id() == asked  # a tie unchanged: the same answer, from memory


def test_a_closed_session_reconnects(server, monkeypatch):
    name, pane, client = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    other = T._run(["new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "b", "sleep 60"]).strip()
    T._run(["display-message", "-p", "-t", pane, "x"])
    _, session = client.own()
    gone = pane if session == "a" else other
    subprocess.run(["tmux", "-L", name, "kill-pane", "-t", gone], check=True)
    monkeypatch.setattr(tmux_control, "RETRY_SECONDS", 0)
    left = other if gone == pane else pane
    for _ in range(50):  # the old client's exit lands a moment later
        if T._run(["display-message", "-p", "-t", left, "#{pane_id}"]).strip() == left \
                and client.own()[1] not in ("", session):
            break
    assert T._run(["display-message", "-p", "-t", left, "#{pane_id}"]).strip() == left
