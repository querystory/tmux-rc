"""Stale sessions (openbus/stale.py): which Claude panes count as stale, and stopping one
keeps it resumable. Every process, pane and transcript here is a fake: nothing is signalled
and the user's tmux is never reached. A few tests, resuming after a reboot among them, run
a real tmux on a private socket, and skip where tmux is missing."""

import json
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from openbus import accounts, agent_history, server, stale, tmux, transcript
from openbus.tmux import Pane

SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
NOW = time.time()
OLD = NOW - 10 * 86400  # past the 7-day line
SENT = []  # the tmux commands and signals stop() sent, none of them delivered
OFF, ON = ("select-pane", "-d", "-t", "%5"), ("select-pane", "-e", "-t", "%5")
ASK = ("show-options", "-p", "-q", "-v", "-t", "%5", "remain-on-exit")  # the pane's own
KEEP = ("set-option", "-p", "-t", "%5", "remain-on-exit", "on")
UNKEEP = ("set-option", "-p", "-u", "-t", "%5", "remain-on-exit")  # it had none of its own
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
    _write(tmp_path / f"claude/sessions/{os.getpid()}.json", [{
        "pid": pid, "sessionId": SID, "procStart": transcript._started(pid),
        "cwd": "/work/docs", "status": "idle"}])
    said(tmp_path, OLD)
    tty = tmp_path / "pts"
    tty.write_text("")
    os.utime(tty, (OLD, NOW))  # input long ago; the status line wrote just now
    monkeypatch.setattr(tmux, "cursor", lambda pane_id: ("bash", 2, "$", ""))  # empty "$ "
    monkeypatch.setattr(os.path, "isdir", lambda path: path == "/work/docs")
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: str(os.getppid()))
    SENT.clear()
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig: SENT.append(sig))
    monkeypatch.setattr(tmux, "run", lambda *a: SENT.append(a))
    monkeypatch.setattr(tmux, "pane_dead", lambda pane_id: False)  # its shell lives on
    monkeypatch.setattr(stale, "identity", lambda: "boot:100:7")  # the tmux server's
    monkeypatch.setattr(os, "kill", lambda pid, sig: pytest.fail("signalled by pid"))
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
    {**IDLE, "subagents": ["audit links"]},  # a roster entry the model garbled
    {**IDLE, "subagents": 1},  # a roster that is no list at all
    {**IDLE, "subagents": {}},  # nor an empty one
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


def test_a_message_too_long_to_read_is_never_counted_as_quiet(pane, tmp_path):
    """The parent's latest message is past the tail read, so its time is unknown: an old
    subagent's time must not stand in for it."""
    said(tmp_path, NOW - 600, content="x" * transcript._TAIL)
    said(tmp_path, OLD, name=f"{SID}/subagents/agent-1.jsonl")
    assert stale.check(IDLE, pane, NOW) is None


def test_a_record_it_cannot_read_after_the_last_message_is_never_counted_as_quiet(pane, tmp_path):
    path = tmp_path / f"claude/projects/-work-docs/{SID}.jsonl"
    kept = path.read_text()
    for line in ('{"type": "assistant", "timestamp": ', "[]"):  # a half-written record; a list
        path.write_text(kept + line + "\n")
        assert stale.check(IDLE, pane, NOW) is None


def test_stop_refuses_a_pane_whose_latest_read_failed(pane, monkeypatch):
    stopped = []
    monkeypatch.setattr(stale, "stop", lambda *a: stopped.append(a))
    monkeypatch.setattr(tmux, "find_pane", lambda pane_id: pane)
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        states=[{"pane_id": "%5", **IDLE}], pane_parse_valid=lambda pane_id: False,
        wake=lambda: None), raising=False)
    answer = TestClient(server.app).post("/api/stale/stop", json={"panes": [["%5", pane.pid, SID]]})
    assert answer.json()["refused"] == [["%5", "its latest read failed"]] and not stopped


