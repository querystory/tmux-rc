"""transcript.last_reply: the agent's latest message in its current turn, read from a
Claude or Codex session file located from the pane."""

import json
import os
import subprocess
import sys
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
    assert transcript.earlier_replies(_pane(str(os.getppid())), "") == ("Run this:",)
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
    _write(homes / f"claude/sessions/{os.getpid()}.json", [_registration()])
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


def test_a_viewer_pane_reads_the_transcript_of_the_pane_it_shows(homes, monkeypatch):
    # Pane 800 runs `scientists attach`: a tmux client (900) showing the pane whose
    # shell is this test's parent, where Claude (this test process) runs.
    _write(homes / "claude/sessions/1.json", [_registration()])
    _write(homes / f"claude/projects/-x/{SID}.jsonl", [
        _say("user", "ask"), _say("assistant", [{"type": "text", "text": "Close it?"}])])
    real_read, real_processes = transcript.tmux.proc_read, transcript.tmux.processes
    monkeypatch.setattr(transcript.tmux, "processes",
                        lambda pid: ["800", "900"] if pid == "800" else real_processes(pid))
    monkeypatch.setattr(transcript.tmux, "proc_read", lambda pid, name: "tmux: client\n" if (
        str(pid), name) == ("900", "comm") else real_read(pid, name))
    monkeypatch.setattr(transcript.tmux, "run", lambda *_: f"900\t{os.getppid()}\n901\t1")
    viewer, shown = _pane("800"), _pane(str(os.getppid()))
    assert transcript.last_reply(viewer, "") == "Close it?"
    assert transcript.turn(viewer, "") == transcript.turn(shown, "")
    # A client on another server is not in this one's list: no transcript, as before.
    monkeypatch.setattr(transcript.tmux, "run", lambda *_: "")
    assert transcript.last_reply(viewer, "") is None


def _line(text):
    return json.dumps({"type": "user", "message": {"content": text}}, separators=(",", ":")) + "\n"


def test_a_number_counts_only_where_the_conversation_names_it(homes):
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    pane = _pane("7")
    assert transcript.mentions(pane, SID, 418) is None  # no transcript: can't tell
    path.parent.mkdir(parents=True)
    for text in ("commit 9f418ac", "41800 rows", "port 1418", "v0.418", "418.5 ms", "bed_418",
                 "id 59152646-418f-4930", "id 5915-418-4930", "12:418:07", "at 07:418"):
        path.unlink(missing_ok=True)  # each a file of its own: none is read from an offset
        transcript._unsaid.clear()
        path.write_text(_line(text))
        assert transcript.mentions(pane, SID, 418) is False, text
    path.write_text('{"usage":{"input_tokens":418,"output_tokens": 418}}\n')
    transcript._unsaid.clear()
    assert transcript.mentions(pane, SID, 418) is False
    path.write_text('{"timestamp":"2026-10-09T23:18:40.000Z"}\n')
    assert transcript.mentions(pane, SID, 18) is transcript.mentions(pane, SID, 23) is False
    path.write_text(_line("4180" * 500_000))  # a huge result costs its length, once
    started = time.monotonic()
    assert transcript.mentions(pane, SID, 418) is False
    assert time.monotonic() - started < 10
    for text in ("fix #418", "418", "PR 418.", "see\n418 and 419", "(418,419)",
                 "https://github.com/example-org/garden/pull/418", '{"number":418}'):
        path.write_text(_line(text))
        assert transcript.mentions(pane, SID, 418) is True, text
    path.write_text(_line("plan the beds"))  # the work went to a background subagent
    (sub := path.with_suffix("") / "subagents/workflows/w/agent-1.jsonl").parent.mkdir(parents=True)
    sub.write_text(_line("opened PR 418"))  # a workflow's worker, a level down
    assert transcript.mentions(pane, SID, 418) is True


def test_a_missing_number_is_looked_for_again_only_in_what_is_new(homes, monkeypatch):
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    pane, read = _pane("7"), []
    alone = transcript._alone
    monkeypatch.setattr(transcript, "_alone", lambda data, n: read.append(data) or alone(data, n))
    path.parent.mkdir(parents=True)
    path.write_text(_line("plan the beds"))
    assert transcript.mentions(pane, SID, 418) is False
    assert transcript.mentions(pane, SID, 418) is False
    assert read == [_line("plan the beds").encode()]  # unchanged: nothing read twice
    with path.open("a") as f:
        f.write(_line("fix PR 418")[:-4])  # a line still being written
    assert transcript.mentions(pane, SID, 418) is False
    with path.open("a") as f:
        f.write(_line("fix PR 418")[-4:])
    assert transcript.mentions(pane, SID, 418) is True
    assert read[-1] == _line("fix PR 418").encode()
    path.write_text(_line("x" * 200))  # another file in its place, then one that is shorter
    assert transcript.mentions(pane, SID, 418) is False
    path.write_text(_line("PR 418"))
    assert transcript.mentions(pane, SID, 418) is True


def test_a_full_memory_of_missing_numbers_drops_only_the_oldest(homes, monkeypatch):
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(_line("plan the beds"))
    monkeypatch.setattr(transcript, "_unsaid", {(path, n): (0, 0) for n in range(1, 1025)})
    for number in (1, 5000):  # one already held, then a new one
        assert transcript.mentions(_pane("7"), SID, number) is False
    assert len(transcript._unsaid) == 1024
    assert [(path, n) in transcript._unsaid for n in (1, 2, 3, 5000)] == [True, False, True, True]


def test_a_resumed_codex_threads_earlier_file_counts(homes):
    day = homes / "codex/sessions/2026/10/09"
    day.mkdir(parents=True)
    (day / f"rollout-2026-10-09T09-00-00-{SID}.jsonl").write_text(_line("address PR 418"))
    (day / f"rollout-2026-10-09T11-00-00-{SID}_2.jsonl").write_text(_line("go on"))
    assert transcript.mentions(_pane("7"), SID, 418) is True
    assert transcript.mentions(_pane("7"), SID, 419) is False
