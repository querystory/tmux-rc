"""transcript.last_reply: the agent's latest message in its current turn, read from a
Claude or Codex session file located from the pane."""

import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from openbus import transcript
from openbus.tmux import Pane

SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _write(path, entries, junk=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(junk + "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def _registration():
    """The test process, registered as Claude would register it."""
    pid = os.getpid()
    return {"pid": pid, "sessionId": SID, "procStart": transcript._started(pid)}


def _pane(pid):
    return Pane("work", "0", "node", "0", "%0", "node", "t", "/x", pid=pid)


@pytest.fixture
def homes(tmp_path):
    return tmp_path  # conftest points both agent homes under it


def _say(role, content, **extra):
    if role == "user" and isinstance(content, str):
        extra = {"origin": {"kind": "human"}, **extra}  # a person typed it
    return {"type": role, "message": {"role": role, "content": content}, **extra}


def test_claude_reply_from_the_session_running_under_the_pane(homes):
    # This test process stands in for Claude; its parent is the pane's shell.
    _write(homes / "claude/sessions/1.json", [_registration()])
    # Registered before its transcript exists: found once it appears.
    assert transcript.last_reply(_pane(str(os.getppid())), "") is None
    _write(homes / f"claude/projects/-x/{SID}.jsonl", [
        _say("user", "first ask"),
        _say("assistant", [{"type": "text", "text": "old reply"}]),
        _say("user", "second ask"),
        _say("assistant", [{"type": "text", "text": "Run this:"}]),
        _say("assistant", [{"type": "tool_use", "name": "Bash"}]),
        _say("user", [{"type": "tool_result", "content": "ok"}]),
        _say("assistant", [{"type": "text", "text": "sidechain"}], isSidechain=True),
        _say("assistant", [{"type": "thinking"}, {"type": "text", "text": "Done."}]),
        _say("user", "<system-reminder>x</system-reminder>", isMeta=True, origin=None),
        _say("user", "<task-notification>x", origin={"kind": "task-notification"}),
        _say("user", "malformed", origin="human"),
    ])
    assert transcript.last_reply(_pane(str(os.getppid())), "") == "Done."
    # The turn stands still with the conversation, and moves on with it.
    pane, path = _pane(str(os.getppid())), homes / f"claude/projects/-x/{SID}.jsonl"
    turn = transcript.turn(pane, "")
    assert turn and transcript.turn(pane, "") == turn
    with path.open("a") as f:  # bookkeeping is not the conversation moving on
        f.write(json.dumps({"type": "system", "subtype": "turn_duration"}) + "\n")
        f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count"}}) + "\n")
        f.write(json.dumps(_say("assistant", [{"type": "text", "text": "x"}], isSidechain=True))
                + "\n")
    assert transcript.turn(pane, "") == turn
    with path.open("a") as f:
        f.write(json.dumps(_say("user", "third ask")) + "\n")
    assert transcript.turn(pane, "") not in (turn, None)
    # The cached registration is rechecked: once its process is gone, so is its reply.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(transcript, "_started", lambda pid: None)
        assert transcript.last_reply(_pane(str(os.getppid())), "") is None
    # The same pid registered by a process that started at another time is stale.
    _write(homes / "claude/sessions/1.json",
           [{"pid": os.getpid(), "sessionId": SID, "procStart": "1"}])
    assert transcript.last_reply(_pane(str(os.getppid())), "") is None
    # A process under some other pane is not this pane's agent.
    assert transcript.last_reply(_pane("999999999"), "") is None
    # Two under the pane (one suspended behind the other): which is on screen is unknown.
    _write(homes / "claude/sessions/1.json", [_registration()])
    _write(homes / "claude/sessions/2.json", [_registration()])
    assert transcript._claude_file(_pane(str(os.getppid()))) is None
    # Once one of them has exited, the other is the pane's again.
    real = transcript._started
    with pytest.MonkeyPatch.context() as mp:
        calls = iter([real(os.getpid()), None])
        mp.setattr(transcript, "_started", lambda pid: next(calls, real(pid)))
        assert transcript._claude_file(_pane(str(os.getppid()))) is not None


def test_claude_new_user_message_clears_the_reply(homes):
    _write(homes / "claude/sessions/1.json", [_registration()])
    _write(homes / f"claude/projects/-x/{SID}.jsonl", [
        _say("assistant", [{"type": "text", "text": "old reply"}]),
        _say("user", [{"type": "text", "text": "next"}], promptSource="sdk"),
    ])
    assert transcript.last_reply(_pane(str(os.getppid())), "") is None


def test_codex_reply_from_the_thread_named_in_the_status_bar(homes, monkeypatch):
    monkeypatch.setattr(transcript, "_programs", lambda pid: {"codex"} if pid == "7" else set())
    def item(kind, text=None, tag="Text"):
        content = [{"type": tag, "text": text}] if text else []
        return {"type": "event_msg",
                "payload": {"type": "item_completed", "item": {"type": kind, "content": content}}}
    # A line that isn't JSON (a write cut short) is skipped, not fatal.
    _write(homes / f"codex/sessions/2026/10/09/rollout-2026-10-09T09-00-00-{SID}.jsonl",
           [item("UserMessage"), item("AgentMessage", "old"), item("UserMessage"),
            item("AgentMessage", "new", tag="text"), item("Reasoning")], junk='{"cut":')
    status = f"› Ask Codex to do anything\n  {SID} · gpt-6-sol medium · ~/src/app · Ready"
    assert transcript.last_reply(_pane("7"), status) == "new"
    # The same footer printed in a pane not running Codex is just text.
    assert transcript.last_reply(_pane("8"), status) is None
    # Resumed, the thread continues in a segment file, here in the older flat shapes.
    today = time.strftime("%Y/%m/%d")  # a resume writes its segment in today's folder
    resumed = homes / f"codex/sessions/{today}/rollout-2026-10-10T09-00-00-{SID}_seg.jsonl"
    flat = [{"type": "event_msg", "payload": {"type": t, "message": m}}
            for t, m in (("agent_message", "stale"), ("user_message", "go on"),
                         ("agent_message", "resumed"))]
    _write(resumed, flat)
    assert transcript.last_reply(_pane("7"), status) == "resumed"
    turn = transcript.turn(_pane("7"), status)  # these shapes move the turn on, too
    _write(resumed, flat[:2])
    assert transcript.turn(_pane("7"), status) not in (turn, None)
    assert transcript.last_reply(_pane("7"), status) is None
    assert transcript.last_reply(_pane("7"), "› Ready\n  gpt-6-sol · ~/src/app") is None


def test_codex_turn_open_from_its_rollout(homes, monkeypatch):
    monkeypatch.setattr(transcript, "_programs", lambda pid: {"codex"})
    path = homes / f"codex/sessions/2026/10/09/rollout-2026-10-09T09-00-00-{SID}.jsonl"
    status = f"› Ask Codex to do anything\n  {SID} · gpt-6-sol medium · ~/src/app · Ready"
    def event(kind):
        return json.dumps({"type": "event_msg", "payload": {"type": kind}}) + "\n"
    _write(path, [])
    assert transcript.turn_live(_pane("7"), status) is None  # no turn yet
    with path.open("a") as f:
        f.write(event("task_started") + event("item_completed") + '{"cut":')
    assert transcript.turn_live(_pane("7"), status) is True
    # Read on from where it stopped: the cut line, finished, counts once it is whole.
    with path.open("a") as f:
        f.write("1}\n" + event("task_complete"))
    assert transcript.turn_live(_pane("7"), status) is False
    with path.open("a") as f:
        f.write(event("task_started") + event("turn_aborted"))
    assert transcript.turn_live(_pane("7"), status) is False
    assert transcript.turn_live(_pane("7"), "› Ask Codex to do anything") is None
    # Fit to a phone, the bar is cut to its thread and a clipped model, dimmed.
    with path.open("a") as f:
        f.write(event("task_started"))
    narrow = f"⟪/dim⟫› Ask Codex to do anything\n\n  ⟪/dim⟫{SID} · GPT-6.1-…"
    assert transcript.turn_live(_pane("7"), narrow) is True
    assert transcript.turn_live(_pane("7"), f"›\n  {SID} · gpt-6.1-sol high") is True
    # A model cut to its first letters, or crowded out by a warnings segment, still counts.
    assert transcript.turn_live(_pane("7"), f"›\n  {SID} · GPT-6-So…") is True
    warned = f"›\n  ⟪/dim⟫{SID} · GPT…  ⚠ 2 warnings · f2 to view"
    assert transcript.turn_live(_pane("7"), warned) is True
    # A bare id on the bottom row is output naming some other thread, not the bar.
    decoy = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    path.with_name(f"rollout-2026-10-09T08-00-00-{decoy}.jsonl").write_text(event("task_started"))
    assert transcript.turn_live(_pane("7"), f"› ps\n{decoy}") is None
    assert transcript.turn_live(_pane("7"), f"› ps\n  41 codex resume {decoy}") is None
    # Copied over by a shorter session whose turn is closed: read afresh, not from the
    # old offset.
    path.unlink()
    path.write_text(event("task_started") + event("task_complete"))
    assert transcript.turn_live(_pane("7"), status) is False
    # A bar without the id (cut to a phone's width, or not configured to show it): the
    # thread the pane's title names, by Codex's index, and only that one.
    path.write_text(event("task_started"))
    monkeypatch.setattr(transcript, "_host_tool", lambda pane: "codex")  # Codex in front
    bare = "› Ask Codex to do anything\n  gpt-6-sol medium · ~/src/app · Plan a garden…"
    titled = replace(_pane("7"), title="Plan a garden | app")
    assert transcript.turn_live(titled, bare) is None  # no index yet
    _write(homes / "codex/session_index.jsonl", [{"id": SID, "thread_name": "Plan a garden"}])
    assert transcript.turn_live(titled, bare) is True
    assert transcript.codex_session(titled, bare) == (homes / "codex", SID)
    assert transcript.turn_live(replace(titled, title="Bake bread | app"), bare) is None


def test_claude_model_from_its_latest_assistant_record(homes):
    _write(homes / "claude/sessions/1.json", [_registration()])
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    pane = _pane(str(os.getppid()))
    def ran(model, **extra):
        return {"type": "assistant", "message": {"role": "assistant", "model": model,
                                                 "content": []}, **extra}
    _write(path, [_say("user", "hi")])
    assert transcript.model(pane, "") is None  # a brand-new session: the screen's, if any
    with path.open("a") as f:
        for e in (ran("claude-sonnet-5"), _say("user", "switch"), ran("claude-opus-5-5")):
            f.write(json.dumps(e) + "\n")
    assert transcript.model(pane, "") == "Opus 5.5"
    # Neither a subagent's model nor a message Claude wrote itself is the pane's.
    with path.open("a") as f:
        f.write(json.dumps(ran("claude-haiku-5", isSidechain=True)) + "\n")
        f.write(json.dumps(ran("<synthetic>")) + "\n")
    assert transcript.model(pane, "") == "Opus 5.5"
    with path.open("a") as f:  # a dated id reads as the status line names it
        f.write(json.dumps(ran("claude-haiku-4-5-20251001")) + "\n")
    assert transcript.model(pane, "") == "Haiku 4.5"
    assert transcript.model(_pane("999999999"), "") is None  # not this pane's agent


def test_codex_model_from_its_latest_turn_context(homes, monkeypatch):
    monkeypatch.setattr(transcript, "_programs", lambda pid: {"codex"})
    path = homes / f"codex/sessions/2026/10/09/rollout-2026-10-09T09-00-00-{SID}.jsonl"
    status = f"› Ask Codex to do anything\n  {SID} · GPT-6…"
    def context(model):
        return {"type": "turn_context", "payload": {"cwd": "/x", "model": model}}
    _write(path, [context("gpt-6-sol"), {"type": "event_msg", "payload": {"type": "task_started"}},
                  context("gpt-6.1-sol")])
    assert transcript.model(_pane("7"), status) == "gpt-6.1-sol"  # Codex shows its id as is
    assert transcript.turn_live(_pane("7"), status) is True  # one read serves both


def test_said_at_decodes_each_file_once_until_it_changes(tmp_path, monkeypatch):
    def write(path, at):
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))
        path.write_text(json.dumps({"type": "assistant", "timestamp": stamp}) + "\n")
    now = 2_000_000_000
    main = tmp_path / "s.jsonl"
    write(main, now - 100)
    for i in range(1100):  # more subagents than the 1,024-entry cache this replaced held
        write(tmp_path / f"s/subagents/a-{i}.jsonl", now - 10_000 - i)
    (tmp_path / "s/subagents/a-0.jsonl").write_text("not json\n")  # unreadable: unknown
    monkeypatch.setattr(transcript, "_said", transcript.OrderedDict())
    transcript._entries.cache_clear()
    decoded = []
    real = transcript._read_entries
    monkeypatch.setattr(transcript, "_read_entries",
                        lambda f, *a: decoded.append(f.name) or real(f, *a))
    assert transcript.said_at(main) is None  # one unknown file keeps the answer unknown
    assert len(decoded) == 1101
    assert transcript.said_at(main) is None and len(decoded) == 1101  # nothing decoded again
    write(tmp_path / "s/subagents/a-0.jsonl", now - 5)  # it changed: read again, alone
    assert transcript.said_at(main) == pytest.approx(now - 5) and len(decoded) == 1102


