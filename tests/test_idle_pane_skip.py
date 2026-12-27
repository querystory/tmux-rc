"""Skip capture_pane on silent panes using #{window_activity} + geometry/mode/tty guards."""

import os
import shutil
import subprocess
import time

import pytest

import openbus.watcher as W
from openbus import fit, tmux
from openbus.watcher import Watcher


def _pane(
    pane_id="%1",
    *,
    activity="100",
    width="80",
    height="24",
    in_mode="0",
    dead="0",
    tty="/dev/pts/9",
    pid="500",
    title="Task",
    window_name="work",
):
    return tmux.Pane(
        session="work",
        window_index="0",
        window_name=window_name,
        pane_index="0",
        id=pane_id,
        current_command="node",
        title=title,
        cwd="/home/u/proj",
        pid=pid,
        window_active="1",
        pane_active="1",
        window_activity=activity,
        session_attached="0",
        tty=tty,
        width=width,
        height=height,
        in_mode=in_mode,
        dead=dead,
    )


def _harness(monkeypatch, frame_holder, *, clock=None, quiet=None, secret=None):
    """Watcher with mocked capture_pane, classify, clock, quiet_reader, and _password_prompt."""
    now = clock if clock is not None else [105.0]
    quiet_val = quiet if quiet is not None else [True]
    secret_val = secret if secret is not None else [False]
    counts = {"capture": 0, "parse": 0, "quiet": 0, "password_check": 0}

    def fake_capture(pid, mark_dim=False, **_kw):
        counts["capture"] += 1
        return frame_holder[0]

    def fake_classify(pane, text, **_kw):
        counts["parse"] += 1
        return {
            "pane_id": pane.id,
            "activity": "idle",
            "events": [],
            "label": pane.label,
            "tool": "claude",
        }

    def fake_quiet(tty, pid):
        if not tty or not pid:
            return None
        counts["quiet"] += 1
        return quiet_val[0]

    def fake_password_prompt(pane_id, tty, pid, *, quiet=None):
        counts["password_check"] += 1
        if isinstance(secret_val[0], BaseException):
            raise secret_val[0]
        return bool(secret_val[0])

    monkeypatch.setattr(W.time, "time", lambda: now[0])
    monkeypatch.setattr(W.tmux, "capture_pane", fake_capture)
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"srv:1:{pane.id}")
    monkeypatch.setattr(W.tmux, "quiet_reader", fake_quiet)
    monkeypatch.setattr(W.tmux, "_password_prompt", fake_password_prompt)
    monkeypatch.setattr(W, "classify", fake_classify)
    monkeypatch.setattr(fit, "_resized", {})
    w = Watcher(target=None, use_llm=False)
    return w, counts, now, quiet_val, secret_val


def test_silent_pane_skips_capture_and_secret_while_updating_clocks_and_identity(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[165.0])
    w._forced_this_tick = set()
    first = w._tick_pane(_pane(activity="100", title="First title"))
    assert counts == {"capture": 1, "parse": 1, "quiet": 1, "password_check": 1}
    assert first["title"] == "First title"
    assert first["idle_seconds"] == 65

    # Silent ticks within IDLE_RECAPTURE_SECONDS skip capture AND _password_prompt.
    now[0] = 175.0
    renamed = _pane(activity="100", title="Second title")
    ran = ["Opus 5.5"]
    monkeypatch.setattr(W.transcript, "model", lambda p, text: ran[0])
    w._forced_this_tick = set()
    second = w._tick_pane(renamed)
    assert counts == {"capture": 1, "parse": 1, "quiet": 2, "password_check": 1}
    assert second["updated_at"] == 175.0
    assert second["idle_seconds"] == 75
    assert second["state_since"] == first["state_since"]
    assert second["title"] == "Second title"
    assert second["model"] == "Opus 5.5"
    assert second["secret"] is False

    # _finish also preserves secret without calling _password_prompt again.
    w._boot[renamed.id] = {"summary": "Did stuff", "name": "Work", "tool": "claude"}
    w._finish(second, renamed)
    assert counts["password_check"] == 1

    # Idle summarizer still runs when idle >= IDLE_SUMMARY_AFTER on a skipped capture.
    w.use_llm = True
    w._burst[renamed.id] = {"start": 100.0, "events": [{"text": "ran tests", "ts": 100.0}]}
    monkeypatch.setattr(W, "summarize_events", lambda texts: "Ran the test suite")
    now[0] = 180.0
    third = w._tick_pane(_pane(activity="100", title="Second title"))
    assert counts["capture"] == 1
    assert third["summary"]["text"] == "Ran the test suite"

    # Crossing IDLE_RECAPTURE_SECONDS forces a periodic reconciliation capture.
    now[0] = 165.0 + W.IDLE_RECAPTURE_SECONDS
    w._tick_pane(_pane(activity="100", title="Second title"))
    assert counts["capture"] == 2
    # And resets the reconciliation window so the next tick skips again.
    now[0] += 2.0
    w._tick_pane(_pane(activity="100", title="Second title"))
    assert counts["capture"] == 2


