"""Password-prompt detection when Linux /proc cannot be read.

`_quiet_reader` used to open `/proc/<pid>/stat` and let `FileNotFoundError` out.
`at_password_prompt` treats any unreadable check as a password prompt on the send
path, so a raw TUI on macOS — echo off, line editing off, no password on the
cursor's row — answered 409 and the phone kept the draft. The foreground group is
read with tcgetpgrp, then /proc, then `ps -o tpgid=`, and only then is that row
checked. conftest stubs `at_password_prompt`; tests that send restore the real one.
"""

import errno
import os
import subprocess
import termios
from contextlib import contextmanager
from io import StringIO

import pytest

from openbus import tmux

# Saved at import, before the autouse fixture replaces it.
AT_PROMPT = tmux.at_password_prompt

SHELL = "4242"
TUI = "codex\n› implement the widget\n"
PASSWORD = "[sudo] password for ada: \n"
MISS = object()


@contextmanager
def _tty(*, icanon):
    """A pty with echo off, the way a TUI or a password prompt leaves it."""
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] &= ~termios.ECHO
        attr[3] = (attr[3] | termios.ICANON) if icanon else (attr[3] & ~termios.ICANON)
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        yield os.ttyname(slave)
    finally:
        os.close(slave)
        os.close(master)


def _stat(tpgid):
    # Field 8, index 5 after the command's closing ")", is the foreground group.
    return f"1 (bash) S 1 {SHELL} {SHELL} 0 {tpgid} 0\n"


def _install(monkeypatch, *, tcget, proc, ps):
    """Each lookup returns its value, or fails when passed MISS."""
    real_open = open

    def tcgetpgrp(fd):
        if isinstance(tcget, BaseException):
            raise tcget
        if tcget is MISS:
            raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")
        return tcget

    def fake_open(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith("/proc/"):
            if isinstance(proc, BaseException):
                raise proc
            if proc is MISS:
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
            return StringIO(proc)
        return real_open(path, *args, **kwargs)

    def check_output(args, **kwargs):
        if isinstance(ps, BaseException):
            raise ps
        if ps is MISS:
            raise subprocess.CalledProcessError(1, args, output="")
        return ps

    monkeypatch.setattr(os, "tcgetpgrp", tcgetpgrp)
    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(subprocess, "check_output", check_output)


def _send(monkeypatch, *, icanon, tcget, proc, ps, screen):
    """Deliver one literal. True when send-keys ran; False when the prompt refused it."""
    calls = []

    def run(args, stdin=None, **kwargs):
        calls.append(list(args))
        if "pane_tty" in args[-1]:
            return f"{tty} {SHELL}\n"
        if "cursor_y" in args[-1]:
            return "1\n"
        if args[0] == "capture-pane":
            return screen
        return ""

    monkeypatch.setattr(tmux, "at_password_prompt", AT_PROMPT)
    _install(monkeypatch, tcget=tcget, proc=proc, ps=ps)
    with _tty(icanon=icanon) as tty:
        monkeypatch.setattr(tmux, "_run", run)
        try:
            tmux.send_keys("%9", "hello", enter=False)
        except tmux.PasswordPromptError:
            sent = False
        else:
            sent = True
    return sent, calls


def _sent_text(calls):
    return [c for c in calls if c[:1] == ["send-keys"]]


def test_tcgetpgrp_is_used_before_proc_or_ps(monkeypatch):
    """macOS can answer from the tty. /proc and ps must not run once it has."""
    _install(monkeypatch, tcget=7777, proc=AssertionError("proc"), ps=AssertionError("ps"))
    assert tmux._foreground_pgrp(3, SHELL) == 7777


def test_a_readable_proc_stat_is_the_group_and_ps_is_not_asked(monkeypatch):
    """Linux keeps today's answer: field 8 of /proc/<pid>/stat, with ps uncalled."""
    if not os.path.exists("/proc/self/stat"):
        pytest.skip("no /proc")

    def enotty(fd):
        raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")

    def no_ps(*args, **kwargs):
        raise AssertionError("ps")

    monkeypatch.setattr(os, "tcgetpgrp", enotty)
    monkeypatch.setattr(subprocess, "check_output", no_ps)
    got = tmux._foreground_pgrp(0, str(os.getpid()))
    with open(f"/proc/{os.getpid()}/stat") as stat:
        body = stat.read()
    assert got == int(body.rpartition(")")[2].split()[5])


def test_ps_tpgid_answers_when_proc_is_missing(monkeypatch):
    """The portable fallback. Leading spaces and a negative group both parse."""
    _install(monkeypatch, tcget=MISS, proc=MISS, ps="     99999\n")
    assert tmux._foreground_pgrp(3, SHELL) == 99999
    _install(monkeypatch, tcget=MISS, proc=MISS, ps="  -1\n")
    assert tmux._foreground_pgrp(3, SHELL) == -1


def test_real_ps_matches_proc_when_proc_cannot_be_opened(monkeypatch):
    """The `ps -o tpgid=` the macOS path runs, checked against this process."""
    if not os.path.exists("/proc/self/stat"):
        pytest.skip("no /proc")
    with open(f"/proc/{os.getpid()}/stat") as stat:
        expect = int(stat.read().rpartition(")")[2].split()[5])
    real_open = open

    def no_proc(path, *args, **kwargs):
        if isinstance(path, str) and path.startswith("/proc/"):
            raise FileNotFoundError(errno.ENOENT, "No such file or directory", path)
        return real_open(path, *args, **kwargs)

    def enotty(fd):
        raise OSError(errno.ENOTTY, "Inappropriate ioctl for device")

    monkeypatch.setattr("builtins.open", no_proc)
    monkeypatch.setattr(os, "tcgetpgrp", enotty)
    assert tmux._foreground_pgrp(0, str(os.getpid())) == expect


def test_a_hung_or_blank_ps_stays_unreadable(monkeypatch):
    """A wedged ps must not stall the watcher, and a blank one must not 500 the send.
    TimeoutExpired is unreadable on its own, so the send path still refuses."""
    _install(monkeypatch, tcget=MISS, proc=MISS, ps=subprocess.TimeoutExpired(["ps"], 2))
    with pytest.raises(subprocess.TimeoutExpired):
        tmux._foreground_pgrp(0, SHELL)
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=MISS,
        ps=subprocess.TimeoutExpired(["ps"], 2), screen=TUI,
    )
    assert not sent
    assert _sent_text(calls) == []
    _install(monkeypatch, tcget=MISS, proc=MISS, ps="\n")
    with pytest.raises(ValueError):
        tmux._foreground_pgrp(0, SHELL)
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=MISS, ps="\n", screen=TUI,
    )
    assert not sent
    assert _sent_text(calls) == []