def test_a_tmux_failure_on_one_pane_leaves_the_rest_of_the_stop(pane, monkeypatch):
    def stop(state, target, sid):
        if target.id == "%5":
            raise subprocess.CalledProcessError(1, ["respawn-pane"])  # its pane went away

    def find(pane_id):
        if pane_id == "%7":
            raise subprocess.CalledProcessError(1, ["list-panes"])  # tmux busy a moment
        return replace(pane, id=pane_id)

    other = replace(pane, id="%6")
    monkeypatch.setattr(stale, "stop", stop)
    monkeypatch.setattr(tmux, "find_pane", find)
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        states=[{"pane_id": p.id, **IDLE} for p in (pane, other)],
        pane_parse_valid=lambda pane_id: True, wake=lambda: None), raising=False)
    answer = TestClient(server.app).post("/api/stale/stop", json={
        "panes": [["%7", pane.pid, SID], ["%5", pane.pid, SID], ["%6", pane.pid, SID]]}).json()
    assert answer["stopped"] == ["%6"]
    assert answer["refused"] == [["%7", "it failed partway; look at its pane"],
                                 ["%5", "it failed partway; look at its pane"]]


def test_forget_answers_the_waiting_phones(monkeypatch):
    nudged = []
    monkeypatch.setattr(stale, "forget", lambda sid: None)
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        nudge=lambda: nudged.append(1)), raising=False)
    TestClient(server.app).post("/api/stale/forget", json={"session_id": SID})
    assert nudged  # its row leaves the page now, not at the next pane change


def test_a_newest_message_without_a_time_is_not_stale(pane, tmp_path):
    said(tmp_path, OLD, timestamp="not a time")  # an older message's time never stands in
    assert stale.check(IDLE, pane, NOW) is None


def test_recent_input_or_a_busy_registration_is_not_stale(pane, tmp_path):
    os.utime(pane.tty, (NOW - 60, NOW))
    assert stale.check(IDLE, pane, NOW) is None
    os.utime(pane.tty, (OLD, NOW))
    reg = tmp_path / f"claude/sessions/{os.getpid()}.json"
    reg.write_text(reg.read_text().replace('"idle"', '"busy"'))
    assert stale.check(IDLE, pane, NOW) is None


def test_stop_judges_again_once_it_holds_the_process(pane, monkeypatch):
    real = os.pidfd_open

    def pidfd_open(pid):  # someone types into the pane just as the handle opens
        os.utime(pane.tty, (NOW, NOW))
        return real(pid)

    monkeypatch.setattr(os, "pidfd_open", pidfd_open)
    with pytest.raises(ValueError, match="no longer stale"):
        stale.stop(IDLE, pane, SID)
    assert stale.stopped() == []  # judged with input off; refused, the pane is as it was
    assert SENT[-2:] == [("set-option", "-p", "-u", "-t", "%5", "remain-on-exit"),
                         ("select-pane", "-e", "-t", "%5")]


def test_stop_keeps_a_pane_whose_process_ends_with_claude(pane, monkeypatch):
    """Claude itself, or a launcher's `sh -c`, as the pane's process: it would close."""
    dead = iter([True])
    monkeypatch.setattr(tmux, "pane_dead", lambda pane_id: next(dead, False))
    monkeypatch.setattr(tmux, "run", lambda *a: SENT.append(a) or ("off" if a == ASK else ""))
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "4242")  # its new shell
    monkeypatch.setenv("SHELL", "/bin/zsh")
    record = stale.stop(IDLE, pane, SID)
    assert SENT == [ASK, KEEP, OFF, signal.SIGTERM, ("respawn-pane", "-t", "%5", "/bin/zsh"),
                    ("set-option", "-p", "-t", "%5", "remain-on-exit", "off"), ON]  # its own
    assert (record["birth"], record["prompt"]) == ("4242", [2, "$"])  # Resume types into it


def test_a_pane_whose_claude_is_slow_to_exit_stays_kept(pane, monkeypatch):
    monkeypatch.setattr(tmux, "cursor", lambda pane_id: ("node", 0, "", "Saving"))  # still up
    monkeypatch.setattr(stale.time, "sleep", lambda s: None)
    record = stale.stop(IDLE, pane, SID)
    assert SENT == [ASK, KEEP, OFF, signal.SIGTERM, ON]  # input back, the pane still kept
    assert "prompt" not in record  # Resume opens a new window


