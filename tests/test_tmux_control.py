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

    pane = session("a", "printf 'one\\ntwo %%end 1 2 1\\n'; sleep 60")
    assert until(lambda: "one" in T._run(["capture-pane", "-p", "-t", pane]))
    yield pane, client, session
    for p in made:  # no kill-server
        subprocess.run(["tmux", "-L", name, "kill-pane", "-t", p], check=False)


@contextmanager
def person(session, **env):
    """A desk terminal: a real tmux client on a pseudo-terminal, stopped by its own PID."""
    pid, fd = pty.fork()
    if pid == 0:
        os.environ.update(TERM="xterm-256color", **env)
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
    """(forked, control) answers, or the error each raised; the control one never forks."""
    def one(flag):
        monkeypatch.setenv("TMUXRC_TMUX_CONTROL", flag)
        with monkeypatch.context() as m:
            if flag == "1":
                m.setattr(T.subprocess, "run", lambda *a, **k: pytest.fail(f"forked {args}"))
            try:
                return T._run(args)
            except subprocess.CalledProcessError as e:
                return ("error", e.returncode)
    return one("0"), one("1")


def test_reads_answer_as_a_fork_does(server, monkeypatch):
    pane, client, _ = server
    with person("a"):
        monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
        T._run(["list-sessions"])  # connects (with a fork or two of its own)
        for args in (["capture-pane", "-p", "-J", "-t", pane],
                     ["display-message", "-p", "-t", pane, "q'uote $HOME ~ ; #{pane_id}"],
                     ["display-message", "-p", "-t", pane, ""],
                     ["list-panes", "-a", "-F", "#{pane_id} #{session_name}"],
                     ["display-message", "-p", "-t", pane, "#{pane_width}", ";",
                      "capture-pane", "-p", "-t", pane, "-S", "0", "-E", "1"],
                     ["display-message", "-p", "-t", pane, "x", ";", "has-session", "-t",
                      "nope", ";", "display-message", "-p", "never"],
                     ["has-session", "-t", "nope"],
                     ["display-message", "-p", "#{pid}"],
                     ["display-message", "-p", "#{pid}\t#{socket_path}"]):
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
        raw = T._run(["display-message", "-p", "-t", "b:", "#{session_attached}"]).strip()
        assert raw == "2"  # the person and the client
        assert {p.session: p.session_attached for p in T.list_panes()} == {"a": "0", "b": "1"}
        loop = "#{L:#{client_activity} #{client_name} #{client_session},}"
        assert client.name in T._run(["display-message", "-p", "-t", pane, loop])
        now = int(time.time())  # a desk terminal long idle, the client just busy: none in use
        stale = now - fit.ACTIVE_CLIENT_SECONDS - 1
        assert fit._in_use(f"{now} {client.name} b,{stale} /dev/pts/9 b,") == set()
        T._run(["rename-session", "-t", "b", "c"])
        assert until(lambda: client.own()[1] == "c")
        assert {p.session: p.session_attached for p in T.list_panes()} == {"a": "0", "c": "1"}
        T._run(["set-option", "-t", "c", "destroy-unattached", "on"])
        assert until(lambda: client.own() == ("", ""))  # it must not keep the session alive
        T._run(["set-option", "-t", "c", "destroy-unattached", "off"])
        assert T._run(["list-sessions"]) and client.own()[1] == "c"  # back beside them
    assert until(lambda: client.own() == ("", ""))  # the person left: so does it
    with person("a"):  # and it comes back beside the next one
        assert T._run(["display-message", "-p", "-t", pane, "#{pane_id}"]).strip() == pane
        assert client.own()[1] == "a"


def test_attaching_leaves_the_session_environment_alone(server, monkeypatch):
    pane, client, _ = server
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)  # the daemon has no agent socket
    with person("a", SSH_AUTH_SOCK="/agent"):  # the person logged in with one
        def agent():
            return T._run(["show-environment", "-t", "a", "SSH_AUTH_SOCK"]).strip()
        assert agent() == "SSH_AUTH_SOCK=/agent"
        monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
        T._run(["display-message", "-p", "-t", pane, "x"])
        assert client.own()[1] == "a"
        assert agent() == "SSH_AUTH_SOCK=/agent"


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


