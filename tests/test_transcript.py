"""transcript.last_reply: the agent's latest message in its current turn, read from a
Claude or Codex session file located from the pane."""

import concurrent.futures
import contextvars
import fcntl
import json
import os
import subprocess
import sys
import select
import shlex
import signal
import sqlite3
import termios
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from openbus import antigravity, plan_usage, tmux, transcript
from openbus.tmux import Pane

SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"


def _write(path, entries, junk=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(junk + "".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


def _append(path, *entries):
    """Add records to a session file; a str goes in as is."""
    with path.open("a") as f:
        f.writelines(e if isinstance(e, str) else json.dumps(e) + "\n" for e in entries)


def _bump_mtime(folder, ms=1):
    """Move the folder's clock on: two writes in one tick of it would read as none."""
    st = folder.stat()
    os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns + ms * 1_000_000))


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
    _write(homes / f"claude/sessions/{os.getpid()}.json", [_registration()])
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
    _write(homes / f"claude/sessions/{os.getpid()}.json",
           [{"pid": os.getpid(), "sessionId": SID, "procStart": "1"}])
    assert transcript.last_reply(_pane(str(os.getppid())), "") is None
    # A process under some other pane is not this pane's agent.
    assert transcript.last_reply(_pane("999999999"), "") is None
    # Two under the pane (one suspended behind the other): which is on screen is unknown.
    _write(homes / f"claude/sessions/{os.getpid()}.json", [_registration()])
    other = subprocess.Popen(["sleep", "60"])
    _write(homes / f"claude/sessions/{other.pid}.json", [{
        "pid": other.pid, "sessionId": SID, "procStart": transcript._started(other.pid)}])
    try:
        assert transcript._claude_file(_pane(str(os.getppid()))) is None
    finally:
        other.kill()
        other.wait()
    # Once one of them has exited, the other is the pane's again.
    assert transcript._claude_file(_pane(str(os.getppid()))) == path


def test_a_registration_is_read_and_its_transcript_looked_for_once(homes, monkeypatch):
    """An account holds one registration per Claude running and one folder per project: a
    pane that read them all, several times a tick, took most of the watcher's time."""
    pane, pid = _pane(str(os.getppid())), os.getpid()
    _write(homes / f"claude/sessions/{pid}.json", [_registration()])
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    _write(path, [_say("assistant", "hi")])
    read, globbed = [], []
    text, glob = Path.read_text, Path.glob
    monkeypatch.setattr(Path, "read_text", lambda p, **k: read.append(p) or text(p, **k))
    monkeypatch.setattr(Path, "glob", lambda p, g: globbed.append(g) or glob(p, g))
    assert transcript._claude_file(pane) == transcript._claude_file(pane) == path
    assert (len(read), len(globbed)) == (1, 1)
    moved = homes / f"claude/projects/-y/{SID}.jsonl"  # gone from there: looked for again
    moved.parent.mkdir()
    path.rename(moved)
    assert transcript._claude_file(pane) == moved


def test_a_reused_pids_claude_is_the_new_panes(homes, monkeypatch):
    """A crash leaves the file; a new Claude under that pid, in another pane, writes over it.
    The old pane may be gone, so the new one's own look must find it."""
    pid, above = os.getpid(), [70]
    file = homes / f"claude/sessions/{pid}.json"
    _write(file, [{**_registration(), "pid": str(pid)}])  # the pid as text reads the same

    def ancestors(p):
        assert p == pid  # a number, as tmux.ancestors compares it
        return [p, *above]
    monkeypatch.setattr(transcript.tmux, "ancestors", ancestors)
    assert transcript.claude_session(_pane("70"))
    assert transcript.claude_session(_pane("80")) is None
    above[:] = [80]
    assert transcript.claude_session(_pane("70")) is None  # moved out, its file untouched
    file.write_text(json.dumps({**_registration(), "status": "busy"}))
    assert transcript.claude_session(_pane("80"))["pid"] == pid
    assert transcript.claude_session(_pane("70")) is None


def test_a_claude_started_off_its_launchers_main_thread_is_still_the_panes(homes):
    """Linux lists a child under the thread that started it: a launcher written in Rust or
    Go has its Claude in no list of the main thread's children."""
    code = ("import subprocess, threading, sys\n"
            "def run():\n p = subprocess.Popen(['sleep', '60']); print(p.pid, flush=True)\n"
            " sys.stdin.read(); p.kill(); p.wait()\n"
            "threading.Thread(target=run).start()")
    with subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as launcher:
        pid = int(launcher.stdout.readline())
        _write(homes / f"claude/sessions/{pid}.json", [{
            "pid": pid, "sessionId": SID, "procStart": transcript._started(pid)}])
        assert (transcript.claude_session(_pane(str(launcher.pid))) or {}).get("pid") == pid
        launcher.stdin.close()


