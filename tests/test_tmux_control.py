"""The control-mode client (openbus/tmux_control.py) answers reads as a forked tmux would,
forks what it must not answer, sits only beside a person's terminal, and never counts as
one.

Runs a REAL tmux on a private socket with no configuration, never the developer's server;
cleanup kills only the panes and clients the test made."""

import os
import pty
import shutil
import subprocess
import time
import uuid
from contextlib import contextmanager

import pytest

from openbus import fit, tmux_control
from openbus import tmux as T

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


def until(check, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not (ok := check()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return ok


@pytest.fixture
def server(monkeypatch):
    name = f"ctl-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "0")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(tmux_control, "RETRY_SECONDS", 0)
    client = tmux_control.Client()
    monkeypatch.setattr(tmux_control, "client", client)
    made = []

    def session(name, command="sleep 60"):
        made.append(subprocess.run(  # -f /dev/null: none of the developer's configuration
            ["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "-f", "/dev/null", "new-session",
             "-d", "-P", "-F", "#{pane_id}", "-s", name, "-x", "80", "-y", "20", command],
            capture_output=True, text=True, check=True).stdout.strip())
        return made[-1]

    pane = session("a", "printf 'one\\ntwo %end 1 2 1\\n'; sleep 60")
    assert until(lambda: "one" in T._run(["capture-pane", "-p", "-t", pane]))
    yield pane, client, session
    for p in made:  # no kill-server
        subprocess.run(["tmux", "-L", name, "kill-pane", "-t", p], check=False)


@contextmanager
def person(session):
    """A desk terminal: a real tmux client on a pseudo-terminal, stopped by its own PID."""
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm-256color"
        os.execvp("tmux", ["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "attach", "-t",
                           session])
    try:
        assert until(lambda: "0 " in T._run(["list-clients", "-F", "#{client_control_mode} "]))
        yield
    finally:
        os.kill(pid, 15)
        os.waitpid(pid, 0)
        os.close(fd)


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
    pane, client, _ = server
    with person("a"):
        for args in (["capture-pane", "-p", "-J", "-t", pane],
                     ["display-message", "-p", "-t", pane, "q'uote $HOME ~ ; #{pane_id}"],
                     ["display-message", "-p", "-t", pane, ""],
                     ["list-panes", "-a", "-F", "#{pane_id} #{session_name}"],
                     ["display-message", "-p", "-t", pane, "#{pane_width}", ";",
                      "capture-pane", "-p", "-t", pane, "-S", "0", "-E", "1"],
                     ["display-message", "-p", "-t", pane, "x", ";", "has-session", "-t",
                      "nope", ";", "display-message", "-p", "never"],
                     ["has-session", "-t", "nope"],
                     ["display-message", "-p", "#{pid}"]):
            forked, control = both(monkeypatch, args)
            assert forked == control, args
        assert client.own() == (client.name, "a")  # those went over the client


def test_what_it_must_not_answer_forks(server, monkeypatch):
    pane, client, _ = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    with person("a"):
        assert client.run(["display-message", "-p", "#{pane_id}"]) is None  # whose pane?
        assert client.run(["send-keys", "-t", pane, "x"]) is None
        assert client.run(["display-message", "-p", "-t", pane, "a\nb"]) is None
        assert client.own() == ("", "")  # nothing started for them


def test_no_person_no_client(server, monkeypatch):
    pane, client, _ = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    assert T._run(["display-message", "-p", "-t", pane, "#{pane_id}"]).strip() == pane
    assert client.own() == ("", "")  # read by a fork: nothing attached where nobody is


def test_it_sits_beside_a_person_and_leaves_with_them(server, monkeypatch):
    pane, client, session = server
    session("b")
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    with person("b"):
        T.list_panes()
        assert client.own()[1] == "b"
        assert {p.session: p.is_attached for p in T.list_panes()} == {"a": False, "b": True}
        loop = "#{L:#{client_activity} #{client_name} #{client_session},}"
        clients = T._run(["display-message", "-p", "-t", pane, loop]).strip()
        assert client.name in clients and fit._in_use(clients) == {"b"}
        T._run(["rename-session", "-t", "b", "c"])
        assert until(lambda: client.own()[1] == "c")
        assert {p.session: p.is_attached for p in T.list_panes()} == {"a": False, "c": True}
    assert until(lambda: client.own() == ("", ""))  # the person left: so does it
    with person("a"):  # and it comes back beside the next one
        assert T._run(["display-message", "-p", "-t", pane, "#{pane_id}"]).strip() == pane
        assert client.own()[1] == "a"


def test_attaching_leaves_the_session_environment_alone(server, monkeypatch):
    pane, client, _ = server
    T._run(["set-environment", "-t", "a", "SSH_AUTH_SOCK", "/agent"])
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    with person("a"):
        T._run(["display-message", "-p", "-t", pane, "x"])
        assert client.own()[1] == "a"
        monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "0")
        assert T._run(["show-environment", "-t", "a", "SSH_AUTH_SOCK"]).strip() == \
            "SSH_AUTH_SOCK=/agent"


def test_focus_is_the_session_tmux_calls_current(server, monkeypatch):
    pane, _, session = server
    asked = T._run(["display-message", "-p", "#{pane_id}"]).strip()
    assert T.active_pane_id() == asked == pane
    session("b")  # likely the same second: a tie
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    with person("a"):
        asked = T._run(["display-message", "-p", "#{pane_id}"]).strip()  # never the client's
        assert T.active_pane_id() == asked
        assert T.active_pane_id() == asked