def test_same_second_burst_does_not_skip_until_post_second_capture_completes(monkeypatch):
    frame = ["line 1"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[100.4])

    # Tick 1 at 100.4: same second as window_activity=100.
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1

    # More output arrived at 100.8 (window_activity STILL "100").
    frame[0] = "line 1\nline 2"
    # Even at 103.0 (> 100 + 2), prior capture was at 100.4 (<= 100 + 1), so MUST capture!
    now[0] = 103.0
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2 and counts["parse"] == 2
    assert w.snapshots["%1"][-1]["text"] == "line 1\nline 2"

    # Now prior capture happened at 103.0 > 101.0: next tick at 104.5 skips!
    now[0] = 104.5
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2

    # Also test exact boundary: if prior capture was at 101.5 (> 101.0) but now is 102.0
    # (not > 102.0), still captures.
    frame[0] = "line 3"
    now[0] = 101.5
    w._tick_pane(_pane(pane_id="%2", activity="100"))
    assert counts["capture"] == 3
    now[0] = 102.0
    w._tick_pane(_pane(pane_id="%2", activity="100"))
    assert counts["capture"] == 4
    now[0] = 102.1
    w._tick_pane(_pane(pane_id="%2", activity="100"))
    assert counts["capture"] == 4

    # Backward wall-clock jump (now < prev_cap_at) refuses to skip.
    now[0] = 101.9
    w._tick_pane(_pane(pane_id="%2", activity="100"))
    assert counts["capture"] == 5


@pytest.mark.parametrize(
    "change",
    [
        {"activity": "106"},   # output bumped window_activity
        {"width": "100"},      # external width resize
        {"height": "40"},      # external height resize
        {"in_mode": "1"},      # entered copy-mode
        {"dead": "1"},         # remain-on-exit pane died
    ],
)
def test_tmux_state_changes_trigger_real_capture(monkeypatch, change):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1

    # Confirm baseline skips.
    now[0] = 107.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1

    # Applying the change must trigger a real capture.
    now[0] = 110.0
    w._tick_pane(_pane(**{"activity": "100", **change}))
    assert counts["capture"] == 2