def test_a_pane_kept_for_its_exit_comes_back_as_a_shell(monkeypatch):
    """On a tmux server of its own, never the user's: the pane's own process exits with
    remain-on-exit set, and _prompt respawns it as the user's shell."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    socket = f"tmuxrc-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", socket)
    monkeypatch.setenv("SHELL", "env PS1='$ ' bash --norc --noprofile")
    pane, pid, path = tmux._run(["new-session", "-d", "-P", "-F",
                                 "#{pane_id} #{pane_pid} #{socket_path}", "sleep 600"]).split()
    try:
        tmux.run("set-option", "-p", "-t", pane, "remain-on-exit", "on")
        os.kill(int(pid), signal.SIGTERM)
        assert stale._prompt(pane) == [2, "$"]
        assert tmux.cursor(pane)[0] == "bash" and tmux.pane_pid(pane) != pid
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-pane", "-t", pane], check=False,
                       env={k: v for k, v in os.environ.items() if k != "TMUX"},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Path(path).unlink(missing_ok=True)


def _typing(typed):
    """A send_keys that runs its guard, as the real one does under the pane lock."""
    return lambda pane_id, line, guard, **k: guard() or typed.append((pane_id, line))


def test_a_copy_in_another_account_never_overwrites_a_stopped_ones_record(pane):
    stale.stop(IDLE, pane, SID)
    [record] = stale.stopped()
    stale._keep(SID, {**record, "home": "/elsewhere/.claude-other"})  # the copy Move made
    SENT.clear()
    with pytest.raises(ValueError, match="another account"):
        stale.stop(IDLE, pane, SID)
    assert not SENT and stale.stopped()[0]["home"] == "/elsewhere/.claude-other"


def test_stop_then_resume_in_the_same_pane(pane, monkeypatch):
    typed = []
    with pytest.raises(ValueError, match="no longer stale"):  # not the session the list drew
        stale.stop(IDLE, pane, "another")
    assert not SENT and stale.stopped() == []
    stale.stop({**IDLE, "headline": "Tidied", "stale": {"verdict": {"verdict": "done"}}}, pane, SID)
    # Through a pidfd, never a pid reused meanwhile; no keys reach the pane until its empty
    # prompt is read, so nothing typed then can pass for the prompt.
    assert SENT == [ASK, KEEP, OFF, signal.SIGTERM, UNKEEP, ON]
    [record] = stale.stopped()
    assert record["title"] == "Tidy docs" and record["pane_id"] == "%5"
    assert record["verdict"] == {"verdict": "done"}  # what the reader shows once it is stopped
    assert record["headline"] == "Tidied" and record["transcript"].endswith(f"{SID}.jsonl")
    # Back at its shell prompt, the same pane resumes it, in its directory and account.
    monkeypatch.setattr(agent_history, "live", lambda home=None: {"sessions": {}, "unknown": []})
    monkeypatch.setattr(tmux, "list_panes", lambda: [replace(pane, current_command="bash")])
    monkeypatch.setattr(tmux, "send_keys", _typing(typed))
    assert stale.resume(SID) == "%5"
    [(target, line)] = typed
    assert target == "%5" and line.startswith("cd /work/docs && env ")
    assert line.endswith(f"claude --resume {SID}") and stale.stopped() == []


def test_resume_refuses_a_shell_prompt_with_text_typed_at_it(pane, monkeypatch):
    stale.stop(IDLE, pane, SID)
    assert stale.stopped()[0]["prompt"] == [2, "$"]  # its prompt once Claude exited
    typed = []
    monkeypatch.setattr(agent_history, "live", lambda home=None: {"sessions": {}, "unknown": []})
    monkeypatch.setattr(tmux, "list_panes", lambda: [replace(pane, current_command="bash")])
    monkeypatch.setattr(tmux, "send_keys", _typing(typed))
    # "$ git sta", then Ctrl-A; and a line left open ("printf a &&", Enter): a continuation
    for draft in [("bash", 9, "$ git sta", ""), ("bash", 2, "$", "git sta"), ("bash", 2, ">", "")]:
        monkeypatch.setattr(tmux, "cursor", lambda pane_id, draft=draft: draft)
        with pytest.raises(ValueError, match="prompt isn't empty"):
            stale.resume(SID)
    monkeypatch.setattr(os.path, "isdir", lambda path: False)
    with pytest.raises(ValueError, match="directory is gone"):
        stale.resume(SID)
    assert not typed and stale.stopped()  # nothing typed, still offered


def test_a_resume_waits_for_a_stop_reading_its_prompt(pane, monkeypatch):
    stale.stop(IDLE, pane, SID)

    def slow(pane_id):  # the shell's prompt still settling
        time.sleep(0.05)
        return ("bash", 2, "$", "")

    monkeypatch.setattr(tmux, "cursor", slow)
    monkeypatch.setattr(agent_history, "live",  # its first look, of two, marks the Resume
                        lambda *home: {"sessions": {}} if home else SENT.append("resume") or {})
    monkeypatch.setattr(tmux, "list_panes", lambda: [replace(pane, id="%9", pid="77")])
    monkeypatch.setattr(tmux, "new_window", lambda *a, **k: "%10")
    SENT.clear()
    again = threading.Thread(target=stale.stop, args=(IDLE, pane, SID))
    again.start()
    time.sleep(0.02)  # the Stop is reading the prompt, its input off
    stale.resume(SID)
    again.join()
    # Input back on, and the pane's own setting, before Resume looks.
    assert SENT == [ASK, KEEP, OFF, signal.SIGTERM, UNKEEP, ON, "resume"]


def test_a_forget_during_a_stop_is_never_undone_by_it(pane, monkeypatch):
    def slow(pane_id):  # the shell's prompt still settling
        time.sleep(0.05)
        return ("bash", 2, "$", "")

    monkeypatch.setattr(tmux, "cursor", slow)
    stop = threading.Thread(target=stale.stop, args=(IDLE, pane, SID))
    stop.start()
    time.sleep(0.02)  # its record is kept; it is reading the prompt to add that
    stale.forget(SID)
    stop.join()
    assert stale.stopped() == []


def test_cursor_counts_cells_not_characters(monkeypatch):
    screen = "\u754c $ x\n\n"  # a wide character in the prompt, "x" typed, then Ctrl-A
    nonce = bytes.fromhex("ab" * 16)
    monkeypatch.setattr(os, "urandom", lambda n: nonce)
    out = f"bash 5 3\nout\n\u754c $ x\n{nonce.hex()}\n{screen}"  # the row above, then the rest
    monkeypatch.setattr(tmux, "_run", lambda args: out)
    assert tmux.cursor("%5") == ("bash", 5, "\u754c $ ", "x\n\n")


def test_two_resumes_at_once_start_it_once(pane, monkeypatch):
    stale.stop(IDLE, pane, SID)
    opened, results = [], []
    monkeypatch.setattr(agent_history, "live", lambda home=None: {"sessions": {}, "unknown": []})
    monkeypatch.setattr(tmux, "list_panes", lambda: [replace(pane, id="%9", pid="77")])

    def new_window(*a, **k):
        time.sleep(0.2)  # the window open while the other tap arrives
        opened.append(a)
        return "%10"

    def tap():
        try:
            results.append(stale.resume(SID))
        except LookupError:
            results.append("gone")

    monkeypatch.setattr(tmux, "new_window", new_window)
    taps = [threading.Thread(target=tap) for _ in range(2)]
    for t in taps:
        t.start()
    for t in taps:
        t.join()
    assert len(opened) == 1 and sorted(results) == ["%10", "gone"]


def test_cursor_sees_text_typed_at_a_real_shell_prompt(monkeypatch):
    """On a tmux server of its own, never the user's: a draft moves the cursor off the
    column where the prompt ends, or (Ctrl-A) sits after it, or wraps back to it; a line
    left open shows the continuation prompt."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    socket = f"tmuxrc-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", socket)
    pane, path = tmux._run(["new-session", "-d", "-P", "-F", "#{pane_id} #{socket_path}",
                            "-x", "20", "-y", "10", "env PS1='$ ' bash --norc --noprofile"]).split()

    def until(want):  # the shell runs on its own clock
        for _ in range(100):
            if (at := tmux.cursor(pane)) and at[:3] == want[:3] and at[3].strip() == want[3]:
                return
            time.sleep(0.02)
        pytest.fail(f"{tmux.cursor(pane)!r} never became {want!r}")

    try:
        until(("bash", 2, "$", ""))
        tmux._run(["send-keys", "-t", pane, "-l", "git sta"])
        until(("bash", 9, "$ git sta", ""))
        tmux._run(["send-keys", "-t", pane, "C-a"])
        until(("bash", 2, "$ ", "git sta"))
        tmux._run(["send-keys", "-t", pane, "C-e"])
        tmux._run(["send-keys", "-t", pane, "-l", "x" * 13])  # 20 cells on: back to column 2
        until(("bash", 2, "xx", "$ git staxxxxxxxxxxxxx"))
        tmux._run(["send-keys", "-t", pane, "C-u"])
        tmux._run(["send-keys", "-t", pane, "-l", "true &&"])
        tmux._run(["send-keys", "-t", pane, "Enter"])  # a line left open: the "> " prompt
        until(("bash", 2, ">", ""))
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-pane", "-t", pane], check=False,
                       env={k: v for k, v in os.environ.items() if k != "TMUX"},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Path(path).unlink(missing_ok=True)


