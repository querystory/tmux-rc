"""Tests for Needs-you pane snooze: persistence, wake rules, push suppression, and HTTP API."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from openbus import live, push, server, tmux
from openbus.history import History, pane_key, state_index
from openbus.watcher import Watcher


def _private_db(tmp_path: Path) -> Path:
    d = tmp_path / "state"
    d.mkdir(mode=0o700)
    return d / "history.sqlite3"


def _waiting_state(pane_id: str = "%4", *, birth: str = "100",
                   prompt: str = "Approve deploy?", activity: str = "waiting",
                   waiting_on: str | None = "user", answer_style: str = "menu",
                   options: list[str] | None = None, selected: int | None = None,
                   parsed_at: float | None = 1.0) -> dict:
    q = ({"prompt": prompt, "options": ["Yes", "No"] if options is None else options,
          "answer_style": answer_style, **({"selected": selected} if selected is not None else {})}
         if activity == "waiting" and waiting_on != "external" else None)
    return {
        "pane_id": pane_id,
        "birth": birth,
        "activity": activity,
        "waiting_on": waiting_on,
        "question": q,
        "turn": "t1",
        "frame": "abc",
        "input_generation": 1,
        **({"parsed_at": parsed_at} if parsed_at is not None else {}),
    }


def _show(w: Watcher, **card) -> None:
    w._publish_states([_waiting_state(**card)], record_history=False)


def _restarted(hist: History, panes: list | None = None) -> Watcher:
    """The next daemon, over the same saved history."""
    w = Watcher(None, use_llm=False, history=hist)
    w._load_checkpoints("srv-1", panes)
    w._server, w._birth["%4"] = "srv-1", "100"
    return w


def _watcher(tmp_path: Path) -> tuple[Watcher, History]:
    hist = History(_private_db(tmp_path))
    w = Watcher(None, use_llm=False, history=hist)
    w._server = "srv-1"
    w._birth["%4"] = "100"
    _show(w)
    return w, hist


def test_history_snooze_roundtrip(tmp_path: Path):
    hist = History(_private_db(tmp_path))
    hist.save_snoozes({"srv-1:%4:100": ("srv-1", 12345.5, "deadbeef"),
                       "srv-1:%5:101": ("srv-1", None, "cafebabe")})
    rows = hist.load_snoozes()
    assert rows["srv-1:%4:100"]["until"] == 12345.5
    assert rows["srv-1:%5:101"]["until"] is None
    hist.save_snoozes({"srv-1:%4:100": None})
    assert set(hist.load_snoozes()) == {"srv-1:%5:101"}


def test_watcher_snooze_wake_and_validation(tmp_path: Path):
    w, hist = _watcher(tmp_path)
    v0 = w.state_version()
    until = time.time() + 3600
    ask_id = w.states[0]["ask_id"]

    assert w.snooze_pane("%4", until, birth="100", ask_id=ask_id) == ("ok", "100")
    assert w.states[0]["snooze"] == {"until": until}
    assert w.state_version() > v0
    rows = hist.load_snoozes()
    uid = pane_key("srv-1", "%4", "100")
    assert uid in rows
    # Digest only: literal prompt text is never written to pane_snoozes.
    assert "Approve deploy?" not in rows[uid]["ask_key"]

    assert w.snooze_pane("%99", until)[0] == "not_found"
    assert w.snooze_pane("%4", until, birth="999")[0] == "birth_mismatch"
    assert w.snooze_pane("%4", until, birth="100", ask_id="wrong-digest")[0] == "ask_mismatch"
    assert w.wake_pane("%4", birth="999") == "birth_mismatch"
    # The old card still shows after its process was forgotten, then after tmux reused the id.
    for tracked in ({}, {"%4": "555"}):
        w._birth = tracked
        assert w.snooze_pane("%4", until, birth="100", ask_id=ask_id)[0] == "birth_mismatch"
    w._birth = {"%4": "100"}

    v1 = w.state_version()
    assert w.wake_pane("%4", birth="100") == "ok"
    assert "snooze" not in w.states[0]
    assert w.state_version() > v1
    assert hist.load_snoozes() == {}

    # Non-waiting and external-waiting panes cannot be snoozed.
    _show(w, activity="running", waiting_on=None)
    assert w.snooze_pane("%4", until)[0] == "not_needs_you"
    _show(w, activity="waiting", waiting_on="external")
    assert w.snooze_pane("%4", until)[0] == "not_needs_you"


class _Loop:
    """The watcher's loop, run by hand: queued callbacks and timers wait for the test."""

    def __init__(self) -> None:
        self.queued, self.timers = [], []

    def call_soon_threadsafe(self, f) -> None:
        self.queued.append(f)

    def call_later(self, delay: float, f) -> None:
        self.timers.append((delay, f))

    def run(self, at: float, monkeypatch, timers: bool = False) -> list[float]:
        """Move the clock to `at` and run what is queued, or the due timers; their delays."""
        monkeypatch.setattr(time, "time", lambda: at)
        if timers:
            due, self.timers = self.timers, []
            for _, f in due:
                f()
        while self.queued:
            self.queued.pop(0)()
        return [d for d, _ in self.timers]


