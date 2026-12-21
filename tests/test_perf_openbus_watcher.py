"""Regression tests for openbus watcher/tmux/transcript/server performance optimizations."""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
import subprocess
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

from openbus import agent_history, scratch, side_by_side, telemetry, tmux, transcript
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
    monkeypatch.setattr(tmux, "_boot_id", lambda *, strict=False: "boot-1")
    monkeypatch.setattr(tmux, "_run", lambda args: f"9001\t%5\n{row}\n")
    running, uid, panes, active = tmux.tick_inventory(need_server=True)
    assert running is True
    assert uid == "boot-1:9001"
    assert active == "%5"
    assert len(panes) == 1 and panes[0].id == "%5"

    # Missing boot_id (e.g. macOS): need_server=True returns uid=None cleanly.
    monkeypatch.setattr(
        tmux, "_boot_id",
        lambda *, strict=False: (_ for _ in ()).throw(OSError("no boot_id"))
        if strict else "nobootid",
    )
    running_no_boot, uid_no_boot, panes_no_boot, _ = tmux.tick_inventory(need_server=True)
    assert running_no_boot is True and uid_no_boot is None and len(panes_no_boot) == 1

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

    # Truncation/rewrite resets cleanly; non-string or explicit null "type" is handled
    # safely as unreadable evidence rather than raising TypeError or preserving old said_at.
    for bad_type in (["not", "a", "string"], None):
        path.write_text(msg("user", "fresh", ts2))
        rep4, _, _, sat4 = transcript._tail_summary(path, transcript._stamp(path))
        assert rep4 is None and sat4 is not None
        with path.open("a") as f:
            f.write(json.dumps({"type": bad_type, "timestamp": ts2}) + "\n")
        rep_bad, _, _, sat_bad = transcript._tail_summary(path, transcript._stamp(path))
        assert rep_bad is None and sat_bad is None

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
        results = [f.result() for f in
                   [pool.submit(contextvars.copy_context().run, worker, i) for i in range(4)]]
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
            S._queue_live_round(None, "%0", "s0", 0.1, changed=True, raw_bytes=1, pane_uid="b:1:%0")
            S._queue_live_round(None, "%0", "s0", 0.1, changed=True, raw_bytes=1, pane_uid="b:1:%0")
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


def test_scratch_version_avoids_subprocess(tmp_path, monkeypatch):
    d = tmp_path / "alpha"
    d.mkdir()
    (d / "index.html").write_text("<h1>hi</h1>")
    (d / "meta.json").write_text(json.dumps({"title": "alpha"}))

    runs = 0
    real_run = subprocess.run

    def counted_run(args, *a, **kw):
        nonlocal runs
        if args and args[0] == "find":
            runs += 1
        return real_run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", counted_run)
    # scratch.version() runs in-process without spawning find.
    v = scratch.version(tmp_path, "alpha")
    assert v is not None and ":index.html:" in v
    assert runs == 0


def test_side_by_side_stamp_tracks_child_file_changes(tmp_path, monkeypatch):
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


