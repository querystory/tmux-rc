import ctypes
import os
import subprocess
import sys

import pytest

from openbus import google_quota, llm, push, server, tmux, transcript, watcher

# no_new_privs (inherited by every child) makes the kernel ignore the setgid bit of
# libutempter's helper, so the tmux servers tests start can't log each pane to utmp/wtmp.
if sys.platform == "linux":
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes, prctl.restype = [ctypes.c_int, *[ctypes.c_ulong] * 4], ctypes.c_int
    if prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")


class _NoLoginShell:
    """subprocess, but a `shell -lc cmd` runs as `shell -c cmd`."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, *args, **kwargs):
        if argv[1:2] == ["-lc"]:
            argv = [argv[0], "-c", *argv[2:]]
        return subprocess.run(argv, *args, **kwargs)


@pytest.fixture(scope="session", autouse=True)
def _no_github(tmp_path_factory):
    """A gh that fails stands before the real one, for everything a test starts, so a run of the
    suite makes no API call."""
    stub = tmp_path_factory.mktemp("bin") / "gh"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
        # Nor the dev's login profile: a server tmux-rc starts asks `$SHELL -lc` for PATH
        # (tmux.server_env), and a profile can take a second or more, every time. That one
        # call runs as `$SHELL -c`; $SHELL itself, and so the server and its panes, is untouched.
        patch.setattr(tmux, "subprocess", _NoLoginShell())
        yield


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    """TestClient uses a fictional hostname; production never implicitly trusts it."""
    monkeypatch.setenv("TMUXRC_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _no_llm_brake(monkeypatch):
    """llm's failure brake is process-wide and lasts 15s or more: one test that arms it must not
    make the next test on the same worker, whichever it is, find the model refusing calls."""
    monkeypatch.setattr(llm, "_backoff", {"delay": 0., "until": 0., "armed": 0., "reason": ""})


@pytest.fixture(autouse=True)
def _no_leftover_watcher():
    """Tests put a stand-in on the shared app; the next test, whichever it is, starts without."""
    server.app.state._state.pop("watcher", None)


@pytest.fixture(autouse=True)
def _vertex_project(monkeypatch, tmp_path):
    """Vertex entries are offered only when a project is set. Supply one so the suite does
    not depend on the checkout's .env (a worktree has none) for what it offers."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # likewise: never the dev's key
    monkeypatch.delenv("TMUXRC_SCRATCH_DIR", raising=False)  # nor the scratch agent shells export
    monkeypatch.delenv("TMUXRC_SUMMARY_LANGUAGE", raising=False)  # nor the dev's summary language
    monkeypatch.delenv("TMUXRC_PR_EXPORT", raising=False)  # nor the dev's pull requests
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "0")  # nor recordings in the dev's state dir
    # Nor the dev's agent-history: its index and binary would have tests grep and reconcile
    # every real transcript, for seconds, as CI (which has neither) never does.
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "agent-history"))
    monkeypatch.setenv("TMUXRC_AGENT_HISTORY", "/nonexistent")
    monkeypatch.setenv("TMUXRC_THUMB_BROWSER", "/nonexistent")  # nor a Chromium per thumbnail


@pytest.fixture(autouse=True)
def _no_agent_transcripts(monkeypatch, tmp_path):
    """The watcher reads agent transcripts from these homes; never the dev's real ones."""
    monkeypatch.setattr(transcript, "_home", lambda pane, tool: tmp_path / tool)


@pytest.fixture(autouse=True)
def _no_agent_logins(monkeypatch, tmp_path):
    """Logins are read in-process (google_quota): never the dev's keyring or token files."""
    def no_bus(*_, **__):
        raise OSError("no keyring in tests")
    monkeypatch.setattr(google_quota, "open_dbus_connection", no_bus)
    monkeypatch.setattr(google_quota, "_token", lambda path: path.read_bytes()
                        if path.is_relative_to(tmp_path) and path.exists() else None)


@pytest.fixture(autouse=True)
def _no_enter_settle(monkeypatch):
    """send_keys waits before the Return so a TUI doesn't read it as a newline
    (tmux._ENTER_SETTLE_S). Real time in every send would tax the whole suite for a
    delay that is about a terminal's paste heuristic, not about our logic — so it is
    zero by default here. test_send_enter_settle.py opts back in."""
    monkeypatch.setattr(tmux, "_ENTER_SETTLE_S", 0)
    monkeypatch.setattr(watcher, "CONFIRM_SECONDS", 0)  # likewise a new question's recapture
    # and a send's wait for the screen to redraw, which a stand-in screen never does
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)
    monkeypatch.setattr(watcher, "SUMMARY_UNVIEWED_SECONDS",  # never the dev's setting
                        watcher.SUMMARY_REFRESH_SECONDS)
    # Unit tests never address a real pane. Identity-specific tests override this.
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda pane_id: False)
    # Nor list the dev's real server and scan all of /proc for a reboot-restore snapshot
    # (test_restore.py drives restore.Recorder itself, on its own server).
    monkeypatch.setattr(watcher, "Recorder", lambda history: None)
    monkeypatch.setattr(tmux, "_last_paste", {})
    tmux.clear_metadata_cache()
    # No picker is open: a typed message goes (test_push tests the hold itself).
    monkeypatch.setattr(push, "typed_held", lambda watcher, pane_id: None)