@pytest.mark.parametrize("restored", [False, True])
def test_snooze_expiry_moves_the_version_without_a_publish(tmp_path: Path, monkeypatch,
                                                           restored: bool):
    """Live re-sends the deck on a version move, so a lapsed snooze must make one itself at
    its deadline, be it new or restored from the last run's history, however late the loop
    arms it and wherever the clock steps meanwhile."""
    loop = _Loop()
    monkeypatch.setattr(time, "time", lambda: 100.0)
    w, hist = _watcher(tmp_path)
    if restored:
        assert w.snooze_pane("%4", 110.0)[0] == "ok"  # no loop: no timer
        w = _restarted(hist)
        w._evloop = loop
        _show(w)  # the restore arms it
    else:
        w._evloop = loop
        assert w.snooze_pane("%4", 110.0)[0] == "ok"
    assert loop.run(104.0, monkeypatch) == [6.0]  # armed late, still due at 110
    v = w.state_version()
    assert loop.run(105.0, monkeypatch, timers=True) == [5.0]  # clock stepped back: rearmed
    assert w.state_version() == v
    assert w.digest()[0]["snoozed"]
    loop.run(110.0, monkeypatch, timers=True)
    assert w.state_version() > v
    assert w.digest()[0]["needs_you"]
    assert w.states[0]["snooze"]  # the pane itself was never republished


def test_a_woken_snooze_moves_no_version_at_its_old_deadline(tmp_path: Path, monkeypatch):
    loop = _Loop()
    monkeypatch.setattr(time, "time", lambda: 100.0)
    w, _ = _watcher(tmp_path)
    w._evloop = loop
    assert w.snooze_pane("%4", 110.0)[0] == "ok"
    loop.run(100.0, monkeypatch)
    assert w.wake_pane("%4") == "ok"
    v = w.state_version()
    loop.run(110.0, monkeypatch, timers=True)
    assert w.state_version() == v


def test_watcher_auto_wake_and_picker_identity(tmp_path: Path):
    w, hist = _watcher(tmp_path)
    future = time.time() + 3600

    # 1. Timer expiry wakes on next publish.
    assert w.snooze_pane("%4", future)[0] == "ok"
    with pytest.MonkeyPatch.context() as later:
        later.setattr(time, "time", lambda: future + 1)
        w._publish_states([_waiting_state()], record_history=False)
    assert "snooze" not in w.states[0]
    assert w._write_snoozes()
    assert hist.load_snoozes() == {}

    # 2. New question prompt wakes immediately on publish.
    assert w.snooze_pane("%4", future)[0] == "ok"
    _show(w, prompt="Different question?")
    assert "snooze" not in w.states[0]

    # 3. Cursor picker highlight movement stays snoozed, but replaced options wake.
    _show(w, prompt="Pick model", answer_style="cursor", options=["Alpha", "Beta"], selected=0)
    assert w.snooze_pane("%4", None)[0] == "ok"
    _show(w, prompt="Pick model", answer_style="cursor", options=["Alpha", "Beta"], selected=1)
    assert w.states[0]["snooze"] == {"until": None}
    _show(w, prompt="Pick model", answer_style="cursor", options=["Gamma", "Delta"], selected=0)
    assert "snooze" not in w.states[0]

    # 4. Free-text suggested replies changing do NOT wake an unchanged prompt.
    _show(w, prompt="What next?", answer_style="text", options=["Run tests"])
    assert w.snooze_pane("%4", None)[0] == "ok"
    _show(w, prompt="What next?", answer_style="text", options=["Ship it"])
    assert w.states[0]["snooze"] == {"until": None}

    # 5. Leaving waiting-on-user wakes. A late drop_question leaves a snoozed question be.
    _show(w, activity="running", waiting_on=None)
    assert "snooze" not in w.states[0]
    _show(w)
    assert w.snooze_pane("%4", future)[0] == "ok"
    w.drop_question("%4", "Approve deploy?")
    assert w.states[0]["question"]
    assert w.states[0]["snooze"] == {"until": future}


def test_watcher_snooze_survives_startup_placeholder_and_expunge(tmp_path: Path):
    w1, hist = _watcher(tmp_path)
    future = time.time() + 3600
    assert w1.snooze_pane("%4", future, birth="100")[0] == "ok"

    # Simulated restart: tick 1 first publishes an `unknown` placeholder (no parsed_at)
    # before the real classified card lands. The saved snooze must survive the placeholder.
    w2 = _restarted(hist)
    placeholder = {"pane_id": "%4", "birth": "100", "activity": "unknown"}
    w2._publish_states([placeholder], record_history=False)
    assert "snooze" not in w2.states[0]
    assert hist.load_snoozes()  # still pending in DB

    _show(w2)
    assert w2.states[0]["snooze"] == {"until": future}

    # Expunge removes pane_snoozes alongside pane_checkpoints.
    uid = pane_key("srv-1", "%4", "100")
    assert w2.forget_checkpoint(uid) is True
    assert hist.load_snoozes() == {}

    # A snooze racing the Expunge never puts the row back.
    assert w2.snooze_pane("%4", future)[0] == "ok"
    assert hist.load_snoozes() == {}


