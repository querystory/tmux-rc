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


def test_password_prompt_uses_single_tmux_call(monkeypatch):
    """_password_prompt expands #{cursor_y} inside capture-pane instead of calling
    display-message first."""
    calls = []
    _install(monkeypatch, tcget=99999, proc=AssertionError("proc"), ps=AssertionError("ps"))
    with _tty(icanon=False) as tty:
        monkeypatch.setattr(tmux, "_run", lambda args: calls.append(list(args)) or PASSWORD)
        assert tmux._password_prompt("%9", tty, SHELL) is True
    assert calls == [["capture-pane", "-p", "-J", "-t", "%9", "-S", "-8", "-E", "#{cursor_y}"]]


def _marked_capture(args, screen, prompt_screen=None):
    """Fake _run for capture_pane(mark_dim=True) with optional piggybacked prompt capture."""
    out = f"0\n{args[19]}\n{screen}\n-1 80 0\n"
    if prompt_screen is not None and len(args) > 38:
        out += f"{args[38]}\n{prompt_screen}"
    return out


@pytest.mark.parametrize(("screen", "want"), [(TUI, False), (PASSWORD, True)])
def test_capture_pane_piggybacks_secret_on_quiet_reader(monkeypatch, screen, want):
    """Quiet-reader panes piggyback the cursor-row prompt check onto capture_pane's
    single tmux call so Pane.secret and _stamp_identity spawn no extra subprocess."""
    calls = []
    _install(monkeypatch, tcget=99999, proc=AssertionError("proc"), ps=AssertionError("ps"))
    with _tty(icanon=False) as tty:
        pane = tmux.Pane("work", "0", "work", "0", "%9", "node", "t", pid=SHELL, tty=tty)
        monkeypatch.setattr(
            tmux, "_run",
            lambda args: calls.append(list(args)) or _marked_capture(args, screen, screen),
        )
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert len(calls) == 1
        assert "#{cursor_y}" in calls[0][-1]
        assert pane.secret is want
        assert len(calls) == 1  # cached on pane: no second tmux subprocess


def test_capture_pane_echoing_pane_skips_prompt_capture(monkeypatch):
    """An echoing tty rules out a password prompt locally; capture_pane appends nothing."""
    calls = []
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] |= termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        pane = tmux.Pane("work", "0", "work", "0", "%9", "bash", "t",
                         pid=SHELL, tty=os.ttyname(slave))
        monkeypatch.setattr(
            tmux, "_run",
            lambda args: calls.append(list(args)) or _marked_capture(args, PASSWORD),
        )
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert len(calls) == 1
        assert calls[0][-1] == "#{e|-|:#{cursor_y},#{pane_height}} #{pane_width} #{alternate_on}"
        assert pane.secret is False
        assert len(calls) == 1
    finally:
        os.close(slave)
        os.close(master)


def test_capture_pane_rechecks_echo_after_capture(monkeypatch):
    """A prompt answered during capture_pane turns ECHO back on before the post-check,
    caching secret=False without a standalone capture."""
    _install(monkeypatch, tcget=99999, proc=AssertionError("proc"), ps=AssertionError("ps"))
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] &= ~termios.ECHO
        attr[3] |= termios.ICANON
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        pane = tmux.Pane("work", "0", "work", "0", "%9", "sudo", "t",
                         pid=SHELL, tty=os.ttyname(slave))
        calls = []

        def fake_run(args):
            calls.append(list(args))
            # Prompt answered while tmux ran: ECHO turns back on though the batched
            # cursor-row capture still holds the Password: prompt.
            restored = termios.tcgetattr(slave)
            restored[3] |= termios.ECHO
            termios.tcsetattr(slave, termios.TCSANOW, restored)
            return _marked_capture(args, PASSWORD, PASSWORD)

        monkeypatch.setattr(tmux, "_run", fake_run)
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert pane.secret is False
        assert len(calls) == 1
    finally:
        os.close(slave)
        os.close(master)


