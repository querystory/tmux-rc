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


class _Now:
    """Runs a judging on the caller's thread, so a test sees it land."""

    def submit(self, fn, *args):
        fn(*args)


@pytest.fixture
def judge(pane, monkeypatch):
    """check()'s facts for the pane with one PR on them, and the model's calls, answered
    Done; verdicts start empty, as on a fresh install."""
    stale._judged.cache_clear()
    stale._asked.clear()
    monkeypatch.setattr(stale, "_pool", _Now())
    calls = []
    answer = {"verdict": "done", "reason": "PR #7 merged", "about": "Tidying the docs.",
              "ask": "Merge it.", "answer": "Merged it."}
    answers = [answer]
    monkeypatch.setattr(stale.llm, "classify_text",
                        lambda system, text, **k: calls.append(text) or answers[0])
    facts = {**stale.check(IDLE, pane, NOW),
             "prs": [{"repo": "example-org/docs", "number": 7, "title": "Tidy", "state": "MERGED"}]}
    yield facts, calls, answers
    stale._judged.cache_clear()


def test_a_verdict_is_judged_once_per_transcript_and_kept_on_disk(judge, tmp_path):
    facts, calls, _ = judge
    said = {"headline": "Merged the docs PR", "summary": None}
    assert stale.verdict(facts, said) is None  # being judged: the row shows no chip yet
    first = stale.verdict(facts, said)
    assert first["verdict"] == "done" and len(calls) == 1
    assert "example-org/docs#7 Tidy: MERGED" in calls[0]
    assert stale.verdict(facts, said) == first and len(calls) == 1  # cached: no second call
    assert not stale._asked  # nothing left marked queued
    stale._judged.cache_clear()  # a restart reads it back
    assert stale.verdict(facts, said) == first and len(calls) == 1
    os.utime(facts["transcript"], (NOW, NOW + 5))  # the conversation moved: judged again
    stale.verdict(facts, said)
    assert len(calls) == 2


def test_a_pr_changing_state_is_judged_again_and_one_unread_waits(judge):
    facts, calls, _ = judge
    stale.verdict(facts, {})
    facts["prs"] = [{**facts["prs"][0], "state": "OPEN"}]
    stale.verdict(facts, {})
    assert len(calls) == 2
    facts["prs"].append({"repo": "example-org/docs", "number": 8})  # its state not read yet
    assert stale.verdict(facts, {}) is None and len(calls) == 2


def test_a_failed_judging_waits_before_it_is_asked_again(judge, monkeypatch):
    facts, calls, answer = judge
    answer[0] = None  # the model failed
    assert stale.verdict(facts, {}) is None and stale.verdict(facts, {}) is None
    assert len(calls) == 1
    later = time.time() + stale.RETRY + 1
    monkeypatch.setattr(stale.time, "time", lambda: later)
    answer[0] = {"verdict": "maybe", "reason": "x"}  # anything but the three reads Unclear
    stale.verdict(facts, {})
    assert stale.verdict(facts, {})["verdict"] == "unclear" and len(calls) == 2


def test_a_queued_judging_is_never_queued_twice(judge, monkeypatch):
    facts, calls, _ = judge
    queued = []
    held = type("Held", (), {"submit": lambda self, *a: queued.append(a)})
    monkeypatch.setattr(stale, "_pool", held())
    stale.verdict(facts, {})
    later = time.time() + 10 * stale.RETRY  # a long queue: still one job for it
    monkeypatch.setattr(stale.time, "time", lambda: later)
    assert stale.verdict(facts, {}) is None and len(queued) == 1 and not calls


def test_the_model_reads_the_last_turns_by_who_said_them(tmp_path):
    path = tmp_path / "t.jsonl"
    _write(path, [
        {"type": "user", "origin": {"kind": "human"}, "message": {"content": "Fix the link."}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Fixed."},
                                                       {"type": "tool_use", "name": "Edit"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Want a test?"}]}},
        {"type": "user", "message": {"content": "A peer's note."}},
        {"type": "assistant", "isSidechain": True, "message": {"content": "sub-agent chatter"}},
    ])
    assert transcript.turns(path, 3) == [("user", "Fix the link."),
                                         ("assistant", "Fixed.\n\nWant a test?"),
                                         ("message", "A peer's note.")]
    assert transcript.turns(path, 1, chars=4) == [("message", "ote.")]