def test_push_uses_wall_clock_and_rechecks_live_snooze(tmp_path: Path):
    store = push.PushStore(tmp_path / "push.json")
    store.upsert({"endpoint": "https://push.example/1", "keys": {"p256dh": "k", "auth": "a"}})
    mono = 100.0
    wall = 1_700_000_000.0
    pane = {**_waiting_state(), "snooze": {"until": wall + 60}}

    watcher = MagicMock()
    watcher.is_stale.return_value = False
    watcher.booted.return_value = True
    watcher.pane_parse_valid.return_value = True
    watcher.pane_birth.return_value = "100"
    watcher.is_snoozed.side_effect = lambda _pid, w: pane.get("snooze", {}).get("until", 0) > w
    watcher.states = [pane]

    sender = MagicMock()
    sender.send.return_value = True
    mgr = push.PushManager(watcher, store, sender=sender, clock=lambda: mono,
                           wall_clock=lambda: wall)

    # While wall < until, evaluate skips without telling (even though mono != wall).
    mgr.evaluate()
    mono += push.SETTLE_SECONDS + 1
    mgr.evaluate()
    assert sender.send.call_count == 0
    assert not store.told("%4:100", "t1")

    # Once wall passes until (while snapshot STILL carries stale snooze dict), push fires.
    wall += 61
    mgr.evaluate()
    mono += push.SETTLE_SECONDS + 1
    mgr.evaluate()
    assert sender.send.call_count == 1
    assert store.told("%4:100", "t1")

    # If a concurrent snooze lands before enqueue, the live is_snoozed recheck blocks sending.
    mgr.forget_turn("%4", "100")
    pane.pop("snooze")
    watcher.is_snoozed.side_effect = lambda _pid, _w: True
    watcher.is_snoozed.reset_mock()
    mgr.evaluate()
    mono += push.SETTLE_SECONDS + 1
    mgr.evaluate()
    assert watcher.is_snoozed.called  # forget_turn cleared the ask's cooldown as well
    assert sender.send.call_count == 1
    assert not store.told("%4:100", "t1")

    # A reset the disk cannot save: the ask sent before the snooze is sent again when the
    # snooze ends, while the disk is still full, as is a second pane's first ask in the
    # same pass, and both are saved once it recovers.
    watcher.is_snoozed.side_effect = lambda _pid, _w: False
    watcher.states = [pane, _waiting_state("%5")]
    mgr.evaluate()  # %5 is seen, and settles before its ask is sent
    assert sender.send.call_count == 2 and store.told("%4:100", "t1")
    with pytest.MonkeyPatch.context() as full:
        full.setattr(push, "tempfile", SimpleNamespace(mkstemp=MagicMock(side_effect=OSError)))
        with pytest.raises(OSError):
            mgr.forget_turn("%4", "100")
        mono += push.SETTLE_SECONDS + 1
        mgr.evaluate()  # the disk still full: one pass retries the save and sends both
        assert sender.send.call_count == 4
        assert store.told("%4:100", "t1") and store.told("%5:100", "t1")
        assert "%5:100" not in json.loads((tmp_path / "push.json").read_text())["turns"]
    mgr.evaluate()
    saved = push.PushStore(tmp_path / "push.json")
    assert saved.told("%4:100", "t1") and saved.told("%5:100", "t1")


def test_http_snooze_wake_and_reply_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    w, hist = _watcher(tmp_path)
    push_mgr = push.PushManager(w, push.PushStore(tmp_path / "push.json"), sender=MagicMock())
    monkeypatch.setattr(server.app.state, "watcher", w, raising=False)
    monkeypatch.setattr(server.app.state, "push", push_mgr, raising=False)
    fake_pane = SimpleNamespace(id="%4", pid="100", session="work")
    monkeypatch.setattr(tmux, "find_pane", lambda pid: fake_pane if pid == "%4" else None)
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, **_kw: None)
    client = TestClient(server.app)

    # Past deadline rejected with 400.
    r = client.post("/api/panes/%254/snooze", json={"until": time.time() - 10})
    assert r.status_code == 400

    # Wrong ask_id rejected with 409.
    until = time.time() + 1800
    r = client.post("/api/panes/%254/snooze",
                    json={"until": until, "birth": "100", "ask_id": "stale"})
    assert r.status_code == 409

    # Valid timed snooze succeeds.
    ask_id = w.states[0]["ask_id"]
    r = client.post("/api/panes/%254/snooze",
                    json={"until": until, "birth": "100", "ask_id": ask_id})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "snooze": {"until": until}}
    # A push store that can't be written: the pane is snoozed, so the phone is told it was,
    # and warned that it may not notify again when the snooze ends.
    with monkeypatch.context() as m:
        m.setattr(push_mgr, "forget_turn", MagicMock(side_effect=OSError("disk full")))
        r = client.post("/api/panes/%254/snooze",
                        json={"until": until + 60, "birth": "100", "ask_id": ask_id})
        assert r.status_code == 200 and w.states[0]["snooze"] == {"until": until + 60}
        assert r.json()["ok"] and "may not notify again" in r.json()["warning"]
        assert hist.load_snoozes()[pane_key("srv-1", "%4", "100")]["until"] == until + 60

    # Submitting a reply via /send (enter=True) wakes the snoozed pane.
    r = client.post("/api/panes/%254/send", json={"keys": "yes", "enter": True, "literal": True})
    assert r.status_code == 200
    assert "snooze" not in w.states[0]

    def snooze() -> None:
        assert client.post("/api/panes/%254/snooze", json={
            "until": None, "birth": "100", "ask_id": ask_id}).status_code == 200

    def press(key: str) -> None:
        assert client.post("/api/panes/%254/send", json={
            "keys": key, "enter": False, "literal": False}).status_code == 200

    # Indefinite snooze succeeds; bare non-Enter key does NOT wake it.
    snooze()
    press("Down")
    assert w.states[0]["snooze"] == {"until": None}

    # Terminal Enter key (literal=False, enter=False) also wakes an indefinite snooze.
    snooze()
    press("Enter")
    assert "snooze" not in w.states[0]

    # So does a composer draft.
    snooze()
    monkeypatch.setattr(server, "_deliver_composer", lambda *_a: None)
    assert client.post("/api/panes/%254/compose", files={"text": (None, "yes")}).status_code == 200
    assert "snooze" not in w.states[0]

    # Explicit DELETE wakes it.
    snooze()
    assert client.delete("/api/panes/%254/snooze?birth=999").status_code == 409
    assert client.delete("/api/panes/%254/snooze?birth=100").status_code == 200
    assert "snooze" not in w.states[0]