def test_claude_new_user_message_clears_the_reply(homes):
    _write(homes / f"claude/sessions/{os.getpid()}.json", [_registration()])
    _write(homes / f"claude/projects/-x/{SID}.jsonl", [
        _say("assistant", [{"type": "text", "text": "old reply"}]),
        _say("user", [{"type": "text", "text": "next"}], promptSource="sdk"),
    ])
    assert transcript.last_reply(_pane(str(os.getppid())), "") is None


@pytest.mark.parametrize("message", [
    {"type": "agent_message", "message": "done"},
    {"type": "item_completed", "item": {"type": "UserMessage", "content": []}}])
def test_codex_messages_written_as_events_date_the_conversation(tmp_path, message):
    path = tmp_path / "rollout.jsonl"
    _write(path, [
        {"type": "response_item", "timestamp": "2026-10-09T09:00:00Z", "payload": {}},
        {"type": "event_msg", "timestamp": "2026-10-09T10:00:00Z", "payload": message},
        {"type": "event_msg", "timestamp": "2026-10-09T11:00:00Z",
         "payload": {"type": "token_count"}},
        {"type": "event_msg", "timestamp": "2026-10-09T12:00:00Z",  # malformed: not a message
         "payload": {"type": ["agent_message"]}}])
    assert transcript.said_at(path) == datetime(2026, 10, 9, 10, tzinfo=UTC).timestamp()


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
        return {"type": "event_msg", "payload": {"type": kind}}
    _write(path, [])
    assert transcript.turn_live(_pane("7"), status) is None  # no turn yet
    _append(path, event("task_started"), event("item_completed"), '{"cut":')
    assert transcript.turn_live(_pane("7"), status) is True
    # Read on from where it stopped: the cut line, finished, counts once it is whole.
    _append(path, "1}\n", event("task_complete"))
    assert transcript.turn_live(_pane("7"), status) is False
    _append(path, event("task_started"), event("turn_aborted"))
    assert transcript.turn_live(_pane("7"), status) is False
    assert transcript.turn_live(_pane("7"), "› Ask Codex to do anything") is None
    # Fit to a phone, the bar is cut to its thread and a clipped model, dimmed.
    _append(path, event("task_started"))
    narrow = f"⟪/dim⟫› Ask Codex to do anything\n\n  ⟪/dim⟫{SID} · GPT-6.1-…"
    assert transcript.turn_live(_pane("7"), narrow) is True
    assert transcript.turn_live(_pane("7"), f"›\n  {SID} · gpt-6.1-sol high") is True
    # A model cut to its first letters, or crowded out by a warnings segment, still counts.
    assert transcript.turn_live(_pane("7"), f"›\n  {SID} · GPT-6-So…") is True
    warned = f"›\n  ⟪/dim⟫{SID} · GPT…  ⚠ 2 warnings · f2 to view"
    assert transcript.turn_live(_pane("7"), warned) is True
    # A bare id on the bottom row is output naming some other thread, not the bar.
    decoy = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    _write(path.with_name(f"rollout-2026-10-09T08-00-00-{decoy}.jsonl"), [event("task_started")])
    assert transcript.turn_live(_pane("7"), f"› ps\n{decoy}") is None
    assert transcript.turn_live(_pane("7"), f"› ps\n  41 codex resume {decoy}") is None
    # Copied over by a shorter session whose turn is closed: read afresh, not from the
    # old offset.
    path.unlink()
    _write(path, [event("task_started"), event("task_complete")])
    assert transcript.turn_live(_pane("7"), status) is False
    # A bar without the id (cut to a phone's width, or not configured to show it): the
    # thread the pane's title names, by Codex's index, and only that one.
    _write(path, [event("task_started")])
    monkeypatch.setattr(transcript, "_host_tool", lambda pane: "codex")  # Codex in front
    bare = "› Ask Codex to do anything\n  gpt-6-sol medium · ~/src/app · Plan a garden…"
    titled = replace(_pane("7"), title="Plan a garden | app")
    assert transcript.turn_live(titled, bare) is None  # no index yet
    _write(homes / "codex/session_index.jsonl", [{"id": SID, "thread_name": "Plan a garden"}])
    assert transcript.turn_live(titled, bare) is True
    assert transcript.codex_session(titled, bare) == (homes / "codex", SID)
    assert transcript.turn_live(replace(titled, title="Bake bread | app"), bare) is None