def test_readline_to_canonical_prompt_mid_capture_masks_unchanged_screen(monkeypatch):
    """An idle readline shell (ECHO off, ICANON off) that enters a canonical password
    prompt (ICANON on) during capture_pane leaves secret uncached so Pane.secret reads
    the fresh cursor row."""
    _install(monkeypatch, tcget=int(SHELL), proc=AssertionError("proc"), ps=AssertionError("ps"))
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] &= ~(termios.ECHO | termios.ICANON)
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        pane = tmux.Pane("work", "0", "sh", "0", "%9", "bash", "t",
                         pid=SHELL, tty=os.ttyname(slave))
        calls = []

        def fake_run(args):
            calls.append(list(args))
            if args[0] == "capture-pane":
                return PASSWORD
            changed = termios.tcgetattr(slave)
            changed[3] |= termios.ICANON
            termios.tcsetattr(slave, termios.TCSANOW, changed)
            return _marked_capture(args, TUI, TUI)

        monkeypatch.setattr(tmux, "_run", fake_run)
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert "secret" not in pane.__dict__
        assert pane.secret is True
        assert len(calls) == 2
    finally:
        os.close(slave)
        os.close(master)


def test_canonical_job_handoff_mid_capture_rechecks(monkeypatch):
    """If a canonical password prompt (ECHO off, ICANON on) hands off to another
    canonical -echo foreground job during capture_pane, the pgrp change leaves secret
    uncached instead of caching stale True from the batched Password: row."""
    pgrp = [11111]
    _install(monkeypatch, tcget=MISS, proc=MISS, ps=AssertionError("ps"))
    monkeypatch.setattr(
        tmux, "proc_stat", lambda pid: _stat(pgrp[0]).rpartition(")")[2].split(),
    )
    with _tty(icanon=True) as tty:
        pane = tmux.Pane("work", "0", "work", "0", "%9", "sudo", "t", pid=SHELL, tty=tty)
        calls = []

        def fake_run(args):
            calls.append(list(args))
            if args[0] == "capture-pane":
                return TUI
            pgrp[0] = 22222  # different canonical -echo job takes over mid-capture
            return _marked_capture(args, PASSWORD, PASSWORD)

        monkeypatch.setattr(tmux, "_run", fake_run)
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert "secret" not in pane.__dict__
        assert pane.secret is False
        assert len(calls) == 2


def test_canonical_prompt_to_fullscreen_app_mid_capture_rechecks(monkeypatch):
    """If a canonical password prompt (ECHO off, ICANON on) is answered and replaced by
    a raw full-screen app (ECHO off, ICANON off) during capture_pane, the mode change
    leaves secret uncached instead of caching stale True from the batched Password: row."""
    _install(monkeypatch, tcget=99999, proc=AssertionError("proc"), ps=AssertionError("ps"))
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] &= ~termios.ECHO
        attr[3] |= termios.ICANON
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        pane = tmux.Pane("work", "0", "work", "0", "%9", "sudo", "t",
                         pid=SHELL, tty=os.ttyname(slave))
        calls = []

        def fake_run(args):
            calls.append(list(args))
            if args[0] == "capture-pane":
                return TUI
            changed = termios.tcgetattr(slave)
            changed[3] &= ~termios.ICANON
            termios.tcsetattr(slave, termios.TCSANOW, changed)
            return _marked_capture(args, PASSWORD, PASSWORD)

        monkeypatch.setattr(tmux, "_run", fake_run)
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert "secret" not in pane.__dict__
        assert pane.secret is False
        assert len(calls) == 2
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.parametrize("mode", ["linux", "macos"])
def test_raw_reader_handoff_mid_capture_masks_unchanged_screen(monkeypatch, mode):
    """When an idle readline shell (ECHO off, ICANON off, tpgid == shell) hands off to
    a raw-mode password reader (tpgid != shell) during capture_pane while the batched row
    still shows the shell prompt, secret stays uncached and Pane.secret masks it — on
    both Linux (/proc) and macOS (ps fallback)."""
    pgrp = [int(SHELL)]
    ps_calls = []

    if mode == "linux":
        _install(monkeypatch, tcget=MISS, proc=MISS, ps=AssertionError("ps"))
        monkeypatch.setattr(
            tmux, "proc_stat", lambda pid: _stat(pgrp[0]).rpartition(")")[2].split(),
        )
    else:
        _install(monkeypatch, tcget=MISS, proc=MISS, ps=MISS)
        monkeypatch.setattr(
            subprocess, "check_output",
            lambda args, **kw: ps_calls.append(list(args)) or f"  {pgrp[0]}\n",
        )

    with _tty(icanon=False) as tty:
        # First tick on macOS observes the idle shell (0 ps in capture_pane, 1 ps total).
        if mode == "macos":
            idle = tmux.Pane("work", "0", "sh", "0", "%9", "bash", "t", pid=SHELL, tty=tty)
            monkeypatch.setattr(tmux, "_run", lambda args: _marked_capture(args, TUI, TUI))
            tmux.capture_pane(idle.id, mark_dim=True, pane=idle)
            assert ps_calls == []
            assert idle.secret is False
            assert len(ps_calls) == 1
            ps_calls.clear()

        pane = tmux.Pane("work", "0", "sh", "0", "%9", "bash", "t", pid=SHELL, tty=tty)
        calls = []

        def fake_run(args):
            calls.append(list(args))
            if args[0] == "capture-pane":
                return PASSWORD
            pgrp[0] = 99999  # raw-mode password reader takes foreground mid-capture
            return _marked_capture(args, TUI, TUI)

        monkeypatch.setattr(tmux, "_run", fake_run)
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert "secret" not in pane.__dict__
        if mode == "macos":
            assert ps_calls == []  # capture_pane never spawns ps
        assert pane.secret is True
        assert len(calls) == 2


