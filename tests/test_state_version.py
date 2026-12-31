"""State long-poll: the deck version bumps only when the phone-facing view changes, and
wait_for_state_change holds until it does. This is what makes /api/state return the
instant a pane switch / add / activity change happens instead of on a fixed interval."""

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import server, tmux
from openbus import watcher as watcher_mod
from openbus.watcher import Watcher


def _states(*panes):
    return [dict(p) for p in panes]


A = {"pane_id": "%1", "tmux_active": True, "label": "a", "activity": "idle", "events_seq": 0}
B = {"pane_id": "%2", "tmux_active": False, "label": "b", "activity": "running", "events_seq": 0}


def test_version_bumps_only_on_deck_change():
    w = Watcher(target=None)
    assert w.state_version() == 0
    w._bump_state_if_changed(_states(A, B))
    assert w.state_version() == 1
    w._bump_state_if_changed(_states(A, B))  # same deck → no bump
    assert w.state_version() == 1
    # pane switch (active flips) → bump
    w._bump_state_if_changed(_states({**A, "tmux_active": False}, {**B, "tmux_active": True}))
    assert w.state_version() == 2
    # new activity on a pane → bump
    w._bump_state_if_changed(
        _states({**A, "tmux_active": False}, {**B, "tmux_active": True, "events_seq": 3})
    )
    assert w.state_version() == 3


@pytest.mark.parametrize(("before", "after", "bumps"), [
    # A focus move WITHIN one session (session_active flips pane) must wake the long
    # poll — it's what the phone follows across multiple attached sessions, where the
    # global tmux_active may not move at all.
    pytest.param(({"session_active": True}, {"session_active": False}),
                 ({"session_active": False}, {"session_active": True}), 1, id="session focus"),
    # The watcher re-reads offers on a screen it does not reparse ("10s" -> "20s").
    pytest.param(({"offers": ["! timeout 10s make deploy"]},),
                 ({"offers": ["! timeout 20s make deploy"]},), 1, id="offer only"),
    # Moving/closing windows renumbers the survivors while their content sits still;
    # the phone renders those numbers (and session headers), so the version must bump.
    pytest.param(({"session": "gtm", "window_index": "3"},),
                 ({"session": "gtm", "window_index": "2"},), 1, id="window renumbered"),
    # tmux reuses %N: a new pane that matches the old one field for field is still a new
    # incarnation, and the phone keeps a killed pane hidden until it sees the new birth.
    pytest.param(({"birth": "100"},), ({"birth": "200"},), 1, id="recycled pane id"),
    # Fields not in the deck fingerprint (a frame hash, cost, etc.) must NOT bump the
    # version — that churn is /api/live's concern, not the deck hold's.
    pytest.param(({},), ({"frame_hash": "abc", "cost": 1.23},), 0, id="live frame churn"),
    pytest.param(({"cwd": "/repo/first"},), ({"cwd": "/repo/second"},), 1, id="cwd"),
    # A field flipping between None and the literal string "None" IS a change and must
    # bump — the fingerprint must not coerce them together (the f-string-join bug).
    pytest.param(({"title": None},), ({"title": "None"},), 1, id="None and 'None'"),
])
def test_what_bumps_the_version(before, after, bumps):
    w = Watcher(target=None)
    for deck, version in ((before, 1), (after, 1 + bumps)):
        w._bump_state_if_changed([{**card, **more}
                                  for card, more in zip((A, B), deck, strict=False)])
        assert w.state_version() == version


def test_fast_active_check_ignores_none_focus(monkeypatch):
    # A transient tmux error makes active_pane_id() return None. The fast check must NOT
    # treat that as "no pane focused" and clear tmux_active on every card (which would
    # bump the version and drop the UI's active selection) — it should bail unchanged.
    w = Watcher(target=None)
    w.states = _states({**A, "tmux_active": True}, {**B, "tmux_active": False})
    w._bump_state_if_changed(w.states)
    v = w.state_version()
    monkeypatch.setattr(watcher_mod.tmux, "active_pane_id", lambda: None)
    w._check_active_fast()
    assert w.state_version() == v  # no bump
    assert w.states[0]["tmux_active"] is True  # selection preserved


def test_first_empty_tick_bumps_off_zero():
    # _state_fp starts as None (not ""), so even a first tick to an EMPTY deck (tmux down /
    # no panes) bumps to version 1 — otherwise version stays 0 through a prolonged empty
    # state and the long-poll (which only engages at version > 0) never kicks in.
    w = Watcher(target=None)
    assert w.state_version() == 0
    w._bump_state_if_changed([])
    assert w.state_version() == 1


def test_reparse_fields_bump_the_version():
    # The phone's reparsing spinner settles on the question prompt changing or parsed_at
    # advancing; both must be in the deck fingerprint so a forced reparse wakes the hold.
    w = Watcher(target=None)
    w._bump_state_if_changed(_states({**A, "parsed_at": 100}))  # version 1
    w._bump_state_if_changed(_states({**A, "parsed_at": 200}))  # fresh parse → bump
    assert w.state_version() == 2
    w._bump_state_if_changed(_states({**A, "parsed_at": 200, "question": {"prompt": "y/n?"}}))
    assert w.state_version() == 3  # question appeared → bump
    w._bump_state_if_changed(_states({**A, "parsed_at": 200}))  # question cleared → bump
    assert w.state_version() == 4


def test_non_dict_question_does_not_raise():
    # classify() pipes raw model JSON through unvalidated, so "question" could arrive as a
    # non-dict (e.g. a bare string) from a misbehaving LLM. The deck fingerprint must
    # tolerate that without raising AttributeError (which would stall the watcher loop).
    w = Watcher(target=None)
    w._bump_state_if_changed(_states({**A, "question": "just a string"}))  # must not raise
    assert w.state_version() == 1
    # A bare-string question fingerprints as None (no prompt), same as no question → the
    # transition to an actual {prompt} object is still a real change and bumps.
    w._bump_state_if_changed(_states({**A, "question": {"prompt": "y/n?"}}))
    assert w.state_version() == 2


