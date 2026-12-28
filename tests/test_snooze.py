"""Tests for Needs-you pane snooze: persistence, wake rules, push suppression, and HTTP API."""

from __future__ import annotations

import asyncio
import json
import sqlite3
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

    status, snooze = w.snooze_pane("%4", until, birth="100", ask_id=ask_id)
    assert status == "ok"
    assert snooze == {"until": until}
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


def test_watcher_auto_wake_and_picker_identity(tmp_path: Path):
    w, hist = _watcher(tmp_path)
    future = time.time() + 3600

    # 1. Timer expiry wakes on next publish.
    assert w.snooze_pane("%4", time.time() - 1)[0] == "ok"
    _show(w)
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


def test_http_snooze_wake_and_reply_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    w, _ = _watcher(tmp_path)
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





def test_ask_log_keeps_when_each_ask_came_and_ended_and_who_answered(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """docs/design/ask-log.md: one row per ask, no words; a restart, an unread screen or an
    unwatched pane neither repeats nor ends an ask; a reply from here marks the ask shown as
    it went out, keeping only a guarded answer's key."""
    w, h = _watcher(tmp_path)
    screen = "Approve deploy?\n1. Yes\n2. No"
    monkeypatch.setitem(server.app.state._state, "history", h)
    monkeypatch.setattr(tmux, "find_pane", lambda _pid: SimpleNamespace(id="%4", pid="100"))
    monkeypatch.setattr(tmux, "capture_pane", lambda *_a, **_kw: screen)
    monkeypatch.setattr(tmux, "send_keys", lambda *_a, guard=None, **_kw: guard and guard())
    monkeypatch.setattr(tmux, "server_uid", lambda **_kw: "srv-1")
    client = TestClient(server.app)

    def show(**card) -> None:  # parsed from `screen` since the last input
        q = _waiting_state(**card)["question"]
        w._publish_states([{**_waiting_state(**card), "state_since": 50.0,
                            "frame": w.frame_fp(screen, q),
                            "input_generation": w.pane_input_generation("%4")}],
                          record_history=False)

    def send(keys: str, enter: bool = False, *, answer: bool = False) -> None:
        s = w.states[0]
        token = ":".join((push.contract(s, "100")[0], str(s["input_generation"]), s["frame"]))
        r = client.post("/api/panes/%254/send", json={
            "keys": keys, "enter": enter, "literal": True,
            **({"question": token} if answer else {})})
        assert r.status_code == 200, r.text

    def rows() -> list[tuple]:  # in the order they were shown
        return [(r["asked"], r["ended"], r["here"], r["option"]) for r in h.asks(0, 2e9)]

    w._publish_states([_waiting_state()])  # a real tick logs it
    assert len(client.get("/api/history/asks").json()["asks"]) == 1
    w = _restarted(h)
    monkeypatch.setitem(server.app.state._state, "watcher", w)
    w._parse_valid["%4"] = True
    show()
    w._record_asks("srv-1", set(), 150.0)  # the same ask, seen again by the next daemon
    send("1")  # pressed in the terminal: a keystroke, not an answer
    w._record_asks("srv-1", set(), 155.0)
    assert rows()[0][2:] == (0, None)
    show()
    send("1", answer=True)
    show(activity="running", waiting_on=None)
    w._record_asks("srv-1", {"%4"}, 160.0)  # its screen went unread: no ending, no reply yet
    assert rows()[0][2:] == (0, None)
    w.target, listed = "%9", [SimpleNamespace(id="%4", pid="100")]
    monkeypatch.setattr(tmux, "list_panes", lambda: listed)
    w._publish_states([], record_history=False)
    w._record_asks("srv-1", set(), 170.0)  # a pane this daemon does not watch: still open
    w.target = None
    show(activity="running", waiting_on=None)
    w._record_asks("srv-1", set(), 200.0)
    show(prompt="Deploy staging too?")  # answered before any tick logged it
    send("ship it, then tell me", enter=True)
    send("and the docs", enter=True)  # a second reply to it: still one ask
    show(prompt="Approve deploy?")  # the first question again: a new showing of it
    send("yes, ship it", enter=True, answer=True)  # guarded, yet words: no key kept
    w._record_asks("srv-1", set(), 300.0)
    w.target = "%4"  # watched alone from here: its own close still ends its ask
    show(prompt="Approve deploy?", options=["Yes", "No", "Later"])  # new choices
    w._record_asks("srv-1", set(), 350.0)
    w._publish_states([], record_history=False)
    listed.clear()  # the pane closed
    w._record_asks("srv-1", set(), 400.0)
    first, quick, again, more = rows()
    assert (first[1:], quick[1:], more[1:]) == ((200.0, 1, "1"), (300.0, 1, None),
                                                 (400.0, 0, None))
    assert again[1:] == (more[0], 1, None)  # replaced: it ends as the new choices appear
    assert quick[0] < again[0] < more[0]  # each showing starts when first shown
    w.target = None
    show()  # replied to, and the daemon stops before a tick writes it
    send("1", answer=True)
    asyncio.run(w.stop())
    w = _restarted(h)
    show()  # still up after the restart: the same ask, answered from here
    w._record_asks("srv-1", set(), 500.0)
    assert rows()[4:] == [(rows()[4][0], None, 1, "1")]
    text = json.dumps(h.asks(0, 2e9))
    assert "Approve deploy?" not in text and "tell me" not in text
    assert push.chosen({"answer_style": "menu", "options": ["Yes", "No"]}, "Yes") is None

    old = {**h.asks(0, 2e9)[0], "uid": "old:1:%2:5", "server": "old:1", "asked": 500.0,
           "ended": None, "prs": "[]"}
    h.record([{"pane_id": "%2", "activity": "idle"}], "old:1", 1.8e9, births={"%2": "5"})
    h.record([], "srv-1", 1.9e9)  # another server, seen later
    h.record_asks([], [old], [], 500.0)
    assert set(h.open_asks("srv-1", lambda _s: False)) == {"srv-1:%4:100"}  # old: gone
    assert h.asks(500, 500)[0]["ended"] == 1.8e9  # its pane's last sight, not the newest