def test_resume_opens_a_new_window_when_the_pane_is_gone(pane, monkeypatch):
    stale.stop(IDLE, pane, SID)
    opened = []
    monkeypatch.setattr(agent_history, "live", lambda home=None: {"sessions": {}, "unknown": []})
    other = replace(pane, id="%9", session="ops", pid="77")
    monkeypatch.setattr(tmux, "list_panes", lambda: [other])
    monkeypatch.setattr(tmux, "new_window", lambda *a, **k: opened.append((a, k)) or "%10")
    assert stale.resume(SID) == "%10"
    [((session, name, argv), kw)] = opened
    assert (session, name, kw) == ("ops", "Tidy docs", {"cwd": "/work/docs"})
    assert argv[-2:] == ["--resume", SID]


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_resume_after_a_reboot_starts_tmux(pane, monkeypatch, tmp_path):
    """No tmux server at all (the host rebooted): no panes is no error, and Resume starts
    a server with the agent's session in it, running its resume in its directory. A real
    tmux on a private socket nobody runs; a title or directory ending in ';' must not end
    the command."""
    stale.stop(IDLE, pane, SID)
    work, out = tmp_path / "work;", tmp_path / "ran"  # tmux reads a trailing ';' as a separator
    work.mkdir()
    [record] = stale.stopped()
    monkeypatch.setattr(stale, "stopped", lambda: [{**record, "cwd": str(work),
                                                    "title": "Tidy docs;"}])
    monkeypatch.setattr(os.path, "isdir", lambda path: path == str(work))
    socket = f"tr-noserver-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", socket)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # no systemd scope in tests
    monkeypatch.setattr(agent_history, "live", lambda home=None: {"sessions": {}, "unknown": []})
    monkeypatch.setattr(accounts, "command", lambda tool, home, args: [  # never a real claude
        "sh", "-c", 'out=$1; shift; echo "$PWD $*" > "$out"; exec sleep 30', "sh", str(out),
        *args])
    assert tmux.list_panes() == []
    pane_id = stale.resume(SID)
    try:
        [opened] = tmux.list_panes()
        assert (opened.id, opened.session, opened.window_name) == (pane_id, "work", "Tidy docs;")
        for _ in range(50):
            if out.exists() and out.read_text():
                break
            time.sleep(0.1)
        assert out.read_text() == f"{work} claude --resume {SID}\n"
    finally:  # the exact pane it made, on its own socket; the last one takes the server along
        subprocess.run(["tmux", "-L", socket, "kill-pane", "-t", pane_id], check=False,
                       env={k: v for k, v in os.environ.items() if k != "TMUX"},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def test_resume_on_another_tmux_server_never_types_into_a_pane_reusing_the_id(pane, monkeypatch):
    stale.stop(IDLE, pane, SID)
    monkeypatch.setattr(stale, "identity", lambda: "boot2:100:9")  # rebooted: %5 is reused
    monkeypatch.setattr(agent_history, "live", lambda home=None: {"sessions": {}, "unknown": []})
    monkeypatch.setattr(tmux, "list_panes", lambda: [replace(pane, current_command="bash")])
    monkeypatch.setattr(tmux, "send_keys", lambda *a, **k: pytest.fail("typed into it"))
    monkeypatch.setattr(tmux, "new_window", lambda *a, **k: "%10")
    assert stale.resume(SID) == "%10"


def test_resume_refuses_a_session_already_running(pane, monkeypatch):
    stale.stop(IDLE, pane, SID)
    # Running though never indexed: live() sees the process, not the index; and in the
    # config dir it ran in, which may be a custom one no default scan reaches.
    [record] = stale.stopped()
    for where in (None, record["home"]):  # another account (a copy Move made), or its own
        monkeypatch.setattr(agent_history, "live", lambda home=None, where=where: {
            "sessions": {SID: {"pid": 7}} if home == where else {}, "unknown": []})
        with pytest.raises(ValueError, match="already running"):
            stale.resume(SID)
    for unsure in (None, {"sessions": {}, "unknown": ["claude"]}):  # it couldn't look
        monkeypatch.setattr(agent_history, "live", lambda home=None, unsure=unsure: unsure)
        with pytest.raises(ValueError, match="can't tell"):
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


def test_copies_in_two_accounts_are_each_judged_once(judge, tmp_path):
    facts, calls, _ = judge
    copy = tmp_path / "copy.jsonl"
    shutil.copy(facts["transcript"], copy)
    os.utime(copy, (NOW, NOW + 5))  # its own mtime
    for _ in range(3):
        stale.verdict(facts, {})
        stale.verdict({**facts, "transcript": str(copy)}, {})
    assert len(calls) == 2


def test_the_verdicts_on_disk_are_the_owners_alone(judge):
    facts, _, _ = judge
    stale.verdict(facts, {})
    assert stale._path("verdicts.json").stat().st_mode & 0o777 == 0o600


def test_a_new_prompt_judges_again(judge, monkeypatch):
    facts, calls, _ = judge
    stale.verdict(facts, {})
    monkeypatch.setattr(stale, "_load_prompt", lambda name: "an edited prompt")
    stale.verdict(facts, {})
    assert len(calls) == 2  # a verdict under the old wording is not kept


def test_a_pr_changing_state_is_judged_again_and_one_unread_waits(judge):
    facts, calls, _ = judge
    stale.verdict(facts, {})
    facts["prs"] = [{**facts["prs"][0], "state": "OPEN"}]
    stale.verdict(facts, {})
    assert len(calls) == 2
    facts["prs"] = [{**facts["prs"][0], "draft": True}]  # a draft is a different ask
    stale.verdict(facts, {})
    assert len(calls) == 3
    facts["prs"].append({"repo": "example-org/docs", "number": 8})  # its state not read yet
    assert stale.verdict(facts, {}) is None and len(calls) == 3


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


def test_the_reader_folds_each_tool_call_to_a_line_and_shows_only_the_two_speakers(tmp_path):
    path = tmp_path / "t.jsonl"
    _write(path, [
        {"type": "user", "origin": {"kind": "human"}, "message": {"content": "Rename the page."}},
        {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Renaming it."},
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "git mv a.md b.md\necho"}}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
        {"type": "user", "message": {"content": "A peer's note."}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"path": "b.md"}},
            {"type": "text", "text": "Done."}]}},
    ])
    assert transcript.turns(path, 5, reader=True) == [  # each call where it was made
        ("user", "Rename the page."),
        ("assistant", "Renaming it.\n\n> Bash git mv a.md b.md\n\n> Read b.md\n\nDone.")]


