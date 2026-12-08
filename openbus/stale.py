"""Stale sessions (docs/design/stale-sessions.md): Claude Code sessions nobody has used for
days, each still holding a few hundred MB, which the user can stop and resume later.
Nothing is stopped unasked: the watcher only marks them, the user picks."""
from __future__ import annotations

import functools
import json
import os
import shlex
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import accounts, agent_history, llm, tmux, transcript
from .classify import _load_prompt
from .restore import SHELLS

DAYS = float(os.environ.get("TMUXRC_STALE_DAYS") or 7)
SWAP_WARN = 75  # % of swap in use: systemd-oomd offers to kill things at 90
PRESSURE_WARN = 10  # % of the last minute some task stalled waiting on memory
_LOCK = threading.Lock()  # the stopped list and the verdicts: read-modify-write from threads
# The verdict on each stale session (docs/design/stale-verdicts.md): judged by one call, off
# the watcher's tick, one session at a time; kept on disk for the most recent KEPT sessions.
VERDICTS = ("done", "unclear", "loose")
TURNS = 6  # the last turns the model reads: how a session ended is what decides
RETRY = 900  # seconds after a judging fails before it is asked for again
KEPT = 500
_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stale-verdict")
_asked: dict[str, tuple[list, float]] = {}  # session id -> (key, not before) while queued or failed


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
            "cwd": reg.get("cwd") or pane.cwd, "home": reg["home"], "pid": reg["pid"],
            "transcript": str(reg["transcript"])}


def verdict(facts: dict, said: dict) -> dict | None:
    """Whether anything is left in a stale session: the model's verdict (one of VERDICTS)
    with its reason and an overview, judged once per state of its transcript and PRs. None
    while that judging runs, off this thread, and while a PR's state is still being read:
    a verdict on half the facts would be judged twice. `facts` is check()'s with the
    session's PRs added; `said` is the daemon's headline and summary of it."""
    prs = facts.get("prs") or []
    try:
        changed = os.stat(facts["transcript"]).st_mtime
    except OSError:
        return None
    if any(not p.get("state") for p in prs):
        return None
    key = [changed, sorted(f"{p['repo']}#{p['number']}:{p['state']}" for p in prs)]
    sid, now = facts["session_id"], time.time()
    with _LOCK:
        judged = _judged()
        found = judged.pop(sid, None)
        if found:
            judged[sid] = found  # read last: the sessions still stale are the last evicted
        if found and found["key"] == key:
            return found["out"]
        asked = _asked.get(sid)
        if asked and asked[0] == key and now < asked[1]:
            return None
        _asked[sid] = (key, float("inf"))  # queued: never twice, however long the queue
    try:
        _pool.submit(_judge, sid, key, facts["transcript"], said, prs)
    except RuntimeError:  # shut down (close): nothing more is judged
        pass
    return None


def evidence(path: str, said: dict, prs: list[dict]) -> str:
    """What the model reads: the daemon's headline and summary, the PRs' states and the
    last turns. Built on the judging thread, since a transcript's tail is a megabyte."""
    listed = "\n".join(f"- {p['repo']}#{p['number']} {p.get('title') or ''}: {p['state']}"
                       f"{' (draft)' if p.get('draft') else ''}" for p in prs) or "- none"
    turns = "\n\n".join(f"{who.upper()}: {t}" for who, t in transcript.turns(Path(path), TURNS))
    return (f"HEADLINE: {said.get('headline') or ''}\nSUMMARY: {said.get('summary') or ''}"
            f"\n\nPULL REQUESTS:\n{listed}\n\nLAST TURNS:\n{turns}")


def _judge(sid: str, key: list, path: str, said: dict, prs: list[dict]) -> None:
    out = llm.classify_text(_load_prompt("stale_prompt.txt"), evidence(path, said, prs),
                            kind="stale")
    if not isinstance(out, dict):
        with _LOCK:
            if _asked.get(sid, (None,))[0] == key:  # not a newer judging queued since
                _asked[sid] = (key, time.time() + RETRY)
        return
    out = {"verdict": out.get("verdict") if out.get("verdict") in VERDICTS else "unclear",
           **{k: str(out.get(k) or "")[:240] for k in ("reason", "about", "ask", "answer")}}
    with _LOCK:
        judged = _judged()
        judged.pop(sid, None)
        judged[sid] = {"key": key, "out": out}
        if _asked.get(sid, (None,))[0] == key:
            del _asked[sid]
        while len(judged) > KEPT:
            del judged[next(iter(judged))]
        _save("verdicts.json", judged)


def close() -> None:
    """At shutdown: drop the judgings still queued; the one running finishes on its own."""
    _pool.shutdown(wait=False, cancel_futures=True)


@functools.cache
def _judged() -> dict[str, dict]:
    """The verdicts kept on disk, read once; _judge adds to this same dict."""
    try:
        data = json.loads(_path("verdicts.json").read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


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


def _path(name: str = "stopped.json") -> Path:
    return accounts.store_path().with_name(name)


def _save(name: str, data) -> None:
    path = _path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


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
        _save("stopped.json", items)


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