def test_said_at_tries_a_failed_read_again(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z"}) + "\n")
    monkeypatch.setattr(transcript, "_said", transcript.OrderedDict())
    transcript._entries.cache_clear()
    opened = Path.open

    def broken(self, *a, **k):
        if self == path:
            raise OSError("for now")
        return opened(self, *a, **k)
    monkeypatch.setattr(Path, "open", broken)
    stamp = transcript._stamp(path)
    assert transcript._entries(path, stamp) == ()  # another caller's read fails: empty, uncached
    assert transcript.said_at(path) is None
    monkeypatch.setattr(Path, "open", opened)  # the same file, the same stamp, readable again
    assert transcript.said_at(path) is not None
    assert transcript._entries(path, stamp)  # and the shared reader sees it too


def test_said_at_keeps_an_unreadably_long_record_unknown(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "assistant", "content": "x" * transcript._TAIL}) + "\n")
    monkeypatch.setattr(transcript, "_said", transcript.OrderedDict())
    reads = []
    real = transcript._read_entries
    monkeypatch.setattr(transcript, "_read_entries", lambda *a: reads.append(1) or real(*a))
    transcript._entries.cache_clear()
    assert transcript.said_at(path) is None
    transcript._entries.cache_clear()  # the shared reader evicted it meanwhile
    assert transcript.said_at(path) is None
    assert len(reads) == 1  # read once, kept unknown until the file changes