def test_the_reader_finds_a_transcript_by_id_and_says_when_more_is_left(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    _write(path, [{"type": "user", "origin": {"kind": "human"},
                   "message": {"content": f"Step {i}."}} if i % 2 == 0
                  else {"type": "assistant", "message": {"content": f"Did {i}."}}
                  for i in range(4)])
    monkeypatch.setattr(agent_history, "get",
                        lambda sid: {"source": str(path)} if sid == SID else None)
    monkeypatch.setattr(agent_history, "indexed", lambda ids: {})
    assert stale.read(SID, 2) == {"turns": [("user", "Step 2."), ("assistant", "Did 3.")],
                                  "more": True}
    assert stale.read(SID, 4)["more"] is False
    with pytest.raises(LookupError):
        stale.read("unknown", 2)


def test_the_reader_answers_only_for_sessions_in_the_view(monkeypatch):
    read = []
    monkeypatch.setattr(stale, "stopped", lambda: [{"session_id": "gone-1"}])
    monkeypatch.setattr(stale, "read", lambda *a: read.append(a) or {"turns": [], "more": False})
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(states=[
        {"pane_id": "%5", "stale": {"session_id": SID, "transcript": "/a/t.jsonl"}},
        {"pane_id": "%6"}]), raising=False)
    client = TestClient(server.app)
    asks = [{"session_id": SID, "transcript": "/a/t.jsonl"}, {"session_id": "gone-1"},
            {"session_id": SID}, {"session_id": "another"},
            {"session_id": SID, "transcript": "/b/t.jsonl"}]  # only a row's own copy
    assert [client.get("/api/stale/turns", params=q).status_code for q in asks] == \
        [200, 200, 200, 404, 404]
    assert read[0] == (SID, 6, "/a/t.jsonl")


