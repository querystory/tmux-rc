import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.watcher as W
from openbus.watcher import SUMMARY_REFRESH_SECONDS, Watcher, _env_seconds


class _Pane:
    def __init__(self, pid="%1", label="work", current_command="bash"):
        self.id = pid
        self.pid = None
        self.current_command = current_command
        self.label = label
        self.title = self.display_title = label
        self.session = "work"
        self.window_index = "0"
        self.window_name = label
        self.session_active = True
        self.fit = ""


def _harness(monkeypatch, frames, *, use_llm=False):
    calls = []
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, mark_dim=False: frames[pid])
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"srv:1:{pane.id}")
    monkeypatch.setattr(W, "backing_off", lambda: False)

    def fake_classify(pane, text, **kw):
        calls.append({"pane_id": pane.id, "text": text, "llm_fn": kw.get("llm_fn")})
        return {"activity": "working", "events": [], "label": pane.label, "tool": "shell"}

    monkeypatch.setattr(W, "classify", fake_classify)
    return Watcher(target=None, use_llm=use_llm), calls


@pytest.mark.parametrize(
    ("raw", "default", "expected"),
    [
        (None, 5.0, 5.0),
        ("", 5.0, 5.0),
        ("   ", 5.0, 5.0),
        ("12.5", 0.0, 12.5),
        (" 0 ", 5.0, 0.0),
        ("-3.5", 5.0, 0.0),
        ("not-a-number", 5.0, 5.0),
        ("nan", 5.0, 5.0),
        ("inf", 5.0, 5.0),
        ("-inf", 5.0, 5.0),
    ],
)
def test_env_seconds_parsing(monkeypatch, raw, default, expected):
    if raw is None:
        monkeypatch.delenv("TMUXRC_TEST_ENV_S", raising=False)
    else:
        monkeypatch.setenv("TMUXRC_TEST_ENV_S", raw)
    assert _env_seconds("TMUXRC_TEST_ENV_S", default) == expected


def test_defaults_are_disabled_and_do_not_throttle(monkeypatch):
    assert W.PARSE_VIEWED_SECONDS == 0.0
    assert W.PARSE_IDLE_SECONDS == 0.0
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    frames = {"%1": "frame 1"}
    w, calls = _harness(monkeypatch, frames)
    pane = _Pane("%1")

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 1

    frames["%1"] = "frame 2"
    clock[0] += 0.1
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 2

    frames["%1"] = "frame 3"
    clock[0] += 0.1
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 3


