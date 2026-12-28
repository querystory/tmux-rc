"""Skip capture_pane on silent panes using #{window_activity} + geometry/mode/tty guards."""

import subprocess
import time
from types import SimpleNamespace

import pytest

import openbus.watcher as W
from openbus import fit, tmux
from openbus.watcher import Watcher
from tests.helpers import until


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


def _idle_state(pane, tool="claude", **extra):
    return {"pane_id": pane.id, "activity": "idle", "events": [], "label": pane.label,
            "tool": tool, **extra}


def _harness(monkeypatch, frame="$ ready"):
    """A Watcher over a faked tmux and classifier, and what it asked of them.

    Returns (watcher, call counts, tick, fakes): `tick(now, ...)` reads one pane at that wall
    time, and `fakes` holds what the fakes answer with."""
    fakes = SimpleNamespace(frame=frame, now=105.0, quiet=True, secret=False,
                            state=_idle_state, parsed_texts=[])
    counts = {"capture": 0, "parse": 0, "quiet": 0, "password_check": 0}

    def fake_capture(pid, mark_dim=False, **_kw):
        counts["capture"] += 1
        return fakes.frame

    def fake_classify(pane, text, **_kw):
        counts["parse"] += 1
        fakes.parsed_texts.append(text)
        return fakes.state(pane)

    def fake_quiet(tty, pid):
        if not tty or not pid:
            return None
        counts["quiet"] += 1
        return fakes.quiet

    def fake_password_prompt(pane_id, tty, pid, *, quiet=None):
        counts["password_check"] += 1
        if isinstance(fakes.secret, BaseException):
            raise fakes.secret
        return bool(fakes.secret)

    monkeypatch.setattr(W.time, "time", lambda: fakes.now)
    monkeypatch.setattr(W.tmux, "capture_pane", fake_capture)
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"srv:1:{pane.id}")
    monkeypatch.setattr(W.tmux, "quiet_reader", fake_quiet)
    monkeypatch.setattr(W.tmux, "_password_prompt", fake_password_prompt)
    monkeypatch.setattr(W, "classify", fake_classify)
    monkeypatch.setattr(fit, "_resized", {})
    w = Watcher(target=None, use_llm=False)

    def tick(at, *, since=0.0, listed_at=None, **pane):
        fakes.now = at
        return w._tick_pane(_pane(**pane), since=since, listed_at=listed_at)

    return w, counts, tick, fakes


def _slow_quiet_reader(monkeypatch, start):
    """Each probe moves the monotonic clock past POLL_SECONDS, like macOS's slow `ps`."""
    mono = [start]
    real_quiet = W.tmux.quiet_reader

    def slow_quiet(tty, pid):
        mono[0] += W.POLL_SECONDS + 0.1
        return real_quiet(tty, pid)

    monkeypatch.setattr(W.time, "monotonic", lambda: mono[0])
    monkeypatch.setattr(W.tmux, "quiet_reader", slow_quiet)


def test_silent_pane_skips_capture_and_secret_while_updating_clocks_and_identity(monkeypatch):
    w, counts, tick, fakes = _harness(monkeypatch)
    first = tick(165.0, title="First title")
    assert counts == {"capture": 1, "parse": 1, "quiet": 1, "password_check": 1}
    assert first["title"] == "First title"
    assert first["idle_seconds"] == 65

    # Silent ticks within IDLE_RECAPTURE_SECONDS skip capture AND _password_prompt.
    fakes.now = 175.0
    renamed = _pane(activity="100", title="Second title")
    ran = ["Opus 5.5"]
    monkeypatch.setattr(W.transcript, "model", lambda p, text: ran[0])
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
    third = tick(180.0, title="Second title")
    assert counts["capture"] == 1
    assert third["summary"]["text"] == "Ran the test suite"

    # Crossing IDLE_RECAPTURE_SECONDS forces a periodic reconciliation capture.
    tick(165.0 + W.IDLE_RECAPTURE_SECONDS, title="Second title")
    assert counts["capture"] == 2
    # And resets the reconciliation window so the next tick skips again.
    tick(fakes.now + 2.0, title="Second title")
    assert counts["capture"] == 2