def test_claude_model_from_its_latest_assistant_record(homes):
    _write(homes / f"claude/sessions/{os.getpid()}.json", [_registration()])
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    pane = _pane(str(os.getppid()))
    def ran(model, **extra):
        return {"type": "assistant", "message": {"role": "assistant", "model": model,
                                                 "content": []}, **extra}
    _write(path, [_say("user", "hi")])
    assert transcript.model(pane, "") is None  # a brand-new session: the screen's, if any
    _append(path, ran("claude-sonnet-5"), _say("user", "switch"), ran("claude-opus-5-5"))
    assert transcript.model(pane, "") == "Opus 5.5"
    # Neither a subagent's model nor a message Claude wrote itself is the pane's.
    _append(path, ran("claude-haiku-5", isSidechain=True), ran("<synthetic>"))
    assert transcript.model(pane, "") == "Opus 5.5"
    _append(path, ran("claude-haiku-4-5-20251001"))  # a dated id reads as the status line names it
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
    transcript._cached_entries.cache_clear()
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
    transcript._cached_entries.cache_clear()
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
    transcript._cached_entries.cache_clear()
    assert transcript.said_at(path) is None
    transcript._cached_entries.cache_clear()  # the shared reader evicted it meanwhile
    assert transcript.said_at(path) is None
    assert len(reads) == 1  # read once, kept unknown until the file changes


