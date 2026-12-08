"""Stale sessions (openbus/stale.py): which Claude panes count as stale, and stopping one
keeps it resumable. Every process, pane and transcript here is a fake: nothing is signalled
and no tmux is reached."""

import json
import os
import signal
import time
from dataclasses import replace

import pytest

from openbus import accounts, agent_history, stale, tmux, transcript
from openbus.tmux import Pane

SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
NOW = time.time()
OLD = NOW - 10 * 86400  # past the 7-day line
IDLE = {"tool": "claude", "activity": "idle", "agents": 0, "subagents": [], "title": "Tidy docs"}


def _iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t))


def _write(path, entries):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


@pytest.fixture
def pane(tmp_path, monkeypatch):
    """A pane whose Claude (this test process, its parent the pane's shell) last said
    something, and last read input, ten days ago."""
    monkeypatch.setattr(accounts, "store_path", lambda: tmp_path / "state/accounts.json")
    pid = os.getpid()
    _write(tmp_path / "claude/sessions/1.json", [{
        "pid": pid, "sessionId": SID, "procStart": transcript._started(pid),
        "cwd": "/work/docs", "status": "idle"}])
    said(tmp_path, OLD)
    tty = tmp_path / "pts"
    tty.write_text("")
    os.utime(tty, (OLD, NOW))  # input long ago; the status line wrote just now
    return Pane("work", "0", "node", "0", "%5", "node", "t", "/work", pid=str(os.getppid()),
                tty=str(tty))


def said(home, at, name=f"{SID}.jsonl", **extra):
    _write(home / "claude/projects/-work-docs" / name, [
        {"type": "user", "timestamp": _iso(at - 60), "origin": {"kind": "human"}},
        {"type": "assistant", "timestamp": _iso(at), **extra},
        {"type": "system", "timestamp": _iso(NOW)},  # bookkeeping is not a message
    ])


def test_quiet_for_days_is_stale(pane):
    found = stale.check(IDLE, pane, NOW)
    assert found["session_id"] == SID and found["cwd"] == "/work/docs"
    assert found["since"] == pytest.approx(OLD, abs=1) and found["rss"] > 0


@pytest.mark.parametrize("state", [
    {**IDLE, "agents": 1},  # background agents running
    {**IDLE, "subagents": [{"label": "audit links", "state": "waiting"}]},
    {**IDLE, "activity": "waiting"},
    {**IDLE, "activity": "running"},
    {**IDLE, "activity": "unknown"},  # unread: never judged stale
    {**IDLE, "tool": "codex"},
])
def test_work_on_screen_is_never_stale(pane, state):
    assert stale.check(state, pane, NOW) is None


def test_a_coordinator_message_received_recently_is_not_stale(pane, tmp_path):
    path = tmp_path / f"claude/projects/-work-docs/{SID}.jsonl"
    with path.open("a") as f:  # a peer's message: a user entry no person typed
        f.write(json.dumps({"type": "user", "timestamp": _iso(NOW - 3600),
                            "origin": {"kind": "coordinator"}}) + "\n")
    assert stale.check(IDLE, pane, NOW) is None


def test_a_background_agent_writing_its_own_transcript_is_not_stale(pane, tmp_path):
    said(tmp_path, NOW - 600, name=f"{SID}/subagents/agent-1.jsonl")
    assert stale.check(IDLE, pane, NOW) is None


def test_recent_input_or_a_busy_registration_is_not_stale(pane, tmp_path):
    os.utime(pane.tty, (NOW - 60, NOW))
    assert stale.check(IDLE, pane, NOW) is None
    os.utime(pane.tty, (OLD, NOW))
    reg = tmp_path / "claude/sessions/1.json"
    reg.write_text(reg.read_text().replace('"idle"', '"busy"'))
    assert stale.check(IDLE, pane, NOW) is None


def test_stop_then_resume_in_the_same_pane(pane, monkeypatch):
    killed, typed = [], []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(ValueError, match="no longer stale"):  # not the session the list drew
        stale.stop(IDLE, pane, "another")
    assert not killed and stale.stopped() == []
    stale.stop(IDLE, pane, SID)
    assert killed == [(os.getpid(), signal.SIGTERM)]
    [record] = stale.stopped()
    assert record["title"] == "Tidy docs" and record["pane_id"] == "%5"
    # Back at its shell prompt, the same pane resumes it, in its directory and account.
    monkeypatch.setattr(agent_history, "get", lambda sid: {"running": False})
    monkeypatch.setattr(tmux, "list_panes", lambda: [replace(pane, current_command="bash")])
    monkeypatch.setattr(tmux, "send_keys", lambda pane_id, line, **k: typed.append((pane_id, line)))
    assert stale.resume(SID) == "%5"
    [(target, line)] = typed
    assert target == "%5" and line.startswith("cd /work/docs && env ")
    assert line.endswith(f"claude --resume {SID}") and stale.stopped() == []


def test_resume_opens_a_new_window_when_the_pane_is_gone(pane, monkeypatch):
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    stale.stop(IDLE, pane, SID)
    opened = []
    monkeypatch.setattr(agent_history, "get", lambda sid: None)
    other = replace(pane, id="%9", session="ops", pid="77")
    monkeypatch.setattr(tmux, "list_panes", lambda: [other])
    monkeypatch.setattr(tmux, "new_window", lambda *a, **k: opened.append((a, k)) or "%10")
    assert stale.resume(SID) == "%10"
    [((session, name, argv), kw)] = opened
    assert (session, name, kw) == ("ops", "Tidy docs", {"cwd": "/work/docs"})
    assert argv[-2:] == ["--resume", SID]


def test_resume_refuses_a_session_already_running(pane, monkeypatch):
    monkeypatch.setattr(os, "kill", lambda pid, sig: None)
    stale.stop(IDLE, pane, SID)
    monkeypatch.setattr(agent_history, "get", lambda sid: {"running": True})
    with pytest.raises(ValueError, match="already running"):
        stale.resume(SID)
    assert stale.stopped()  # still offered
    with pytest.raises(LookupError):
        stale.resume("never-stopped")


def test_memory_warns_before_oomd(monkeypatch, tmp_path):
    files = {"meminfo": "MemTotal: 100 kB\nSwapTotal: 1000 kB\nSwapFree: 200 kB\n",
             "pressure/memory": "some avg10=1.00 avg60=2.50 avg300=1.00 total=9\n"}
    monkeypatch.setattr(stale.Path, "read_text", lambda self: files[str(self)[6:]])
    assert stale.memory() == {"swap_pct": 80, "pressure": 2.5, "high": True}
    files["meminfo"] = "SwapTotal: 1000 kB\nSwapFree: 900 kB\n"
    assert stale.memory()["high"] is False
