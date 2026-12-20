"""session_summary must track a busy session, not freeze at daemon start (#127).
The bootstrap deep read is the ONLY producer of session_summary, and it used to run
once per pane lifetime — so on a busy pane the card's italic summary narrated work
from hours earlier while headline/events stayed current. Pins the refresh contract:
new events since the last read + cadence elapsed ⇒ re-read replaces the summary,
WITHOUT re-seeding events (a re-seed would duplicate the log); an idle pane never
re-reads."""

import time

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
import openbus.watcher as W
from openbus.tmux import Pane
from openbus.watcher import SUMMARY_REFRESH_SECONDS, Watcher, _append_events


class _Pane:
    id = "%1"
    label = "work"


def _watcher(monkeypatch, reads):
    """A Watcher whose deep read pops the next canned {summary, name, events}."""
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(
        W.tmux, "capture_pane", lambda pid, lines=None, mark_dim=False: "txt"
    )
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "srv:1:%1")
    calls = {"n": 0}

    def fake_bootstrap(pane, text, llm_fn, repository=None, known=()):
        calls["n"] += 1
        return reads.pop(0)

    monkeypatch.setattr(W, "bootstrap", fake_bootstrap)
    return Watcher(target=None, use_llm=True), calls


def test_busy_pane_summary_refreshes(monkeypatch):
    w, calls = _watcher(
        monkeypatch,
        [
            {"summary": "old story", "name": None, "events": []},
            {"summary": "new story", "name": None, "events": []},
        ],
    )
    p = _Pane()
    w._maybe_bootstrap([p])
    assert w._boot["%1"]["summary"] == "old story"
    # Live activity lands, but within the cadence nothing re-reads...
    w._events_seq["%1"] = w._events_seq.get("%1", 0) + 3
    w._maybe_bootstrap([p])
    assert calls["n"] == 1
    # ...cadence elapsed -> the deep read re-runs and the summary follows the session.
    # This is the bug: any pane already in _boot was skipped FOREVER.
    w._boot["%1"]["ts"] -= SUMMARY_REFRESH_SECONDS + 1
    w._maybe_bootstrap([p])
    assert calls["n"] == 2
    assert w._boot["%1"]["summary"] == "new story"


@pytest.mark.parametrize("tool", [None, "unknown", "shell", "gemini"])
def test_refresh_does_not_reassign_known_title_provenance(monkeypatch, tool):
    w, _ = _watcher(monkeypatch, [{"summary": "story", "name": "Old name", "events": []}])
    w._boot["%1"] = {"summary": "old", "name": "Old name", "tool": "codex",
                       "ts": 0, "seq": 0}
    w._events_seq["%1"] = 1
    w._state["%1"] = {"tool": "codex", "identity_tool": tool}
    w._maybe_bootstrap([_Pane()])
    assert w._boot["%1"]["tool"] == "codex"


def test_idle_pane_never_rereads(monkeypatch):
    w, calls = _watcher(monkeypatch, [{"summary": "s", "name": None, "events": []}])
    p = _Pane()
    w._maybe_bootstrap([p])
    # No new events since the read -> no re-read, no matter how much time passes.
    w._boot["%1"]["ts"] -= SUMMARY_REFRESH_SECONDS * 10
    w._maybe_bootstrap([p])
    assert calls["n"] == 1


def test_unviewed_summary_waits_longer_and_catches_up(monkeypatch):
    w, calls = _watcher(monkeypatch, [{"summary": s, "name": None, "events": []}
                                      for s in ("first", "unviewed", "viewed")])
    monkeypatch.setattr(W, "SUMMARY_UNVIEWED_SECONDS", 1800)
    p = _Pane()
    w._maybe_bootstrap([p])
    for age, reads in ((SUMMARY_REFRESH_SECONDS + 1, 1), (1800, 2)):
        w._events_seq["%1"] += 1
        w._boot["%1"]["ts"] -= age
        w._maybe_bootstrap([p])
        assert calls["n"] == reads
    w._events_seq["%1"] += 1
    w._boot["%1"]["ts"] -= SUMMARY_REFRESH_SECONDS + 1
    w.note_deck_poll()
    w._maybe_bootstrap([p])
    assert w._boot["%1"]["summary"] == "viewed"