def test_a_picker_select_wakes_only_the_question_it_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    w, _ = _watcher(tmp_path)

    def show(prompt: str) -> None:
        card = _waiting_state(prompt=prompt, answer_style="cursor", selected=0)
        card["question"]["keymap"] = {"next": "Down", "prev": "Up", "select": "Tab"}
        w._publish_states([card], record_history=False)
        assert w.snooze_pane("%4", None)[0] == "ok"

    show("Pick a soup")
    monkeypatch.setattr(server.app.state, "watcher", w, raising=False)
    monkeypatch.setattr(tmux, "find_pane", lambda _p: SimpleNamespace(id="%4", pid="100"))
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, **_kw: None)
    # What /send reads back: the picker it answered is gone.
    monkeypatch.setattr(tmux, "capture_pane", lambda *_a, **_kw: "All done")
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)

    def send(keys: str, **body: object) -> None:
        assert TestClient(server.app).post("/api/panes/%254/send", json={
            "keys": keys, "enter": False, "literal": False, "picker": "read",
            "prompt": "Pick a soup", **body,
        }).status_code == 200

    send("Down")
    send("Down", enter=True, picker=None)  # a named key gets no Enter
    send("Tab", literal=True)  # typed into the search box
    assert w.is_snoozed("%4")
    send("Tab")
    assert not w.is_snoozed("%4")

    # The next picker, worded the same, is snoozed from another phone as the key goes out.
    show("Pick a soup")
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, **_kw: show("Pick a soup"))
    send("Tab")
    assert w.is_snoozed("%4")


def test_malformed_picker_options_do_not_crash_publish(tmp_path: Path):
    w, _ = _watcher(tmp_path)
    bad = _waiting_state("%4", answer_style="cursor")
    bad["question"]["options"] = 3
    bad["question"]["keys"] = 9
    bad["question"]["items"] = 7
    bad["question"]["keymap"] = {"select": ["Enter"], "next": {"key": "Down"}, "prev": 4}
    healthy = _waiting_state("%5", birth="200", prompt="Ship release?")
    w._birth["%5"] = "200"

    w._publish_states([bad, healthy], record_history=False)
    assert len(w.states) == 2
    assert w.states[0]["ask_id"]
    assert w.states[1]["ask_id"]


def test_offer_only_rewind_and_cursor_keymap_change_ask_id(tmp_path: Path):
    w, _ = _watcher(tmp_path)
    offer_a = {
        "pane_id": "%4", "birth": "100", "activity": "waiting", "waiting_on": "user",
        "question": None, "offers": ["Run tests"], "parsed_at": 1.0,
    }
    w._publish_states([offer_a], record_history=False)
    assert w.snooze_pane("%4", None, birth="100", ask_id=w.states[0]["ask_id"])[0] == "ok"

    # Replacing the offer on a questionless card changes ask_id and wakes the snooze.
    offer_b = {**offer_a, "offers": ["Review changes"]}
    w._publish_states([offer_b], record_history=False)
    assert "snooze" not in w.states[0]
    assert w.states[0]["ask_id"] != Watcher._ask_digest(offer_a)

    # Rewind flag also distinguishes a questionless card.
    rewind_card = {**offer_b, "offers": [], "rewind": True}
    assert Watcher._ask_digest(rewind_card) != Watcher._ask_digest({**rewind_card, "rewind": False})

    # Cursor keymap binding change changes ask_id, while highlight movement does not.
    def cursor(selected: int, select: str) -> dict:
        card = _waiting_state("%4", answer_style="cursor", selected=selected)
        card["question"]["keymap"] = {"next": "Down", "prev": "Up", "select": select}
        return card

    cur_enter, cur_moved, cur_tab = cursor(0, "Enter"), cursor(1, "Enter"), cursor(0, "Tab")
    assert Watcher._ask_digest(cur_enter) == Watcher._ask_digest(cur_moved)
    assert Watcher._ask_digest(cur_enter) != Watcher._ask_digest(cur_tab)


def test_retired_unread_startup_parse_keeps_saved_snooze_pending(tmp_path: Path):
    w, h = _watcher(tmp_path)
    until = time.time() + 3600
    assert w.snooze_pane("%4", until, birth="100")[0] == "ok"

    # Simulate daemon restart: first a prepublish placeholder, then a retired unread card
    # (parsed_at set, parse_ok=False, _parse_valid=False, activity="unknown").
    w2 = _restarted(h)
    w2._parse_valid["%4"] = False
    retired = {
        "pane_id": "%4", "birth": "100", "activity": "unknown",
        "parsed_at": time.time(), "parse_ok": False,
    }
    w2._publish_states([retired], record_history=False)
    assert h.load_snoozes()  # saved row still intact in SQLite

    # Later valid parse of the same prompt restores the snooze.
    w2._parse_valid["%4"] = True
    _show(w2)
    assert w2.states[0]["snooze"] == {"until": until}