def test_transition_to_empty_deck_bumps():
    # tmux-down / no-panes sets states=[] via _tick's early returns; that transition must
    # bump so the /api/state hold returns to show "no panes" instead of holding to timeout.
    w = Watcher(target=None)
    w._bump_state_if_changed(_states(A))  # version 1
    w._bump_state_if_changed([])          # populated → empty is a deck change
    assert w.state_version() == 2
    w._bump_state_if_changed([])          # already empty → no further bump
    assert w.state_version() == 2


def test_wait_returns_immediately_when_already_ahead():
    w = Watcher(target=None)
    w._bump_state_if_changed(_states(A))  # version 1
    got = asyncio.run(asyncio.wait_for(w.wait_for_state_change(0, timeout=5), timeout=1))
    assert got == 1  # client behind → return at once, no hold


def test_wait_wakes_on_bump():
    async def scenario():
        w = Watcher(target=None)
        w._evloop = asyncio.get_running_loop()  # so _bump can notify waiters
        w._bump_state_if_changed(_states(A))  # version 1; client caught up at 1
        waiter = asyncio.create_task(w.wait_for_state_change(1, timeout=5))
        await asyncio.sleep(0.05)  # let it start holding
        assert not waiter.done()
        w._bump_state_if_changed(_states({**A, "tmux_active": False}))  # version 2 → wake
        return await asyncio.wait_for(waiter, timeout=1)

    assert asyncio.run(scenario()) == 2


def test_wait_no_missed_wakeup_when_bump_lands_before_wait():
    # A bump that lands after the version bump but before the waiter actually awaits the
    # Event must NOT be lost: the Event stays set (it is never cleared by _bump), and the
    # waiter clears-then-checks, so it returns at once instead of blocking to timeout.
    async def scenario():
        w = Watcher(target=None)
        w._evloop = asyncio.get_running_loop()
        w._bump_state_if_changed(_states(A))  # version 1; client caught up at 1
        # Simulate the racy bump landing "early": version advances and the Event is set
        # before we ever start waiting.
        w._bump_state_if_changed(_states({**A, "tmux_active": False}))  # version 2
        await asyncio.sleep(0)  # let the call_soon_threadsafe(set) run
        # Even with a tiny timeout, we should return immediately with version 2.
        return await asyncio.wait_for(w.wait_for_state_change(1, timeout=0.2), timeout=1)

    assert asyncio.run(scenario()) == 2


def test_wait_times_out_when_nothing_changes():
    w = Watcher(target=None)
    w._bump_state_if_changed(_states(A))  # version 1
    got = asyncio.run(asyncio.wait_for(w.wait_for_state_change(1, timeout=0.2), timeout=1))
    assert got == 1  # timed out → current version unchanged


def test_booted_flips_after_inventory_publication():
    # A failed discovery may stamp _last_tick, but it must not claim an empty inventory.
    w = Watcher(target=None)
    assert w.booted() is False
    w._last_tick = 123.0  # a tick that raised still stamps this — must NOT flip booted
    assert w.booted() is False
    w._publish_states([])
    assert w.booted() is True


def test_a_client_that_sends_back_since_gets_only_the_panes_that_changed(monkeypatch):
    """Ticks move every pane's timers, which change no pane; a closed one leaves `ids`."""
    monkeypatch.setattr(tmux, "prefix_key", lambda: "C-b")
    w = Watcher(None, use_llm=False)
    server.app.state.watcher = w
    peer = {"pane_id": "far:%1", "activity": "idle", "idle_seconds": 1}
    monkeypatch.setattr(server.app.state, "fleet", SimpleNamespace(
        seq=0, peers={}, panes=lambda: [dict(peer)], machines=lambda host: [host, "far"],
        hold=lambda wait: wait), raising=False)
    client = TestClient(server.app)

    def state(*panes, since=None):
        w._publish_states(_states(*panes), record_history=False)
        peer["idle_seconds"] += 1  # another machine's timers tick too
        return client.get("/api/state", params=since and {"since": since}).json()

    full = state({**A, "updated_at": 1, "idle_seconds": 1}, B, {**B, "pane_id": "%3"})
    assert "ids" not in full and full["panes"][0]["idle_seconds"] == 1  # as before
    delta = state({**A, "updated_at": 2, "idle_seconds": 2}, B, since=full["since"])
    assert delta["ids"] == ["%1", "%2", "far:%1"] and delta["panes"] == []
    delta = state({**A, "updated_at": 3}, {**B, "activity": "idle"}, since=delta["since"])
    assert [p["pane_id"] for p in delta["panes"]] == ["%2"]
    # The whole deck for another process's since, a garbled one, and one later than the request
    # began, here due only once the hold ends (the clock reads `ask`, then `ask + 2` after it).
    clock = [time.monotonic_ns()]
    ask = clock[0]

    async def hold(*_):
        clock[0] = ask + 2

    monkeypatch.setattr(server.time, "monotonic_ns", lambda: clock[0])
    monkeypatch.setattr(w, "wait_for_state_change", hold)
    for since in ("gone:1", f"{server.BOOT}:²", f"{server.BOOT}:{ask + 1}"):
        clock[0] = ask
        r = client.get("/api/state", params={"since": since, "v": w.state_version()})
        assert r.status_code == 200 and "ids" not in r.json() and clock[0] == ask + 2
        assert [p["pane_id"] for p in r.json()["panes"]] == ["%1", "%2", "far:%1"]