def test_only_a_visible_app_counts_as_a_viewer(monkeypatch):
    clock = [10.0]  # a machine just booted: nobody has looked yet
    monkeypatch.setattr(W.time, "monotonic", lambda: clock[0])
    w = Watcher(target=None, use_llm=False)
    monkeypatch.setattr(S.app.state, "watcher", w, raising=False)
    monkeypatch.setattr(S.tmux, "prefix_key", lambda: "C-b")
    monkeypatch.setattr(S.stale, "memory", lambda: None)
    monkeypatch.setattr(S.stale, "stopped", list)
    client = TestClient(S.app)
    assert client.get("/api/state?bg=1").status_code == 200
    assert not w.has_viewer("%1")
    assert client.get("/api/state").status_code == 200
    assert w.has_viewer("%1")
    clock[0] += w.LIVE_PRESENCE_WINDOW
    assert not w.has_viewer("%1")


def test_refresh_does_not_reseed_events(monkeypatch):
    seeded = [{"text": "boot event", "historical": True}]
    w, _ = _watcher(
        monkeypatch,
        [
            {"summary": "a", "name": "boot-name", "events": seeded},
            {"summary": "b", "name": None, "events": seeded},
        ],
    )
    p = _Pane()
    w._maybe_bootstrap([p])
    assert [e["text"] for e in w.events_log["%1"]] == ["boot event"]
    # Live activity via the real append path, then an elapsed cadence.
    _append_events(w.events_log["%1"], [{"text": "live"}], 2.0)
    w._events_seq["%1"] += 1
    w._boot["%1"]["ts"] -= SUMMARY_REFRESH_SECONDS + 1
    w._maybe_bootstrap([p])
    # The refresh took the narration only: no duplicate seed in the log, no seq bump
    # (a bump would make the phone refetch an unchanged feed), and the name survives
    # a read that dropped it.
    assert [e["text"] for e in w.events_log["%1"]] == ["boot event", "live"]
    assert w._events_seq["%1"] == 2
    assert {"summary": "b", "name": "boot-name"}.items() <= w._boot["%1"].items()


def test_a_program_switch_reads_the_summary_again_at_once(monkeypatch):
    """The summary of the program that left is dropped, and the new one's read next tick."""
    w, calls = _watcher(monkeypatch, [{"summary": "new story", "name": None, "events": []}])
    qwen = Pane("work", "0", "qwen", "0", "%1", "node", "t", "/x")
    w._boot["%1"] = {"summary": "old story", "name": None, "tool": "shell", "ts": time.time(),
                     "seq": 0}
    card = {"pane_id": "%1", "tool": "qwen"}
    assert w._finish(dict(card), qwen)["session_summary"] is None
    w._maybe_bootstrap([qwen])  # within the cadence, and no new events: due all the same
    assert calls["n"] == 1
    assert w._finish(dict(card), qwen)["session_summary"] == "new story"


def test_a_failed_read_after_a_switch_retries_soon(monkeypatch):
    w, calls = _watcher(monkeypatch, [None, {"summary": "new story", "name": None, "events": []}])
    w._boot["%1"] = {"summary": None, "name": None, "tool": "qwen", "ts": 0, "seq": -1}
    w._maybe_bootstrap([_Pane()])  # fails
    w._boot["%1"]["ts"] -= W.BOOTSTRAP_RETRY_SECONDS + 1
    w._maybe_bootstrap([_Pane()])
    assert calls["n"] == 2 and w._boot["%1"]["summary"] == "new story"


def test_fast_retries_after_a_switch_are_bounded(monkeypatch):
    w, calls = _watcher(monkeypatch, [None] * 9)
    w._boot["%1"] = {"summary": None, "name": None, "tool": "qwen", "ts": 0, "seq": -1}
    for _ in range(6):
        w._boot["%1"]["ts"] -= SUMMARY_REFRESH_SECONDS + 1
        w._maybe_bootstrap([_Pane()])
    assert calls["n"] == W.BOOTSTRAP_ATTEMPTS  # then only new activity reads again


def test_a_blank_summary_is_no_read():
    pane = Pane("work", "0", "qwen", "0", "%1", "node", "t", "/x")
    assert W.bootstrap(pane, "txt", lambda *a: {"summary": "  ", "name": None}) is None