def test_the_reader_reads_back_past_a_large_tool_result_for_earlier_turns(tmp_path):
    path = tmp_path / "t.jsonl"
    big = {"type": "user",
           "message": {"content": [{"type": "tool_result", "content": "x" * (2 << 20)}]}}
    _write(path, [{"type": "user", "origin": {"kind": "human"}, "message": {"content": "First."}},
                  big, {"type": "assistant", "message": {"content": "Second."}}])
    assert transcript.turns(path, 3, reader=True) == [("user", "First."), ("assistant", "Second.")]
    assert transcript.turns(path, 3) == [("assistant", "Second.")]  # the verdict's tail alone
    assert transcript.turns(path, 3, dated=True) == [  # Live's read_pane reads back too
        ("user", "First.", None), ("assistant", "Second.", None)]
    damaged = tmp_path / "d.jsonl"  # an older record the reader can't take keeps the newer
    _write(damaged, [{"type": "event_msg", "payload": {"type": [1]}},  # unhashable: TypeError
                     big, {"type": "assistant", "message": {"content": "Second."}}])
    assert transcript.turns(damaged, 3, dated=True)[-1] == ("assistant", "Second.", None)
    gone = tmp_path / "g.jsonl"  # archived between the first read and the longer one
    _write(gone, [big, {"type": "assistant", "message": {"content": "Second."}}])
    with mock.patch.object(transcript._entries, "__wrapped__", lambda *_: ()):
        assert transcript.turns(gone, 3, dated=True) == [("assistant", "Second.", None)]
    def deep(*_):
        raise RecursionError  # a deeply nested older record, on the longer read only
    with mock.patch.object(transcript._entries, "__wrapped__", deep):
        assert transcript.turns(gone, 3, dated=True) == [("assistant", "Second.", None)]
    assert transcript.turns(path, 1, chars=3, reader=True) == [("assistant", "...\nnd.")]