@pytest.mark.parametrize(("stale_row", "fresh_row", "want", "want_ps"), [
    (PASSWORD, TUI, False, 1),  # resumed TUI: 1 ps before standalone cursor check
    (TUI, PASSWORD, True, 2),  # resumed paused password prompt: ps before + after match
])
def test_macos_non_shell_echo_off_leaves_secret_uncached_for_fresh_check(
    monkeypatch, stale_row, fresh_row, want, want_ps,
):
    """On macOS (no /proc, tcgetpgrp ENOTTY), capture_pane never spawns `ps` and leaves
    non-shell echo-off panes uncached so even after a prior poll of the same job, a
    resumed paused password reader (or resumed TUI) follows the fresh cursor row."""
    ps_calls = []
    _install(monkeypatch, tcget=MISS, proc=MISS, ps=MISS)
    monkeypatch.setattr(
        subprocess, "check_output",
        lambda args, **kw: ps_calls.append(list(args)) or "  99999\n",
    )
    with _tty(icanon=False) as tty:
        # Earlier poll of the same foreground job (99999) when not at a prompt.
        first = tmux.Pane("work", "0", "tui", "0", "%9", "node", "t", pid=SHELL, tty=tty)
        monkeypatch.setattr(
            tmux, "_run",
            lambda args: TUI if args[0] == "capture-pane" else _marked_capture(args, TUI),
        )
        tmux.capture_pane(first.id, mark_dim=True, pane=first)
        assert ps_calls == []
        assert first.secret is False
        assert len(ps_calls) == 1

        # Next poll: same job resumes (e.g. paused password prompt or TUI); capture_pane
        # makes 0 ps calls and leaves secret uncached so Pane.secret reads fresh_row.
        ps_calls.clear()
        pane = tmux.Pane("work", "0", "tui", "0", "%9", "node", "t", pid=SHELL, tty=tty)
        calls = []

        def fake_run(args):
            calls.append(list(args))
            if args[0] == "capture-pane":
                return fresh_row
            return _marked_capture(args, stale_row, stale_row)

        monkeypatch.setattr(tmux, "_run", fake_run)
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert "secret" not in pane.__dict__
        assert ps_calls == []
        assert pane.secret is want
        assert len(ps_calls) == want_ps
        assert len(calls) == 2


def test_quiet_reader_rechecks_icanon_after_ps_lookup(monkeypatch):
    """If idle readline (ECHO off, ICANON off) enters `read -s` (ICANON on) while `ps` is
    running, _quiet_reader re-reads termios after `ps` and detects the password prompt."""
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] &= ~(termios.ECHO | termios.ICANON)
        termios.tcsetattr(slave, termios.TCSANOW, attr)

        def fake_ps(args, **kwargs):
            changed = termios.tcgetattr(slave)
            changed[3] |= termios.ICANON
            termios.tcsetattr(slave, termios.TCSANOW, changed)
            return f"  {SHELL}\n"

        _install(monkeypatch, tcget=MISS, proc=MISS, ps=MISS)
        monkeypatch.setattr(subprocess, "check_output", fake_ps)
        tty = os.ttyname(slave)
        assert tmux._quiet_reader(tty, SHELL) is True
        # Reset ICANON off so Pane.secret exercises the same ps-triggered transition too.
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        pane = tmux.Pane("work", "0", "sh", "0", "%9", "bash", "t", pid=SHELL, tty=tty)
        monkeypatch.setattr(tmux, "_run", lambda args: PASSWORD)
        assert pane.secret is True
    finally:
        os.close(slave)
        os.close(master)