def _busy(h: History, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(h, "connect",
                        MagicMock(side_effect=sqlite3.OperationalError("database is locked")))


def test_wake_is_confirmed_only_once_the_saved_row_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    w, h = _watcher(tmp_path)
    assert w.snooze_pane("%4", None, birth="100")[0] == "ok"
    monkeypatch.setattr(server.app.state, "watcher", w, raising=False)
    client = TestClient(server.app)
    with monkeypatch.context() as m:
        _busy(h, m)
        _show(w, prompt="Approve rollback?")
        assert not w.is_snoozed("%4")  # an automatic wake, its row still saved
        assert client.delete("/api/panes/%254/snooze?birth=100").status_code == 503
    assert h.load_snoozes()
    assert client.delete("/api/panes/%254/snooze?birth=100").status_code == 200
    assert h.load_snoozes() == {}


def test_a_snooze_the_database_refused_replaces_the_row_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    w, h = _watcher(tmp_path)
    until = time.time() + 3600
    assert w.snooze_pane("%4", None)[0] == "ok"
    with monkeypatch.context() as m:
        _busy(h, m)
        w.wake_pane("%4")
        assert w.snooze_pane("%4", until)[0] == "ok"
    monkeypatch.setattr(tmux, "server_running", MagicMock(side_effect=OSError))
    with pytest.raises(OSError):  # a tick that can't read the panes still catches up
        w._tick()
    assert [r["until"] for r in h.load_snoozes().values()] == [until]


def test_new_choices_that_share_a_row_wake_the_pane(tmp_path: Path):
    w, _ = _watcher(tmp_path)

    def show(options: list[str], selected: int) -> str:
        _show(w, prompt="Pick a soup", answer_style="cursor", options=options, selected=selected)
        return w.states[0]["ask_id"]

    old = show(["Leek", "Tomato"], 0)
    assert w.snooze_pane("%4", None, ask_id=old)[0] == "ok"
    show(["Tomato", "Onion"], 1)
    assert not w.is_snoozed("%4")
    assert w.snooze_pane("%4", None, ask_id=old)[0] == "ask_mismatch"


def test_a_snooze_is_refused_while_its_saved_row_cannot_be_named(tmp_path: Path):
    w, h = _watcher(tmp_path)
    assert w.snooze_pane("%4", None)[0] == "ok"
    w._server = None  # tmux's identity lookup failed for a tick
    assert w.snooze_pane("%4", time.time() + 3600)[0] == "unsaved"
    assert w.is_snoozed("%4")
    assert w.wake_pane("%4") == "ok"
    assert h.load_snoozes() == {}


def test_saved_snoozes_load_even_if_checkpoint_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    w, h = _watcher(tmp_path)
    assert w.snooze_pane("%4", None)[0] == "ok"
    monkeypatch.setattr(h, "delete_checkpoints", MagicMock(side_effect=sqlite3.OperationalError))
    w2 = _restarted(h, [SimpleNamespace(id="%4", pid="100")])
    _show(w2)
    assert w2.is_snoozed("%4")


def test_a_reply_during_startup_drops_the_saved_snooze(tmp_path: Path):
    w, h = _watcher(tmp_path)
    assert w.snooze_pane("%4", None)[0] == "ok"
    w2 = _restarted(h)
    w2._publish_states([{"pane_id": "%4", "birth": "100", "activity": "unknown"}],
                       record_history=False)
    w2._server = None  # tmux's identity lookup failed for a tick
    assert w2.wake_pane("%4") == "ok"
    w2._server = "srv-1"
    _show(w2)
    assert not w2.is_snoozed("%4")
    assert h.load_snoozes() == {}


def test_history_counts_a_snoozed_pane_idle_only_until_its_deadline(tmp_path: Path):
    h = History(_private_db(tmp_path))
    waiting = {**_waiting_state(), "tool": "claude"}
    cards = [waiting, {**waiting, "snooze": {"until": None}}, {**waiting, "snooze": {"until": 50}}]
    for now, expected in ((49, [0, 2, 2]), (50, [0, 2, 0])):
        assert [state_index(card, now) for card in cards] == expected
        h.record([cards[2]], "srv-1", now=now)
        pane = json.loads(h._last)["panes"][0]
        assert pane["state"] == expected[2]
        assert pane["foreground"][expected[2]] == 1


def test_live_mode_dispatch_wakes_only_on_submitted_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    w, _ = _watcher(tmp_path)
    assert w.snooze_pane("%4", None, birth="100")[0] == "ok"
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, **_kw: None)
    ws = SimpleNamespace(send_json=AsyncMock())
    # SQLite can hold a wake for its whole busy timeout: never on the event loop.
    wake = w.wake_pane

    def off_loop(pane_id: str, **only: tuple) -> str:
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        return wake(pane_id, **only)

    monkeypatch.setattr(w, "wake_pane", off_loop)

    def call(name: str, **args: object) -> None:
        fc = SimpleNamespace(name=name, args={"pane_id": "%4", **args})
        asyncio.run(live._dispatch(ws, None, fc, w, {}, expected_pid="100"))

    # Cursor navigation via press_key("Up") does not submit and keeps snooze active.
    call("press_key", key="Up")
    assert w.is_snoozed("%4")

    # Submitting Enter via press_key("Enter") wakes the snooze.
    call("press_key", key="Enter")
    assert not w.is_snoozed("%4")

    # Submitting text with press_enter=True wakes the snooze; press_enter=False does not.
    assert w.snooze_pane("%4", None, birth="100")[0] == "ok"
    call("type_in_pane", text="hi", press_enter=False)
    assert w.is_snoozed("%4")
    call("type_in_pane", text="go", press_enter=True)
    assert not w.is_snoozed("%4")