def test_same_second_burst_does_not_skip_until_post_second_capture_completes(monkeypatch):
    w, counts, tick, fakes = _harness(monkeypatch, "line 1")

    # Tick 1 at 100.4: same second as window_activity=100.
    tick(100.4)
    assert counts["capture"] == 1

    # More output arrived at 100.8 (window_activity STILL "100").
    fakes.frame = "line 1\nline 2"
    # Even at 103.0 (> 100 + 2), prior capture was at 100.4 (<= 100 + 1), so MUST capture!
    tick(103.0)
    assert counts["capture"] == 2 and counts["parse"] == 2
    assert w.snapshots["%1"][-1]["text"] == "line 1\nline 2"

    # Now prior capture happened at 103.0 > 101.0: next tick at 104.5 skips!
    tick(104.5)
    assert counts["capture"] == 2

    # Also test exact boundary: if prior capture was at 101.5 (> 101.0) but now is 102.0
    # (not > 102.0), still captures.
    fakes.frame = "line 3"
    tick(101.5, pane_id="%2")
    assert counts["capture"] == 3
    tick(102.0, pane_id="%2")
    assert counts["capture"] == 4
    tick(102.1, pane_id="%2")
    assert counts["capture"] == 4

    # Backward wall-clock jump (now < prev_cap_at) refuses to skip.
    tick(101.9, pane_id="%2")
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
    _w, counts, tick, _ = _harness(monkeypatch)
    tick(105.0)
    assert counts["capture"] == 1

    # Confirm baseline skips.
    tick(107.0)
    assert counts["capture"] == 1

    # Applying the change must trigger a real capture.
    tick(110.0, **change)
    assert counts["capture"] == 2


def test_control_mode_decides_by_output_not_the_window_clock(monkeypatch):
    """A control client's report stands in for window_activity: a busy sibling pane moving
    the window's clock is no reason to recapture, output is, even within the same second;
    with no report (its session unwatched) the clock decides as before."""
    w, counts, tick, _ = _harness(monkeypatch)
    said = [True]
    w._control = SimpleNamespace(silent_since=lambda session, pane_id, at: said[0])
    tick(100.4)
    assert counts["capture"] == 1
    tick(100.6, activity="101")  # the sibling printed; this pane did not
    assert counts["capture"] == 1
    said[0] = False
    tick(100.8, activity="101")
    assert counts["capture"] == 2
    said[0] = None
    tick(101.5, activity="102")
    assert counts["capture"] == 3


def test_forced_reparse_and_phone_input_after_transcript_parse_trigger_real_capture(monkeypatch):
    w, counts, tick, _ = _harness(monkeypatch)
    reply = [None]
    monkeypatch.setattr(W.transcript, "last_reply", lambda p, text: reply[0])
    tick(105.0)
    tick(106.0)
    assert counts["capture"] == 1 and counts["parse"] == 1

    # Transcript change on a skipped capture advances parsed_at to 107.1 without taking a
    # real capture, and a later reconciliation capture at 135.0 refreshes _captured without
    # re-parsing an unchanged screen: a phone input queued at since=107.0 must STILL take
    # a fresh real capture AND re-parse because _parsed_capture_at is still 105.0!
    reply[0] = "Done"
    tick(107.1)
    assert counts["capture"] == 1 and counts["parse"] == 2
    assert w._state["%1"]["parsed_at"] == 107.1
    assert w._parsed_capture_at["%1"] == 105.0

    # Reconciliation capture refreshes _captured[1] to 135.0 without parsing.
    tick(105.0 + W.IDLE_RECAPTURE_SECONDS)
    assert counts["capture"] == 2 and counts["parse"] == 2
    assert w._captured["%1"][1] == 135.0 and w._parsed_capture_at["%1"] == 105.0

    tick(136.0, since=107.0)
    assert counts["capture"] == 3 and counts["parse"] == 3
    assert w._parsed_capture_at["%1"] == 136.0

    # Once a real capture was parsed at >= since (136.0 >= 107.0), silent tick skips.
    tick(138.0, since=107.0)
    assert counts["capture"] == 3

    # _forced_this_tick forces capture + parse.
    w._forced_this_tick = {"%1"}
    tick(140.0)
    assert counts["capture"] == 4 and counts["parse"] == 4


def test_delayed_inventory_row_forces_real_capture(monkeypatch):
    _w, counts, tick, _ = _harness(monkeypatch)
    tick(105.0)
    assert counts["capture"] == 1

    # Fresh listing (< POLL_SECONDS old) skips.
    tick(107.0, listed_at=time.monotonic())
    assert counts["capture"] == 1

    # Delayed worker (>= POLL_SECONDS after list_panes) must take a fresh real capture.
    tick(109.0, listed_at=time.monotonic() - W.POLL_SECONDS - 0.1)
    assert counts["capture"] == 2

    # A slow quiet probe that pushes listing age past POLL_SECONDS must also force capture.
    _slow_quiet_reader(monkeypatch, 1000.0)
    tick(111.0, listed_at=1000.0)
    assert counts["capture"] == 3