def test_tty_state_rechecks_echo_after_proc_lookup(monkeypatch):
    """If a password prompt restores ECHO during post-capture /proc lookup without a pgrp
    change, _tty_state re-reads termios so capture_pane caches False instead of stale True."""
    master, slave = os.openpty()
    try:
        attr = termios.tcgetattr(slave)
        attr[3] &= ~termios.ECHO
        attr[3] |= termios.ICANON
        termios.tcsetattr(slave, termios.TCSANOW, attr)
        reads = [0]

        def fake_proc_stat(pid):
            reads[0] += 1
            if reads[0] == 2:  # post-capture _tty_state lookup
                restored = termios.tcgetattr(slave)
                restored[3] |= termios.ECHO
                termios.tcsetattr(slave, termios.TCSANOW, restored)
            return _stat(99999).rpartition(")")[2].split()

        _install(monkeypatch, tcget=MISS, proc=MISS, ps=AssertionError("ps"))
        monkeypatch.setattr(tmux, "proc_stat", fake_proc_stat)
        pane = tmux.Pane("work", "0", "pw", "0", "%9", "sudo", "t",
                         pid=SHELL, tty=os.ttyname(slave))
        calls = []
        monkeypatch.setattr(
            tmux, "_run",
            lambda args: calls.append(list(args)) or _marked_capture(args, PASSWORD, PASSWORD),
        )
        tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
        assert "secret" in pane.__dict__ and pane.__dict__["secret"] is False
        assert pane.secret is False
        assert len(calls) == 1
    finally:
        os.close(slave)
        os.close(master)


def test_macos_idle_shell_avoids_repeated_ps_calls_during_capture(monkeypatch):
    """On macOS (no /proc, tcgetpgrp ENOTTY), an idle readline shell has echo and line
    editing off. capture_pane never spawns `ps`, so Pane.secret runs only its single `ps`
    check (and zero extra tmux calls)."""
    ps_calls = []

    def fake_ps(args, **kwargs):
        ps_calls.append(list(args))
        return f"  {SHELL}\n"

    _install(monkeypatch, tcget=MISS, proc=MISS, ps=MISS)
    monkeypatch.setattr(subprocess, "check_output", fake_ps)
    with _tty(icanon=False) as tty:
        for screen in (TUI, PASSWORD):
            ps_calls.clear()
            tmux_calls = []
            pane = tmux.Pane("work", "0", "sh", "0", "%9", "bash", "t", pid=SHELL, tty=tty)
            monkeypatch.setattr(
                tmux, "_run",
                lambda args, s=screen, c=tmux_calls: (
                    c.append(list(args)) or _marked_capture(args, s)
                ),
            )
            tmux.capture_pane(pane.id, mark_dim=True, pane=pane)
            assert ps_calls == []
            assert pane.secret is False
            assert len(ps_calls) == 1
            assert len(tmux_calls) == 1


def test_echo_turning_off_mid_capture_masks_unchanged_screen(monkeypatch):
    """If a password prompt starts while an echoing pane's screen capture is in flight,
    capture_pane leaves secret uncached so the unchanged-screen tick still masks it."""
    from openbus import watcher as W

    quiet = [False]
    monkeypatch.setattr(tmux, "_tty_state", lambda tty, pid: (quiet[0], False, 99999))
    monkeypatch.setattr(tmux, "_quiet_reader", lambda tty, pid: quiet[0])
    calls = []

    def fake_run(args):
        calls.append(list(args))
        if args[0] == "capture-pane":
            return PASSWORD
        # On tick 2, echo turns off mid-capture while the main screen stays unchanged.
        if len(calls) >= 2:
            quiet[0] = True
        return _marked_capture(args, TUI)

    monkeypatch.setattr(tmux, "_run", fake_run)
    monkeypatch.setattr(tmux, "server_running", lambda: True)
    monkeypatch.setattr(tmux, "server_uid", lambda **_kw: "srv:1")
    monkeypatch.setattr(
        tmux, "list_panes",
        lambda: [tmux.Pane("work", "0", "sh", "0", "%1", "bash", "t", pid=SHELL, tty="/dev/pts/1")],
    )
    monkeypatch.setattr(tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(tmux, "pane_uid", lambda p: f"srv:1:{p.id}")
    monkeypatch.setattr(
        W, "classify",
        lambda p, text, **_kw: {"pane_id": p.id, "activity": "idle", "events": [],
                                "tool": "shell"},
    )
    w = W.Watcher(None, use_llm=False)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **kw: None)
    w._tick()
    assert w.states[0]["secret"] is False

    # Tick 2 (unchanged screen): quiet flips True during _run, so capture_pane leaves
    # secret uncached and _stamp_identity reads the fresh password prompt.
    w._tick()
    assert w.states[0]["secret"] is True