def test_has_deck_viewer_false_before_poll_even_with_low_monotonic_clock(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    w = Watcher(target=None, use_llm=False)

    assert w.has_deck_viewer() is False
    assert w.has_viewer("%1") is False

    w.note_deck_poll()
    assert w.has_deck_viewer() is True
    assert w.has_viewer("%1") is True

    clock[0] += w.LIVE_PRESENCE_WINDOW
    assert w.has_deck_viewer() is False
    assert w.has_viewer("%1") is False


def test_viewed_pane_throttles_to_parse_viewed_seconds(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "frame 1"}
    w, calls = _harness(monkeypatch, frames)
    pane = _Pane("%1")

    w.note_live_poll("%1")
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 1

    frames["%1"] = "frame 2"
    clock[0] += 5.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 1

    clock[0] += 5.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 2


def test_unviewed_pane_throttles_to_parse_idle_seconds(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "frame 1"}
    w, calls = _harness(monkeypatch, frames)
    pane = _Pane("%1")

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 1

    frames["%1"] = "frame 2"
    clock[0] += 30.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 1

    clock[0] += 30.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 2


def test_returning_deck_viewer_refreshes_only_changed_panes(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "p1 initial", "%2": "p2 initial"}
    w, calls = _harness(monkeypatch, frames)
    wakes = {"n": 0}
    monkeypatch.setattr(w, "wake", lambda: wakes.__setitem__("n", wakes["n"] + 1))
    p1, p2 = _Pane("%1"), _Pane("%2")

    w._forced_this_tick = set()
    w._tick_pane(p1)
    w._tick_pane(p2)
    assert len(calls) == 2

    frames["%1"] = "p1 changed while unviewed"
    clock[0] += 15.0
    w._forced_this_tick = set()
    w._tick_pane(p1)
    w._tick_pane(p2)
    assert len(calls) == 2

    w.note_deck_poll()
    assert wakes["n"] == 1
    assert w._last_parse_at == {}

    w._forced_this_tick = set()
    w._tick_pane(p1)
    w._tick_pane(p2)
    assert len(calls) == 3
    assert calls[-1]["pane_id"] == "%1"

    clock[0] += 5.0
    w.note_deck_poll()
    assert wakes["n"] == 1
    assert "%1" in w._last_parse_at


def test_returning_live_viewer_refreshes_only_changed_target_pane(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "p1 initial", "%2": "p2 initial"}
    w, calls = _harness(monkeypatch, frames)
    wakes = {"n": 0}
    monkeypatch.setattr(w, "wake", lambda: wakes.__setitem__("n", wakes["n"] + 1))
    p1, p2 = _Pane("%1"), _Pane("%2")

    w._forced_this_tick = set()
    w._tick_pane(p1)
    w._tick_pane(p2)
    assert len(calls) == 2

    frames["%1"] = "p1 changed"
    frames["%2"] = "p2 changed"
    clock[0] += 15.0
    w.note_live_poll("%1")
    assert wakes["n"] == 1
    assert "%1" not in w._last_parse_at
    assert "%2" in w._last_parse_at

    w._forced_this_tick = set()
    w._tick_pane(p1)
    w._tick_pane(p2)
    assert len(calls) == 3
    assert calls[-1]["pane_id"] == "%1"

    clock[0] += 2.0
    w.note_live_poll("%1")
    assert wakes["n"] == 1
    assert "%1" in w._last_parse_at


def test_returning_live_viewer_does_not_reparse_unchanged_pane(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "unchanged"}
    w, calls = _harness(monkeypatch, frames)
    p1 = _Pane("%1")

    w._forced_this_tick = set()
    w._tick_pane(p1)
    assert len(calls) == 1

    clock[0] += 15.0
    w.note_live_poll("%1")
    w._forced_this_tick = set()
    w._tick_pane(p1)
    assert len(calls) == 1


def test_forced_reparse_bypasses_throttle_and_preserves_changed_telemetry(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "frame 1"}
    w, calls = _harness(monkeypatch, frames, use_llm=True)
    pane = _Pane("%1")

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert len(calls) == 1
    assert calls[-1]["llm_fn"].keywords["changed"] is True

    clock[0] += 2.0
    w._forced_this_tick = {"%1"}
    w._tick_pane(pane)
    assert len(calls) == 2
    assert calls[-1]["llm_fn"].keywords["changed"] is False

    frames["%1"] = "frame 2"
    clock[0] += 2.0
    w._forced_this_tick = set()
    w._tick_pane(pane, since=w._state["%1"]["parsed_at"] + 1.0)
    assert len(calls) == 3
    assert calls[-1]["llm_fn"].keywords["changed"] is True


def test_failed_parse_clears_last_parse_at_and_retries_immediately(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_VIEWED_SECONDS", 10.0)
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 60.0)
    frames = {"%1": "frame 1"}
    w, _ = _harness(monkeypatch, frames)
    results = [
        {"activity": "working", "events": [], "label": "work", "tool": "shell", "parse_ok": True},
        {"activity": "working", "events": [], "label": "work", "tool": "shell", "parse_ok": False},
        {"activity": "idle", "events": [], "label": "work", "tool": "shell", "parse_ok": True},
    ]
    calls = {"n": 0}

    def fake_classify(pane, text, **_kw):
        calls["n"] += 1
        return results.pop(0)

    monkeypatch.setattr(W, "classify", fake_classify)
    pane = _Pane("%1")

    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["n"] == 1
    assert "%1" in w._last_parse_at

    frames["%1"] = "frame 2"
    clock[0] += 60.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["n"] == 2
    assert "%1" not in w._last_parse_at

    clock[0] += 1.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert calls["n"] == 3
    assert "%1" in w._last_parse_at


def test_maybe_bootstrap_stretches_refresh_when_unviewed_and_catches_up_on_viewer(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(W, "PARSE_IDLE_SECONDS", 900.0)
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, lines=None, mark_dim=False: "txt")
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "srv:1:%1")
    reads = [
        {"summary": "s1", "name": None, "events": []},
        {"summary": "s2", "name": None, "events": []},
    ]
    calls = {"n": 0}

    def fake_bootstrap(pane, text, llm_fn, repository=None, known=()):
        calls["n"] += 1
        return reads.pop(0)

    monkeypatch.setattr(W, "bootstrap", fake_bootstrap)
    w = Watcher(target=None, use_llm=True)
    pane = _Pane("%1")

    w._maybe_bootstrap([pane])
    assert calls["n"] == 1

    w._events_seq["%1"] = w._events_seq.get("%1", 0) + 1
    w._boot["%1"]["ts"] -= SUMMARY_REFRESH_SECONDS + 10
    w._maybe_bootstrap([pane])
    assert calls["n"] == 1

    w.note_deck_poll()
    w._maybe_bootstrap([pane])
    assert calls["n"] == 2
    assert w._boot["%1"]["summary"] == "s2"


def test_forget_clears_last_parse_at(monkeypatch):
    monkeypatch.setattr(W.tmux, "server_uid", lambda: "srv:1")
    w = Watcher(target=None, use_llm=False)
    w._last_parse_at["%1"] = 123.0
    w._forget("%1")
    assert "%1" not in w._last_parse_at


def test_api_state_notes_deck_poll(monkeypatch):
    noted = {"n": 0}

    class _StubWatcher:
        def __init__(self):
            self.states = []
            self.tmux_running = True

        def note_deck_poll(self):
            noted["n"] += 1

        def state_version(self):
            return 1

        def is_stale(self):
            return False

        def booted(self):
            return True

    monkeypatch.setattr(S.app.state, "watcher", _StubWatcher(), raising=False)
    monkeypatch.setattr(S.app.state, "push", None, raising=False)
    monkeypatch.setattr(S.app.state, "worktrees", None, raising=False)
    monkeypatch.setattr(S.tmux, "prefix_key", lambda: "C-b")
    monkeypatch.setattr(S.stale, "memory", lambda: None)
    monkeypatch.setattr(S.stale, "stopped", list)

    client = TestClient(S.app)
    resp = client.get("/api/state")
    assert resp.status_code == 200
    assert noted["n"] == 1


def test_api_state_bg_poll_does_not_mark_deck_viewer(monkeypatch):
    w = Watcher(target=None, use_llm=False)
    monkeypatch.setattr(S.app.state, "watcher", w, raising=False)
    monkeypatch.setattr(S.app.state, "push", None, raising=False)
    monkeypatch.setattr(S.app.state, "worktrees", None, raising=False)
    monkeypatch.setattr(S.tmux, "prefix_key", lambda: "C-b")
    monkeypatch.setattr(S.stale, "memory", lambda: None)
    monkeypatch.setattr(S.stale, "stopped", list)

    client = TestClient(S.app)
    resp = client.get("/api/state?bg=1")
    assert resp.status_code == 200
    assert w.has_deck_viewer() is False

    resp = client.get("/api/state")
    assert resp.status_code == 200
    assert w.has_deck_viewer() is True