def test_said_at_tries_a_read_that_fails_after_opening_again(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z"}) + "\n")
    monkeypatch.setattr(transcript, "_said", transcript.OrderedDict())
    transcript._entries.cache_clear()
    opened = Path.open

    class Failing:  # opens, then its read fails
        def __init__(self, f):
            self.f = f
        def __enter__(self):
            return self
        def __exit__(self, *a):
            self.f.close()
        def seek(self, *a):
            return self.f.seek(*a)
        def read(self, *a):
            raise OSError("read failed")
    monkeypatch.setattr(Path, "open", lambda self, *a, **k: Failing(opened(self, *a, **k))
                        if self == path else opened(self, *a, **k))
    assert transcript.said_at(path) is None
    monkeypatch.setattr(Path, "open", opened)
    assert transcript.said_at(path) is not None  # same stamp: nothing failed was kept
    assert transcript._entries(path, transcript._stamp(path))  # nor in the shared reader


def test_said_at_and_the_reply_share_one_read(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
                                "message": {"content": [{"type": "text", "text": "hi"}]}}) + "\n")
    monkeypatch.setattr(transcript, "_said", transcript.OrderedDict())
    transcript._entries.cache_clear()
    reads = []
    real = transcript._read_entries
    monkeypatch.setattr(transcript, "_read_entries", lambda *a: reads.append(1) or real(*a))
    transcript.said_at(path)
    transcript._entries(path, transcript._stamp(path))  # what the reply and turn readers use
    assert len(reads) == 1
