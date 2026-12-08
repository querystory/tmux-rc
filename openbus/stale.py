"""Stale sessions (docs/design/stale-sessions.md): Claude Code sessions nobody has used for
days, each still holding a few hundred MB, which the user can stop and resume later.
Nothing is stopped unasked: the watcher only marks them, the user picks."""
from __future__ import annotations

import functools
import json
import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import accounts, agent_history, tmux, transcript
from .restore import SHELLS, identity

DAYS = float(os.environ.get("TMUXRC_STALE_DAYS") or 7)
SWAP_WARN = 75  # % of swap in use: systemd-oomd offers to kill things at 90
PRESSURE_WARN = 10  # % of the last minute some task stalled waiting on memory
_LOCK = threading.Lock()  # the stopped list: read-modify-write from API worker threads
# One Stop or Resume at a time, each reading its record and pane afresh inside: two taps
# can't start a session twice, nor one Stop turn a pane's input back on (select-pane -e)
# while another still reads its prompt.
_TURN = threading.Lock()


def _one_at_a_time(fn):
    @functools.wraps(fn)
    def run(*args):
        with _TURN:
            return fn(*args)
    return run


def check(state: dict, pane: tmux.Pane, now: float | None = None) -> dict | None:
    """Why the pane's Claude counts as stale, else None. Stale is every signal quiet for
    DAYS: no turn, sub-agent or busy status, on screen or in Claude's own registration; no
    input on the pane's tty (its atime: the status line rewrites it, so mtime says
    nothing); no message in or out of the transcript, a coordinator's or a background
    agent's included. Cheapest first, so most panes stop at the first test."""
    roster = state.get("subagents")  # missing is none; anything else but a list, unreadable
    if state.get("tool") != "claude" or state.get("activity") != "idle" or state.get("agents") \
            or (roster is not None and not isinstance(roster, list)) \
            or any(not isinstance(a, dict) or a.get("state") != "done"  # unreadable: not quiet
                   for a in roster or ()):
        return None
    cutoff = (now or time.time()) - DAYS * 86400
    try:
        typed = os.stat(pane.tty).st_atime
    except OSError:
        return None
    reg = typed <= cutoff and transcript.claude_session(pane)
    said = reg and reg.get("status") != "busy" and reg["transcript"] \
        and transcript.said_at(reg["transcript"])
    if not said or said > cutoff:
        return None
    return {"since": max(typed, said), "rss": rss(reg["pid"]), "session_id": reg["sessionId"],
            "cwd": reg.get("cwd") or pane.cwd, "home": reg["home"], "pid": reg["pid"],
            "start": reg.get("procStart")}


def rss(pid: int | str) -> int:
    """The process's resident memory in bytes, 0 once it is gone."""
    status = tmux.proc_read(pid, "status").splitlines()
    line = next((x for x in status if x.startswith("VmRSS:")), "")
    return int(line.split()[1]) * 1024 if line else 0


def memory() -> dict:
    """Swap in use and memory pressure (the share of the last minute some task waited on
    memory), and whether either is past its line: early enough that stopping idle
    sessions can still head off oomd. Empty where /proc can't say."""
    def read(name: str) -> list[str]:
        try:
            return Path("/proc", name).read_text().splitlines()
        except OSError:
            return []
    info = {k: int(v.split()[0]) for k, _, v in (x.partition(":") for x in read("meminfo"))}
    some = dict(kv.split("=") for kv in (read("pressure/memory") or ["some"])[0].split()[1:])
    if not info:
        return {}
    swap = round(100 * (1 - info["SwapFree"] / info["SwapTotal"])) if info.get("SwapTotal") else 0
    pressure = float(some.get("avg60", 0))
    return {"swap_pct": swap, "pressure": pressure,
            "high": swap >= SWAP_WARN or pressure >= PRESSURE_WARN}


def _path() -> Path:
    return accounts.store_path().with_name("stopped.json")


def stopped() -> list[dict]:
    """The sessions stopped here and not yet resumed or forgotten, oldest first."""
    try:
        data = json.loads(_path().read_text())
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _keep(session_id: str, record: dict | None = None) -> None:
    with _LOCK:
        items = [r for r in stopped() if r.get("session_id") != session_id]
        items += [record] if record else []
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(items))
        tmp.replace(path)


@_one_at_a_time  # a Stop still reading its prompt writes its record again: Forget waits
def forget(session_id: str) -> None:
    _keep(session_id)