def test_the_reader_cuts_a_long_turn_where_its_markdown_still_reads(tmp_path):
    assert transcript._clip("x" * 50 + " `a.md and **b** \n- **c**` d", 12) == \
        "...\n`- **c**` d"  # at the line, inside the span it cut
    assert transcript._clip("one ``two ` three four`` five", 17) == "...\n``four`` five"
    fenced = "```py\n" + "a = 1\n" * 9 + "```\nDone `x`."
    assert transcript._clip(fenced, 30) == "...\n```\na = 1\na = 1\n```\nDone `x`."
    closed = "```\nsay `hi\n```\n" + "y" * 30 + "\nSee `a.md`."  # a closed fence, whatever it holds
    assert transcript._clip(closed, 20) == "...\nSee `a.md`."
    assert transcript._clip("Result." + " " * 30, 20) == "...\n"
    assert transcript._clip(r"Type \` then \\`a b` and " + "y" * 20 + " see `c.md`.", 14) == \
        "...\nsee `c.md`."  # an escaped backtick opens nothing; an escaped backslash does
    tilde = "~~~py\n" + "a = 1\n" * 9 + "~~~\nDone `x`."  # a tilde fence is a fence too
    assert transcript._clip(tilde, 30) == "...\n~~~\na = 1\na = 1\n~~~\nDone `x`."
    trailed = "```\na = 1\n``` literal\n" + "b = 2\n" * 9 + "```\nDone."  # text after it: no close
    assert transcript._clip(trailed, 20) == "...\n```\nb = 2\n```\nDone."
    inline = "```x```\n" + "y" * 30 + "\nSee `a.md`."  # backticks after the run: a span, no fence
    assert transcript._clip(inline, 20) == "...\nSee `a.md`."
    # a backtick nothing closes is literal: its paragraph ends it, and so does a tail without one
    assert transcript._clip("A lone ` here.\n\n" + "y" * 30 + " see `c.md` now.", 16) == \
        "...\n`c.md` now."
    assert transcript._unclosed("```\na\n```\nb") == ""  # the closing line opens nothing
    assert transcript._clip("A lone ` here " + "y" * 30 + " and done now.", 14) == "...\ndone now."
    path = tmp_path / "t.jsonl"  # the person's turn shows as typed, so it is cut as before
    _write(path, [{"type": "user", "origin": {"kind": "human"}, "message": {"content": "`a ``x`"}}])
    assert transcript.turns(path, 1, chars=4, reader=True) == [("user", "...``x`")]