def test_a_tie_asks_tmux_at_most_once_a_second(monkeypatch):
    clock, answer, asked = [100.0], ["%1"], []

    def run(args):
        if args[0] == "list-sessions":  # two sessions used in the same second
            return "50 %1\n50 %2\n40 %3\n"
        asked.append(args)
        return answer[0] + "\n"
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setattr(T, "_run", run)
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(T, "_tie", ((), 0.0, None))
    assert T.active_pane_id() == "%1"
    answer[0] = "%2"  # tmux's pick moves inside the tied second
    clock[0] += 0.5
    assert T.active_pane_id() == "%1"  # remembered
    clock[0] += 0.6
    assert T.active_pane_id() == "%2"  # a second on: asked again
    assert len(asked) == 2


def test_commands_from_the_command_line_still_work_beside_it(server, monkeypatch):
    """tmux may make the attached client the "current client" of a command run outside
    tmux; such commands must still run (a read-only client made every send-keys fail)."""
    pane, client, _ = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    with person("a"):
        T._run(["list-sessions"])
        assert client.own()[1] == "a"
        sock = os.environ["TMUXRC_TMUX_SOCKET"]
        for args in (["send-keys", "-t", pane, ""], ["display-message", "-p", "x"],
                     ["select-pane", "-t", pane], ["send-keys", "-t", pane, "-l", "y"]):
            done = subprocess.run(["tmux", "-L", sock, *args], capture_output=True, text=True,
                                  check=False)
            assert done.returncode == 0, (args, done.stderr)


def test_it_is_off_unless_asked_for(server, monkeypatch):
    pane, client, _ = server
    monkeypatch.delenv("TMUXRC_TMUX_CONTROL")
    with person("a"):
        assert T._run(["display-message", "-p", "-t", pane, "#{pane_id}"]).strip() == pane
        assert client.own() == ("", "")


def test_moved_off_the_persons_session_it_leaves(server, monkeypatch):
    _, client, session = server
    session("b")
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    with person("a"):
        T._run(["list-sessions"])
        assert client.own()[1] == "a"
        sock = os.environ["TMUXRC_TMUX_SOCKET"]
        subprocess.run(["tmux", "-L", sock, "switch-client", "-c", client.name, "-t", "b"],
                       check=True)
        assert until(lambda: client.own() == ("", ""))


def test_a_wedged_server_times_the_read_out_once(server, monkeypatch):
    _, client, _ = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    monkeypatch.setattr(tmux_control, "RETRY_SECONDS", 5.0)
    clock, started = [100.0], []

    def wedged(args, **_):
        started.append(args)
        clock[0] += 10  # the probe takes its whole timeout
        raise subprocess.TimeoutExpired(args, 10)
    with monkeypatch.context() as m:  # undone before the fixture's cleanup runs tmux
        m.setattr(tmux_control.subprocess, "run", wedged)
        m.setattr(tmux_control.time, "monotonic", lambda: clock[0])
        with pytest.raises(subprocess.CalledProcessError) as e:
            client.run(["list-sessions"])
        assert e.value.returncode == 124 and len(started) == 1
        assert client.run(["list-sessions"]) is None and len(started) == 1  # backs off


def test_a_new_connection_that_never_answers_times_the_read_out(server, monkeypatch):
    pane, client, _ = server
    monkeypatch.setenv("TMUXRC_TMUX_CONTROL", "1")
    sent = []
    real_send = client._send

    def silent(proc, args):  # the attach check goes out and no answer ever comes
        call = real_send(proc, args)
        call.done.clear()
        client._pending.clear()
        sent.append(args)
        return call
    with person("a"), monkeypatch.context() as m:
        m.setattr(client, "_send", silent)
        m.setattr(tmux_control.threading.Event, "wait", lambda self, t=None: self.is_set())
        forks = []
        run = subprocess.run
        m.setattr(T.subprocess, "run", lambda *a, **k: forks.append(a) or run(*a, **k))
        with pytest.raises(subprocess.CalledProcessError) as e:
            T._run(["display-message", "-p", "-t", pane, "x"])
        assert e.value.returncode == 124 and client.own() == ("", "")
        assert len(forks) == 1  # the pre-attach listing; no one-shot read after it
        assert sent and sent[0][0] == "refresh-client"