def test_watcher_tick_reads_secret_without_extra_tmux_calls(monkeypatch):
    """Steady-state ticks (with or without a bootstrap record) update state['secret']
    from capture_pane with zero standalone secret tmux calls, including when a password
    prompt toggles while the main capture stays unchanged."""
    from openbus import watcher as W

    _install(monkeypatch, tcget=99999, proc=MISS, ps=AssertionError("ps"))
    with _tty(icanon=False) as tty_tui, _tty(icanon=False) as tty_pw:
        main_screens = {"%1": TUI, "%2": TUI}
        prompt_screens = {"%1": TUI, "%2": PASSWORD}

        def make_panes():
            return [
                tmux.Pane("work", "0", "tui", "0", "%1", "node", "t", pid=SHELL, tty=tty_tui),
                tmux.Pane("work", "1", "pw", "0", "%2", "sudo", "t", pid=SHELL, tty=tty_pw),
            ]

        captures = []

        def fake_run(args):
            captures.append(list(args))
            if args[0] == "capture-pane":
                return prompt_screens[args[4]]
            pid = args[3]
            return _marked_capture(args, main_screens[pid], prompt_screens[pid])

        monkeypatch.setattr(tmux, "_run", fake_run)
        monkeypatch.setattr(tmux, "server_running", lambda: True)
        monkeypatch.setattr(tmux, "list_panes", make_panes)
        monkeypatch.setattr(tmux, "active_pane_id", lambda: "%1")
        monkeypatch.setattr(tmux, "pane_uid", lambda p: f"srv:1:{p.id}")
        monkeypatch.setattr(
            W, "classify",
            lambda p, text, **_kw: {"pane_id": p.id, "activity": "idle", "events": [],
                                    "tool": "codex"},
        )
        w = W.Watcher(None, use_llm=False)
        monkeypatch.setattr(w, "_pane_event", lambda *a, **kw: None)
        # Only %1 has a bootstrap record; %2 exercises _read_pane's cached path alone.
        w._boot["%1"] = {"summary": "s1", "name": "n1", "tool": "codex", "ts": 0, "seq": 0}

        # Tick 1 (startup prepublish): fresh panes check secret right away so %2 is masked.
        w._tick()
        assert [s["secret"] for s in w.states] == [False, True]

        # Tick 2 (steady-state cached path): one capture per pane, zero extra secret calls.
        captures.clear()
        w._tick()
        assert len(captures) == 2
        assert [s["secret"] for s in w.states] == [False, True]

        # Tick 3: %2's prompt clears while its main screen stays unchanged (no _boot).
        prompt_screens["%2"] = TUI
        captures.clear()
        w._tick()
        assert len(captures) == 2
        assert [s["secret"] for s in w.states] == [False, False]

        # Tick 4: %2 enters a password prompt again on the same unchanged main screen.
        prompt_screens["%2"] = PASSWORD
        captures.clear()
        w._tick()
        assert len(captures) == 2
        assert [s["secret"] for s in w.states] == [False, True]


