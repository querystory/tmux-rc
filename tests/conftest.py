import ctypes
import gc
import os
import sys

# Before openbus.llm reads these at import: the suite's calls never land in the developer's
# real metrics log, which `make llm-costs` prices, nor in their trace (empty turns it off),
# nor at their telemetry receiver.
os.environ["TMUXRC_METRICS_LOG"] = os.devnull
os.environ["TMUXRC_LLM_LOG"] = ""
os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = ""  # set, so a later .env load can't fill it

import pytest

from openbus import google_quota, llm, push, session_pins, tmux, transcript, watcher

# no_new_privs (inherited by every child) makes the kernel ignore the setgid bit of
# libutempter's helper, so the tmux servers tests start can't log each pane to utmp/wtmp.
if sys.platform == "linux":
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes, prctl.restype = [ctypes.c_int, *[ctypes.c_ulong] * 4], ctypes.c_int
    if prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")


@pytest.fixture(scope="session", autouse=True)
def _no_github(tmp_path_factory):
    """A gh that fails stands before the real one, for everything a test starts, so a run of the
    suite makes no API call."""
    stub = tmp_path_factory.mktemp("bin") / "gh"
    stub.write_text("#!/bin/sh\nexit 1\n")
    stub.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", f"{stub.parent}{os.pathsep}{os.environ['PATH']}")
        yield


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    """TestClient uses a fictional hostname; production never implicitly trusts it."""
    monkeypatch.setenv("TMUXRC_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _no_leftover_watcher():
    """Tests put a stand-in on the shared app; the next test, whichever it is, starts without."""
    if server := sys.modules.get("openbus.server"):
        server.app.state._state.pop("watcher", None)


@pytest.fixture(autouse=True)
def _no_leftover_backoff(monkeypatch):
    """A failure one test provokes pauses every model call for 15s: not the next test's."""
    monkeypatch.setattr(llm, "_backoff", {"delay": 0.0, "until": 0.0, "armed": 0.0, "reason": ""})


@pytest.fixture(autouse=True)
def _vertex_project(monkeypatch):
    """Vertex entries are offered only when a project is set. Supply one so the suite does
    not depend on the checkout's .env (a worktree has none) for what it offers."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # likewise: never the dev's key
    monkeypatch.delenv("TMUXRC_SCRATCH_DIR", raising=False)  # nor the scratch agent shells export
    monkeypatch.delenv("TMUXRC_SUMMARY_LANGUAGE", raising=False)  # nor the dev's summary language
    monkeypatch.delenv("TMUXRC_PR_EXPORT", raising=False)  # nor the dev's pull requests
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "0")  # nor recordings in the dev's state dir
    monkeypatch.delenv("TMUXRC_LLM_CAPTURE", raising=False)  # nor the dev's replay capture
    monkeypatch.setattr(llm, "_CAPTURE", "")


@pytest.fixture(autouse=True)
def _no_agent_transcripts(monkeypatch, tmp_path):
    """The watcher reads agent transcripts from these homes; never the dev's real ones."""
    monkeypatch.setattr(transcript, "_home", lambda pane, tool: tmp_path / tool)


@pytest.fixture(autouse=True)
def _own_session_pins(monkeypatch, tmp_path):
    """Every watcher reads and saves the pinned sessions: never the dev's real ones."""
    monkeypatch.setattr(session_pins, "store", lambda: tmp_path / "session_pins.json")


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
    monkeypatch.setattr(gc, "freeze", lambda: None)  # never the suite's heap (server.lifespan)
    monkeypatch.setattr(watcher, "CONFIRM_SECONDS", 0)  # likewise a new question's recapture
    monkeypatch.setattr(watcher, "SUMMARY_UNVIEWED_SECONDS",  # never the dev's setting
                        watcher.SUMMARY_REFRESH_SECONDS)
    # Unit tests never address a real pane. Identity-specific tests override this.
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda pane_id: False)
    monkeypatch.setattr(tmux, "_last_paste", {})
    tmux.clear_metadata_cache()
    # No picker is open: a typed message goes (test_push tests the hold itself).
    monkeypatch.setattr(push, "typed_held", lambda watcher, pane_id: None)


@pytest.fixture(autouse=True)
def _no_batched_reads(monkeypatch):
    """A watcher pass batches its screens (tmux.capture_panes); unit tests fake their panes
    and must never reach a real tmux with those ids. Each pane falls back to its own read,
    which the tests stub. tests/test_capture_batch.py runs the real one on its own socket."""
    monkeypatch.setattr(tmux, "capture_panes", lambda *a, **k: {})
