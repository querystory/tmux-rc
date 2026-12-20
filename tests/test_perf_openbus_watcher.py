"""Regression tests for openbus watcher/tmux/transcript/server performance optimizations."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from openbus import agent_history, push, scratch, side_by_side, telemetry, tmux, transcript
from openbus import server as S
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
    tmux._server_uids.clear()
    tmux._server_uid_checks.clear()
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

    # Switching TMUXRC_TMUX_SOCKET must not return the previous server's cached identity.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "sock-a")
    monkeypatch.setattr(tmux, "_run", lambda _args: "1111\n")
    monkeypatch.setattr(tmux, "_tmux_proc_start", lambda pid: f"t-{pid}")
    uid_a = tmux.server_uid()
    assert uid_a.endswith(":1111")

    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "sock-b")
    monkeypatch.setattr(tmux, "_run", lambda _args: "2222\n")
    uid_b = tmux.server_uid()
    assert uid_b.endswith(":2222")
    assert uid_b == tmux.server_uid(strict=True)

    # prefix_key() reflects config reloads immediately without a stale TTL window.
    keys = iter(["prefix C-b\n", "prefix C-a\n"])
    monkeypatch.setattr(tmux, "_run", lambda _args: next(keys))
    assert tmux.prefix_key() == "C-b"
    assert tmux.prefix_key() == "C-a"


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

    # Same-inode overwrite with LONGER non-assistant content must not reuse deleted reply/model.
    ov = tmp_path / "overwrite.jsonl"
    ov.write_text(msg("assistant", "old-reply", ts1, model="claude-opus-5-5"))
    r_old, _, m_old, s_old = transcript._tail_summary(ov, transcript._stamp(ov))
    assert r_old == "old-reply" and m_old == "claude-opus-5-5" and s_old is not None
    # Open in r+ mode and truncate in place (keeps exact same inode) with longer system records.
    with ov.open("r+") as f:
        f.seek(0)
        f.truncate()
        f.write(pad * 3)
    r_new, t_new, m_new, s_new = transcript._tail_summary(ov, transcript._stamp(ov))
    assert (r_new, t_new, m_new, s_new) == (None, None, None, None)

    # Same-length in-place edit of a cached assistant record followed by an appended system
    # record must be detected by full-region SHA-256 verification.
    inplace = tmp_path / "inplace.jsonl"
    prefix_line = msg("assistant", "A" * 120 + "first-answer", ts1, model="claude-opus-5-5")
    inplace.write_text(prefix_line + pad)
    r_ip1, t_ip1, _, _ = transcript._tail_summary(inplace, transcript._stamp(inplace))
    assert r_ip1 == "A" * 120 + "first-answer"
    edited_line = msg("assistant", "A" * 120 + "other-answer", ts1, model="claude-opus-5-5")
    assert len(edited_line) == len(prefix_line)
    with inplace.open("r+") as f:
        f.seek(0)
        f.write(edited_line + pad + pad)
    r_ip2, t_ip2, _, _ = transcript._tail_summary(inplace, transcript._stamp(inplace))
    assert r_ip2 == "A" * 120 + "other-answer" and t_ip2 != t_ip1

    # Rewrite of the skipped boundary line at size - _TAIL (turning it into a pair of lines
    # ending in an assistant reply while keeping all bytes after it unchanged + appending)
    # must invalidate the continuity hash and match a cold read.
    bnd = tmp_path / "boundary.jsonl"
    big_pad = json.dumps({"type": "system", "pad": "p" * 4000}) + "\n"
    bnd.write_text(big_pad * 300)  # ~1.2 MiB > _TAIL
    orig_size = bnd.stat().st_size
    assert transcript._tail_summary(bnd, transcript._stamp(bnd)) == (None, None, None, None)
    # Find the line spanning `orig_size - _TAIL` and replace it with an equal-length pair
    # of lines ending in an assistant reply, then append one more system record.
    raw_bytes = bnd.read_bytes()
    cut = orig_size - transcript._TAIL
    line_start = raw_bytes.rfind(b"\n", 0, cut) + 1
    line_end = raw_bytes.find(b"\n", cut) + 1
    span_len = line_end - line_start
    injected = msg("assistant", "boundary-reply", ts2, model="claude-opus-5-5").encode()
    prefix_len = span_len - len(injected)
    assert prefix_len > 30
    first_half = (
        '{"type":"system","p":"' + "q" * (prefix_len - 25) + '"}\n'
    ).encode()
    assert len(first_half) + len(injected) == span_len
    with bnd.open("r+b") as f:
        f.seek(line_start)
        f.write(first_half + injected)
        f.seek(0, os.SEEK_END)
        f.write(b'{"type":"system","tail":1}\n')
    warm_bnd = transcript._tail_summary(bnd, transcript._stamp(bnd))
    transcript._tail_cache.pop(bnd, None)
    cold_bnd = transcript._tail_summary(bnd, transcript._stamp(bnd))
    assert warm_bnd == cold_bnd
    assert warm_bnd[0] == "boundary-reply" and warm_bnd[2] == "claude-opus-5-5"

    # Tail-window expiry: appending > _TAIL bytes of non-conversation records expires older
    # reply/turn/model/said_at so warm cache matches a cold read.
    exp = tmp_path / "expire.jsonl"
    exp.write_text(msg("assistant", "will-expire", ts1, model="claude-opus-5-5"))
    r_warm, t_warm, m_warm, s_warm = transcript._tail_summary(exp, transcript._stamp(exp))
    assert r_warm == "will-expire" and m_warm == "claude-opus-5-5" and t_warm and s_warm
    # Append in two steps (< _TAIL each, total > _TAIL) to exercise incremental expiry.
    half = pad * 150  # ~600 KiB each -> 2 appends = ~1.2 MiB > 1 MiB _TAIL
    with exp.open("a") as f:
        f.write(half)
    r_mid, _, _, _ = transcript._tail_summary(exp, transcript._stamp(exp))
    assert r_mid == "will-expire"
    with exp.open("a") as f:
        f.write(half)
    warm_after = transcript._tail_summary(exp, transcript._stamp(exp))
    transcript._tail_cache.pop(exp, None)
    cold_after = transcript._tail_summary(exp, transcript._stamp(exp))
    assert warm_after == cold_after == (None, None, None, None)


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
            time.sleep(0.02)  # hold scan briefly so concurrent workers collide on cold cache
        return real_scandir(p)

    monkeypatch.setattr(os, "scandir", counted_scandir)
    barrier = threading.Barrier(4)

    def worker(_):
        barrier.wait()
        return transcript._claude_registry(tmp_path)

    with transcript.tick_cache(), ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    assert scans == 1
    assert len(set(results)) == 1


def test_watcher_has_any_viewer_gates_fast_poll(monkeypatch):
    w = W.Watcher(target=None, use_llm=False)
    assert w.has_any_viewer() is False
    w.note_deck_poll()
    assert w.has_any_viewer() is True
    w._deck_seen = time.monotonic() - (w.LIVE_PRESENCE_WINDOW + 1)
    assert w.has_any_viewer() is False

    # Internal observers (side_by_side, worktrees) and bg=1 tabs call wait_for_state_change
    # with viewer=False and must NOT keep fast polling alive.
    async def exercise_waiters():
        w._state_version = 1
        bg_task = asyncio.create_task(w.wait_for_state_change(1, 5.0))
        await asyncio.sleep(0)
        assert w.has_any_viewer() is False

        fg_task = asyncio.create_task(w.wait_for_state_change(1, 5.0, viewer=True))
        await asyncio.sleep(0)
        assert w.has_any_viewer() is True

        fg_task.cancel()
        bg_task.cancel()
        for t in (fg_task, bg_task):
            try:
                await t
            except asyncio.CancelledError:
                pass
        assert w.has_any_viewer() is False

    asyncio.run(exercise_waiters())

    # Prepublish checks p.secret for both brand-new panes and previously shown panes
    # (so an existing pane that enters a password prompt as a second pane opens updates
    # immediately rather than carrying over secret=False).
    published: list[list[dict]] = []
    pane_specs = [
        ("s", "0", "w", "0", "%1", "sudo", "t", "/", "123", "/dev/pts/9"),
    ]
    secret_for = {"%1": False, "%2": False}
    monkeypatch.setattr(tmux, "server_running", lambda: True)
    monkeypatch.setattr(
        tmux, "list_panes",
        lambda: [tmux.Pane(*sp[:8], pid=sp[8], tty=sp[9]) for sp in pane_specs],
    )
    monkeypatch.setattr(tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(tmux, "_password_prompt", lambda pid_id, tty, pid: secret_for[pid_id])
    monkeypatch.setattr(tmux, "capture_pane_for_tick", lambda p: "Password:")
    orig_pub = w._publish_states

    def capture_pub(states, **kw):
        published.append([dict(s) for s in states])
        return orig_pub(states, **kw)

    monkeypatch.setattr(w, "_publish_states", capture_pub)
    w._tick()
    assert published and published[0][0]["secret"] is False

    # Now %1 enters a password prompt at the same moment %2 opens -> prepublish refreshes %1.
    published.clear()
    secret_for["%1"] = True
    pane_specs.append(("s", "0", "w", "1", "%2", "bash", "t", "/", "124", "/dev/pts/10"))
    w._tick()
    assert published and published[0][0]["pane_id"] == "%1" and published[0][0]["secret"] is True


def test_demo_watcher_and_idle_peer_viewer_propagation(monkeypatch):
    import sys

    import httpx

    from openbus import peers

    # Run DemoWatcher /api/state + /api/state?v=1 in an isolated subprocess using
    # demo_server.install() so tmux is completely unplugged and pytest env stays clean.
    script = (
        "from fastapi.testclient import TestClient\n"
        "from scripts import demo_server\n"
        "import openbus.server as S\n"
        "demo_server.install()\n"
        "S.STATE_HOLD_SECONDS = 0.05\n"
        "S.app.state.watcher, S.app.state.push = demo_server.DemoWatcher(), None\n"
        "S.app.state.fleet = S.app.state.worktrees = None\n"
        "c = TestClient(S.app)\n"
        "r1 = c.get('/api/state')\n"
        "assert r1.status_code == 200, r1.text\n"
        "v = r1.json()['version']\n"
        "r2 = c.get(f'/api/state?v={v}')\n"
        "assert r2.status_code == 200 and r2.json()['version'] == v, r2.text\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout

    # Idle hub + peer: Fleet._follow sends bg=1 when hub has no viewer (keeping peer idle),
    # and BOTH live_frame() AND get_state() wake an in-flight bg=1 peer hold immediately.
    monkeypatch.setattr(S.app.state, "push", None, raising=False)
    monkeypatch.setattr(S.app.state, "worktrees", None, raising=False)
    monkeypatch.setattr(tmux, "prefix_key", lambda: "C-b")
    monkeypatch.setattr(tmux, "capture_live", lambda _pid: ("hi", 0, "0:1"))
    monkeypatch.setattr(S.fit, "alternate", lambda _pid: False)
    monkeypatch.setattr(side_by_side, "stamp", lambda: "s")
    for trigger in ("live", "deck"):
        hub_w = W.Watcher(target=None, use_llm=False)
        peer_w = W.Watcher(target=None, use_llm=False)
        seen_bg: list[str | None] = []

        async def exercise_peer(kind=trigger, hw=hub_w, pw=peer_w, log=seen_bg):
            bg_in_flight = asyncio.Event()
            never = asyncio.Event()

            class BlockingTransport(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    bg = request.url.params.get("bg")
                    log.append(bg)
                    if not bg:
                        pw.note_deck_poll()
                    if len(log) == 1:
                        assert pw.has_any_viewer() is False
                        return httpx.Response(200, json={"version": 1, "panes": []})
                    if len(log) == 2:
                        assert bg == "1"
                        bg_in_flight.set()
                        await never.wait()
                    if len(log) == 3:
                        assert bg is None and pw.has_any_viewer() is True
                        return httpx.Response(200, json={"version": 2, "panes": []})
                    await never.wait()

            peer = peers.Peer(name="lab", url="http://lab.test", iap=False)
            fleet = peers.Fleet([peer], has_viewer=hw.has_any_viewer)
            await fleet.client.aclose()
            fleet.client = httpx.AsyncClient(transport=BlockingTransport())
            monkeypatch.setitem(S.app.state._state, "watcher", hw)
            monkeypatch.setitem(S.app.state._state, "fleet", fleet)
            follow_task = asyncio.create_task(fleet._follow(peer))
            try:
                await asyncio.wait_for(bg_in_flight.wait(), timeout=2.0)
                if kind == "live":
                    await S.live_frame("%1", request=None, frame="", session="s1")
                else:
                    await S.get_state()
                deadline = time.monotonic() + 2.0
                while len(log) < 3 or (peer.state or {}).get("version") != 2:
                    assert time.monotonic() < deadline, f"{kind} did not wake peer: {log}"
                    await asyncio.sleep(0.01)
            finally:
                follow_task.cancel()
                try:
                    await follow_task
                except asyncio.CancelledError:
                    pass
                await fleet.close()

        asyncio.run(exercise_peer())
        assert seen_bg[:3] == ["1", "1", None], f"{trigger}: {seen_bg}"


def test_telemetry_disabled_skips_server_uid(monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    telemetry._provider.cache_clear()
    telemetry._logger.cache_clear()
    calls: list[dict] = []
    monkeypatch.setattr(tmux, "server_uid", lambda **kw: calls.append(kw) or "b:1")
    assert telemetry.live_enabled() is False
    telemetry.audit("send_keys", "%1", "local:127.0.0.1")
    assert calls == []

    # With a 1-worker default executor and _LIVE_TELEMETRY_POOL completely blocked by prior
    # jobs, live_frame() still returns immediately BEFORE releasing the telemetry workers,
    # and _queue_live_round() never invokes telemetry._provider() on the event loop.
    both_blocked = threading.Barrier(3)  # 2 telemetry workers + test coroutine wait
    release = threading.Event()
    provider_on_loop: list[int] = []
    loop_tid: list[int] = []

    def blocked_emit(*a, **kw):
        try:
            both_blocked.wait(timeout=2.0)
        except threading.BrokenBarrierError:
            pass
        release.wait(timeout=5.0)

    def guarded_provider():
        if loop_tid and threading.get_ident() == loop_tid[0]:
            provider_on_loop.append(1)

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4317")
    telemetry._provider.cache_clear()
    telemetry._logger.cache_clear()
    monkeypatch.setattr(telemetry, "_provider", guarded_provider)
    monkeypatch.setattr(S, "_emit_live_round", blocked_emit)
    monkeypatch.setattr(tmux, "capture_live", lambda _pid: ("hello", 0, "0:1"))
    monkeypatch.setattr(S.fit, "alternate", lambda _pid: False)
    monkeypatch.setattr(
        S.app.state, "watcher", W.Watcher(target=None, use_llm=False), raising=False,
    )

    async def check_live_frame_isolated_from_blocked_telemetry():
        loop = asyncio.get_running_loop()
        loop_tid.append(threading.get_ident())
        single_default = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(single_default)
        try:
            # Saturate both workers of _LIVE_TELEMETRY_POOL and wait until both are blocked.
            S._queue_live_round(None, "%0", "s0", 0.1, changed=True, raw_bytes=1)
            S._queue_live_round(None, "%0", "s0", 0.1, changed=True, raw_bytes=1)
            await asyncio.to_thread(both_blocked.wait, 2.0)

            # Now invoke live_frame() while telemetry pool is 100% blocked: it MUST complete
            # immediately using the 1-worker default executor BEFORE release.set().
            t0 = time.monotonic()
            resp = await S.live_frame("%1", request=None, frame="", session="s1")
            elapsed = time.monotonic() - t0
            assert resp["text"] == "hello"
            assert elapsed < 0.5
            assert provider_on_loop == []
        finally:
            release.set()
            if S._LIVE_TELEMETRY_TASKS:
                await asyncio.gather(*list(S._LIVE_TELEMETRY_TASKS), return_exceptions=True)
            single_default.shutdown(wait=True)
            telemetry._logger.cache_clear()

    asyncio.run(check_live_frame_isolated_from_blocked_telemetry())


def test_agent_history_entries_cache_and_invalidation(tmp_path, monkeypatch):
    # First-level symlink (index/claude -> external storage) must be traversed while nested
    # directory symlinks must not be recursed into.
    external = tmp_path / "ext_claude" / "2026"
    external.mkdir(parents=True)
    entry = external / "s1.md"
    entry.write_text('---\nsession_id: "s1"\ncwd: "/tmp"\n---\nhello\n')
    nested_target = tmp_path / "nested_loop"
    nested_target.mkdir()
    (nested_target / "hidden.md").write_text('---\nsession_id: "hidden"\n---\n')
    (external / "nested_link").symlink_to(nested_target)

    idx_root = tmp_path / "index"
    idx_root.mkdir()
    (idx_root / "claude").symlink_to(tmp_path / "ext_claude")
    agent_history._ENTRY_CACHE.clear()

    from pathlib import Path

    opens = 0
    real_open = Path.open

    def counted_open(self, *a, **kw):
        nonlocal opens
        mode = a[0] if a else kw.get("mode", "r")
        if str(self).endswith("s1.md") and "r" in str(mode):
            opens += 1
        return real_open(self, *a, **kw)

    monkeypatch.setattr(Path, "open", counted_open)
    first = list(agent_history._entries(tmp_path))
    second = list(agent_history._entries(tmp_path))
    assert first == second and len(first) == 1
    assert first[0]["session_id"] == "s1"  # nested_link/hidden.md skipped, first-level link seen
    assert opens == 1  # second call served from cache

    # Equal-length replacement preserving mtime_ns (different inode/ctime) invalidates cache.
    st_orig = entry.stat()
    replacement = external / "s1.md.new"
    replacement.write_text('---\nsession_id: "s1"\ncwd: "/var"\n---\nhello\n')
    assert replacement.stat().st_size == st_orig.st_size
    os.utime(replacement, ns=(st_orig.st_atime_ns, st_orig.st_mtime_ns))
    replacement.replace(entry)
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

    # Large galleries split into bounded batches so ARG_MAX is never exceeded.
    monkeypatch.setattr(scratch, "_FIND_BATCH_MAX", 2)
    runs = 0
    split = scratch.files_for(tmp_path, ["alpha", "beta", "gamma"])
    assert set(split.keys()) == {"alpha", "beta", "gamma"}
    assert runs == 2

    # scratch.version() runs in-process without spawning find.
    v = scratch.version(tmp_path, "alpha")
    assert v is not None and ":index.html:" in v
    assert runs == 2


def test_side_by_side_stamp_and_push_landed(tmp_path, monkeypatch):
    sbs_root = tmp_path / "sbs"
    sbs_root.mkdir()
    scratch_root = tmp_path / "scratch"
    scratch_root.mkdir()
    monkeypatch.setattr(side_by_side, "root", lambda: sbs_root)
    monkeypatch.setenv("TMUXRC_SCRATCH_DIR", str(scratch_root))

    # Register a run owning scratch page "run-1-a" and verify child-file changes move stamp().
    (sbs_root / "runs.json").write_text(json.dumps([{
        "id": "r1",
        "entries": [{"branch": "run-1/a", "worktree": str(sbs_root / "r1-1-claude")}],
    }]))
    pdir = scratch_root / "run-1-a"
    pdir.mkdir()
    page = pdir / "index.html"
    page.write_text("<h1>v1</h1>")
    s1 = side_by_side.stamp()
    time.sleep(0.01)
    page.write_text("<h1>v2 longer</h1>")
    s2 = side_by_side.stamp()
    assert s1 != s2

    # Drive PushManager.landed() across multiple folders: verifies 1 batched find, page
    # detection, and retry of folders when a find batch fails with OSError.
    for name in ("p1", "p2"):
        d = scratch_root / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"title": name, "created": "2026-12-19T18:00:00Z"}))
    class FakeSender:
        def __init__(self):
            self.sent: list[dict] = []

        def send(self, payload: dict) -> bool:
            self.sent.append(payload)
            return True

    sender = FakeSender()
    mgr = push.PushManager(
        W.Watcher(target=None, use_llm=False),
        store=push.PushStore(tmp_path / "subs.json"),
        sender=sender,
        scratch=scratch_root,
    )

    # Simulate first tick failing with OSError: failed folders must stay eligible for retry.
    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess, "run",
        lambda args, *a, **kw: (_ for _ in ()).throw(OSError("E2BIG"))
        if args and args[0] == "find" else real_run(args, *a, **kw),
    )
    mgr.landed()
    assert "p1" not in mgr._mtimes and "p2" not in mgr._mtimes

    # Second tick succeeds in 1 find (both folders start as pending since index.html is missing).
    find_calls = 0

    def counted_run(args, *a, **kw):
        nonlocal find_calls
        if args and args[0] == "find":
            find_calls += 1
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", counted_run)
    mgr.landed()
    assert find_calls == 1
    assert any(k[0] == "p1" for k in mgr._waiting) and any(k[0] == "p2" for k in mgr._waiting)

    # Landing both index.html files triggers batched detection and Ready notifications.
    (scratch_root / "p1" / "index.html").write_text("<h1>p1</h1>")
    (scratch_root / "p2" / "index.html").write_text("<h1>p2</h1>")
    find_calls = 0
    mgr.landed()
    assert find_calls == 1
    assert len(sender.sent) == 2
    assert {s["title"] for s in sender.sent} == {"Ready: p1", "Ready: p2"}

    # Nonzero exit with one broken folder (even with an apostrophe in its name) binary-splits
    # to scan healthy folders cleanly while isolating only the broken folder(s); startup
    # suppression checks the page file's own mtime so adding a thumbnail/unrelated file does
    # not cause a duplicate Ready push, while a page that lands after startup DOES announce.
    from datetime import UTC, datetime

    scratch2 = tmp_path / "scratch2"
    scratch2.mkdir()
    recent_iso = datetime.now(UTC).isoformat()
    # "healthy": readable at startup -> scanned immediately even when sibling fails.
    # "already-done": complete at startup, fails startup scan, gets a thumb/unrelated file
    #                 before retry -> page mtime <= startup_wall -> MUST NOT notify.
    # "folder's name": pending (meta.json only) at startup, fails startup scan, index.html
    #                  lands after startup -> page mtime > startup_wall -> MUST notify.
    d_ok = scratch2 / "healthy"
    d_ok.mkdir()
    (d_ok / "index.html").write_text("<h1>ok</h1>")
    (d_ok / "meta.json").write_text(json.dumps({"title": "ok", "created": recent_iso}))

    d_done = scratch2 / "already-done"
    d_done.mkdir()
    (d_done / "index.html").write_text("<h1>done</h1>")
    (d_done / "meta.json").write_text(json.dumps({"title": "done", "created": recent_iso}))

    d_pend = scratch2 / "folder's name"
    d_pend.mkdir()
    (d_pend / "meta.json").write_text(json.dumps({"title": "landed", "created": recent_iso}))

    sender2 = FakeSender()
    settled_items: list[dict] = []
    mgr2 = push.PushManager(
        W.Watcher(target=None, use_llm=False),
        store=push.PushStore(tmp_path / "subs2.json"),
        sender=sender2,
        scratch=scratch2,
        settled=settled_items.append,
    )
    # Also test a prebuilt index.html with an older preserved mtime moved into an
    # unreadable-at-startup folder (simulating _has_index returning None): rename bumps ctime.
    d_moved = scratch2 / "moved-in"
    d_moved.mkdir()
    (d_moved / "meta.json").write_text(json.dumps({"title": "moved", "created": recent_iso}))
    prebuilt = tmp_path / "prebuilt.html"
    prebuilt.write_text("<h1>moved</h1>")
    old_ts = time.time() - 120
    os.utime(prebuilt, (old_ts, old_ts))

    failing_dirs = {str(d_done), str(d_pend), str(d_moved)}
    orig_has_index = push._has_index
    monkeypatch.setattr(
        push, "_has_index",
        lambda folder: None if folder == d_moved else orig_has_index(folder),
    )

    def partial_find(args, *a, **kw):
        if args and args[0] == "find" and any(p in failing_dirs for p in args[1:]):
            return subprocess.CompletedProcess(args, 1, b"", b"find: Permission denied\n")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", partial_find)
    mgr2.landed()
    # Binary split isolated only failing dirs; "healthy" was actually read & settled on tick 1.
    assert "healthy" in {i["name"] for i in settled_items}
    assert "already-done" not in mgr2._mtimes and "folder's name" not in mgr2._mtimes
    assert "already-done" in mgr2._startup_pending and "folder's name" in mgr2._startup_pending
    assert sender2.sent == []

    # Before retry: an unrelated file + thumbnail are added to "already-done", "folder's name"
    # writes a new index.html, and "moved-in" renames a prebuilt index.html with old mtime.
    time.sleep(0.02)
    (d_done / "thumb.webp").write_bytes(b"img")
    (d_done / "notes.txt").write_text("extra")
    (d_pend / "index.html").write_text("<h1>landed</h1>")
    prebuilt.replace(d_moved / "index.html")

    # Retry succeeds: "already-done" stays suppressed; both newly landed and renamed-in
    # pages announce Ready.
    monkeypatch.setattr(subprocess, "run", real_run)
    mgr2.landed()
    assert "already-done" in mgr2._mtimes and "folder's name" in mgr2._mtimes
    assert not mgr2._startup_pending
    assert {s["title"] for s in sender2.sent} == {"Ready: landed", "Ready: moved"}