def test_live_round_snapshots_pane_identity_before_telemetry_pool_runs(monkeypatch):
    """A backed-up telemetry pool must still attribute completed frames to the server
    and pane identity active when the frame completed, even if tmux restarts before emit."""
    both_blocked = threading.Barrier(3)
    release = threading.Event()
    emitted: list[dict] = []
    current_uid = ["boot1:100"]

    w = W.Watcher(target=None, use_llm=False)
    w._tool["%1"] = ("claude", "2026-01-01")
    w._state["%1"] = {"pane_id": "%1", "label": "old-label"}

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4317")
    telemetry._provider.cache_clear()
    telemetry._logger.cache_clear()
    monkeypatch.setattr(telemetry, "live_enabled", lambda: True)
    monkeypatch.setattr(telemetry, "emit_live", lambda **kw: emitted.append(kw))
    monkeypatch.setattr(tmux, "server_uid", lambda **_kw: current_uid[0])
    monkeypatch.setattr(tmux, "capture_live", lambda _pid: ("frame-1", 0, "0:1"))
    monkeypatch.setattr(S.fit, "alternate", lambda _pid: False)
    monkeypatch.setattr(S.app.state, "watcher", w, raising=False)

    real_emit_round = S._emit_live_round

    def maybe_block(*a, **kw):
        if a[0] == "s0":
            try:
                both_blocked.wait(timeout=2.0)
            except threading.BrokenBarrierError:
                pass
            release.wait(timeout=5.0)
            return
        real_emit_round(*a, **kw)

    monkeypatch.setattr(S, "_emit_live_round", maybe_block)

    async def scenario():
        try:
            S._queue_live_round(None, "%0", "s0", 0.1, changed=True, raw_bytes=1, pane_uid="b:1:%0")
            S._queue_live_round(None, "%0", "s0", 0.1, changed=True, raw_bytes=1, pane_uid="b:1:%0")
            await asyncio.to_thread(both_blocked.wait, 2.0)

            await S.live_frame("%1", request=None, frame="", session="s1")

            # Simulate tmux server restart and pane reuse while the telemetry job is queued.
            current_uid[0] = "boot1:200"
            w._tool["%1"] = ("codex", "2026-01-02")
            w._state["%1"] = {"pane_id": "%1", "label": "new-label"}
        finally:
            release.set()
            if S._LIVE_TELEMETRY_TASKS:
                await asyncio.gather(*list(S._LIVE_TELEMETRY_TASKS), return_exceptions=True)

    asyncio.run(scenario())
    assert len(emitted) == 1
    assert emitted[0]["pane_uid"] == "boot1:100:%1"
    assert emitted[0]["pane_label"] == "old-label"
    assert emitted[0]["tool"] == "claude"


def test_live_round_never_waits_on_tmux_and_keeps_unknown_tool(monkeypatch):
    """A cold server-identity cache drops the round's telemetry instead of asking tmux
    after the frame is ready, and a pane not yet classified stays tool=None even if an
    agent takes it over before the queued job runs."""
    emitted: list[dict] = []
    tmux_calls: list[list[str]] = []
    w = W.Watcher(target=None, use_llm=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4317")
    monkeypatch.setattr(telemetry, "live_enabled", lambda: True)
    monkeypatch.setattr(telemetry, "emit_live", lambda **kw: emitted.append(kw))
    monkeypatch.setattr(tmux, "_server_uid", None)  # the real lookup, cache cleared
    monkeypatch.setattr(tmux, "_run", lambda args, *a, **kw: tmux_calls.append(args) or "1")
    monkeypatch.setattr(tmux, "capture_live", lambda _pid: ("frame-1", 0, "0:1"))
    monkeypatch.setattr(S.fit, "alternate", lambda _pid: False)
    monkeypatch.setattr(S.app.state, "watcher", w, raising=False)
    gate = threading.Event()
    real_emit = S._emit_live_round
    monkeypatch.setattr(S, "_emit_live_round",
                        lambda *a, **kw: gate.wait(5) and real_emit(*a, **kw))

    async def scenario():
        await S.live_frame("%1", request=None, frame="", session="s1")
        assert not S._LIVE_TELEMETRY_TASKS  # cold cache: nothing queued
        assert tmux_calls == []  # and tmux never asked
        monkeypatch.setattr(tmux, "server_uid", lambda **_kw: "boot1:100")
        await S.live_frame("%1", request=None, frame="", session="s1")
        w._tool["%1"] = ("codex", "2026-01-02")
        gate.set()
        await asyncio.gather(*list(S._LIVE_TELEMETRY_TASKS), return_exceptions=True)

    asyncio.run(scenario())
    assert len(emitted) == 1
    assert emitted[0]["pane_uid"] == "boot1:100:%1"
    assert emitted[0]["tool"] is None


def test_tick_cache_reaches_only_the_ticks_workers(monkeypatch, tmp_path):
    """Two panes read concurrently in one watcher tick share one Claude registry scan; an
    independent reparse running meanwhile (a worker started outside the tick) reads
    fresh. tmux is stubbed throughout: the tick never reaches a real server."""
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "1.json").write_text("{}")
    scans: list = []
    fresh: list = []
    real_scandir = os.scandir

    def counted_scandir(p):
        if str(p) == str(sessions):
            scans.append(p)
            time.sleep(0.02)  # both workers arrive while the first scan runs
        return real_scandir(p)

    both = threading.Barrier(2)
    panes = [tmux.Pane("s", "0", "w", str(i), f"%{i}", "sh", "t", "/tmp", pid=str(i + 1))
             for i in range(2)]
    with ThreadPoolExecutor(max_workers=1) as other:
        other.submit(lambda: None).result()  # started before the tick: inherits nothing

        def tick_pane(_self, _p):
            both.wait(timeout=5)
            transcript._claude_registry(tmp_path)
            fresh.append(other.submit(transcript._tick_state.get).result())

        w = W.Watcher(target=None, use_llm=False)
        w.history = None
        warm = threading.Barrier(2)  # start both pane workers before the tick, inheriting nothing
        list(w._pool.map(lambda _: warm.wait(timeout=5), range(2)))
        monkeypatch.setattr(os, "scandir", counted_scandir)
        monkeypatch.setattr(tmux, "_run", lambda *_a, **_kw: "")  # no real tmux, ever
        monkeypatch.setattr(tmux, "can_batch_tick", lambda: False)
        monkeypatch.setattr(tmux, "server_running", lambda: True)
        monkeypatch.setattr(tmux, "list_panes", lambda: panes)
        monkeypatch.setattr(W.fit, "release_attached", lambda _rows: None)
        monkeypatch.setattr(W, "live_configured", lambda: False)
        monkeypatch.setattr(W.Watcher, "_tick_pane", tick_pane)
        w._tick()
    assert len(scans) == 1
    assert fresh == [None, None]


