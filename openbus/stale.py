"""Stale sessions (docs/design/stale-sessions.md): Claude Code sessions nobody has used for
days, each still holding a few hundred MB, which the user can stop and resume later.
Nothing is stopped unasked: the watcher only marks them, the user picks."""
from __future__ import annotations

import json
import os
import shlex
import signal
import threading
import time
from pathlib import Path

from . import accounts, agent_history, tmux, transcript
from .restore import SHELLS

DAYS = float(os.environ.get("TMUXRC_STALE_DAYS") or 7)
SWAP_WARN = 75  # % of swap in use: systemd-oomd offers to kill things at 90
PRESSURE_WARN = 10  # % of the last minute some task stalled waiting on memory
_LOCK = threading.Lock()  # the stopped list: read-modify-write from API worker threads


def check(state: dict, pane: tmux.Pane, now: float | None = None) -> dict | None:
    """Why the pane's Claude counts as stale, else None. Stale is every signal quiet for
    DAYS: no turn, sub-agent or busy status, on screen or in Claude's own registration; no
    input on the pane's tty (its atime: the status line rewrites it, so mtime says
    nothing); no message in or out of the transcript, a coordinator's or a background
    agent's included. Cheapest first, so most panes stop at the first test."""
    if state.get("tool") != "claude" or state.get("activity") != "idle" or state.get("agents") \
            or any(a.get("state") != "done" for a in state.get("subagents") or ()):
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
            "cwd": reg.get("cwd") or pane.cwd, "home": reg["home"], "pid": reg["pid"]}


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


def forget(session_id: str) -> None:
    _keep(session_id)


def stop(state: dict, pane: tmux.Pane, session_id: str) -> dict:
    """End the pane's stale Claude with SIGTERM, which it handles as a clean exit, and
    keep what resumes it. Judged again here, so it ends only the session the user picked,
    still stale, its process the one registered (check matched its start time)."""
    facts = check(state, pane)
    if not facts or facts["session_id"] != session_id:
        raise ValueError("it is no longer stale")
    record = {"session_id": session_id, "cwd": facts["cwd"], "home": facts["home"],
              "pane_id": pane.id, "birth": pane.pid, "session": pane.session,
              "title": state.get("title") or pane.window_name, "rss": facts["rss"],
              "stopped_at": time.time()}
    _keep(session_id, record)
    os.kill(int(facts["pid"]), signal.SIGTERM)
    return record


def resume(session_id: str) -> str:
    """Start a stopped session again, `claude --resume` on the account and in the directory
    it ran in: in its own pane while that is the same pane back at a shell prompt, else in
    a new window in its tmux session (or the first one there is). Returns the pane id."""
    record = next((r for r in stopped() if r.get("session_id") == session_id), None)
    if record is None:
        raise LookupError("no such stopped session")
    found = agent_history.get(session_id) or {}
    if found.get("running") or found.get("running_unknown"):
        raise ValueError("it is already running")
    argv = accounts.command("claude", record["home"], [*accounts.RESUME["claude"], session_id])
    panes = tmux.list_panes()
    pane = next((p for p in panes if p.id == record["pane_id"] and p.pid == record["birth"]), None)
    if pane and pane.current_command in SHELLS:
        line = shlex.join(["cd", record["cwd"]]) + " && " + shlex.join(argv)
        tmux.send_keys(pane.id, line, expected_pid=pane.pid)
        pane_id = pane.id
    elif panes:
        session = record["session"] if any(p.session == record["session"] for p in panes) \
            else panes[0].session
        pane_id = tmux.new_window(session, record["title"] or "claude", argv, cwd=record["cwd"])
    else:
        raise ValueError("no tmux session to open it in")
    forget(session_id)
    return pane_id