@_one_at_a_time
def stop(state: dict, pane: tmux.Pane, session_id: str) -> dict:
    """End the pane's stale Claude with SIGTERM, which it handles as a clean exit, and
    keep what resumes it. Judged again once a handle on the process is open (a pidfd), so
    it ends only the session the user picked, still stale, its process the one registered
    (check matched its start time), never another that inherits its pid meanwhile; and
    judged with the pane's input already off, so nothing typed meanwhile goes unseen."""
    facts = check(state, pane)
    if not facts or facts["session_id"] != session_id:
        raise ValueError("it is no longer stale")
    # One record per session: a copy in another account (Move makes them) would overwrite
    # the Resume of one already stopped, its account, directory and pane with it.
    if any(r.get("session_id") == session_id and r.get("home") != facts["home"]
           for r in stopped()):
        raise ValueError("a copy of it in another account is stopped: resume or forget that")
    pid = int(facts["pid"])
    try:
        fd = os.pidfd_open(pid)
    except (AttributeError, OSError):  # no pidfd here (or it exited: judged again below)
        fd = None
    try:
        # A pane whose process ends with Claude (Claude itself, as in Resume's new windows,
        # or a launcher's `sh -c`) would close: it is kept, to come back as a shell
        # (_prompt), its own setting restored once its shell is back; until then Claude
        # may still be exiting, so a pane whose prompt never settled stays kept. No keys
        # reach it until its empty prompt is read, so nothing typed meanwhile can pass
        # for the prompt itself.
        kept = tmux.run("show-options", "-p", "-q", "-v", "-t", pane.id, "remain-on-exit")
        tmux.run("set-option", "-p", "-t", pane.id, "remain-on-exit", "on")
        tmux.run("select-pane", "-d", "-t", pane.id)
        def unkeep() -> None:  # the pane's own setting back
            tmux.run("set-option", "-p", *(("-t", pane.id, "remain-on-exit", kept) if kept
                                           else ("-u", "-t", pane.id, "remain-on-exit")))
        try:
            again = check(state, pane) or {}
            if any(again.get(k) != facts[k] for k in ("pid", "start", "session_id")):
                unkeep()
                raise ValueError("it is no longer stale")
            record = {"session_id": session_id, "cwd": facts["cwd"], "home": facts["home"],
                      "pane_id": pane.id, "birth": pane.pid, "session": pane.session,
                      "server": _server(),
                      "title": state.get("title") or pane.window_name, "rss": facts["rss"],
                      "stopped_at": time.time()}
            _keep(session_id, record)
            if fd is None:
                os.kill(pid, signal.SIGTERM)
            else:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            if (prompt := _prompt(pane.id)) is not None:
                unkeep()
                _keep(session_id, record := {**record, "prompt": prompt,
                                             "birth": tmux.pane_pid(pane.id)})
        finally:
            tmux.run("select-pane", "-e", "-t", pane.id)
    finally:
        if fd is not None:
            os.close(fd)
    return record


def _server() -> str | None:
    """The tmux server's lifetime identity (restore.identity), None when unreadable."""
    try:
        return identity()
    except (OSError, IndexError, subprocess.SubprocessError):
        return None


def _prompt(pane_id: str, tries: int = 30) -> list | None:
    """The cursor's column and the prompt before it once Claude has exited and its shell's
    prompt is drawn (the same two reads in a row), or None if that takes over 3s. Resume
    types into the pane only while both are back with nothing after the cursor: anything
    typed at the prompt since moves the cursor or sits after it (Ctrl-A), and a line left
    open (a continuation) shows the continuation prompt instead. A pane kept (remain-on-exit)
    whose process ended with Claude's starts the user's shell."""
    last = None
    for _ in range(tries):
        if tmux.pane_dead(pane_id):
            tmux.run("respawn-pane", "-t", pane_id, os.environ.get("SHELL") or "/bin/sh")
        now = tmux.cursor(pane_id)
        if now and now[0] in SHELLS and not now[3].strip() and now == last:
            return list(now[1:3])
        last = now
        time.sleep(0.1)
    return None


@_one_at_a_time
def resume(session_id: str) -> str:
    """Start a stopped session again, `claude --resume` on the account and in the directory
    it ran in: in its own pane while that is the same pane back at its empty shell prompt,
    else in a new window in its tmux session (or the first one there is). Returns the pane
    id."""
    record = next((r for r in stopped() if r.get("session_id") == session_id), None)
    if record is None:
        raise LookupError("no such stopped session")
    # Every live process, indexed or not, in every account (a copy may run in another, as
    # Move makes) and in its own config dir, which may be a custom one no default scan reaches.
    for alive in (agent_history.live(), agent_history.live(record["home"])):
        if alive is None or "claude" in (alive.get("unknown") or ()):
            raise ValueError("can't tell whether it's already running")
        if session_id in (alive.get("sessions") or {}):
            raise ValueError("it is already running")
    if not os.path.isdir(record["cwd"]):
        raise ValueError("its directory is gone")
    argv = accounts.command("claude", record["home"], [*accounts.RESUME["claude"], session_id])
    panes = tmux.list_panes()
    # Its own pane only on the same tmux server: a new one (a reboot, a restart) reuses ids
    # and pids, and a record from before this was kept opens a new window.
    here = record.get("server") and record["server"] == _server()
    pane = next((p for p in panes if here and p.id == record["pane_id"]
                 and p.pid == record["birth"]), None)
    if pane and pane.current_command in SHELLS and "prompt" in record:
        def empty() -> None:  # under send_keys' pane lock, last before typing
            now = tmux.cursor(pane.id)
            if not now or list(now[:3]) != [pane.current_command, *record["prompt"]] \
                    or now[3].strip():
                raise ValueError("its shell prompt isn't empty (the cursor moved since Claude "
                                 "stopped): clear that line, or close the pane to resume in "
                                 "a new window")
        line = shlex.join(["cd", record["cwd"]]) + " && " + shlex.join(argv)
        tmux.send_keys(pane.id, line, expected_pid=pane.pid, guard=empty)
        pane_id = pane.id
    elif panes:
        session = record["session"] if any(p.session == record["session"] for p in panes) \
            else panes[0].session
        pane_id = tmux.new_window(session, record["title"] or "claude", argv, cwd=record["cwd"])
    else:
        raise ValueError("no tmux session to open it in")
    _keep(session_id)  # forgotten: not forget(), which waits on this same turn
    return pane_id
