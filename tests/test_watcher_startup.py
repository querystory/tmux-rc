"""Startup visibility is independent of slow parsers. No real tmux or model calls."""

import asyncio
import threading
import time

import pytest

from openbus import llm
from openbus import watcher as W


@pytest.fixture
def inventory(monkeypatch):
    panes = [W.tmux.Pane("work", str(i), f"agent-{i}", "0", f"%{i}",
                        "node", f"Task {i}", pid=str(100 + i),
                        window_active="1", pane_active="1",
                        window_activity=str(1_000 + i)) for i in range(2)]
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    w = W.Watcher(None, use_llm=True)
    monkeypatch.setattr(w, "_pane_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(w, "_maybe_bootstrap", lambda panes: None)
    return w, panes


def parsed(pane, **fields):  # a successful read, as _tick_pane returns it (parsed_at set)
    state = {"pane_id": pane.id, "activity": "idle", "tool": "codex", "parsed_at": 1, **fields}
    W._stamp_identity(state, pane)
    return state


def test_presence_and_results_publish_before_slow_work_finishes(inventory, monkeypatch):
    w, panes = inventory
    entered = [threading.Event(), threading.Event()]
    release = [threading.Event(), threading.Event()]

    def classify(pane):
        index = panes.index(pane)
        entered[index].set()
        assert release[index].wait(5), "test did not release parser"
        return parsed(pane)

    def bootstrap(panes):
        assert [s["activity"] for s in w.states] == ["idle", "idle"]

    monkeypatch.setattr(w, "_tick_pane", classify)
    monkeypatch.setattr(w, "_maybe_bootstrap", bootstrap)

    async def scenario():
        w._evloop = asyncio.get_running_loop()
        tick = asyncio.create_task(asyncio.to_thread(w._tick))
        try:
            assert await asyncio.to_thread(entered[0].wait, 3)
            assert not tick.done()
            assert w.booted()
            assert [s["pane_id"] for s in w.states] == ["%0", "%1"]
            assert [s["label"] for s in w.states] == [p.label for p in panes]
            assert [s["session"] for s in w.states] == ["work", "work"]
            assert [s["window_index"] for s in w.states] == ["0", "1"]
            assert [s["tmux_active"] for s in w.states] == [False, True]
            assert all(s["activity"] == "unknown" for s in w.states)
            # Aged from tmux's own activity clock until classified, not from the epoch.
            assert [s["last_activity_at"] for s in w.states] == [1_000.0, 1_001.0]
            assert not w._state and not w._prev_fp
            presence = w.states
            version = w.state_version()
            assert version > 0
            waiter = asyncio.create_task(w.wait_for_state_change(version, timeout=3))
            release[0].set()
            assert await asyncio.to_thread(entered[1].wait, 3)
            assert await asyncio.wait_for(waiter, 3) > version
            assert not tick.done()
            assert [s["activity"] for s in w.states] == ["idle", "unknown"]
            assert all(s["activity"] == "unknown" for s in presence)
        finally:
            for event in release:
                event.set()
            await asyncio.wait_for(tick, 3)
        assert [s["activity"] for s in w.states] == ["idle", "idle"]

    asyncio.run(scenario())


@pytest.mark.parametrize("running", [True, False])
def test_empty_discovery_publishes_booted_state(inventory, monkeypatch, running):
    w, panes = inventory
    panes.clear()
    monkeypatch.setattr(W.tmux, "server_running", lambda: running)
    w._tick()
    assert w.booted() and w.states == [] and w.state_version() == 1
    w._tick()
    assert w.state_version() == 1


def test_server_stopping_under_an_empty_deck_bumps_the_version(inventory, monkeypatch):
    w, panes = inventory
    panes.clear()
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    w._tick()
    monkeypatch.setattr(W.tmux, "server_running", lambda: False)
    w._tick()
    assert w.state_version() == 2 and not w.tmux_running


def test_each_tmux_server_that_appears_is_told_once(inventory, monkeypatch):
    """What tmux must be told (the scratch dir) waits for a server, after a reboot too; a
    replacement between two ticks is a new server, and a failed telling is tried again."""
    w, panes = inventory
    panes.clear()
    told, server, ok = [], None, True
    w._on_server = lambda: told.append(server) or ok
    monkeypatch.setattr(W.tmux, "server_running", lambda: server is not None)
    monkeypatch.setattr(W.tmux, "server_uid", lambda **_: server)
    w._tick()
    assert told == []
    server = "boot:100"
    w._tick()
    w._tick()
    assert told == ["boot:100"]
    server, ok = "boot:200", False  # replaced between ticks; its first telling fails
    w._tick()
    ok = True
    w._tick()
    w._tick()
    assert told == ["boot:100", "boot:200", "boot:200"]


def test_failed_discovery_stays_loading_then_recovers(inventory, monkeypatch):
    w, panes = inventory
    with monkeypatch.context() as patch:
        patch.setattr(
            W.tmux, "list_panes", lambda: (_ for _ in ()).throw(RuntimeError("tmux failed"))
        )
        with pytest.raises(RuntimeError, match="tmux failed"):
            w._tick()
    assert not w.booted() and w.states == [] and w.state_version() == 0
    monkeypatch.setattr(w, "_tick_pane", parsed)
    w._tick()
    assert w.booted() and len(w.states) == len(panes)


def test_target_discovery_does_not_publish_other_panes(inventory, monkeypatch):
    w, panes = inventory
    w.target = "%1"
    monkeypatch.setattr(W.tmux, "find_pane", lambda target: panes[1])
    def classify(pane):
        assert [s["pane_id"] for s in w.states] == ["%1"]
        return parsed(pane)
    monkeypatch.setattr(w, "_tick_pane", classify)
    w._tick()
    monkeypatch.setattr(W.tmux, "find_pane", lambda target: None)
    w._tick()
    assert w.booted() and w.states == []


def test_bad_pane_does_not_hide_other_results(inventory, monkeypatch):
    w, panes = inventory
    def classify(pane):
        if pane == panes[0]:
            raise RuntimeError("bad pane")
        return parsed(pane)
    monkeypatch.setattr(w, "_tick_pane", classify)
    w._tick()
    assert [s["activity"] for s in w.states] == ["unknown", "idle"]
    assert w.states[0]["label"] == panes[0].label


def test_later_ticks_keep_classified_state_until_replacement(inventory, monkeypatch):
    w, _panes = inventory
    monkeypatch.setattr(w, "_tick_pane", parsed)
    w._tick()
    before = w.states
    version = w.state_version()
    def classify(pane):
        assert w.states is before
        assert all(s["activity"] == "idle" for s in w.states)
        return parsed(pane)
    monkeypatch.setattr(w, "_tick_pane", classify)
    w._tick()
    assert w.state_version() == version


def _parser(w):
    """Stand in for _tick_pane INCLUDING its side effect: a real parse caches the state
    it returns (_tick_pane's last line), and the prepublish's carry-over reads that
    cache. A stub that only returned would leave it empty, so every "an existing card
    keeps its state" assertion here would hold for the wrong reason — the carry-over
    branch would never run at all."""
    def parse(pane):
        state = parsed(pane)
        w._state[pane.id] = state
        return state
    return parse


def _tick_blocked_on(w, monkeypatch, pane_id, inspect):
    """Run one _tick with the classification of `pane_id` held open, run `inspect` while
    it is stuck there, then release it and let the tick finish. That window is where the
    pre-classification publish is observable — and the only place it can be asserted on,
    since by the time the tick returns the real states have overwritten it."""
    entered, release = threading.Event(), threading.Event()
    parse = _parser(w)

    def classify(pane):
        if pane.id == pane_id:
            entered.set()
            assert release.wait(5), "test did not release parser"
        return parse(pane)

    monkeypatch.setattr(w, "_tick_pane", classify)

    async def scenario():
        w._evloop = asyncio.get_running_loop()
        tick = asyncio.create_task(asyncio.to_thread(w._tick))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            assert not tick.done()  # still classifying
            inspect()
        finally:
            release.set()
            await tick

    asyncio.run(scenario())


def _classified(w, monkeypatch, panes):
    """Get the fixture past startup: every pane seen, classified, and published."""
    monkeypatch.setattr(w, "_tick_pane", _parser(w))
    w._tick()
    assert [s["activity"] for s in w.states] == ["idle"] * len(panes)


def test_new_pane_is_visible_before_it_is_classified(inventory, monkeypatch):
    """A window opened mid-session (the dock's "+") must show up as a known-but-
    unclassified card at once, not only once the model has finished with it — the same
    presence-before-parse guarantee startup gets."""
    w, panes = inventory
    _classified(w, monkeypatch, panes)
    panes.append(W.tmux.Pane("work", "2", "agent-2", "0", "%2", "claude", "Task 2",
                             pid="102", window_active="0", pane_active="0"))

    def while_blocked():
        # The new pane is already published, with identity, awaiting classification:
        # the agent its process proves, but no activity until the model reads it.
        assert [s["pane_id"] for s in w.states] == ["%0", "%1", "%2"]
        new = w.states[-1]
        assert new["activity"] == "unknown" and new["label"] == panes[-1].label
        assert new["tool"] == "claude"
        # ...and the panes already classified did NOT flicker back to unknown.
        assert [s["activity"] for s in w.states[:2]] == ["idle", "idle"]

    _tick_blocked_on(w, monkeypatch, "%2", while_blocked)
    assert [s["activity"] for s in w.states] == ["idle"] * 3


def test_new_pane_does_not_reset_the_other_cards(inventory, monkeypatch):
    """Opening a window republishes EVERY pane before classifying any of them, and the
    other cards have to survive that intact — not just their activity but the fields the
    client acts on, events_seq above all (the phone reads a changed one as "refetch this
    pane's activity log", so a dropped one would make every card reload its history every
    time some unrelated window opened). Blocked on the FIRST pane deliberately: that is
    the only moment the carried-over values are still on screen, since every pane after
    it is overwritten by its own classification as the tick walks on."""
    w, panes = inventory
    w._events_seq.update({"%0": 7, "%1": 3})
    _classified(w, monkeypatch, panes)
    assert [s["events_seq"] for s in w.states] == [7, 3]
    panes.append(W.tmux.Pane("work", "2", "agent-2", "0", "%2", "node", "Task 2",
                             pid="102", window_active="0", pane_active="0"))

    def while_blocked():
        # %1 has not been re-classified yet, so this is the carried-over card itself.
        assert [s["pane_id"] for s in w.states] == ["%0", "%1", "%2"]
        assert w.states[1]["activity"] == "idle" and w.states[1]["events_seq"] == 3
        assert w.states[1]["tool"] == "codex"

    _tick_blocked_on(w, monkeypatch, "%0", while_blocked)


def test_new_pane_never_prepublishes_an_unconfirmed_ask(inventory, monkeypatch):
    """The parse cache can hold an ask its second capture did not confirm (_confirmed):
    opening a window republishes the deck's card, never that read."""
    w, panes = inventory
    _classified(w, monkeypatch, panes)
    w._state["%1"] = {**w._state["%1"], "activity": "waiting", "question": {"prompt": "Run?"}}
    panes.append(W.tmux.Pane("work", "2", "agent-2", "0", "%2", "node", "Task 2",
                             pid="102", window_active="0", pane_active="0"))

    def while_blocked():
        assert w.states[1]["activity"] == "idle" and "question" not in w.states[1]

    _tick_blocked_on(w, monkeypatch, "%0", while_blocked)


def test_recycled_pane_id_does_not_prepublish_the_old_occupant(inventory, monkeypatch):
    """tmux hands a closed pane's id to the next pane. The pre-publish keys "already
    known" off the PID, not the id, so a recycled id is treated as a brand-new pane: it
    must show the NEW pane's identity as unclassified, never the classified card of the
    tenant that just died — a card that would name the wrong window and, worse, look
    settled rather than pending."""
    w, panes = inventory
    _classified(w, monkeypatch, panes)
    panes[1] = W.tmux.Pane("work", "7", "agent-new", "0", "%1", "node", "Task new",
                           pid="999", window_active="0", pane_active="0")

    def while_blocked():
        recycled = w.states[1]
        assert recycled["pane_id"] == "%1"
        assert recycled["activity"] == "unknown"  # not the dead pane's "idle"
        assert recycled["label"] == panes[1].label and recycled["window_index"] == "7"
        assert w.states[0]["activity"] == "idle"  # the untouched pane is undisturbed

    _tick_blocked_on(w, monkeypatch, "%1", while_blocked)
    assert [s["activity"] for s in w.states] == ["idle", "idle"]


def test_failed_pane_tick_does_not_persist_a_partial_inventory(inventory, monkeypatch):
    import subprocess
    from unittest.mock import Mock

    w, panes = inventory
    w.history = Mock()
    monkeypatch.setattr(W.tmux, "server_uid", lambda **_kwargs: "s")

    def capture(pane):
        if pane.id == panes[0].id:
            raise subprocess.CalledProcessError(124, "tmux")
        return parsed(pane)

    monkeypatch.setattr(w, "_tick_pane", capture)
    w._tick()
    assert w.states[0]["activity"] == "unknown"
    w.history.record.assert_not_called()
    monkeypatch.setattr(w, "_tick_pane", parsed)
    w._tick()
    w.history.record.assert_called_once()
    assert not w.is_stale()


@pytest.mark.parametrize(("code", "stderr", "level"), [
    (1, "can't find pane: %0\n", "INFO"),  # closed between list-panes and capture-pane
    (1, "no server running on /tmp/tmux-1000/default\n", "WARNING"),
    (124, None, "WARNING"),
])
def test_failed_pane_tick_log_level(inventory, monkeypatch, caplog, code, stderr, level):
    """Only a pane that closed mid-tick is routine; every other tmux failure still warns."""
    import subprocess

    w, panes = inventory
    monkeypatch.setattr(W.tmux, "server_uid", lambda **_kwargs: "s")

    def capture(pane):
        if pane.id == panes[0].id:
            raise subprocess.CalledProcessError(code, "tmux", stderr=stderr)
        return parsed(pane)

    monkeypatch.setattr(w, "_tick_pane", capture)
    caplog.set_level("INFO", logger=W.logger.name)
    w._tick()
    assert [r.levelname for r in caplog.records if "mid-tick" in r.message] == [level]


def test_restarted_server_during_tick_does_not_record_old_panes(inventory, monkeypatch):
    from unittest.mock import Mock

    w, _ = inventory
    w.history = Mock()
    monkeypatch.setattr(W.tmux, "server_uid", Mock(side_effect=["old", "new"]))
    monkeypatch.setattr(w, "_tick_pane", parsed)
    w._tick()
    assert w.states
    w.history.record.assert_not_called()


def test_unknown_server_identity_leaves_history_gap(inventory, monkeypatch):
    import subprocess
    from unittest.mock import Mock

    w, _ = inventory
    w.history = Mock()
    lookup = Mock(side_effect=subprocess.CalledProcessError(124, "tmux"))
    monkeypatch.setattr(W.tmux, "server_uid", lookup)
    monkeypatch.setattr(w, "_tick_pane", parsed)
    w._tick()
    assert w.states
    w.history.record.assert_not_called()


def test_unread_screen_records_unknown_without_stopping_history(inventory, monkeypatch):
    from unittest.mock import Mock

    w, _ = inventory
    w.use_llm = False
    w.history = Mock()
    w.history.load_checkpoints.return_value = {}
    monkeypatch.setattr(W.tmux, "server_uid", lambda **_kwargs: "s")
    frame = ["unread screen"]
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: frame[0])
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W, "classify", lambda pane, *args, **kwargs: {
        "pane_id": pane.id, "activity": "idle", "tool": "claude", "parse_ok": pane.id != "%0",
        "subagents": [{"name": "w", "state": "running"}], "agents": 2,
    })  # only %0 goes unread
    monkeypatch.setattr(W.stale, "check", lambda s, p: {"session_id": "quiet for days"})
    for _ in range(W.PARSE_RETRIES + 2):
        w._tick()
    # Its last card says idle, but only a pane read this tick can be judged stale.
    assert [s["pane_id"] for s in w.states if not s["stale"]] == ["%0"]
    # The heartbeat keeps going, with the unread pane as unknown rather than its last card.
    assert w.history.record.call_count == W.PARSE_RETRIES + 2
    recorded, healthy = w.history.record.call_args.args[0]
    assert recorded["activity"] == "unknown"
    assert (recorded["subagents"], recorded["agents"]) == ([], 0)  # the old card's workers
    assert (healthy["activity"], healthy["agents"]) == ("idle", 2)  # a read pane is as parsed
    assert w.states[0]["subagents"]  # the phone still shows the last card
    assert not w.pane_parse_valid("%0")
    # One pane's unread screen is that pane's, not a stalled watcher: the global
    # "Stalled" status stays off while tmux keeps answering.
    assert not w.is_stale()
    frame[0] = "successfully read screen"
    monkeypatch.setattr(W, "classify", lambda pane, *args, **kwargs: {
        "pane_id": pane.id, "activity": "idle", "tool": "claude",
    })
    w.history.record.reset_mock()
    w._tick()
    assert w.history.record.call_args.args[0][0]["activity"] == "idle"
    assert w.pane_parse_valid("%0")
    assert not w.is_stale()


