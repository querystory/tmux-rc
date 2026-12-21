import pytest

from openbus import google_quota, push, session_pins, tmux, transcript, watcher


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    """TestClient uses a fictional hostname; production never implicitly trusts it."""
    monkeypatch.setenv("TMUXRC_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _vertex_project(monkeypatch):
    """Vertex entries are offered only when a project is set. Supply one so the suite does
    not depend on the checkout's .env (a worktree has none) for what it offers."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # likewise: never the dev's key
    monkeypatch.delenv("TMUXRC_SCRATCH_DIR", raising=False)  # nor the scratch agent shells export
    monkeypatch.delenv("TMUXRC_SUMMARY_LANGUAGE", raising=False)  # nor the dev's summary language
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "0")  # nor recordings in the dev's state dir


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
    monkeypatch.setattr(watcher, "CONFIRM_SECONDS", 0)  # likewise a new question's recapture
    monkeypatch.setattr(watcher, "SUMMARY_UNVIEWED_SECONDS",  # never the dev's setting
                        watcher.SUMMARY_REFRESH_SECONDS)
    # Unit tests never address a real pane. Identity-specific tests override this.
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda pane_id: False)
    monkeypatch.setattr(tmux, "_last_paste", {})
    # No picker is open: a typed message goes (test_push tests the hold itself).
    monkeypatch.setattr(push, "typed_held", lambda watcher, pane_id: None)
