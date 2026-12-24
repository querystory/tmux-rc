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
    """Watcher with mocked capture_pane, classify, clock, quiet_reader, and Pane.secret."""
    now = clock if clock is not None else [105.0]
    quiet_val = quiet if quiet is not None else [True]
    secret_val = secret if secret is not None else [False]
    counts = {"capture": 0, "parse": 0, "secret": 0}

    def fake_capture(pid, mark_dim=False):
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

    def fake_secret(self):
        counts["secret"] += 1
        return secret_val[0]

    monkeypatch.setattr(W.time, "time", lambda: now[0])
    monkeypatch.setattr(W.tmux, "capture_pane", fake_capture)
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"srv:1:{pane.id}")
    monkeypatch.setattr(W.tmux, "quiet_reader", lambda tty, pid: quiet_val[0] if tty else None)
    monkeypatch.setattr(tmux.Pane, "secret", property(fake_secret))
    monkeypatch.setattr(W, "classify", fake_classify)
    monkeypatch.setattr(fit, "_resized", {})
    w = Watcher(target=None, use_llm=False)
    return w, counts, now, quiet_val, secret_val


def test_silent_pane_skips_capture_and_secret_while_updating_clocks_and_identity(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    pane = _pane(activity="100", title="First title")
    w._forced_this_tick = set()
    first = w._tick_pane(pane)
    assert counts == {"capture": 1, "parse": 1, "secret": 1}
    assert first["title"] == "First title"
    assert first["idle_seconds"] == 5

    # Silent ticks past activity + 2 with prior capture at 105 > 100 + 1 skip capture AND secret.
    now[0] = 165.0
    renamed = _pane(activity="100", title="Second title")
    ran = ["Opus 5.5"]
    monkeypatch.setattr(W.transcript, "model", lambda p, text: ran[0])
    w._forced_this_tick = set()
    second = w._tick_pane(renamed)
    assert counts == {"capture": 1, "parse": 1, "secret": 1}
    assert second["updated_at"] == 165.0
    assert second["idle_seconds"] == 65
    assert second["state_since"] == first["state_since"]
    assert second["title"] == "Second title"
    assert second["model"] == "Opus 5.5"
    assert second["secret"] is False

    # _finish also preserves secret without calling Pane.secret again.
    w._boot[pane.id] = {"summary": "Did stuff", "name": "Work", "tool": "claude"}
    w._finish(second, renamed)
    assert counts["secret"] == 1

    # Idle summarizer still runs when idle crosses IDLE_SUMMARY_AFTER on a skipped capture.
    w.use_llm = True
    w._burst[pane.id] = {"start": 100.0, "events": [{"text": "ran tests", "ts": 100.0}]}
    monkeypatch.setattr(W, "summarize_events", lambda texts: "Ran the test suite")
    now[0] = 170.0
    third = w._tick_pane(renamed)
    assert counts["capture"] == 1
    assert third["summary"]["text"] == "Ran the test suite"


def test_same_second_burst_does_not_skip_until_post_second_capture_completes(monkeypatch):
    frame = ["line 1"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[100.4])
    pane = _pane(activity="100")

    # Tick 1 at 100.4: same second as window_activity=100.
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert counts["capture"] == 1

    # More output arrived at 100.8 (window_activity STILL "100").
    frame[0] = "line 1\nline 2"
    # Even at 103.0 (> 100 + 2), prior capture was at 100.4 (<= 100 + 1), so MUST capture!
    now[0] = 103.0
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert counts == {"capture": 2, "parse": 2, "secret": 2}
    assert w.snapshots["%1"][-1]["text"] == "line 1\nline 2"

    # Now prior capture happened at 103.0 > 101.0: next tick at 104.5 skips!
    now[0] = 104.5
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert counts["capture"] == 2

    # Also test exact boundary: if prior capture was at 101.5 (> 101.0) but now is 102.0
    # (not > 102.0), still captures.
    frame[0] = "line 3"
    pane2 = _pane(pane_id="%2", activity="100")
    now[0] = 101.5
    w._tick_pane(pane2)
    assert counts["capture"] == 3
    now[0] = 102.0
    w._tick_pane(pane2)
    assert counts["capture"] == 4
    now[0] = 102.1
    w._tick_pane(pane2)
    assert counts["capture"] == 4

    # Backward wall-clock jump (now < prev_cap_at) refuses to skip.
    now[0] = 101.9
    w._tick_pane(pane2)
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


def test_forced_reparse_and_since_trigger_real_capture(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    pane = _pane(activity="100")
    w._forced_this_tick = set()
    w._tick_pane(pane)
    now[0] = 107.0
    w._tick_pane(pane)
    assert counts["capture"] == 1

    # _forced_this_tick forces capture + parse.
    now[0] = 109.0
    w._forced_this_tick = {pane.id}
    w._tick_pane(pane)
    assert counts == {"capture": 2, "parse": 2, "secret": 2}

    # request_reparse (`since` newer than `parsed_at`) forces capture + parse.
    w._forced_this_tick = set()
    now[0] = 112.0
    w._tick_pane(pane, since=111.0)
    assert counts == {"capture": 3, "parse": 3, "secret": 3}

    # Once parsed_at >= since, subsequent silent tick skips again.
    now[0] = 115.0
    w._tick_pane(pane, since=111.0)
    assert counts["capture"] == 3


def test_fit_just_resized_prevents_skip_without_consuming_settled_token(monkeypatch):
    frame = ["hello world"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    pane = _pane(activity="100")
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert counts["capture"] == 1

    # Arm a settled fit resize token (older than REDRAW_SECONDS).
    t0 = time.monotonic() - fit.REDRAW_SECONDS - 1.0
    fit._resized[pane.id] = (t0, t0)
    # Same content reflowed onto two lines: must capture, and settled token must still be
    # intact for _read_pane so _reflowed excuses the resize without re-parsing!
    frame[0] = "hello\nworld"
    now[0] = 108.0
    w._tick_pane(pane)
    assert counts["capture"] == 2
    assert counts["parse"] == 1, "settled resize token must not be consumed before capture"
    assert pane.id not in fit._resized

    # Next tick after settle skips again.
    now[0] = 110.0
    w._tick_pane(pane)
    assert counts["capture"] == 2


def test_secret_and_quiet_reader_changes_prevent_skip(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, quiet, secret = _harness(
        monkeypatch, frame, clock=[105.0], quiet=[False], secret=[False],
    )
    pane = _pane(activity="100")
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert counts == {"capture": 1, "parse": 1, "secret": 1}

    # Unchanged quiet=False, secret=False -> skips both capture and secret.
    now[0] = 107.0
    w._tick_pane(pane)
    assert counts == {"capture": 1, "parse": 1, "secret": 1}

    # Program turns ECHO off without printing yet -> quiet flips False -> True -> captures!
    quiet[0] = True
    now[0] = 109.0
    w._tick_pane(pane)
    assert counts["capture"] == 2 and counts["secret"] == 2

    # Unreadable tty (quiet=None while tty is set) -> never skips!
    quiet[0] = None
    now[0] = 111.0
    w._tick_pane(pane)
    assert counts["capture"] == 3

    # Password prompt (secret=True) -> never skips while prompt is active!
    quiet[0], secret[0] = True, True
    now[0] = 113.0
    w._tick_pane(pane)
    assert counts["capture"] == 4
    now[0] = 115.0
    w._tick_pane(pane)
    assert counts["capture"] == 5

    # Once secret clears back to False, skipping resumes on the tick after.
    secret[0] = False
    now[0] = 117.0
    w._tick_pane(pane)
    assert counts["capture"] == 6
    now[0] = 119.0
    w._tick_pane(pane)
    assert counts["capture"] == 6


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
    pane = _pane(activity="100")
    ok = [False]
    monkeypatch.setattr(
        W, "classify",
        lambda p, text, **_kw: {
            "pane_id": p.id, "activity": "idle", "events": [],
            "label": p.label, "tool": "claude", "parse_ok": ok[0],
        },
    )
    w._forced_this_tick = set()
    w._tick_pane(pane)
    now[0] = 108.0
    w._tick_pane(pane)
    assert counts["capture"] == 2

    # Succeed once, then simulate _confirmed popping _prev_fp: next tick must still capture.
    ok[0] = True
    now[0] = 110.0
    w._tick_pane(pane)
    assert counts["capture"] == 3
    w._prev_fp.pop(pane.id)
    now[0] = 112.0
    w._tick_pane(pane)
    assert counts["capture"] == 4


def test_transcript_change_on_silent_screen_reparses_using_cached_text(monkeypatch):
    frame = ["• Run check"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    pane = _pane(activity="100")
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
    w._tick_pane(pane)
    assert counts == {"capture": 1, "parse": 1, "secret": 1}

    # Transcript finishes flushing while screen stays silent -> re-parses with cached text,
    # zero extra capture_pane calls!
    reply[0] = "Run check:\n```\nmake test\n```"
    now[0] = 108.0
    w._tick_pane(pane)
    assert counts == {"capture": 1, "parse": 2, "secret": 1}
    assert seen_texts == ["• Run check", "• Run check"]


def test_forget_cleans_up_captured_store(monkeypatch):
    frame = ["$ ready"]
    w, counts, now, _quiet, _secret = _harness(monkeypatch, frame, clock=[105.0])
    pane = _pane(activity="100")
    w._forced_this_tick = set()
    w._tick_pane(pane)
    assert pane.id in w._captured
    w._forget(pane.id)
    assert pane.id not in w._captured
    now[0] = 108.0
    w._tick_pane(pane)
    assert counts["capture"] == 2


def test_real_tmux_skip(tmp_path, monkeypatch):
    """End-to-end against a private tmux server: silent panes skip capture_pane; resize,
    copy-mode, and real output each trigger a fresh capture_pane."""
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
        "sh -c 'echo hello; sleep 30'",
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
        # Wait until "hello" is printed and 2+ seconds past window_activity.
        for _ in range(40):
            if "hello" in real_capture(pane_id):
                break
            time.sleep(0.05)
        pane = tmux.list_panes()[0]
        assert (pane.width, pane.height, pane.in_mode, pane.dead) == ("80", "24", "0", "0")
        act = float(pane.window_activity)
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

        # External resize doesn't bump window_activity, but width changes -> captures!
        run(["resize-window", "-x", "100", "-t", pane_id])
        clock[0] = act + 7.0
        resized = tmux.list_panes()[0]
        assert resized.width == "100"
        w._tick_pane(resized)
        assert len(captures) == 2

        # Silent at new width -> skips again!
        clock[0] = act + 9.0
        w._tick_pane(tmux.list_panes()[0])
        assert len(captures) == 2

        # Entering copy-mode changes pane_in_mode -> captures!
        run(["copy-mode", "-t", pane_id])
        clock[0] = act + 11.0
        in_copy = tmux.list_panes()[0]
        assert in_copy.in_mode == "1"
        w._tick_pane(in_copy)
        assert len(captures) == 3
    finally:
        subprocess.run(["tmux", "-S", sock, "kill-pane", "-t", pane_id],
                       env=env, check=False, capture_output=True)
