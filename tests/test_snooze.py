"""Tests for Needs-you pane snooze: persistence, wake rules, push suppression, and HTTP API."""

from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from openbus import push, server
from openbus.history import History, pane_key
from openbus.watcher import Watcher

if TYPE_CHECKING:
    import pytest


def _private_db(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    return d / "history.sqlite3"


def _waiting_state(pane_id: str = "%4", *, birth: str = "100",
                   prompt: str = "Approve deploy?", activity: str = "waiting",
                   waiting_on: str | None = "user") -> dict:
    return {
        "pane_id": pane_id,
        "birth": birth,
        "activity": activity,
        "waiting_on": waiting_on,
        "question": {"prompt": prompt, "options": ["Yes", "No"], "answer_style": "menu"}
        if activity == "waiting" and waiting_on != "external" else None,
        "turn": "t1",
        "frame": "abc",
        "input_generation": 1,
    }


def _watcher(tmp_path: Path) -> tuple[Watcher, History]:
    hist = History(_private_db(tmp_path))
    w = Watcher(None, use_llm=False, history=hist)
    w._server = "srv-1"
    w._birth["%4"] = "100"
    w._publish_states([_waiting_state()], record_history=False)
    return w, hist


def test_history_snooze_roundtrip(tmp_path: Path):
    hist = History(_private_db(tmp_path))
    hist.save_snooze("srv-1:%4:100", "srv-1", 12345.5, '["waiting","Approve?"]')
    hist.save_snooze("srv-1:%5:101", "srv-1", None, '["waiting","Other?"]')
    rows = hist.load_snoozes()
    assert rows["srv-1:%4:100"]["until"] == 12345.5
    assert rows["srv-1:%5:101"]["until"] is None
    hist.delete_snoozes(["srv-1:%4:100"])
    assert set(hist.load_snoozes()) == {"srv-1:%5:101"}


def test_watcher_snooze_wake_and_validation(tmp_path: Path):
    w, hist = _watcher(tmp_path)
    v0 = w.state_version()
    until = time.time() + 3600

    status, snooze = w.snooze_pane("%4", until, birth="100")
    assert status == "ok"
    assert snooze == {"until": until}
    assert w.states[0]["snooze"] == {"until": until}
    assert w.state_version() > v0
    assert pane_key("srv-1", "%4", "100") in hist.load_snoozes()

    assert w.snooze_pane("%99", until)[0] == "not_found"
    assert w.snooze_pane("%4", until, birth="999")[0] == "birth_mismatch"
    assert w.wake_pane("%4", birth="999") == "birth_mismatch"

    v1 = w.state_version()
    assert w.wake_pane("%4", birth="100") == "ok"
    assert "snooze" not in w.states[0]
    assert w.state_version() > v1
    assert hist.load_snoozes() == {}

    # Non-waiting and external-waiting panes cannot be snoozed.
    w._publish_states([_waiting_state(activity="running", waiting_on=None)], record_history=False)
    assert w.snooze_pane("%4", until)[0] == "not_needs_you"
    w._publish_states([_waiting_state(activity="waiting", waiting_on="external")],
                      record_history=False)
    assert w.snooze_pane("%4", until)[0] == "not_needs_you"


def test_watcher_auto_wake_rules(tmp_path: Path):
    w, hist = _watcher(tmp_path)
    future = time.time() + 3600

    # 1. Timer expiry wakes on next publish.
    assert w.snooze_pane("%4", time.time() - 1)[0] == "ok"
    w._publish_states([_waiting_state()], record_history=False)
    assert "snooze" not in w.states[0]
    assert hist.load_snoozes() == {}

    # 2. New question prompt wakes immediately on publish.
    assert w.snooze_pane("%4", future)[0] == "ok"
    w._publish_states([_waiting_state(prompt="Different question?")], record_history=False)
    assert "snooze" not in w.states[0]

    # 3. Leaving waiting-on-user wakes.
    assert w.snooze_pane("%4", future)[0] == "ok"
    w._publish_states([_waiting_state(activity="running", waiting_on=None)], record_history=False)
    assert "snooze" not in w.states[0]

    # 4. User input (note_input) wakes.
    w._publish_states([_waiting_state()], record_history=False)
    assert w.snooze_pane("%4", None)[0] == "ok"
    assert w.states[0]["snooze"] == {"until": None}
    w.note_input("%4")
    assert "snooze" not in w.states[0]

    # 5. drop_question wakes.
    assert w.snooze_pane("%4", future)[0] == "ok"
    w.drop_question("%4", "Approve deploy?")
    assert "snooze" not in w.states[0]


def test_watcher_snooze_persists_across_restart(tmp_path: Path):
    w1, hist = _watcher(tmp_path)
    future = time.time() + 3600
    assert w1.snooze_pane("%4", future, birth="100")[0] == "ok"

    # Simulated restart with a fresh Watcher reading the same SQLite DB.
    w2 = Watcher(None, use_llm=False, history=hist)
    w2._load_checkpoints("srv-1", None)
    w2._server = "srv-1"
    w2._birth["%4"] = "100"
    w2._publish_states([_waiting_state()], record_history=False)
    assert w2.states[0]["snooze"] == {"until": future}

    # If the prompt changed while the daemon was down, the restored snooze auto-wakes.
    w3 = Watcher(None, use_llm=False, history=hist)
    w3._load_checkpoints("srv-1", None)
    w3._server = "srv-1"
    w3._birth["%4"] = "100"
    w3._publish_states([_waiting_state(prompt="New prompt after restart")], record_history=False)
    assert "snooze" not in w3.states[0]
    assert hist.load_snoozes() == {}


def test_push_suppressed_while_snoozed_and_re_alerts_after_wake(tmp_path: Path):
    store = push.PushStore(tmp_path / "push.json")
    store.upsert({"endpoint": "https://push.example/1", "keys": {"p256dh": "k", "auth": "a"}})
    now = 1_000_000.0
    pane = {**_waiting_state(), "snooze": {"until": now + 3600}}

    watcher = MagicMock()
    watcher.is_stale.return_value = False
    watcher.booted.return_value = True
    watcher.pane_parse_valid.return_value = True
    watcher.pane_birth.return_value = "100"
    watcher.states = [pane]

    sender = MagicMock()
    sender.send.return_value = True
    mgr = push.PushManager(watcher, store, sender=sender, clock=lambda: now)

    # While snoozed, evaluate skips the pane and does not mark the turn told.
    mgr.evaluate()
    now += push.SETTLE_SECONDS + 1
    mgr.evaluate()
    assert sender.send.call_count == 0
    assert not store.told("%4:100", "t1")

    # Once woken, settle window passes and push fires.
    pane.pop("snooze")
    mgr.evaluate()
    now += push.SETTLE_SECONDS + 1
    mgr.evaluate()
    assert sender.send.call_count == 1
    assert store.told("%4:100", "t1")

    # Snoozing again forgets the told turn so a future wake can notify again.
    mgr.forget_turn("%4", "100")
    assert not store.told("%4:100", "t1")


def test_http_snooze_and_wake_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    w, _ = _watcher(tmp_path)
    push_mgr = MagicMock()
    monkeypatch.setattr(server.app.state, "watcher", w, raising=False)
    monkeypatch.setattr(server.app.state, "push", push_mgr, raising=False)
    client = TestClient(server.app)

    # Past deadline rejected with 400.
    r = client.post("/api/panes/%254/snooze", json={"until": time.time() - 10})
    assert r.status_code == 400

    # Valid timed snooze succeeds and forgets push turn.
    until = time.time() + 1800
    r = client.post("/api/panes/%254/snooze", json={"until": until, "birth": "100"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "snooze": {"until": until}}
    push_mgr.forget_turn.assert_called_once_with("%4", "100")

    # Indefinite snooze (until=None) succeeds.
    r = client.post("/api/panes/%254/snooze", json={"until": None, "birth": "100"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "snooze": {"until": None}}

    # Wrong birth returns 409; missing pane returns 404.
    r = client.post("/api/panes/%254/snooze", json={"until": None, "birth": "999"})
    assert r.status_code == 409
    assert client.post("/api/panes/%2599/snooze", json={"until": None}).status_code == 404

    # Wake clears snooze; mismatched birth returns 409.
    assert client.delete("/api/panes/%254/snooze?birth=999").status_code == 409
    r = client.delete("/api/panes/%254/snooze?birth=100")
    assert r.status_code == 200
    assert "snooze" not in w.states[0]