def test_ask_log_keeps_each_showing_of_an_ask_and_who_answered_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """docs/design/ask-log.md: one row per showing, no words. A new ask ends the one before
    at the moment it appears; an unread screen changes nothing; a reply from here marks the
    showing it went to, keeping only a guarded answer's key; a restart carries an open
    showing on, and ends one whose pane is gone at its last sight."""
    from openbus import watcher as watcher_mod

    clock = [0.0]
    monkeypatch.setattr(watcher_mod, "time", SimpleNamespace(
        time=lambda: clock[0], monotonic=time.monotonic, sleep=time.sleep))
    h = History(_private_db(tmp_path))
    screen = "Approve deploy?\n1. Yes\n2. No"
    pane = SimpleNamespace(id="%4", pid="100")
    monkeypatch.setitem(server.app.state._state, "history", h)
    monkeypatch.setattr(tmux, "find_pane", lambda _pid: pane)
    monkeypatch.setattr(tmux, "capture_pane", lambda *_a, **_kw: screen)
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, guard=None, **_kw: guard and guard())
    client = TestClient(server.app)

    def start(panes: list) -> Watcher:
        w = _restarted(h, panes)
        w._parse_valid["%4"] = True
        monkeypatch.setitem(server.app.state._state, "watcher", w)
        return w

    def show(at: float, **card) -> None:  # parsed from `screen` since the last input
        clock[0], w._birth["%4"] = at, "100"
        q = _waiting_state(**card)["question"]
        w._publish_states([{**_waiting_state(**card), "frame": w.frame_fp(screen, q),
                            "input_generation": w.pane_input_generation("%4"),
                            "state_since": 5.0}], record_history=False)

    def send(keys: str, enter: bool = False, *, answer: bool = False) -> None:
        s = w.states[0]
        token = ":".join((push.contract(s, "100")[0], str(s["input_generation"]), s["frame"]))
        r = client.post("/api/panes/%254/send", json={
            "keys": keys, "enter": enter, "literal": True,
            **({"question": token} if answer else {})})
        assert r.status_code == 200, r.text

    def rows() -> list[tuple]:  # as a routine publish leaves them, no flush of their own
        return [(r["asked"], r["ended"], r["here"], r["option"]) for r in h.asks(0, 2e9)]

    w = start([pane])
    show(10)
    send("1")  # pressed in the terminal: a keystroke, not an answer
    show(11)
    assert rows() == [(10, None, 0, None)]
    send("1", answer=True)
    show(20, activity="running", waiting_on=None)
    show(30, prompt="Deploy staging too?")
    send("ship it, then tell me", enter=True)
    send("and the docs", enter=True)  # a second reply to it: still one showing
    show(32)  # the first question again: a showing of its own
    send("yes, ship it", enter=True, answer=True)  # guarded, yet words: no key kept
    show(40, options=["Yes", "No", "Later"])  # new choices, the waiting clock unmoved
    card = w.states[0]
    for drawn in ({"activity": "unknown", "parse_ok": False},  # an unread screen
                  {"activity": "running", "unconfirmed": {"prompt": "Next?"}},  # a flicker
                  {"activity": "running", "unconfirmed": None}):  # one with no question
        w._publish_states([{**card, **drawn}], record_history=False)
    w._publish_states([card], record_history=False)
    w._state["%4"] = {**card, "question": {"prompt": "Cached?"}}  # a read not yet published
    w.drop_question("%4", "Cached?")  # answered: only that read's question is taken off
    assert w.shown_ask("%4")["asked"] == 40
    assert rows() == [(10, 20, 1, "1"), (30, 32, 1, None), (32, 40, 1, None),
                      (40, None, 0, None)]
    shown = client.get("/api/history/asks?window=90d").json()["asks"]
    assert [r["asked"] for r in shown] == [40]  # long ago, but still waiting

    asyncio.run(w.stop())
    w = start([pane])
    show(60, options=["Yes", "No", "Later"])  # still up after the restart: carried on
    w.drop_question("%4", "Approve deploy?")  # the dashboard took the answer off the card
    send("", enter=True)  # so a terminal Enter now answers nothing
    show(61, options=["Yes", "No", "Later"])  # and asked again: a showing of its own
    assert rows()[3:] == [(40, 60, 0, None), (61, None, 0, None)]
    send("1", answer=True)
    show(62, options=["Yes", "No", "Later"])
    assert rows()[3:] == [(40, 60, 0, None), (61, None, 1, "1")]
    w._forget("%4")  # the pane closed
    w._publish_states([], record_history=False)
    assert rows()[4] == (61, 62, 1, "1")
    text = json.dumps(h.asks(0, 2e9))
    assert "Approve deploy?" not in text and "tell me" not in text

    show(80)  # open when the daemon stops; its pane is gone by the next start
    asyncio.run(w.stop())
    h.record([{"pane_id": "%4", "activity": "waiting"}], "srv-1", 85, births={"%4": "100"})
    w = start([])
    w._publish_states([], record_history=False)
    assert rows()[5] == (80, 85, 0, None)  # its pane's last sight
    show(90)  # one more left open, whose pane then closes before any read of it
    asyncio.run(w.stop())
    w = start([pane])
    w._server = None  # in a tick that could not look the server up
    w._forget("%4")
    w._publish_states([], record_history=False)
    assert rows()[6][:2] == (90, 90)
    w = start([pane])
    show(92)  # and one the next daemon finds with no tmux server up, as after a reboot
    asyncio.run(w.stop())
    monkeypatch.setattr(tmux, "server_running", lambda: False)
    monkeypatch.setattr(tmux, "server_uid", lambda **_kw: "boot-2:0")
    clock[0] = 94
    Watcher(None, use_llm=False, history=h)._tick()
    assert rows()[7][:2] == (92, 92)
    w = start([pane])
    w.target = "%4"  # one pane watched: no log, its view cannot tell closed from unwatched
    show(95)
    asyncio.run(w.stop())
    assert len(rows()) == 8