def test_live_hold_excludes_the_auto_fit_query(monkeypatch):
    """A round's telemetry (its hold, and the pane identity read when it is queued) is
    taken at frame capture: a slow Auto fit query after it is not viewing time, and a
    tmux restart during it cannot change whose frame it was."""
    clock = [100.0]
    held: list = []

    def advance(dt, *, value):
        clock[0] += dt
        return value

    monkeypatch.setattr(S, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(tmux, "capture_live", lambda _p: advance(0.125, value=("f", 0, "0:1")))
    monkeypatch.setattr(S.fit, "alternate",
                        lambda _p: held.append("fit") or advance(8.0, value=False))
    monkeypatch.setattr(S, "_queue_live_round",
                        lambda _r, _p, _s, hold, *_a, **_kw: held.append(hold))
    monkeypatch.setattr(S, "_note_live_poll", lambda _p: None)
    asyncio.run(S.live_frame("%1", request=None, frame="", session="s1"))
    assert held == [0.125, "fit"]


def test_inventory_without_boot_id_still_caches_live_identity(monkeypatch):
    """With no /proc boot id (macOS), the inventory returns no strict uid for history but
    still refreshes the cached identity the live frame path reads."""
    def boot_id(*, strict=False):
        if strict:
            raise OSError
        return "nobootid"

    runs: list = []
    pid = os.getpid()  # a live pid, checked by kill(pid, 0) as on macOS
    monkeypatch.setattr(tmux, "_server_uid", None)
    monkeypatch.setattr(tmux, "_boot_id", boot_id)
    monkeypatch.setattr(tmux, "_tmux_proc_start", lambda _pid: None)  # no /proc
    monkeypatch.setattr(tmux.sys, "platform", "darwin")
    monkeypatch.setattr(tmux, "_run", lambda *a, **_kw: runs.append(a) or f"{pid}\t%1\n")
    running, uid, _panes, active = tmux.tick_inventory()
    assert (running, uid, active) == (True, None, "%1")
    assert tmux.server_uid(cached_only=True) == f"nobootid:{pid}"
    assert len(runs) == 1  # the inventory alone: the live lookup asked tmux nothing


def _targeted_tick_uid_runs(monkeypatch, *, history=None, boot=True, live=True,
                            fail=None) -> int:
    """tmux identity commands one single-pane tick runs, through the real lookup."""
    runs: list = []
    looked: list = []

    def boot_id(*, strict=False):
        if strict and not boot:
            raise OSError
        return "boot1" if boot else "nobootid"

    def run(args, *_a, **_kw):
        runs.append(args)
        if fail:
            raise fail
        return "123"

    w = W.Watcher(target="%1", use_llm=False)
    w.history = history
    monkeypatch.setattr(tmux, "_server_uid", None)
    monkeypatch.setattr(tmux, "_boot_id", boot_id)
    monkeypatch.setattr(tmux, "_run", run)
    monkeypatch.setattr(W, "live_configured", lambda: live)
    monkeypatch.setattr(tmux, "server_running", lambda: True)
    monkeypatch.setattr(tmux, "find_pane", lambda t: looked.append(t))
    w._tick()
    assert looked == ["%1"]  # pane collection goes on whatever the lookup did
    return len(runs)


def test_targeted_tick_identity_commands(monkeypatch):
    """Single-pane ticks keep the live frame path's identity cached without history or
    without a boot id, spawn nothing for it with telemetry off, and never repeat a strict
    tmux call that failed (a timeout, or a failed launch)."""
    timeout = subprocess.CalledProcessError(124, ["tmux"])
    assert _targeted_tick_uid_runs(monkeypatch) == 1
    assert _targeted_tick_uid_runs(monkeypatch, live=False) == 0
    assert _targeted_tick_uid_runs(monkeypatch, history=object(), boot=False) == 1
    assert _targeted_tick_uid_runs(monkeypatch, history=object(), boot=False, live=False) == 0
    assert _targeted_tick_uid_runs(monkeypatch, history=object(), fail=timeout) == 1
    assert _targeted_tick_uid_runs(monkeypatch, history=object(), fail=BlockingIOError()) == 1


def test_pane_state_preserves_codex_turn_live_alongside_claude(tmp_path, monkeypatch):
    """When a suspended Claude session and a foreground Codex rollout both exist in a
    pane, pane_state() must still return Codex's independent turn_live() signal."""
    claude_file = tmp_path / "claude.jsonl"
    claude_file.write_text(json.dumps({
        "type": "assistant",
        "timestamp": "2026-04-12T10:00:00Z",
        "message": {"model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "Hi"}]},
    }) + "\n")
    codex_file = tmp_path / "codex.jsonl"
    codex_file.write_text(json.dumps({
        "type": "event_msg",
        "payload": {"type": "task_started"},
    }) + "\n")
    pane = tmux.Pane("s", "0", "w", "0", "%9", "codex", "t", "/tmp", pid="123")
    monkeypatch.setattr(transcript, "_claude_file", lambda _p: claude_file)
    monkeypatch.setattr(transcript, "_codex_file", lambda _p, _t: codex_file)

    rep, live, trn, mod = transcript.pane_state(pane, "screen")
    assert rep == "Hi"
    assert live is True
    assert trn is not None
    assert mod == "Sonnet 4.6"


def test_idle_watcher_wakes_fast_check_on_viewer_arrival_without_full_tick(monkeypatch):
    """Arriving during an idle sleep enables fast focus polling immediately without
    forcing a full _tick()."""
    w = W.Watcher(target=None, use_llm=False)
    ticks = 0
    fast_checks = 0
    tick_done = asyncio.Event()
    fast_done = asyncio.Event()

    def fake_tick():
        nonlocal ticks
        ticks += 1
        w._evloop.call_soon_threadsafe(tick_done.set)

    def fake_fast():
        nonlocal fast_checks
        fast_checks += 1
        w._evloop.call_soon_threadsafe(fast_done.set)

    monkeypatch.setattr(W, "POLL_SECONDS", 5.0)
    monkeypatch.setattr(W, "FAST_POLL", 0.05)
    monkeypatch.setattr(w, "_tick", fake_tick)
    monkeypatch.setattr(w, "_check_active_fast", fake_fast)

    async def scenario():
        w._evloop = asyncio.get_running_loop()
        task = asyncio.create_task(w._loop())
        try:
            await asyncio.wait_for(tick_done.wait(), timeout=2.0)
            await asyncio.sleep(0.05)
            assert ticks == 1
            assert fast_checks == 0

            t0 = time.monotonic()
            w.note_deck_poll()
            await asyncio.wait_for(fast_done.wait(), timeout=1.0)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.5
            assert ticks == 1  # no forced full tick
            assert fast_checks >= 1
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