def test_failed_loop_tick_reports_stale_even_with_recent_heartbeat(monkeypatch):
    async def scenario():
        w = W.Watcher(None, use_llm=False)
        failed = asyncio.Event()
        loop = asyncio.get_running_loop()

        def tick():
            loop.call_soon_threadsafe(failed.set)
            raise RuntimeError("collection failed")

        monkeypatch.setattr(w, "_tick", tick)
        task = asyncio.create_task(w._loop())
        try:
            await asyncio.wait_for(failed.wait(), 2)
            for _ in range(100):
                if w._last_tick: break
                await asyncio.sleep(.001)
            assert w._last_tick > 0
            assert w.is_stale()
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(scenario())


def test_failed_pane_collection_reports_stale(inventory, monkeypatch):
    w, _ = inventory

    def broken(_pane):
        raise RuntimeError("tmux gave nothing")

    monkeypatch.setattr(w, "_tick_pane", broken)
    w._tick()
    assert w.is_stale()


def test_a_slow_classifier_is_not_stale_between_pane_heartbeats(inventory):
    """A pane read may make two LLM calls: a gap inside two deadlines plus the five-poll
    margin is a live tick; past it, stalled."""
    w, _ = inventory
    limit = 2 * llm._DEADLINE_S + 5 * W.POLL_SECONDS
    assert limit == W.STALE_AFTER_SECONDS
    w._last_tick = time.time() - (llm._DEADLINE_S + 5 * W.POLL_SECONDS + 1)  # past one call
    assert not w.is_stale()
    w._last_tick = time.time() - (limit - 1)  # still inside two calls plus the margin
    assert not w.is_stale()
    w._last_tick = time.time() - limit - 1
    assert w.is_stale()