def test_reparse_now_forces_real_capture_when_quiet_probe_delays_listing(monkeypatch):
    """_reparse_now passes its own listed_at, so a slow quiet_reader probe cannot let a
    phone refresh reuse a stale inventory listing."""
    w, counts, tick, fakes = _harness(monkeypatch)
    first = tick(105.0)
    w._birth["%1"] = "500"
    w.states = [dict(first)]
    assert counts["capture"] == 1

    monkeypatch.setattr(W, "SETTLE_SECONDS", 0)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [_pane(activity="100")])
    _slow_quiet_reader(monkeypatch, 2000.0)
    # since <= _parsed_capture_at (105.0) so only the post-probe listing age forces capture.
    w._queued["%1"] = 104.0
    fakes.now = 107.0
    w._reparse_now("%1")
    assert counts["capture"] == 2


def test_active_pane_probes_quiet_reader_at_most_once_per_tick(monkeypatch):
    """Exercise the real `_password_prompt` path (not mocked) and count `_quiet_reader`
    calls directly, proving `Pane.secret_state` reuses `Pane.quiet` without a duplicate."""
    real_quiet, real_prompt = W.tmux.quiet_reader, W.tmux._password_prompt
    _w, _counts, tick, fakes = _harness(monkeypatch)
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

    monkeypatch.setattr(W.tmux, "quiet_reader", real_quiet)
    monkeypatch.setattr(W.tmux, "_password_prompt", real_prompt)
    monkeypatch.setattr(W.tmux, "_quiet_reader", fake_quiet_reader)
    monkeypatch.setattr(W.tmux, "_run", fake_run)
    for i in range(4):
        fakes.frame = f"tick {i}"
        state = tick(105.0 + i * 2.0, activity=str(100 + i * 2))
        assert state["secret"] is False
    assert quiet_calls == 4, "active pane must call _quiet_reader at most once per tick"


def test_fit_just_resized_prevents_skip_without_consuming_settled_token(monkeypatch):
    _w, counts, tick, fakes = _harness(monkeypatch, "hello world")
    tick(105.0)
    assert counts["capture"] == 1

    # Arm a settled fit resize token (older than REDRAW_SECONDS).
    t0 = time.monotonic() - fit.REDRAW_SECONDS - 1.0
    fit._resized["%1"] = (t0, t0)
    # Same content reflowed onto two lines: must capture, and settled token must still be
    # intact for _read_pane so _reflowed excuses the resize without re-parsing!
    fakes.frame = "hello\nworld"
    tick(108.0)
    assert counts["capture"] == 2
    assert counts["parse"] == 1, "settled resize token must not be consumed before capture"
    assert "%1" not in fit._resized

    # Next tick after settle skips again.
    tick(110.0)
    assert counts["capture"] == 2


def test_secret_quiet_reader_and_failed_password_check_prevent_skip(monkeypatch):
    _w, counts, tick, fakes = _harness(monkeypatch)
    fakes.quiet = False
    tick(105.0)
    assert counts == {"capture": 1, "parse": 1, "quiet": 1, "password_check": 0}

    # Unchanged quiet=False, secret=False -> skips both capture and password check.
    tick(107.0)
    assert counts["capture"] == 1 and counts["password_check"] == 0

    # Program turns ECHO off without printing yet -> quiet flips False -> True -> captures!
    fakes.quiet = True
    tick(109.0)
    assert counts["capture"] == 2 and counts["password_check"] == 1

    # Failed password-prompt check (tmux timeout) must NOT cache secret=False: next tick retries!
    fakes.secret = subprocess.CalledProcessError(124, "tmux")
    tick(111.0, activity="106")  # activity bumped so this tick runs the failing check
    assert counts["capture"] == 3 and counts["password_check"] == 2
    fakes.secret = False  # tmux recovers on the next tick
    tick(113.0, activity="106")
    assert counts["capture"] == 4 and counts["password_check"] == 3
    # Once definitively checked as False, subsequent tick skips again.
    tick(115.0, activity="106")
    assert counts["capture"] == 4 and counts["password_check"] == 3

    # Unreadable tty (quiet=None while tty is set) -> never skips!
    fakes.quiet = None
    tick(117.0, activity="106")
    assert counts["capture"] == 5

    # Password prompt (secret=True) -> never skips while prompt is active!
    fakes.quiet, fakes.secret = True, True
    tick(119.0, activity="106")
    assert counts["capture"] == 6
    tick(121.0, activity="106")
    assert counts["capture"] == 7

    # Once secret clears back to False, skipping resumes on the tick after.
    fakes.secret = False
    tick(123.0, activity="106")
    assert counts["capture"] == 8
    tick(125.0, activity="106")
    assert counts["capture"] == 8


