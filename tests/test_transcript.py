"""transcript.last_reply: the agent's latest message in its current turn, read from a
Claude or Codex session file located from the pane."""

import concurrent.futures
import contextvars
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from openbus import plan_usage, transcript
from openbus.tmux import Pane

SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
GARDEN = "example-org/garden"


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
    assert transcript.mentions(pane, SID, 418, GARDEN) is None  # no transcript: can't tell
    path.parent.mkdir(parents=True)
    for text in ("commit 9f418ac", "41800 rows", "port 1418", "v0.418", "418.5 ms", "bed_418",
                 "id 59152646-418f-4930", "id 5915-418-4930", "12:418:07", "at 07:418",
                 "\u201c9418\u201d", "u201c418"):
        path.unlink(missing_ok=True)  # each a file of its own: none is read from an offset
        transcript._named.clear()
        path.write_text(_line(text))
        assert transcript.mentions(pane, SID, 418, GARDEN) is False, text
    path.write_text('{"usage":{"input_tokens":418,"output_tokens": 418}}\n')
    transcript._named.clear()
    assert transcript.mentions(pane, SID, 418, GARDEN) is False
    path.write_text('{"timestamp":"2026-10-09T23:18:40.000Z"}\n')
    assert [transcript.mentions(pane, SID, n, GARDEN) for n in (18, 23)] == [False, False]
    path.write_text(_line("4180" * 500_000))  # a huge result costs its length, once
    started = time.monotonic()
    assert transcript.mentions(pane, SID, 418, GARDEN) is False
    assert time.monotonic() - started < 10
    for text in ("fix #418", "418", "PR 418.", "see\n418 and 419", "(418,419)",
                 "Review PR \u201c418\u201d",
                 "https://github.com/example-org/garden/pull/418", '{"number":418}'):
        transcript._named.clear()
        path.write_text(_line(text))
        assert transcript.mentions(pane, SID, 418, GARDEN) is True, text
    path.write_text(_line("plan the beds"))  # the work went to a background subagent
    (sub := path.with_suffix("") / "subagents/workflows/w/agent-1.jsonl").parent.mkdir(parents=True)
    sub.write_text(_line("opened PR 418"))  # a workflow's worker, a level down
    assert transcript.mentions(pane, SID, 418, GARDEN) is True


def test_a_number_another_repository_is_named_with_is_that_ones(homes):
    """A bare "#4" counts for this repository's PR 4 unless the conversation writes 4 with
    another repository (its link or owner/name#4), and then only where it writes this one's."""
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    path.parent.mkdir(parents=True)
    pane = _pane("7")
    for lines, told in (
            (["review the seed-swap PR #4", "https://github.com/example-org/seed-swap/pull/4"],
             False),
            (["merged example-org/seed-swap#4", "now fix #4"], False),
            (["review #4 next", "opened PR #4"], True),
            (["seed-swap PR #4 is in", "example-org/garden#4 too"], True),
            (["see\nhttps://github.com/example-org/seed-swap/pull/4", "and #4"], False),
            (["https://github.com/example-org/garden/pull/4/files", "and seed-swap#4"], True)):
        transcript._named.clear()
        path.write_text("".join(map(_line, lines)))
        assert transcript.mentions(pane, SID, 4, GARDEN) is told, lines


def test_a_missing_number_is_looked_for_again_only_in_what_is_new(homes, monkeypatch):
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    pane, read = _pane("7"), []
    alone = transcript._alone
    monkeypatch.setattr(transcript, "_alone", lambda data, n: read.append(data) or alone(data, n))
    path.parent.mkdir(parents=True)
    path.write_text(_line("plan the beds"))
    assert transcript.mentions(pane, SID, 418, GARDEN) is False
    assert transcript.mentions(pane, SID, 418, GARDEN) is False
    assert read == [_line("plan the beds").encode()]  # unchanged: nothing read twice
    with path.open("a") as f:
        f.write(_line("fix PR 418")[:-4])  # a line still being written
    assert transcript.mentions(pane, SID, 418, GARDEN) is False
    with path.open("a") as f:
        f.write(_line("fix PR 418")[-4:])
    assert transcript.mentions(pane, SID, 418, GARDEN) is True
    assert read[-1] == _line("fix PR 418").encode()
    (other := path.with_name("other")).write_text(_line("x" * 200))
    other.replace(path)  # another file in its place, then one that is shorter
    assert transcript.mentions(pane, SID, 418, GARDEN) is False
    path.write_text(_line("PR 418"))
    assert transcript.mentions(pane, SID, 418, GARDEN) is True


def test_a_full_memory_of_missing_numbers_drops_only_the_oldest(homes, monkeypatch):
    path = homes / f"claude/projects/-x/{SID}.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(_line("plan the beds"))
    monkeypatch.setattr(transcript, "_named",
                        {(path, n): (0, 0, frozenset()) for n in range(1, 1025)})
    for number in (1, 5000):  # one already held, then a new one
        assert transcript.mentions(_pane("7"), SID, number, GARDEN) is False
    assert len(transcript._named) == 1024
    assert [(path, n) in transcript._named for n in (1, 2, 3, 5000)] == [True, False, True, True]


def test_a_resumed_codex_threads_earlier_file_counts(homes):
    day = homes / "codex/sessions/2026/10/09"
    day.mkdir(parents=True)
    (day / f"rollout-2026-10-09T09-00-00-{SID}.jsonl").write_text(_line("address PR 418"))
    (day / f"rollout-2026-10-09T11-00-00-{SID}_2.jsonl").write_text(_line("go on"))
    assert transcript.mentions(_pane("7"), SID, 418, GARDEN) is True
    assert transcript.mentions(_pane("7"), SID, 419, GARDEN) is False


def test_an_archived_codex_thread_counts(homes):
    (archive := homes / "codex/archived_sessions").mkdir(parents=True)
    (archive / f"rollout-2026-10-09T09-00-00-{SID}.jsonl").write_text(_line("address PR 418"))
    assert transcript.mentions(_pane("7"), SID, 418, GARDEN) is True
    assert transcript.mentions(_pane("7"), SID, 419, GARDEN) is False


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
    st = hist2.stat()
    os.utime(hist2, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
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
    st = day6.stat()
    os.utime(day6, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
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
    st = day6.stat()
    os.utime(day6, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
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
    st = hist_clean.stat()
    os.utime(hist_clean, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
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
            st = today.stat()
            os.utime(today, ns=(st.st_atime_ns, st.st_mtime_ns + (n + 1) * 1_000_000))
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
    real_claude, real_codex = transcript.claude_session, transcript.codex_session
    real_follow = transcript._follow
    monkeypatch.setattr(transcript, "claude_session",
                        lambda p: (calls.__setitem__("claude", calls["claude"] + 1),
                                   real_claude(p))[1])
    monkeypatch.setattr(transcript, "codex_session",
                        lambda p, t: (calls.__setitem__("codex", calls["codex"] + 1),
                                      real_codex(p, t))[1])
    monkeypatch.setattr(transcript, "_follow",
                        lambda p: (calls.__setitem__("follow", calls["follow"] + 1),
                                   real_follow(p))[1])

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
