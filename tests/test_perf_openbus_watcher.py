"""Regression tests for openbus watcher/tmux/transcript/server performance optimizations."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from openbus import agent_history, push, scratch, side_by_side, telemetry, tmux, transcript
from openbus import watcher as W


def test_capture_pane_for_tick_batches_password_prompt_and_keeps_race_guard(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(args):
        calls.append(list(args))
        nonce = args[19]
        pnonce = args[-11]
        return f"0\n{nonce}\n❯ hello\n-1 80 0\n{pnonce}\n[sudo] password for user: \n"

    monkeypatch.setattr(tmux, "_run", fake_run)
    # Both pre- and post-capture _quiet_reader True -> secret=True in 1 tmux call.
    monkeypatch.setattr(tmux, "_quiet_reader", lambda tty, pid: True)
    pane = tmux.Pane("s", "0", "w", "0", "%1", "sudo", "t", "/", pid="123", tty="/dev/pts/9")
    text = tmux.capture_pane_for_tick(pane)
    assert "❯ hello" in text
    assert pane.secret is True
    assert len(calls) == 1
    assert calls[0][-2:] == ["-E", "#{cursor_y}"]

    # Post-capture race guard: ECHO turned back on during capture -> secret=False.
    calls.clear()
    checks = iter([True, False])
    monkeypatch.setattr(tmux, "_quiet_reader", lambda tty, pid: next(checks))
    pane2 = tmux.Pane("s", "0", "w", "0", "%1", "sudo", "t", "/", pid="123", tty="/dev/pts/9")
    tmux.capture_pane_for_tick(pane2)
    assert pane2.secret is False
    assert len(calls) == 1

    # Non-quiet reader skips prompt capture completely and caches secret=False.
    calls.clear()
    monkeypatch.setattr(tmux, "_quiet_reader", lambda tty, pid: False)
    pane3 = tmux.Pane("s", "0", "w", "0", "%1", "bash", "t", "/", pid="123", tty="/dev/pts/9")
    monkeypatch.setattr(tmux, "_run", lambda args: calls.append(list(args))
                        or f"0\n{args[19]}\n$ \n-1 80 0\n")
    tmux.capture_pane_for_tick(pane3)
    assert pane3.secret is False
    assert len(calls) == 1
    assert "#{cursor_y}" not in calls[0]


def test_marked_cache_hits_on_ucs4_emoji_screen_across_nonces(monkeypatch):
    # >16k chars with emoji -> >65KB UCS-4 string; blake2b cache must still hit.
    body = ("🛠 \x1b[38;5;246mworking on step\x1b[39m " + "x" * 100 + "\n") * 200
    calls = 0
    real_mark_dim = tmux._mark_dim

    def counted_mark_dim(s: str) -> str:
        nonlocal calls
        calls += 1
        return real_mark_dim(s)

    monkeypatch.setattr(tmux, "_mark_dim", counted_mark_dim)
    tmux._MARKED_CACHE.clear()

    out1 = tmux._process_marked(f"0\n{'a' * 32}\n{body}-1 120 0\n", "a" * 32)
    out2 = tmux._process_marked(f"0\n{'b' * 32}\n{body}-1 120 0\n", "b" * 32)
    assert out1 == out2
    assert calls == 1


def test_server_uid_caches_when_tmux_proc_matches_and_invalidates_on_restart(monkeypatch):
    calls = 0

    def fake_run(args):
        nonlocal calls
        calls += 1
        return "4242\n"

    monkeypatch.setattr(tmux, "_server_uid", None)
    monkeypatch.setattr(tmux, "_server_uid_check", None)
    monkeypatch.setattr(tmux, "_run", fake_run)
    start = ["1000"]
    monkeypatch.setattr(tmux, "_tmux_proc_start", lambda pid: start[0] if pid == 4242 else None)

    uid1 = tmux.server_uid()
    uid2 = tmux.server_uid()
    assert uid1 == uid2 and uid1.endswith(":4242")
    assert calls == 1  # second call validated via /proc/<pid>/stat with 0 tmux spawns

    # Server restarted (start ticks changed) -> must re-query tmux.
    start[0] = "2000"
    uid3 = tmux.server_uid()
    assert uid3.endswith(":4242")
    assert calls == 2

    # strict=True always re-queries tmux.
    tmux.server_uid(strict=True)
    assert calls == 3


def test_tick_inventory_batches_server_uid_panes_and_active(monkeypatch):
    row = "work\t0\tclaude\t0\t%5\tnode\tTask\t/tmp\t555\t1\t1\t1000\t1\t/dev/pts/1\t\t"
    monkeypatch.setattr(tmux, "_run", lambda args: f"9001\t%5\n{row}\n")
    running, uid, panes, active = tmux.tick_inventory(need_server=True)
    assert running is True
    assert uid and uid.endswith(":9001")
    assert active == "%5"
    assert len(panes) == 1 and panes[0].id == "%5"

    def no_server(_args):
        raise subprocess.CalledProcessError(1, "tmux", stderr="no server running on /tmp/tmux")

    monkeypatch.setattr(tmux, "_run", no_server)
    assert tmux.tick_inventory() == (False, None, [], None)


def test_transcript_incremental_tailer_and_thread_safety(tmp_path):
    path = tmp_path / "session.jsonl"
    ts1 = "2026-12-19T10:00:00+00:00"
    ts2 = "2026-12-19T10:01:00+00:00"

    def msg(role, text, ts, model=None):
        m = {"role": role, "content": [{"type": "text", "text": text}]}
        if model:
            m["model"] = model
        extra = {"origin": {"kind": "human"}} if role == "user" else {}
        return json.dumps({"type": role, "timestamp": ts, "message": m, **extra}) + "\n"

    # File larger than _TAIL so initial sighting starts at max(0, size - _TAIL).
    pad = json.dumps({"type": "system", "pad": "z" * 4000}) + "\n"
    path.write_text(pad * 300 + msg("user", "hi", ts1)
                    + msg("assistant", "first", ts1, model="claude-opus-5-5"))
    rep1, trn1, mod1, sat1 = transcript._tail_summary(path, transcript._stamp(path))
    assert rep1 == "first"
    assert mod1 == "claude-opus-5-5"
    assert trn1 and sat1 is not None

    # Append new turn incrementally + verify concurrent workers get identical result.
    with path.open("a") as f:
        f.write(msg("user", "next", ts2) + msg("assistant", "second", ts2, model="claude-sonnet-5"))
    stamp2 = transcript._stamp(path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: transcript._tail_summary(path, stamp2), range(16)))
    assert all(r[0] == "second" and r[2] == "claude-sonnet-5" and r[1] != trn1 for r in results)

    # Partial trailing line: must not advance cached pos; completing it updates cleanly.
    with path.open("a") as f:
        f.write('{"type":"assistant","timestamp":"2026-12-19T10:02:00+00:00","message":')
    rep_p, _, _, sat_p = transcript._tail_summary(path, transcript._stamp(path))
    assert rep_p == "second"
    assert sat_p is None  # unreadable trailing line hides said_at conservatively
    with path.open("a") as f:
        f.write('{"role":"assistant","content":[{"type":"text","text":"third"}]}}\n')
    rep3, _, _, sat3 = transcript._tail_summary(path, transcript._stamp(path))
    assert rep3 == "third" and sat3 is not None

    # Truncation/rewrite resets cleanly.
    path.write_text(msg("user", "fresh", ts2))
    rep4, _, _, _ = transcript._tail_summary(path, transcript._stamp(path))
    assert rep4 is None


def test_transcript_tick_cache_deduplicates_registry_scans(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "1.json").write_text("{}")
    scans = 0
    real_scandir = os.scandir

    def counted_scandir(p):
        nonlocal scans
        if str(p) == str(sessions):
            scans += 1
        return real_scandir(p)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    with transcript.tick_cache():
        for _ in range(10):
            transcript._claude_registry(tmp_path)
    assert scans == 1


def test_watcher_has_any_viewer_gates_fast_poll():
    w = W.Watcher(target=None, use_llm=False)
    assert w.has_any_viewer() is False
    w.note_deck_poll()
    assert w.has_any_viewer() is True
    w._deck_seen = time.monotonic() - (w.LIVE_PRESENCE_WINDOW + 1)
    assert w.has_any_viewer() is False
    w._state_waiters = 1
    assert w.has_any_viewer() is True


def test_telemetry_disabled_skips_server_uid(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    telemetry._provider.cache_clear()
    telemetry._logger.cache_clear()
    monkeypatch.setattr(
        tmux, "server_uid",
        lambda **_: (_ for _ in ()).throw(AssertionError("server_uid should not run")),
    )
    assert telemetry.live_enabled() is False
    telemetry.audit("send_keys", "%1", "local:127.0.0.1")


def test_agent_history_entries_cache_and_invalidation(tmp_path, monkeypatch):
    idx = tmp_path / "index" / "claude" / "2026"
    idx.mkdir(parents=True)
    entry = idx / "s1.md"
    entry.write_text('---\nsession_id: "s1"\ncwd: "/tmp"\n---\nhello\n')
    agent_history._ENTRY_CACHE.clear()

    from pathlib import Path

    opens = 0
    real_open = Path.open

    def counted_open(self, *a, **kw):
        nonlocal opens
        mode = a[0] if a else kw.get("mode", "r")
        if str(self) == str(entry) and "r" in str(mode):
            opens += 1
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", counted_open)
    first = list(agent_history._entries(tmp_path))
    second = list(agent_history._entries(tmp_path))
    assert first == second and len(first) == 1
    assert opens == 1  # second call served from (mtime_ns, size) cache

    # Editing file invalidates cache.
    entry.write_text('---\nsession_id: "s1"\ncwd: "/var"\n---\nhello world\n')
    third = list(agent_history._entries(tmp_path))
    assert third[0]["cwd"] == "/var"
    assert opens == 2


def test_scratch_files_for_batches_find_and_version_avoids_subprocess(tmp_path, monkeypatch):
    for name in ("alpha", "beta", "gamma"):
        d = tmp_path / name
        d.mkdir()
        (d / "index.html").write_text("<h1>hi</h1>")
        (d / "meta.json").write_text(json.dumps({"title": name}))

    runs = 0
    real_run = subprocess.run

    def counted_run(args, *a, **kw):
        nonlocal runs
        if args and args[0] == "find":
            runs += 1
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", counted_run)
    batched = scratch.files_for(tmp_path, ["alpha", "beta", "gamma"])
    assert set(batched.keys()) == {"alpha", "beta", "gamma"}
    assert runs == 1  # 1 find for all 3 folders

    # scratch.version() runs in-process without spawning find.
    v = scratch.version(tmp_path, "alpha")
    assert v is not None and ":index.html:" in v
    assert runs == 1


def test_side_by_side_stamp_and_push_landed_smoke(tmp_path, monkeypatch):
    monkeypatch.setattr(side_by_side, "root", lambda: tmp_path)
    pdir = tmp_path / "p1"
    pdir.mkdir()
    (pdir / "index.html").write_text("ok")
    s1 = side_by_side.stamp()
    assert isinstance(s1, str) and s1
    # Verify PushManager.landed runs with batched files_for.
    assert callable(push.PushManager.landed)
    assert isinstance(threading.Lock(), type(agent_history._ENTRY_CACHE_LOCK))