def test_live_snoozes_by_the_phones_path_and_says_what_it_did(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """Asked to snooze two panes, Live had no way to and typed the request into one of them,
    whose agent took it as an instruction. snooze_pane is the phone's own snooze, typing nothing."""
    w, hist = _watcher(tmp_path)
    w._birth["%5"] = "200"
    w._publish_states([_waiting_state(), _waiting_state("%5", birth="200")],
                      record_history=False)
    push_mgr = push.PushManager(w, push.PushStore(tmp_path / "push.json"), sender=MagicMock())
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, **_kw: pytest.fail("typed into a pane"))
    # The serving app's own state: a daemon run as __main__ has a second, empty server.app.
    ws = SimpleNamespace(send_json=AsyncMock(), app=SimpleNamespace(state=SimpleNamespace(
        watcher=w, push=push_mgr)))
    meter = live._Meter("s", "a", live.offered()[0])
    session = SimpleNamespace(send_tool_result=AsyncMock())

    def call(**args) -> dict:  # names the ask the pane shows unless the call gives its own
        shown = {d["pane_id"]: live._ask_token(d) for d in w.digest() if d.get("ask_id")}
        fc = SimpleNamespace(id="c", name="snooze_pane",
                             args={"ask_id": shown.get(args["pane_id"], "x"), **args})
        session.send_tool_result.reset_mock()
        asyncio.run(live._handle_tool_call(ws, session, fc, w, meter))
        [(_, reply)] = [c.args for c in session.send_tool_result.await_args_list]
        return reply

    # Two panes in one request: both go, unlike typing, which holds a request to one window.
    forgot = []  # the push already sent for its ask is forgotten, as the phone's snooze does
    with monkeypatch.context() as spy:
        spy.setattr(push_mgr, "forget_turn", lambda *a: forgot.append(a))
        timed = call(pane_id="%4", hours=2)
    assert forgot == [("%4", "100")]
    assert timed["status"] == "snoozed" and timed["question"] == "Approve deploy?"
    assert timed["until"] == time.strftime("until %a %b %d %H:%M %Z", time.localtime(
        w.states[0]["snooze"]["until"])) + ", or until its question changes if that is sooner"
    done = call(pane_id="%5")
    assert done["status"] == "snoozed" and done["until"] == "until its question changes"
    assert w.is_snoozed("%4") and w.is_snoozed("%5")
    assert 7100 < w.states[0]["snooze"]["until"] - time.time() <= 7200
    # A push store that can't be written: the snooze is saved all the same, the record of the
    # push sent stays on disk, and the user is told it may not notify again.
    push_mgr.store.tell("%4:100", "t2")
    with monkeypatch.context() as full:
        full.setattr(push, "tempfile", SimpleNamespace(mkstemp=MagicMock(side_effect=OSError)))
        told = call(pane_id="%4", hours=1)
    assert told["status"] == "snoozed" and "may not notify again" in told["note"]
    assert 3500 < w.states[0]["snooze"]["until"] - time.time() <= 3600  # the new hour stands
    row = hist.load_snoozes()[pane_key("srv-1", "%4", "100")]  # saved, not only in memory
    assert 3500 < row["until"] - time.time() <= 3600
    on_disk = json.loads((tmp_path / "push.json").read_text())["turns"]
    assert on_disk.get("%4:100") == "t2"  # still recorded as sent
    assert not push_mgr.store.told("%4:100", "t2")  # but not in memory: it alerts again
    push_mgr.store.keep({"%4:100", "%5:200"})  # the disk recovers: the next pass saves it
    assert "%4:100" not in json.loads((tmp_path / "push.json").read_text())["turns"]
    # A Chat turn the user typed past: its later snooze is declined, as a card would be.
    meter.superseded = True
    assert call(pane_id="%5")["reason"] == live._DECLINED["superseded"]
    meter.superseded = False
    (tmp_path / "bad.json").write_text("{not json")  # and one that can't even be read
    for hours, broken in [(2, OSError), (3, RecursionError)]:  # too deeply nested, too
        push_mgr.store = push.PushStore(tmp_path / "bad.json")
        if broken is RecursionError:
            monkeypatch.setattr(push.json, "loads", MagicMock(side_effect=RecursionError))
        told = call(pane_id="%4", hours=hours)
        assert told["status"] == "snoozed" and "may not notify again" in told["note"]
        row = hist.load_snoozes()[pane_key("srv-1", "%4", "100")]
        assert hours * 3600 - 100 < row["until"] - time.time() <= hours * 3600, hours
    w._publish_states([_waiting_state(), _waiting_state("%5", birth="200", activity="idle")],
                      record_history=False)
    # A time of day is the local clock's, whatever offset the model's clock had.
    at = time.strftime("%Y-%m-%dT%H:%M", time.localtime(time.time() + 5400))
    assert call(pane_id="%4", until=at)["status"] == "snoozed"
    assert w.states[0]["snooze"]["until"] == pytest.approx(
        time.mktime(time.strptime(at, "%Y-%m-%dT%H:%M")), abs=0.01)
    w._publish_states([_waiting_state(), _waiting_state("%5", birth="200", activity="idle")],
                      record_history=False)
    assert call(pane_id="%4", until=at + "+05:00")["status"] == "snoozed"  # an offset copied
    assert w.states[0]["snooze"]["until"] == pytest.approx(
        time.mktime(time.strptime(at, "%Y-%m-%dT%H:%M")), abs=0.01)
    for args, reason in [({"pane_id": "%5"}, "pane does not need you right now"),
                         ({"pane_id": "%4", "until": "9 tomorrow"}, "not a local date"),
                         ({"pane_id": "%4", "until": ""}, "not a local date"),
                         ({"pane_id": "%4", "until": at[:10]}, "not a local date"),
                         ({"pane_id": "%4", "until": None}, "malformed call"),
                         ({"pane_id": "%4", "until": "2001-01-01T09:00"}, "within 30 days"),
                         ({"pane_id": "%9"}, "pane not found"),
                         ({"pane_id": "%4", "hours": -1}, "within 30 days"),
                         ({"pane_id": "%4", "hours": 10 ** 400}, "within 30 days"),
                         ({"pane_id": "%4", "hours": "2"}, "malformed call"),
                         ({"pane_id": "%4", "ask_id": "0" * 8}, "the question changed"),
                         ({"pane_id": "%4", "ask_id": live._ask_token(  # a prefix
                             next(d for d in w.digest() if d["pane_id"] == "%4"))[:1]},
                          "the question changed")]:
        result = call(**args)
        assert result["status"] == "rejected" and reason in result["reason"], args
    # The same question in a new process under the id is a new ask: the token heard is refused.
    heard = live._ask_token(next(d for d in w.digest() if d["pane_id"] == "%4"))
    w._birth["%4"] = "101"
    w._publish_states([_waiting_state(birth="101")], record_history=False)
    assert call(pane_id="%4", ask_id=heard)["reason"].startswith("the question changed")
    # A wall time the clock skips is refused, and a date with an offset is no time of day.
    tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    try:
        for until in ("2027-03-14T02:30", "2027-03-14T02:30-08:00", "2027-01-01-08:00"):
            assert "not a local date" in call(pane_id="%4", until=until)["reason"], until
    finally:
        if tz is None:
            monkeypatch.delenv("TZ")
        else:
            monkeypatch.setenv("TZ", tz)
        time.tzset()


