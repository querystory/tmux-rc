"""server_uid() must not cache a FAILED read.

Started at boot by a systemd unit, the daemon can outlive several tmux servers — and,
the case that motivated this, start before any server exists. The old @cache froze the
no-server fallback for the process's life, so every pane_uid stayed ':0' and telemetry
from unrelated tmux servers fused together under one identity.
"""

import subprocess

import pytest

import openbus.tmux as T


def _fail(_argv):
    raise subprocess.CalledProcessError(returncode=1, cmd="tmux")


def test_no_server_then_server(monkeypatch):
    monkeypatch.setattr(T, "_server_uid", None)
    monkeypatch.setattr(T, "_run", _fail)
    assert T.server_uid().endswith(":0")  # nothing to report yet

    monkeypatch.setattr(T, "_run", lambda argv: "4242\n")
    uid = T.server_uid()
    assert uid.endswith(":4242")  # the later read wins — no frozen fallback


def test_pid_change_re_derives(monkeypatch):
    monkeypatch.setattr(T, "_server_uid", None)
    monkeypatch.setattr(T, "_run", lambda argv: "1\n")
    first = T.server_uid()
    monkeypatch.setattr(T, "_run", lambda argv: "2\n")
    assert T.server_uid() != first  # a new tmux server is a new identity


def test_failure_keeps_last_good(monkeypatch):
    monkeypatch.setattr(T, "_server_uid", None)
    monkeypatch.setattr(T, "_run", lambda argv: "77\n")
    good = T.server_uid()
    monkeypatch.setattr(T, "_run", _fail)
    # A momentary failure must not invent a DIFFERENT identity — the backend would read
    # that as another server. Serve the last known one.
    assert T.server_uid() == good


def _mac(monkeypatch, sysctl_gives):
    """A Mac whose sysctl prints `sysctl_gives` (or raises it), with tmux server 4242,
    started at 1000."""
    def run(argv, **options):
        assert argv == ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"]
        assert options == {"check": True, "capture_output": True, "text": True, "timeout": 5}
        if isinstance(sysctl_gives, Exception):
            raise sysctl_gives
        return subprocess.CompletedProcess(argv, 0, stdout=sysctl_gives)

    monkeypatch.setattr(T.sys, "platform", "darwin")
    monkeypatch.setattr(T.subprocess, "run", run)
    asked = []  # each time tmux is asked when it started

    def tmux(argv):
        if argv == ["display-message", "-p", "#{start_time}"]:
            asked.append(argv)
            return "1000\n"
        return "4242\n"

    monkeypatch.setattr(T, "_run", tmux)
    return asked


def test_macos_names_the_boot_without_proc(monkeypatch):
    """macOS has no /proc: a strict read used to raise there on every tick, so the watcher
    never recorded any history and the hourly chart stayed empty."""
    asked = _mac(monkeypatch, "B007-1D\n")
    assert T.server_uid(strict=True) == "B007-1D:4242"
    # What it recorded before then still names this server, if it has run since before.
    assert T.same_server("B007-1D:4242", 0)
    assert T.same_server("nobootid:4242", 1500)
    assert not T.same_server("nobootid:4242", 900)
    assert not T.same_server("nobootid:7", 1500)
    assert len(asked) == 1  # once a server: the phone's every poll asks no more


@pytest.mark.parametrize("broken", [subprocess.TimeoutExpired("sysctl", 5),
                                    subprocess.CalledProcessError(1, "sysctl"), "\n"])
def test_macos_unreadable_boot_id_fails_only_strict_reads(monkeypatch, broken):
    _mac(monkeypatch, broken)
    assert T.server_uid() == "nobootid:4242"
    with pytest.raises(OSError, match="bootsessionuuid"):
        T.server_uid(strict=True)