def test_slow_tick_still_beats_per_pane(inventory, monkeypatch):
    w, _ = inventory
    w._last_tick = ended = time.time() - W.STALE_AFTER_SECONDS - 1  # already past the threshold
    seen = []

    def read(pane):  # the second pane checks mid-tick, once the first was read
        if pane.id == "%1":
            deadline = time.time() + 3
            while w._last_tick == ended and time.time() < deadline:
                time.sleep(.001)
            seen.append(w.is_stale())
        return parsed(pane)

    monkeypatch.setattr(w, "_tick_pane", read)
    w._tick()
    assert seen == [False], "the first pane's read should have moved the heartbeat"


def test_a_pending_card_publishes_its_first_read_without_waiting(inventory, monkeypatch):
    """Copilot: once booted, a card whose first read failed must not wait on the slowest
    other pane to show the read that finally lands."""
    w, _ = inventory
    monkeypatch.setattr(w, "_tick_pane",
                        lambda pane: parsed(pane, parsed_at=None if pane.id == "%1" else 1))
    w._tick()  # booted; %1's first read failed, so it is still pending
    landed, release = threading.Event(), threading.Event()

    def read(pane):
        if pane.id == "%0":
            assert release.wait(10)  # held past the check below, so only a mid-tick publish passes
            return parsed(pane)
        landed.set()
        return parsed(pane, activity="working")

    monkeypatch.setattr(w, "_tick_pane", read)
    tick = threading.Thread(target=w._tick)
    tick.start()
    try:
        assert landed.wait(3)
        deadline = time.time() + 2
        while w.states[1]["activity"] != "working" and time.time() < deadline:
            time.sleep(.001)
        assert w.states[1]["activity"] == "working", "the pending card waited on %0"
    finally:
        release.set()
        tick.join(10)


def test_one_slow_pane_does_not_hold_up_the_others(inventory, monkeypatch):
    """Panes are read in parallel: a pane whose model call hangs (a restart's first token
    refresh did, for 10 minutes) must not keep every other card a placeholder."""
    w, _ = inventory
    other_read = threading.Event()

    def read(pane):
        if pane.id == "%0":  # read one after another, this would never see %1
            assert other_read.wait(3), "%1 waited behind %0"
        else:
            other_read.set()
        return parsed(pane)

    monkeypatch.setattr(w, "_tick_pane", read)
    w._tick()
    assert [s["activity"] for s in w.states] == ["idle", "idle"]


def test_a_boot_tick_that_never_finishes_reads_stale(monkeypatch):
    """The stale clock starts with the loop, so a first tick that hangs is visible."""
    async def scenario():
        w = W.Watcher(None, use_llm=False)
        monkeypatch.setattr(w, "_loop", lambda: asyncio.sleep(0))
        w.start()
        await w._task
        assert not w.is_stale()
        later = time.time() + W.STALE_AFTER_SECONDS + 1
        monkeypatch.setattr(W.time, "time", lambda: later)
        assert w.is_stale()

    asyncio.run(scenario())