def test_said_at_tries_a_read_that_fails_after_opening_again(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:00Z"}) + "\n")
    monkeypatch.setattr(transcript, "_said", transcript.OrderedDict())
    transcript._cached_entries.cache_clear()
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
    transcript._cached_entries.cache_clear()
    reads = []
    real = transcript._read_entries
    monkeypatch.setattr(transcript, "_read_entries", lambda *a: reads.append(1) or real(*a))
    transcript.said_at(path)
    transcript._entries(path, transcript._stamp(path))  # what the reply and turn readers use
    assert len(reads) == 1


def test_codex_rollout_index_scans_only_today_on_new_session(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    tid_a = "11111111-2222-4333-8444-555555555555"
    tid_b = "22222222-3333-4444-8555-666666666666"
    tid_c = "33333333-4444-4555-8666-777777777777"
    missing = "44444444-5555-4666-8777-888888888888"
    monkeypatch.setattr(transcript.time, "strftime", lambda fmt: "2026/10/10")
    hist1 = home / "sessions/2020/01/05"
    hist2 = home / "sessions/2020/01/06"
    old_a = hist1 / f"rollout-2020-01-05T09-00-00-{tid_a}.jsonl"
    _write(old_a, [])
    hist2.mkdir(parents=True)

    assert transcript._codex_rollout(home, tid_a) == old_a

    scanned: list[Path] = []
    real_scandir = os.scandir

    def spy_scandir(path):
        scanned.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", spy_scandir)

    # A new session in today's folder scans only today, never historical date folders.
    today = home / "sessions/2026/10/10"
    today_b = today / f"rollout-2026-10-10T10-00-00-{tid_b}.jsonl"
    _write(today_b, [])
    assert transcript._codex_rollout(home, tid_a) == old_a
    assert transcript._codex_rollout(home, tid_b) == today_b
    assert scanned == [today]

    # Steady state with today unchanged scans nothing.
    scanned.clear()
    assert transcript._codex_rollout(home, tid_a) == old_a
    assert transcript._codex_rollout(home, tid_b) == today_b
    assert scanned == []

    # A brand-new thread added to a historical dir is found without rescanning untouched days.
    hist_c = hist2 / f"rollout-2020-01-06T12-00-00-{tid_c}.jsonl"
    _write(hist_c, [])
    _bump_mtime(hist2)
    assert transcript._codex_rollout(home, tid_c) == hist_c
    assert hist1 not in scanned
    assert hist2 in scanned

    # An absent thread is negative-cached so repeated lookups do not rescan.
    assert transcript._codex_rollout(home, missing) is None
    scanned.clear()
    assert transcript._codex_rollout(home, missing) is None
    assert scanned == []


def test_codex_rollout_index_resume_midnight_and_deletion(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    tid_a = "55555555-6666-4777-8888-999999999999"
    tid_late = "66666666-7777-4888-8999-aaaaaaaaaaaa"
    tid_next = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
    clock = ["2020/01/06"]
    monkeypatch.setattr(transcript.time, "strftime", lambda fmt: clock[0])

    old_a = home / f"sessions/2020/01/05/rollout-2020-01-05T09-00-00-{tid_a}.jsonl"
    _write(old_a, [])
    assert transcript._codex_rollout(home, tid_a) == old_a

    # Resumed in today's folder: supersedes the older rollout.
    day6 = home / "sessions/2020/01/06"
    resumed_a = day6 / f"rollout-2020-01-06T10-00-00-{tid_a}_0001.jsonl"
    _write(resumed_a, [])
    assert transcript._codex_rollout(home, tid_a) == resumed_a

    # Midnight rollover: rollouts written to yesterday's dir just before midnight (both a
    # newer segment of an already-indexed thread and a new thread) are picked up when the
    # clock advances, even when the first post-midnight lookup is the known thread.
    resumed_a_late = day6 / f"rollout-2020-01-06T23-59-58-{tid_a}_0002.jsonl"
    late = day6 / f"rollout-2020-01-06T23-59-59-{tid_late}.jsonl"
    _write(resumed_a_late, [])
    _write(late, [])
    _bump_mtime(day6)
    clock[0] = "2020/01/07"
    day7 = home / "sessions/2020/01/07"
    day7_file = day7 / f"rollout-2020-01-07T00-00-02-{tid_next}.jsonl"
    _write(day7_file, [])
    assert transcript._codex_rollout(home, tid_a) == resumed_a_late
    assert transcript._codex_rollout(home, tid_late) == late
    assert transcript._codex_rollout(home, tid_next) == day7_file

    # Deleting the resumed files falls back to the older rollout; deleting that yields None.
    resumed_a_late.unlink()
    assert transcript._codex_rollout(home, tid_a) == resumed_a
    resumed_a.unlink()
    assert transcript._codex_rollout(home, tid_a) == old_a
    old_a.unlink()
    assert transcript._codex_rollout(home, tid_a) is None

    # cache_clear drops the index so a newer historical segment added off-today is loaded.
    day6_newer = day6 / f"rollout-2020-01-06T23-59-59-{tid_late}_2.jsonl"
    _write(day6_newer, [])
    _bump_mtime(day6)
    assert transcript._codex_rollout(home, tid_late) == late
    transcript._codex_rollout.cache_clear()
    assert transcript._codex_rollout(home, tid_late) == day6_newer


def test_codex_rollout_index_imports_errors_and_broken_links(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    tid_known = "12121212-3434-4565-8787-909090909090"
    tid_imported = "23232323-4545-4676-8898-a1a1a1a1a1a1"
    tid_retry = "34343434-5656-4787-89a9-b2b2b2b2b2b2"
    tid_sibling = "45454545-6767-4898-8aba-c3c3c3c3c3c3"
    now = [100.0]
    monkeypatch.setattr(transcript.time, "strftime", lambda fmt: "2026/10/10")
    monkeypatch.setattr(transcript.time, "monotonic", lambda: now[0])

    hist1 = home / "sessions/2020/01/05"
    hist_clean = home / "sessions/2020/01/06"
    hist_link = home / "sessions/2020/01/09"
    old_known = hist1 / f"rollout-2020-01-05T09-00-00-{tid_known}.jsonl"
    _write(old_known, [])
    hist_clean.mkdir(parents=True)
    hist_link.mkdir(parents=True)

    # Broken symlink in its own folder must never shadow a valid rollout, while hist_clean
    # scans cleanly and has its stamp recorded.
    target = tmp_path / "returned-target.jsonl"
    broken = hist_link / f"rollout-2020-01-09T12-00-00-{tid_known}_9.jsonl"
    broken.symlink_to(target)
    assert transcript._codex_rollout(home, tid_known) == old_known
    assert transcript._codex_rollout(home, tid_imported) is None

    # After the periodic refresh window, imports into a previously-clean historical folder
    # update both known threads and previously-missing threads via its changed mtime.
    newer_known = hist_clean / f"rollout-2020-01-06T10-00-00-{tid_known}_2.jsonl"
    imported = hist_clean / f"rollout-2020-01-06T11-00-00-{tid_imported}.jsonl"
    _write(newer_known, [])
    _write(imported, [])
    _bump_mtime(hist_clean)
    now[0] += transcript._HISTORY_REFRESH_S
    assert transcript._codex_rollout(home, tid_known) == newer_known
    assert transcript._codex_rollout(home, tid_imported) == imported

    # When the broken symlink's target returns, periodic refresh discovers it without a dir mtime
    # bump because hist_link was not marked clean while the dangling symlink existed.
    _write(target, [])
    now[0] += transcript._HISTORY_REFRESH_S
    assert transcript._codex_rollout(home, tid_known) == broken

    # One unreadable entry yielded first must not hide other valid rollouts in the same day dir.
    hist4 = home / "sessions/2020/01/08"
    good_sibling = hist4 / f"rollout-2020-01-08T10-00-00-{tid_sibling}.jsonl"
    _write(good_sibling, [])
    bad_name = f"rollout-2020-01-08T09-00-00-{tid_known}_bad.jsonl"
    _write(hist4 / bad_name, [])
    real_scandir = os.scandir

    class _BadEntry:
        name = bad_name
        path = str(hist4 / bad_name)

        def is_file(self, *, follow_symlinks=True):
            raise PermissionError("unreadable link")

    class _WrappedScan:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            entries = list(self._inner.__enter__())
            return [_BadEntry(), *(e for e in entries if e.name != bad_name)]

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    # A transient OSError scanning a folder is retried on the periodic schedule, not every tick.
    hist3 = home / "sessions/2020/01/07"
    retry_file = hist3 / f"rollout-2020-01-07T09-00-00-{tid_retry}.jsonl"
    _write(retry_file, [])
    fail = [True]
    hist3_attempts = [0]

    def flaky_scandir(path):
        p = Path(path)
        if p == hist4:
            return _WrappedScan(real_scandir(path))
        if p == hist3:
            hist3_attempts[0] += 1
            if fail[0]:
                raise PermissionError("transient")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", flaky_scandir)
    assert transcript._codex_rollout(home, tid_sibling) == good_sibling
    assert transcript._codex_rollout(home, tid_retry) is None
    before_repeat = hist3_attempts[0]
    assert transcript._codex_rollout(home, tid_retry) is None
    assert hist3_attempts[0] == before_repeat  # gated until the refresh interval elapses
    fail[0] = False
    now[0] += transcript._HISTORY_REFRESH_S
    assert transcript._codex_rollout(home, tid_retry) == retry_file

    # An OSError from path.exists() degrades cleanly to None instead of raising.
    real_exists = Path.exists

    def denied_exists(self):
        if self == retry_file:
            raise PermissionError("denied")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", denied_exists)
    assert transcript._codex_rollout(home, tid_retry) is None

    # Eviction removes only the least-recently-used home, keeping active homes cached.
    transcript._codex_rollout.cache_clear()
    homes = [tmp_path / f"acct-{i}" for i in range(65)]
    for h in homes[:64]:
        transcript._codex_rollout(h, tid_known)
    transcript._codex_rollout(homes[0], tid_known)  # refresh acct-0 so acct-1 is LRU
    transcript._codex_rollout(homes[64], tid_known)
    assert homes[0] in transcript._rollouts
    assert homes[1] not in transcript._rollouts
    assert homes[64] in transcript._rollouts
    assert len(transcript._rollouts) == 64


def test_codex_rollout_index_concurrent_lookups(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    monkeypatch.setattr(transcript.time, "strftime", lambda fmt: "2026/10/10")
    today = home / "sessions/2026/10/10"
    stable = {}
    for i in range(6):
        tid = f"0000000{i}-1111-4222-8333-444444444444"
        path = home / f"sessions/2020/01/0{i + 1}/rollout-2020-01-0{i + 1}T09-00-00-{tid}.jsonl"
        _write(path, [])
        stable[tid] = path
    churn_tid = "99999999-1111-4222-8333-444444444444"

    def reader(tid: str, expected: Path) -> None:
        for _ in range(40):
            assert transcript._codex_rollout(home, tid) == expected

    def writer() -> None:
        for n in range(15):
            extra = today / f"rollout-2026-10-10T10-00-{n:02d}-{churn_tid}_{n}.jsonl"
            _write(extra, [])
            _bump_mtime(today, n + 1)
            got = transcript._codex_rollout(home, churn_tid)
            assert got is not None and got.exists()
            extra.unlink()
            transcript._codex_rollout(home, churn_tid)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(reader, tid, path) for tid, path in stable.items()]
        futs.append(pool.submit(writer))
        for fut in futs:
            fut.result()


def test_rollout_thread_parses_known_filename_shapes():
    seg = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
    assert transcript._rollout_thread(f"rollout-2026-10-09T09-00-00-{SID}.jsonl") == SID
    assert transcript._rollout_thread(f"rollout-2026-10-09T09-00-00-{SID}_{seg}.jsonl") == SID
    assert transcript._rollout_thread(f"rollout-2026-10-09T09-00-{SID}.jsonl") == SID
    assert transcript._rollout_thread("rollout-2-t7.jsonl") == "t7"
    assert transcript._rollout_thread("rollout-2026-01-01T09-00-00-t1_1.jsonl") == "t1"
    assert transcript._rollout_thread("rollout-x.jsonl") is None
    assert transcript._rollout_thread("other-2026-10-09T09-00-00-t1.jsonl") is None
def test_read_pane_resolves_claude_and_codex_once(homes, monkeypatch):
    """Watcher._read_pane asks for reply, live turn, turn token and model together: resolve
    the pane's transcript once rather than four times."""
    pane = _pane(str(os.getppid()))
    _write(homes / f"claude/sessions/{os.getpid()}.json", [_registration()])
    cpath = homes / f"claude/projects/-x/{SID}.jsonl"
    _write(cpath, [
        _say("user", "bake bread"),
        {"type": "assistant", "message": {"role": "assistant", "model": "claude-opus-5-5",
                                          "content": [{"type": "text", "text": "Baked."}]}},
    ])
    calls = {"claude": 0, "codex": 0, "follow": 0}

    def count(what, name):
        real = getattr(transcript, name)

        def counted(*args):
            calls[what] += 1
            return real(*args)
        monkeypatch.setattr(transcript, name, counted)

    count("claude", "claude_session")
    count("codex", "codex_session")
    count("follow", "_follow")

    state = transcript.read_pane(pane, "")
    assert state == transcript.PaneTranscript("Baked.", None, transcript._turn(
        cpath, transcript._stamp(cpath)), "Opus 5.5")
    assert calls == {"claude": 1, "codex": 1, "follow": 0}

    # Codex pane: checks Claude once, Codex once, and follows the rollout once for both
    # turn_live and model.
    monkeypatch.setattr(transcript, "_programs", lambda pid: {"codex"} if pid == "7" else set())
    xpath = homes / f"codex/sessions/2026/10/09/rollout-2026-10-09T09-00-00-{SID}.jsonl"
    status = f"› Ask Codex to do anything\n  {SID} · GPT-6…"
    _write(xpath, [
        {"type": "turn_context", "payload": {"cwd": "/x", "model": "gpt-6.1-sol"}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "Rising."}},
    ])
    calls.update(claude=0, codex=0, follow=0)
    xstate = transcript.read_pane(_pane("7"), status)
    assert (xstate.reply, xstate.turn_live, xstate.model) == ("Rising.", True, "gpt-6.1-sol")
    assert xstate.turn == transcript._turn(xpath, transcript._stamp(xpath))
    assert calls == {"claude": 1, "codex": 1, "follow": 1}

    # Suspended Claude behind active Codex in the same pane still reports Codex's turn_live.
    monkeypatch.setattr(transcript, "_programs",
                        lambda pid: {"codex"} if pid in ("7", str(os.getppid())) else set())
    calls.update(claude=0, codex=0, follow=0)
    both = transcript.read_pane(pane, status)
    assert both == transcript.PaneTranscript(
        "Baked.", turn_live=True, turn=transcript._turn(cpath, transcript._stamp(cpath)),
        model="Opus 5.5")
    assert calls == {"claude": 1, "codex": 1, "follow": 1}

    # A non-agent pane checks Claude once and Codex once.
    calls.update(claude=0, codex=0, follow=0)
    assert transcript.read_pane(_pane("999999999"), "") == (None, None, None, None)
    assert calls == {"claude": 1, "codex": 1, "follow": 0}

    # Monkeypatching an individual reader still takes effect through read_pane.
    monkeypatch.setattr(transcript, "model", lambda _p, _t: "Custom 1")
    assert transcript.read_pane(_pane("999999999"), "").model == "Custom 1"


def test_session_scan_shares_one_directory_scan_across_panes_and_threads(homes, monkeypatch):
    """During a watcher tick, every pane shares one scan of claude/sessions per config dir,
    while live process checks still run per pane and the next tick picks up new files."""
    pid = os.getpid()
    sessions_dir = homes / "claude/sessions"
    _write(sessions_dir / f"{pid}.json", [_registration()])
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    _write(path, [_say("assistant", "ready")])
    scans, reads, globs = [], [], []
    real_scandir, real_read, real_glob = os.scandir, Path.read_text, Path.glob

    def spy_scandir(p):
        if Path(p) == sessions_dir:
            scans.append(Path(p))
        return real_scandir(p)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(Path, "read_text", lambda p, **k: reads.append(p) or real_read(p, **k))
    monkeypatch.setattr(Path, "glob", lambda p, g: globs.append(g) or real_glob(p, g))

    panes = [_pane(str(os.getppid())), *(_pane(str(900000 + i)) for i in range(15))]
    with transcript.session_scan(), ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(contextvars.copy_context().run, transcript._claude_file, p)
                   for p in panes]
        results = [f.result() for f in futures]
    assert results[0] == path and all(r is None for r in results[1:])
    assert (len(scans), len(reads), len(globs)) == (1, 1, 1)

    # A brand-new session written after tick 1 is discovered on tick 2.
    sid2, pid2 = "1b2c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e", 880002
    path2 = homes / f"claude/projects/-x/{sid2}.jsonl"
    _write(path2, [_say("assistant", "second")])
    with transcript.session_scan():
        assert transcript._claude_file(_pane("880001")) is None
    _write(sessions_dir / f"{pid2}.json",
           [{"pid": pid2, "sessionId": sid2, "procStart": "start2"}])
    real_started, real_ancestors = transcript._started, transcript.tmux.ancestors
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(transcript, "_started",
                   lambda p: "start2" if p == pid2 else real_started(p))
        mp.setattr(transcript.tmux, "ancestors",
                   lambda p: [p, 880001] if p == pid2 else real_ancestors(p))
        with transcript.session_scan():
            assert transcript._claude_file(_pane("880001")) == path2
    (sessions_dir / f"{pid2}.json").unlink()

    # A transient /proc ancestry failure on a brand-new registration's very first lookup
    # must not be cached: the next scan finds it without rewriting the registration file.
    sid3, pid3 = "2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f", 880003
    path3 = homes / f"claude/projects/-x/{sid3}.jsonl"
    _write(path3, [_say("assistant", "recovered")])
    _write(sessions_dir / f"{pid3}.json",
           [{"pid": pid3, "sessionId": sid3, "procStart": "start3"}])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(transcript, "_started",
                   lambda p: "start3" if p == pid3 else real_started(p))
        mp.setattr(transcript.tmux, "ancestors",
                   lambda p: [p] if p == pid3 else real_ancestors(p))
        with transcript.session_scan():
            assert transcript._claude_file(_pane("880004")) is None
        mp.setattr(transcript.tmux, "ancestors",
                   lambda p: [p, 880004] if p == pid3 else real_ancestors(p))
        with transcript.session_scan():
            assert transcript._claude_file(_pane("880004")) == path3
    (sessions_dir / f"{pid3}.json").unlink()

    # An exited or reparented process is still dropped inside a cached scan.
    with transcript.session_scan():
        assert transcript._claude_file(panes[0]) == path
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(transcript, "_started", lambda _pid: None)
            assert transcript._claude_file(panes[0]) is None
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(transcript.tmux, "ancestors", lambda _pid: [])
            assert transcript._claude_file(panes[0]) is None

    # A moved or temporarily inaccessible cached transcript path falls back to glob.
    moved = homes / f"claude/projects/-y/{SID}.jsonl"
    moved.parent.mkdir()
    path.rename(moved)
    assert transcript._claude_file(panes[0]) == moved
    real_exists, denied = Path.exists, [False]
    globs_before = len(globs)
    with pytest.MonkeyPatch.context() as mp:
        def deny_once(p):
            if p == moved and not denied[0]:
                denied[0] = True
                raise PermissionError("denied")
            return real_exists(p)
        mp.setattr(Path, "exists", deny_once)
        assert transcript._claude_file(panes[0]) == moved
        assert denied[0] and len(globs) == globs_before + 1

    # Empty or non-numeric pids skip _home entirely.
    monkeypatch.setattr(transcript, "_home", lambda *_: (_ for _ in ()).throw(AssertionError()))
    assert transcript.claude_session(_pane("")) is None
    assert transcript.claude_session(_pane("not-a-pid")) is None


def test_reused_pid_registration_and_failed_scan_recovery(homes, monkeypatch):
    """Overwriting a registration for a reused pid under another pane is seen on the next
    look, transient read errors are not cached, and a failing scan wakes a blocked waiter."""
    pid, above = os.getpid(), [70]
    file = homes / f"claude/sessions/{pid}.json"
    _write(file, [{**_registration(), "pid": str(pid)}])
    monkeypatch.setattr(transcript.tmux, "ancestors", lambda p: [p, *above])

    # A transient OSError reading a registration is retried on the next call (not cached).
    real_read, failed_once = Path.read_text, [False]

    def flaky_read(p, **kw):
        if p == file and not failed_once[0]:
            failed_once[0] = True
            raise OSError("transient read error")
        return real_read(p, **kw)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(Path, "read_text", flaky_read)
        assert transcript.claude_session(_pane("70")) is None
        assert transcript.claude_session(_pane("70"))["pid"] == str(pid)

    # A damaged registration file with invalid UTF-8 is skipped without breaking valid ones.
    bad = homes / "claude/sessions/damaged.json"
    bad.write_bytes(b"\xff\xfe\x00not-utf8")
    assert transcript.claude_session(_pane("70"))["pid"] == str(pid)
    bad.unlink()

    assert transcript.claude_session(_pane("80")) is None
    above[:] = [80]
    assert transcript.claude_session(_pane("70")) is None
    file.write_text(json.dumps({**_registration(), "status": "busy"}), encoding="utf-8")
    assert transcript.claude_session(_pane("80"))["pid"] == pid
    assert transcript.claude_session(_pane("70")) is None

    # If the first thread's scan fails while a second thread is blocked waiting on it,
    # the waiter wakes and retries cleanly without deadlocking or poisoning the scope.
    entered, waiter_blocked, release = threading.Event(), threading.Event(), threading.Event()
    calls, real_scan = [0], transcript._scan_sessions

    def flaky_scan(claude):
        calls[0] += 1
        if calls[0] == 1:
            entered.set()
            assert release.wait(timeout=5)
            raise RuntimeError("transient")
        return real_scan(claude)

    monkeypatch.setattr(transcript, "_scan_sessions", flaky_scan)
    with transcript.session_scan(), ThreadPoolExecutor(max_workers=2) as pool:
        scope = transcript._scan_scope.get()
        f1 = pool.submit(contextvars.copy_context().run, transcript.claude_session, _pane("80"))
        assert entered.wait(timeout=5)
        inflight = scope._inflight[homes / "claude"]
        real_wait, woke = inflight.wait, []

        def track_wait(timeout=None):
            waiter_blocked.set()
            notified = real_wait(5 if timeout is None else timeout)
            woke.append(notified)
            return notified

        monkeypatch.setattr(inflight, "wait", track_wait)
        f2 = pool.submit(contextvars.copy_context().run, transcript.claude_session, _pane("80"))
        assert waiter_blocked.wait(timeout=5)
        release.set()
        with pytest.raises(RuntimeError, match="transient"):
            f1.result(timeout=5)
        assert f2.result(timeout=5)["pid"] == pid
        assert woke == [True]


def test_plan_usage_agent_short_circuits_on_first_match(monkeypatch):
    walked, programs = [], []

    def fake_processes(_pid):
        for p in ("10", "11", "12"):
            walked.append(p)
            yield p

    monkeypatch.setattr(plan_usage.tmux, "processes", fake_processes)
    monkeypatch.setattr(plan_usage.tmux, "proc_read",
                        lambda p, name: "claude\n" if (p, name) == ("11", "comm") else "bash\n")
    monkeypatch.setattr(plan_usage.tmux, "program",
                        lambda p: programs.append(p) or "bash")
    assert plan_usage._agent("10", "claude") == "11"
    assert walked == ["10", "11"]  # stopped before descendant 12
    assert programs == ["10"]  # skipped cmdline read once comm matched "claude"


def test_an_agy_turn_is_live_as_its_own_conversation_list_says(tmp_path, monkeypatch):
    """agy's turn state is the row Agent View reads for the conversation the pane's foreground
    agy holds the presence lock of, reread as agy writes its log. A suspended agy job's row,
    another program in front, and a conversation with no row yet say nothing."""
    home = tmp_path / ".gemini"
    (home / "antigravity-cli/presence").mkdir(parents=True)
    for c in ("front", "back"):
        (home / f"antigravity-cli/presence/{c}.lock").touch()
    agy = tmp_path / "agy"
    agy.symlink_to("/bin/sh")
    with closing(sqlite3.connect(home / antigravity.STORE, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")  # every change stays in the log
        db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, status TEXT,"
                   " not_fully_idle NUMERIC)")
        db.execute("INSERT INTO conversation_summaries VALUES ('front',"
                   " 'CASCADE_RUN_STATUS_RUNNING', 0), ('back', 'CASCADE_RUN_STATUS_IDLE', 0)")
        # A shell leading a terminal of its own, with job control: one agy job suspended in
        # the background, another in front.
        def job(c):
            lock = home / f"antigravity-cli/presence/{c}.lock"
            return shlex.join([str(agy), "-c", 'exec 3<"$0"; echo; read -r _', str(lock)])
        main, tty = os.openpty()
        def lead():
            os.setsid()
            fcntl.ioctl(tty, termios.TIOCSCTTY, 0)
        # The shell outlives its front job only to end and reap the suspended one.
        jobs = f"set -m; {job('back')} & b=$!; {job('front')}; kill -9 $b; wait -f $b"
        p = subprocess.Popen(["bash", "-c", jobs],
                             env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                             stdin=tty, stdout=tty, stderr=tty,
                             preexec_fn=lead)  # noqa: PLW1509 (no threads; only the child can take a terminal)
        os.close(tty)  # the child's exit now reads as EOF here
        try:
            seen = b""
            while seen.count(b"\n") < 2 and select.select([main], [], [], 5)[0]:
                seen += os.read(main, 64)  # both hold their locks
            assert seen.count(b"\n") >= 2
            pane = Pane("work", "0", "agy", "0", "%0", "agy", "t", "/x", pid=str(p.pid))
            assert transcript.read_pane(pane, "").turn_live is True  # front's, never back's
            db.execute("UPDATE conversation_summaries SET status = 'CASCADE_RUN_STATUS_IDLE',"
                       " not_fully_idle = 1 WHERE conversation_id = 'front'")  # background work
            assert transcript.turn_live(pane, "") is True
            db.execute("UPDATE conversation_summaries SET not_fully_idle = 0")
            db.execute("UPDATE conversation_summaries SET status = 'CASCADE_RUN_STATUS_RUNNING'"
                       " WHERE conversation_id = 'back'")
            assert transcript.turn_live(pane, "") is False
            assert transcript.read_pane(replace(pane, current_command="vim"), "").turn_live is None
            db.execute("DELETE FROM conversation_summaries WHERE conversation_id = 'front'")
            assert transcript.turn_live(pane, "") is None  # no row for it yet
            # A Claude suspended behind it is not on screen: its transcript is never read.
            monkeypatch.setattr(transcript, "_claude_file", lambda _p: pytest.fail("read Claude"))
            assert transcript.read_pane(pane, "") == (None, None, None, None)
        finally:
            os.write(main, b"\n")  # the front job's read returns; the shell ends the other
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                for pid in reversed(list(tmux.processes(p.pid))):  # its jobs before the shell
                    with suppress(ProcessLookupError):
                        os.kill(int(pid), signal.SIGKILL)
                p.wait()
            os.close(main)