def test_forced_reparse_and_phone_input_after_transcript_parse_trigger_real_capture(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    reply = [None]
    monkeypatch.setattr(W.transcript, "last_reply", lambda p, text: reply[0])
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    now[0] = 106.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1 and counts["parse"] == 1

    # Transcript change on a skipped capture advances parsed_at to 107.1 without taking a
    # real capture, and a later reconciliation capture at 135.0 refreshes _captured without
    # re-parsing an unchanged screen: a phone input queued at since=107.0 must STILL take
    # a fresh real capture AND re-parse because _parsed_capture_at is still 105.0!
    reply[0] = "Done"
    now[0] = 107.1
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1 and counts["parse"] == 2
    assert w._state["%1"]["parsed_at"] == 107.1
    assert w._parsed_capture_at["%1"] == 105.0

    # Reconciliation capture refreshes _captured[1] to 135.0 without parsing.
    now[0] = 105.0 + W.IDLE_RECAPTURE_SECONDS
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2 and counts["parse"] == 2
    assert w._captured["%1"][1] == 135.0 and w._parsed_capture_at["%1"] == 105.0

    now[0] = 136.0
    w._tick_pane(_pane(activity="100"), since=107.0)
    assert counts["capture"] == 3 and counts["parse"] == 3
    assert w._parsed_capture_at["%1"] == 136.0

    # Once a real capture was parsed at >= since (136.0 >= 107.0), silent tick skips.
    now[0] = 138.0
    w._tick_pane(_pane(activity="100"), since=107.0)
    assert counts["capture"] == 3

    # _forced_this_tick forces capture + parse.
    now[0] = 140.0
    w._forced_this_tick = {"%1"}
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 4 and counts["parse"] == 4


def test_delayed_inventory_row_forces_real_capture(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1

    # Fresh listing (< POLL_SECONDS old) skips.
    now[0] = 107.0
    w._tick_pane(_pane(activity="100"), listed_at=time.monotonic())
    assert counts["capture"] == 1

    # Delayed worker (>= POLL_SECONDS after list_panes) must take a fresh real capture.
    now[0] = 109.0
    w._tick_pane(_pane(activity="100"), listed_at=time.monotonic() - W.POLL_SECONDS - 0.1)
    assert counts["capture"] == 2

    # A slow quiet probe that pushes listing age past POLL_SECONDS must also force capture.
    mono = [1000.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: mono[0])
    real_quiet = W.tmux.quiet_reader

    def slow_quiet(tty, pid):
        mono[0] += W.POLL_SECONDS + 0.1  # simulate a slow macOS `ps` fallback
        return real_quiet(tty, pid)

    monkeypatch.setattr(W.tmux, "quiet_reader", slow_quiet)
    now[0] = 111.0
    w._tick_pane(_pane(activity="100"), listed_at=1000.0)
    assert counts["capture"] == 3


def test_reparse_now_forces_real_capture_when_quiet_probe_delays_listing(monkeypatch):
    """_reparse_now passes its own listed_at, so a slow quiet_reader probe cannot let a
    phone refresh reuse a stale inventory listing."""
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    w._forced_this_tick = set()
    first = w._tick_pane(_pane(activity="100"))
    w._birth["%1"] = "500"
    w.states = [dict(first)]
    assert counts["capture"] == 1

    mono = [2000.0]
    monkeypatch.setattr(W.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(W, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [_pane(activity="100")])
    real_quiet = W.tmux.quiet_reader

    def slow_quiet(tty, pid):
        mono[0] += W.POLL_SECONDS + 0.1
        return real_quiet(tty, pid)

    monkeypatch.setattr(W.tmux, "quiet_reader", slow_quiet)
    # since <= _parsed_capture_at (105.0) so only the post-probe listing age forces capture.
    w._queued["%1"] = 104.0
    now[0] = 107.0
    w._reparse_now("%1")
    assert counts["capture"] == 2


def test_active_pane_probes_quiet_reader_at_most_once_per_tick(monkeypatch):
    """Exercise the real `_password_prompt` path (not mocked) and count `_quiet_reader`
    calls directly, proving `Pane.secret_state` reuses `Pane.quiet` without a duplicate."""
    frame = ["tick 0"]
    now = [105.0]
    quiet_calls = 0

    def fake_quiet_reader(tty, pid):
        nonlocal quiet_calls
        quiet_calls += 1
        return True  # raw TUI: enters _password_prompt

    def fake_run(args, **_kw):
        if args[0] == "display-message":
            return "0\n"
        if args[0] == "capture-pane":
            return "$ ready\n"  # non-password cursor row
        raise AssertionError(f"unexpected tmux call: {args}")

    monkeypatch.setattr(W.time, "time", lambda: now[0])
    monkeypatch.setattr(W.tmux, "capture_pane", lambda pid, mark_dim=False, **_kw: frame[0])
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"srv:1:{pane.id}")
    monkeypatch.setattr(W.tmux, "_quiet_reader", fake_quiet_reader)
    monkeypatch.setattr(W.tmux, "_run", fake_run)
    monkeypatch.setattr(
        W, "classify",
        lambda p, text, **_kw: {
            "pane_id": p.id, "activity": "idle", "events": [],
            "label": p.label, "tool": "claude",
        },
    )
    monkeypatch.setattr(fit, "_resized", {})
    w = Watcher(target=None, use_llm=False)
    w._forced_this_tick = set()
    for i in range(4):
        frame[0] = f"tick {i}"
        now[0] = 105.0 + i * 2.0
        state = w._tick_pane(_pane(activity=str(100 + i * 2)))
        assert state["secret"] is False
    assert quiet_calls == 4, "active pane must call _quiet_reader at most once per tick"


def test_fit_just_resized_prevents_skip_without_consuming_settled_token(monkeypatch):
    frame = ["hello world"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1

    # Arm a settled fit resize token (older than REDRAW_SECONDS).
    t0 = time.monotonic() - fit.REDRAW_SECONDS - 1.0
    fit._resized["%1"] = (t0, t0)
    # Same content reflowed onto two lines: must capture, and settled token must still be
    # intact for _read_pane so _reflowed excuses the resize without re-parsing!
    frame[0] = "hello\nworld"
    now[0] = 108.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2
    assert counts["parse"] == 1, "settled resize token must not be consumed before capture"
    assert "%1" not in fit._resized

    # Next tick after settle skips again.
    now[0] = 110.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2


def test_secret_quiet_reader_and_failed_password_check_prevent_skip(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, quiet, secret = _harness(
        monkeypatch, frame, clock=[105.0], quiet=[False], secret=[False],
    )
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts == {"capture": 1, "parse": 1, "quiet": 1, "password_check": 0}

    # Unchanged quiet=False, secret=False -> skips both capture and password check.
    now[0] = 107.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 1 and counts["password_check"] == 0

    # Program turns ECHO off without printing yet -> quiet flips False -> True -> captures!
    quiet[0] = True
    now[0] = 109.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2 and counts["password_check"] == 1

    # Failed password-prompt check (tmux timeout) must NOT cache secret=False: next tick retries!
    secret[0] = subprocess.CalledProcessError(124, "tmux")
    now[0] = 111.0
    w._tick_pane(_pane(activity="106"))  # activity bumped so this tick runs the failing check
    assert counts["capture"] == 3 and counts["password_check"] == 2
    secret[0] = False  # tmux recovers on the next tick
    now[0] = 113.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 4 and counts["password_check"] == 3
    # Once definitively checked as False, subsequent tick skips again.
    now[0] = 115.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 4 and counts["password_check"] == 3

    # Unreadable tty (quiet=None while tty is set) -> never skips!
    quiet[0] = None
    now[0] = 117.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 5

    # Password prompt (secret=True) -> never skips while prompt is active!
    quiet[0], secret[0] = True, True
    now[0] = 119.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 6
    now[0] = 121.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 7

    # Once secret clears back to False, skipping resumes on the tick after.
    secret[0] = False
    now[0] = 123.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 8
    now[0] = 125.0
    w._tick_pane(_pane(activity="106"))
    assert counts["capture"] == 8


def test_stub_panes_without_activity_or_geometry_never_skip(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    w._forced_this_tick = set()
    for stub in (
        _pane(pane_id="%1", activity=""),
        _pane(pane_id="%2", activity="not-a-number"),
        _pane(pane_id="%3", activity="100", width="", height=""),
    ):
        now[0] = 105.0
        w._tick_pane(stub)
        now[0] = 110.0
        w._tick_pane(stub)
    assert counts["capture"] == 6


def test_failed_or_unconfirmed_parse_does_not_skip(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    ok = [False]
    monkeypatch.setattr(
        W, "classify",
        lambda p, text, **_kw: {
            "pane_id": p.id, "activity": "idle", "events": [],
            "label": p.label, "tool": "claude", "parse_ok": ok[0],
        },
    )
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    now[0] = 108.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2

    # Succeed once, then simulate _confirmed popping _prev_fp: next tick must still capture.
    ok[0] = True
    now[0] = 110.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 3
    w._prev_fp.pop("%1")
    now[0] = 112.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 4


def test_transcript_change_on_silent_screen_reparses_using_cached_text(monkeypatch):
    frame = ["• Run check"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    reply = [None]
    seen_texts = []
    monkeypatch.setattr(W.transcript, "last_reply", lambda p, text: reply[0])
    monkeypatch.setattr(
        W, "classify",
        lambda p, text, **_kw: (
            seen_texts.append(text),
            counts.__setitem__("parse", counts["parse"] + 1),
            {"pane_id": p.id, "activity": "idle", "events": [],
             "label": p.label, "tool": "claude"},
        )[-1],
    )
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert counts == {"capture": 1, "parse": 1, "quiet": 1, "password_check": 1}

    # Transcript finishes flushing while screen stays silent -> re-parses with cached text,
    # zero extra capture_pane or _password_prompt calls!
    reply[0] = "Run check:\n```\nmake test\n```"
    now[0] = 108.0
    w._tick_pane(_pane(activity="100"))
    assert counts == {"capture": 1, "parse": 2, "quiet": 2, "password_check": 1}
    assert seen_texts == ["• Run check", "• Run check"]


def test_forget_cleans_up_captured_store(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    w._forced_this_tick = set()
    w._tick_pane(_pane(activity="100"))
    assert "%1" in w._captured and "%1" in w._parsed_capture_at
    w._forget("%1")
    assert "%1" not in w._captured and "%1" not in w._parsed_capture_at
    now[0] = 108.0
    w._tick_pane(_pane(activity="100"))
    assert counts["capture"] == 2


def test_real_tmux_skip(tmp_path, monkeypatch):
    """End-to-end against a private tmux server: silent panes skip capture_pane; real
    output, external resize, copy-mode, and bounded reconciliation after `send-keys -R`
    each trigger a fresh capture_pane."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    sock = str(tmp_path / "s.sock")
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}

    def run(args, stdin=None, **_kw):
        return subprocess.run(
            ["tmux", "-f", "/dev/null", "-S", sock, *args],
            input=stdin, env=env, text=True, capture_output=True, check=True,
        ).stdout

    pane_id = run([
        "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "s", "-x", "80", "-y", "24",
        "sh -c 'echo hello; cat'",
    ]).strip()
    try:
        monkeypatch.setattr(tmux, "_run", run)
        captures = []
        real_capture = tmux.capture_pane

        def counting_capture(pid, *args, **kwargs):
            captures.append(pid)
            return real_capture(pid, *args, **kwargs)

        monkeypatch.setattr(W.tmux, "capture_pane", counting_capture)
        monkeypatch.setattr(
            W, "classify",
            lambda p, text, **_kw: {
                "pane_id": p.id, "activity": "idle", "events": [],
                "label": p.label, "tool": "shell",
            },
        )
        for _ in range(40):
            if "hello" in real_capture(pane_id):
                break
            time.sleep(0.05)
        pane = tmux.list_panes()[0]
        assert (pane.width, pane.height, pane.in_mode, pane.dead) == ("80", "24", "0", "0")
        act = float(pane.window_activity)
        real_time = time.time
        # Advance mocked wall clock past act + 2 so we don't have to sleep 2s in CI.
        clock = [act + 3.0]
        monkeypatch.setattr(W.time, "time", lambda: clock[0])

        w = Watcher(target=None, use_llm=False)
        w._forced_this_tick = set()
        w._tick_pane(pane)
        assert len(captures) == 1

        # Silent tick -> skips capture_pane!
        clock[0] = act + 5.0
        w._tick_pane(tmux.list_panes()[0])
        assert len(captures) == 1

        # Real output in a new wall-clock second bumps window_activity -> captures it!
        deadline = time.monotonic() + 5.0
        while int(real_time()) <= int(act):
            assert time.monotonic() < deadline, "wall clock did not advance past window_activity"
            time.sleep(0.05)
        run(["send-keys", "-t", pane_id, "-l", "wake-line"])
        run(["send-keys", "-t", pane_id, "Enter"])
        for _ in range(40):
            woken = tmux.list_panes()[0]
            if woken.window_activity != pane.window_activity and "wake-line" in real_capture(
                pane_id,
            ):
                break
            time.sleep(0.05)
        assert woken.window_activity != pane.window_activity
        act2 = float(woken.window_activity)
        clock[0] = act2 + 3.0
        w._tick_pane(woken)
        assert len(captures) == 2
        assert "wake-line" in w.snapshots[pane_id][-1]["text"].rsplit(tmux.VISIBLE_SCREEN, 1)[-1]

        # Silent again -> skips!
        clock[0] = act2 + 5.0
        w._tick_pane(tmux.list_panes()[0])
        assert len(captures) == 2

        # External resize doesn't bump window_activity, but width changes -> captures!
        run(["resize-window", "-x", "100", "-t", pane_id])
        clock[0] = act2 + 7.0
        resized = tmux.list_panes()[0]
        assert resized.width == "100"
        w._tick_pane(resized)
        assert len(captures) == 3

        # Silent at new width -> skips again!
        clock[0] = act2 + 9.0
        w._tick_pane(tmux.list_panes()[0])
        assert len(captures) == 3

        # Terminal reset (`send-keys -R`) clears the screen without bumping window_activity;
        # bounded reconciliation after IDLE_RECAPTURE_SECONDS catches it!
        run(["send-keys", "-R", "-t", pane_id])
        reset_pane = tmux.list_panes()[0]
        assert reset_pane.window_activity == woken.window_activity
        clock[0] = act2 + 7.0 + W.IDLE_RECAPTURE_SECONDS
        w._tick_pane(reset_pane)
        assert len(captures) == 4
        assert "wake-line" not in w.snapshots[pane_id][-1]["text"].rsplit(
            tmux.VISIBLE_SCREEN, 1,
        )[-1]

        # Entering copy-mode changes pane_in_mode -> captures!
        run(["copy-mode", "-t", pane_id])
        clock[0] += 2.0
        in_copy = tmux.list_panes()[0]
        assert in_copy.in_mode == "1"
        w._tick_pane(in_copy)
        assert len(captures) == 5
    finally:
        subprocess.run(["tmux", "-S", sock, "kill-pane", "-t", pane_id],
                       env=env, check=False, capture_output=True)