def test_stub_panes_without_activity_or_geometry_never_skip(monkeypatch):
    _w, counts, tick, _ = _harness(monkeypatch)
    for stub in (
        {"pane_id": "%1", "activity": ""},
        {"pane_id": "%2", "activity": "not-a-number"},
        {"pane_id": "%3", "width": "", "height": ""},
    ):
        tick(105.0, **stub)
        tick(110.0, **stub)
    assert counts["capture"] == 6


def test_failed_or_unconfirmed_parse_does_not_skip(monkeypatch):
    w, counts, tick, fakes = _harness(monkeypatch)
    fakes.state = lambda pane: _idle_state(pane, parse_ok=False)
    tick(105.0)
    tick(108.0)
    assert counts["capture"] == 2

    # Succeed once, then simulate _confirmed popping _prev_fp: next tick must still capture.
    fakes.state = lambda pane: _idle_state(pane, parse_ok=True)
    tick(110.0)
    assert counts["capture"] == 3
    w._prev_fp.pop("%1")
    tick(112.0)
    assert counts["capture"] == 4


def test_transcript_change_on_silent_screen_reparses_using_cached_text(monkeypatch):
    _w, counts, tick, fakes = _harness(monkeypatch, "• Run check")
    reply = [None]
    monkeypatch.setattr(W.transcript, "last_reply", lambda p, text: reply[0])
    tick(105.0)
    assert counts == {"capture": 1, "parse": 1, "quiet": 1, "password_check": 1}

    # Transcript finishes flushing while screen stays silent -> re-parses with cached text,
    # zero extra capture_pane or _password_prompt calls!
    reply[0] = "Run check:\n```\nmake test\n```"
    tick(108.0)
    assert counts == {"capture": 1, "parse": 2, "quiet": 2, "password_check": 1}
    assert fakes.parsed_texts == ["• Run check", "• Run check"]


def test_forget_cleans_up_captured_store(monkeypatch):
    w, counts, tick, _ = _harness(monkeypatch)
    tick(105.0)
    assert "%1" in w._captured and "%1" in w._parsed_capture_at
    w._forget("%1")
    assert "%1" not in w._captured and "%1" not in w._parsed_capture_at
    tick(108.0)
    assert counts["capture"] == 2


def test_real_tmux_skip(monkeypatch, private_tmux):
    """End-to-end against a private tmux server: silent panes skip capture_pane; real
    output, external resize, copy-mode, and bounded reconciliation after `send-keys -R`
    each trigger a fresh capture_pane."""
    run = tmux._run
    pane_id = private_tmux("-s", "s", "-x", "80", "-y", "24", "sh -c 'echo hello; cat'")
    captures = []
    real_capture = tmux.capture_pane

    def counting_capture(pid, *args, **kwargs):
        captures.append(pid)
        return real_capture(pid, *args, **kwargs)

    monkeypatch.setattr(W.tmux, "capture_pane", counting_capture)
    monkeypatch.setattr(W, "classify", lambda p, text, **_kw: _idle_state(p, tool="shell"))
    until(lambda: "hello" in real_capture(pane_id))
    pane = tmux.list_panes()[0]
    assert (pane.width, pane.height, pane.in_mode, pane.dead) == ("80", "24", "0", "0")
    act = float(pane.window_activity)
    real_time = time.time
    # Advance mocked wall clock past act + 2 so we don't have to sleep 2s in CI.
    clock = [act + 3.0]
    monkeypatch.setattr(W.time, "time", lambda: clock[0])

    w = Watcher(target=None, use_llm=False)
    w._tick_pane(pane)
    assert len(captures) == 1

    # Silent tick -> skips capture_pane!
    clock[0] = act + 5.0
    w._tick_pane(tmux.list_panes()[0])
    assert len(captures) == 1

    # Real output in a new wall-clock second bumps window_activity -> captures it!
    until(lambda: int(real_time()) > int(act),
          lambda: "wall clock did not advance past window_activity")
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