def test_tcgetpgrp_other_group_plus_the_password_row_is_refused(monkeypatch):
    """When tcgetpgrp works, a different group and a password row is still a prompt."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=99999, proc=AssertionError("proc"),
        ps=AssertionError("ps"), screen=PASSWORD,
    )
    assert not sent
    assert _sent_text(calls) == []


def test_tcgetpgrp_of_the_shell_itself_is_not_a_prompt(monkeypatch):
    """A successful tcgetpgrp that names the shell rules the row out, with no /proc read."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=int(SHELL), proc=AssertionError("proc"),
        ps=AssertionError("ps"), screen=PASSWORD,
    )
    assert sent
    assert _sent_text(calls) == [["send-keys", "-t", "%9", "-l", "hello"]]


def test_a_raw_tui_without_proc_accepts_text(monkeypatch):
    """The reported bug: Codex-style raw tty, no /proc, cursor row is not a prompt."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=MISS, ps="     99999\n", screen=TUI,
    )
    assert sent
    assert _sent_text(calls) == [["send-keys", "-t", "%9", "-l", "hello"]]


def test_a_raw_password_prompt_without_proc_is_still_refused(monkeypatch):
    """macOS still blocks a real prompt once ps shows the reader is not the shell."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=MISS, ps="     99999\n", screen=PASSWORD,
    )
    assert not sent
    assert _sent_text(calls) == []


def test_the_shells_own_group_is_not_a_prompt_even_from_ps(monkeypatch):
    """Idle readline prints Password: and is the shell. ps must still rule that out."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=MISS, ps=f"  {SHELL}\n", screen=PASSWORD,
    )
    assert sent
    assert _sent_text(calls) == [["send-keys", "-t", "%9", "-l", "hello"]]


def test_linux_proc_still_refuses_a_raw_password_prompt(monkeypatch):
    """/proc answers; ps is not consulted. A different group plus the row is a prompt."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=_stat(99999),
        ps=AssertionError("ps"), screen=PASSWORD,
    )
    assert not sent
    assert _sent_text(calls) == []


def test_linux_proc_still_allows_the_shell_itself(monkeypatch):
    """The shell's own tpgid in /proc is not a prompt, even when the row says password."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=_stat(int(SHELL)),
        ps=AssertionError("ps"), screen=PASSWORD,
    )
    assert sent
    assert _sent_text(calls) == [["send-keys", "-t", "%9", "-l", "hello"]]


def test_line_editing_still_detects_a_prompt_with_no_process_table(monkeypatch):
    """`read -s` leaves ICANON on. That decision never needed /proc or ps."""
    sent, calls = _send(
        monkeypatch, icanon=True, tcget=AssertionError("tcgetpgrp"),
        proc=AssertionError("proc"), ps=AssertionError("ps"), screen=PASSWORD,
    )
    assert not sent
    assert _sent_text(calls) == []


def test_when_every_lookup_fails_the_send_path_still_refuses(monkeypatch):
    """Missing /proc is not, by itself, failure: ps answers it. Only when tcgetpgrp,
    /proc and ps all fail does the send path keep its fail-closed refusal."""
    sent, calls = _send(
        monkeypatch, icanon=False, tcget=MISS, proc=MISS, ps=MISS, screen=TUI,
    )
    assert not sent
    assert _sent_text(calls) == []