def test_live_shows_a_snooze_only_until_it_ends():
    pane = {"pane_id": "%4", "title": "deploy", "activity": "waiting", "ask_id": "a" * 32}
    for until, shown in [(None, True), (time.time() + 60, True), (time.time() - 1, False)]:
        head = live._pane_block({**pane, "snooze": {"until": until}}, None).splitlines()[0]
        assert ("snoozed by the user until " in head) is shown, until
        assert ("until its question changes" in head) is (until is None)
    idle = live._pane_block({**pane, "activity": "idle", "snooze": {"until": None}}, None)
    assert "snoozed" not in idle  # a snooze left on a pane that no longer asks is not shown


@pytest.mark.parametrize("held", ["push", "watcher"])
def test_a_snooze_still_waiting_when_live_ends_never_lands(tmp_path: Path, held: str):
    w, _ = _watcher(tmp_path)
    push_mgr = push.PushManager(w, push.PushStore(tmp_path / "push.json"), sender=MagicMock())
    ws = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(watcher=w, push=push_mgr)))
    [d] = w.digest()
    fc = SimpleNamespace(id="c", name="snooze_pane",
                         args={"pane_id": "%4", "ask_id": live._ask_token(d)})
    waiting = threading.Event()

    owner, name = {"push": (push_mgr, "snooze_lock"), "watcher": (w, "_publish_lock")}[held]

    class Lock:  # the held lock, saying when the worker has come to wait for it
        real = getattr(owner, name)

        def __enter__(self):
            waiting.set()
            self.real.acquire()

        def __exit__(self, *_):
            self.real.release()

    async def end_live() -> None:
        with Lock.real:
            setattr(owner, name, Lock())
            call = asyncio.create_task(live._dispatch(ws, None, fc, w, {}))
            assert await asyncio.to_thread(waiting.wait, 5)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call

    asyncio.run(end_live())  # returns once its worker threads have finished
    assert not w.is_snoozed("%4")


@pytest.mark.parametrize("held", ["push", "watcher"])
def test_a_snooze_whose_deadline_passed_waiting_for_a_lock_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str,
):
    w, hist = _watcher(tmp_path)
    push_mgr = push.PushManager(w, push.PushStore(tmp_path / "push.json"), sender=MagicMock())
    push_mgr.store.tell("%4:100", "t1")
    until = time.time() + 60

    class Lock:  # a push delivery, or a publish, holds the lock past the deadline
        def __enter__(self):
            monkeypatch.setattr(time, "time", lambda: until + 1)

        def __exit__(self, *_):
            pass

    owner, name = {"push": (push_mgr, "snooze_lock"), "watcher": (w, "_publish_lock")}[held]
    monkeypatch.setattr(owner, name, Lock())
    assert server.snooze(w, push_mgr, "%4", until) == "invalid_until"
    assert "snooze" not in w.states[0]
    assert hist.load_snoozes() == {}
    assert "%4:100" in json.loads((tmp_path / "push.json").read_text())["turns"]


def test_a_snooze_forgets_the_push_of_the_process_it_snoozed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    """The id goes to a new pane while the snooze is being saved."""
    w, _ = _watcher(tmp_path)
    push_mgr = push.PushManager(w, push.PushStore(tmp_path / "push.json"), sender=MagicMock())
    push_mgr.store.tell("%4:100", "t1")
    push_mgr.store.tell("%4:555", "t9")
    monkeypatch.setattr(w, "_write_snoozes", lambda: w._birth.update({"%4": "555"}))
    assert server.snooze(w, push_mgr, "%4", None) == "ok"
    assert set(json.loads((tmp_path / "push.json").read_text())["turns"]) == {"%4:555"}


def test_a_snooze_of_a_card_kept_after_a_failed_read_ends_at_the_next_read(tmp_path: Path):
    """So it need not be refused, which would leave no snooze at all while the parser is down."""
    w, _ = _watcher(tmp_path)
    w._parse_valid["%4"] = False
    assert w.snooze_pane("%4", None)[0] == "ok"
    w._parse_valid["%4"] = True
    w._publish_states([_waiting_state(prompt="Delete the backups?")], record_history=False)
    assert not w.is_snoozed("%4")