@pytest.mark.parametrize(("before_quiet", "before_prompt", "after_quiet", "after_prompt", "want"), [
    (True, PASSWORD, False, PASSWORD, False),  # answered mid-classify (echo back on)
    (True, PASSWORD, True, TUI, False),  # answered and replaced by raw-mode TUI
    (False, TUI, True, PASSWORD, True),  # prompt appeared mid-classify
])
def test_slow_classify_rechecks_secret_before_publishing(
    monkeypatch, before_quiet, before_prompt, after_quiet, after_prompt, want,
):
    """The slow classify() path invalidates the pre-capture secret cache so any prompt
    answered, replaced by a raw TUI, or newly opened during classify() is rechecked."""
    from openbus import watcher as W

    quiet, prompt = [before_quiet], [before_prompt]
    monkeypatch.setattr(tmux, "_tty_state", lambda tty, pid: (quiet[0], False, 99999))
    monkeypatch.setattr(tmux, "_quiet_reader", lambda tty, pid: quiet[0])
    pane = tmux.Pane("work", "0", "pw", "0", "%9", "sudo", "t", pid=SHELL, tty="/dev/pts/9")
    calls = []

    def fake_run(args):
        calls.append(list(args))
        if args[0] == "capture-pane":
            return prompt[0]
        return _marked_capture(args, prompt[0], prompt[0])

    monkeypatch.setattr(tmux, "_run", fake_run)
    monkeypatch.setattr(tmux, "pane_uid", lambda p: f"srv:1:{p.id}")

    def slow_classify(p, text, **_kw):
        quiet[0], prompt[0] = after_quiet, after_prompt
        return {"pane_id": p.id, "activity": "idle", "events": [], "tool": "shell"}

    monkeypatch.setattr(W, "classify", slow_classify)
    w = W.Watcher(None, use_llm=False)
    w._forced_this_tick = set()
    state = w._tick_pane(pane)
    assert state["secret"] is want
    assert pane.secret is want
    # When echo returned, recheck needs no standalone capture-pane call.
    assert len(calls) == (1 if not after_quiet else 2)


def test_prepublish_masks_existing_and_fresh_panes_and_failed_capture_rechecks(monkeypatch):
    """prepublish masks both existing and newly opened panes at password prompts, and a
    failed screen capture leaves secret uncached so the error stub rechecks fresh."""
    from openbus import watcher as W

    quiet = {"%1": False, "%2": True}
    prompt_screens = {"%1": TUI, "%2": PASSWORD}
    include_new = [False]
    fail_pane = [None]
    prepublish_seen = []

    monkeypatch.setattr(tmux, "_tty_state", lambda tty, pid: (quiet[tty], False, 99999))
    monkeypatch.setattr(tmux, "_quiet_reader", lambda tty, pid: quiet[tty])

    def make_panes():
        out = [tmux.Pane("work", "0", "tui", "0", "%1", "node", "t", pid=SHELL, tty="%1")]
        if include_new[0]:
            out.append(tmux.Pane("work", "1", "pw", "0", "%2", "sudo", "t", pid=SHELL, tty="%2"))
        return out

    def fake_run(args):
        if args[0] == "capture-pane":
            return prompt_screens[args[4]]
        pid = args[3]
        if pid == fail_pane[0]:
            # Switch from echoing to a password prompt while the failing capture is in flight.
            quiet[pid], prompt_screens[pid] = True, PASSWORD
            raise subprocess.CalledProcessError(1, args, stderr="capture failed")
        return _marked_capture(args, TUI, prompt_screens[pid])

    monkeypatch.setattr(tmux, "_run", fake_run)
    monkeypatch.setattr(tmux, "server_running", lambda: True)
    monkeypatch.setattr(tmux, "server_uid", lambda **_kw: "srv:1")
    monkeypatch.setattr(tmux, "list_panes", make_panes)
    monkeypatch.setattr(tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(tmux, "pane_uid", lambda p: f"srv:1:{p.id}")
    monkeypatch.setattr(
        W, "classify",
        lambda p, text, **_kw: {"pane_id": p.id, "activity": "idle", "events": [],
                                "tool": "codex"},
    )
    w = W.Watcher(None, use_llm=False)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **kw: None)
    w._tick()
    assert [s["secret"] for s in w.states] == [False]

    # Tick 2: existing pane %1 enters a password prompt AND fresh pane %2 opens at one.
    # prepublish must mask both immediately.
    quiet["%1"], prompt_screens["%1"] = True, PASSWORD
    include_new[0] = True
    real_publish = w._publish_states

    def spy_publish(states, **kw):
        if not prepublish_seen:
            prepublish_seen.append({s["pane_id"]: s["secret"] for s in states})
        real_publish(states, **kw)

    monkeypatch.setattr(w, "_publish_states", spy_publish)
    w._tick()
    assert prepublish_seen[0] == {"%1": True, "%2": True}

    # Tick 3 (steady state): %1 starts echoing at capture_pane entry, then switches to a
    # password prompt during a failing _run(). Because capture_pane does not cache False
    # until _run succeeds, the error stub's _stamp_identity rechecks and publishes True.
    quiet["%1"], prompt_screens["%1"] = False, TUI
    fail_pane[0] = "%1"
    w._tick()
    assert {s["pane_id"]: s["secret"] for s in w.states} == {"%1": True, "%2": True}
