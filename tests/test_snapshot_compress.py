"""Tests for zlib compression of older entries in Watcher.snapshots."""

from __future__ import annotations

import sys
import zlib

import openbus.watcher as W


def _fake_screen(step: int, *, lines: int = 200) -> str:
    """Invented fictional build log (~20 KB) for testing snapshot compression."""
    rows = [
        f"2026-04-01 12:{step % 60:02d}:{i % 60:02d} INFO bakery-oven[{i % 4}] "
        f"batch=loaf-{step:04d}-{i:03d} temp=215C rack={i % 6} status=baking"
        for i in range(lines)
    ]
    return "\n".join(rows) + f"\n⟪dim⟫suggestion step {step}⟪/dim⟫\n$ ready {step}"


def test_hot_tail_stays_uncompressed_and_older_entries_compress():
    w = W.Watcher(None, use_llm=False)
    hist = w.snapshots.setdefault("%1", [])
    total = W.SNAPSHOT_HOT + 6

    for i in range(total):
        W._append_snapshot(hist, f"id-{i}", _fake_screen(i, lines=20), 1000.0 + i)

    assert len(hist) == total
    cold = hist[: -W.SNAPSHOT_HOT]
    hot = hist[-W.SNAPSHOT_HOT :]
    assert len(hot) == W.SNAPSHOT_HOT == W.PRIOR_FRAMES + 2

    for i, entry in enumerate(cold):
        assert entry["id"] == f"id-{i}"
        assert entry["ts"] == 1000.0 + i
        assert "text" not in entry
        assert isinstance(entry["z"], bytes)
        assert w.snapshot_text("%1", f"id-{i}") == W.tmux.strip_dim(_fake_screen(i, lines=20))

    for offset, entry in enumerate(hot):
        idx = len(cold) + offset
        assert entry["id"] == f"id-{idx}"
        assert entry["ts"] == 1000.0 + idx
        assert "z" not in entry
        assert entry["text"] == _fake_screen(idx, lines=20)
        assert w.snapshot_text("%1", f"id-{idx}") == W.tmux.strip_dim(_fake_screen(idx, lines=20))

    assert w.snapshot_text("%1", "missing") is None
    assert w.snapshot_text("%999", "id-0") is None


def test_snapshot_text_stays_readable_during_compression(monkeypatch):
    w = W.Watcher(None, use_llm=False)
    hist = w.snapshots.setdefault("%1", [])
    expected = W.tmux.strip_dim(_fake_screen(0, lines=20))
    for i in range(W.SNAPSHOT_HOT):
        W._append_snapshot(hist, f"id-{i}", _fake_screen(i, lines=20), 1000.0 + i)

    mid_reads: list[str | None] = []
    real_compress = zlib.compress

    def spy_compress(data: bytes, level: int = -1) -> bytes:
        # While entry 0 is being compressed, concurrent readers must still see its full text
        # (fails if the entry were mutated in place by popping "text" before compressing).
        mid_reads.append(w.snapshot_text("%1", "id-0"))
        return real_compress(data, level)

    monkeypatch.setattr(W.zlib, "compress", spy_compress)
    nxt = W.SNAPSHOT_HOT
    W._append_snapshot(hist, f"id-{nxt}", _fake_screen(nxt, lines=20), 1000.0 + nxt)

    assert mid_reads == [expected]
    assert "text" not in hist[0] and isinstance(hist[0]["z"], bytes)
    assert w.snapshot_text("%1", "id-0") == expected


def test_ring_cap_and_memory_footprint():
    w = W.Watcher(None, use_llm=False)
    hist = w.snapshots.setdefault("%2", [])
    extra = 15
    raw_bytes = 0

    for i in range(W.SNAPSHOT_HISTORY + extra):
        screen = _fake_screen(i, lines=200)
        W._append_snapshot(hist, f"s-{i}", screen, 2000.0 + i)
        if i >= extra:
            raw_bytes += sys.getsizeof(screen)

    assert len(hist) == W.SNAPSHOT_HISTORY
    assert hist[0]["id"] == f"s-{extra}"
    assert hist[-1]["id"] == f"s-{W.SNAPSHOT_HISTORY + extra - 1}"

    cold = hist[: -W.SNAPSHOT_HOT]
    hot = hist[-W.SNAPSHOT_HOT :]
    assert all("z" in s and "text" not in s for s in cold)
    assert all("text" in s and "z" not in s for s in hot)

    # Both oldest surviving (compressed) and newest (hot) round-trip cleanly.
    assert w.snapshot_text("%2", f"s-{extra}") == W.tmux.strip_dim(_fake_screen(extra, lines=200))
    newest = W.SNAPSHOT_HISTORY + extra - 1
    assert w.snapshot_text("%2", f"s-{newest}") == W.tmux.strip_dim(
        _fake_screen(newest, lines=200)
    )

    stored_bytes = sum(
        sys.getsizeof(s["text"]) if "text" in s else sys.getsizeof(s["z"]) for s in hist
    )
    assert raw_bytes / stored_bytes > 5.0


def test_prior_frames_and_reflow_with_compressed_history(monkeypatch):
    pane = W.tmux.Pane("work", "0", "bakery", "0", "%1", "bash", "Oven", pid="501",
                       window_activity="1000")
    screens = [f"oven log step {i} alpha beta gamma delta" for i in range(W.SNAPSHOT_HOT + 4)]
    current = {"text": screens[0], "now": 5000.0}
    seen_priors: list[list[str]] = []

    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [pane])
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(W.tmux, "server_uid", lambda **_kw: "boot:1")
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *_a, **_kw: current["text"])
    monkeypatch.setattr(W.time, "time", lambda: current["now"])
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W, "summarize_events", lambda _texts: None)

    def fake_classify(p, text, *, prior=None, **_kw):
        seen_priors.append(list(prior or []))
        return {
            "pane_id": p.id, "activity": "running", "tool": "shell",
            "headline": text[:30], "working_prs": [], "events": [],
        }

    monkeypatch.setattr(W, "classify", fake_classify)
    w = W.Watcher(None, use_llm=False)
    monkeypatch.setattr(w, "_pane_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(w, "_repository_for", lambda _p: None)

    for i, screen in enumerate(screens):
        current["text"] = screen
        current["now"] = 5000.0 + i
        w._tick()

    hist = w.snapshots["%1"]
    assert len(hist) == len(screens)
    assert all("z" in s and "text" not in s for s in hist[: -W.SNAPSHOT_HOT])
    assert all("text" in s and "z" not in s for s in hist[-W.SNAPSHOT_HOT :])

    # Every tick saw the exact prior frames from the hot tail.
    expected_priors = [
        screens[max(0, i - W.PRIOR_FRAMES) : i] for i in range(len(screens))
    ]
    assert seen_priors == expected_priors
    assert w.snapshot_text("%1", hist[0]["id"]) == screens[0]

    # Reflow check compares against the hot latest snapshot and skips re-parsing.
    # Call _tick_pane directly so any snapshot lookup error raises instead of being caught.
    parses_before = len(seen_priors)
    monkeypatch.setattr(W.fit, "just_resized", lambda _pid, _t: "settled")
    current["text"] = screens[-1].replace(" gamma ", "\ngamma ")
    current["now"] += 1.0
    state = w._tick_pane(pane)
    assert state["activity"] == "running"
    assert state["snapshot_id"] == hist[-1]["id"]
    assert len(seen_priors) == parses_before
    assert len(w.snapshots["%1"]) == len(screens)
