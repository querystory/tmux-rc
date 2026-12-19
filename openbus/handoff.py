"""Cross-harness session handoff: compact any agent session into a grounded, editable brief
and launch any target harness with it, keeping the source pane untouched.

See docs/design/cross-harness-handoff.md. Unlike agent_move.py (which translates native
transcripts between Claude Code and Codex), handoff reads transcripts off disk where the
live foreground process proves which conversation is open (falling back to tmux screen
capture otherwise — including OpenCode, whose session picker switches conversations in-process
without a per-pane session file), adds deterministic git/PR grounding, and distills a ~6 KB
brief via either the daemon's LLM or an isolated target CLI. Zero tokens are spent on an
exhausted source account, and zero private session writers are needed.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from . import (
    accounts,
    agent_move,
    classify,
    expunge,
    google_quota,
    llm,
    llm_compatible,
    plan_usage,
    side_by_side,
    tmux,
    transcript,
)
from .classify import _load_prompt

BRIEF_BYTES = 10_000  # well below side_by_side.PROMPT_BYTES (12 KB) and tmux's 16 KB argv cap
GROUNDING_BYTES = 3_000  # reserved cap for git status/diff so next_step & closing always fit
INPUT_CHARS = 160_000  # ~40-45k tokens max sent to the compactor
FIRST_ASK_CHARS = 8_000
HUMAN_TURN_CHARS = 4_000
HUMAN_TOTAL_CHARS = 40_000
RECENT_TURNS = 12
RECENT_TURN_CHARS = 8_000
TURN_READ_CAP = 12_000  # cap per turn during streaming extraction to bound memory
TOOL_RESULT_CHARS = 1_000
MAX_JSONL_LINE = 1 << 20  # read/drain >1 MiB JSONL records in chunks so inline images never OOM
MAX_JSON_DOC = 8 << 20  # refuse to decode nonstreaming JSON docs >8 MiB; fall back to screen
MIDDLE_SAMPLE_CAP = 24  # bounded reservoir of middle assistant turns kept during streaming
SECTION_REQ_BYTES = 2_000  # individual cap for goal and next_step so neither crowds out closing
SCREEN_LINES = 2_000
SCREEN_CHARS = 32_000
GIT_TIMEOUT_S = 5.0
COMPACT_TIMEOUT_S = 90.0
RETENTION_DAYS = 30
LINEAGE_CAP = 500
_HEADER_PREFIX = "<!-- tmux-rc-handoff "
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Harness:
    key: str
    label: str
    vendor: str
    binary: str
    # Headless no-persist argv with verified tool-free or read-only isolation reading stdin.
    target_compact: tuple[str, ...] | None


HARNESSES: dict[str, Harness] = {
    "claude": Harness(
        "claude", "Claude Code", "Anthropic", "claude",
        ("claude", "-p", "--no-session-persistence", "--strict-mcp-config",
         "--setting-sources", "", "--settings", '{"disableAllHooks": true}',
         "--disable-slash-commands", "--tools", "", "--output-format", "text"),
    ),
    "codex": Harness(
        "codex", "Codex", "OpenAI", "codex",
        ("codex", "exec", "--ephemeral", "--sandbox", "read-only",
         "--skip-git-repo-check", "--ignore-user-config",
         "--disable", "hooks", "--disable", "plugins",
         "--disable", "shell_tool", "--disable", "apps",
         "-c", "mcp_servers={}", "-"),
    ),
    "omp": Harness("omp", "omp", "Anthropic/OpenAI", "omp", None),
    "opencode": Harness("opencode", "OpenCode", "OpenCode", "opencode", None),
    "freehand": Harness("freehand", "Freehand", "Freehand", "freehand", None),
    "gemini": Harness("gemini", "Gemini CLI", "Google", "gemini", None),
    "antigravity": Harness("antigravity", "Antigravity", "Google", "agy", None),
}


@dataclass(frozen=True)
class LiveAgent:
    tool: str
    pid: int
    start: str

    @property
    def token(self) -> str:
        return f"{self.tool}:{self.pid}:{self.start}"


@dataclass(frozen=True)
class Source:
    harness: str
    session_id: str
    cwd: str
    title: str
    transcript_paths: tuple[Path, ...]
    turns: tuple[tuple[str, str], ...]
    screen_tail: str
    raw_bytes: int
    prs: tuple[str, ...] = ()
    truncated: bool = False

    @property
    def evidence_kind(self) -> str:
        return "transcript" if self.turns else "screen"


def handoffs_dir() -> Path:
    """Private 0700 directory for saved handoff briefs and lineage, never inside a git repo."""
    root = accounts.store_path().with_name("handoffs")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _clean_line(text: str, limit: int = 200) -> str:
    """Strip control characters so git/title output stays single-line printable text."""
    return "".join(c for c in text if c == " " or (c.isprintable() and c not in "\r\n\t"))[:limit]


def _safe_id(sid: str) -> bool:
    return bool(sid) and not sid.startswith("-") and "/" not in sid and "\\" not in sid \
        and sid not in (".", "..")


def _confine_files(paths: list[Path], root: Path) -> list[Path]:
    """Ensure every path resolves inside `root` and is a regular non-symlink file."""
    accounts.confined(paths, root)
    if any(p.is_symlink() or not p.is_file() for p in paths):
        raise ValueError("a session transcript file is a symlink or not a regular file")
    return paths


def live_agent(pane: tmux.Pane) -> LiveAgent | None:
    """Live foreground agent running in `pane`, read directly from /proc (never cached state
    or stale pane titles). Requires candidates to share the pane's controlling terminal and
    foreground process group (ignoring child PTYs and background jobs), selects the outermost
    verified agent (ignoring helper subagents of another harness), and prefers a native child
    over an interpreter wrapper only when both belong to that same harness."""
    if not pane.pid:
        return None
    pane_stat = tmux.proc_stat(pane.pid)
    if len(pane_stat) <= 5:
        return None
    pane_tty, pane_tpgid = pane_stat[4], pane_stat[5]
    proc_tools = classify._PROCESS_TOOLS  # noqa: SLF001 - shared process-to-harness map
    found: dict[int, tuple[int, LiveAgent, bool]] = {}
    for pid_s in tmux.processes(pane.pid):
        stat = tmux.proc_stat(pid_s)
        if (len(stat) <= 19 or stat[0] in ("T", "t", "Z")
                or stat[4] != pane_tty or stat[2] != pane_tpgid or stat[2] != stat[5]):
            continue
        comm = tmux.proc_read(pid_s, "comm").strip()
        prog = tmux.program(pid_s)
        tool = proc_tools.get(comm) or proc_tools.get(prog)
        if tool in HARNESSES:
            pid = int(pid_s)
            ppid = int(stat[1]) if stat[1].isdigit() else 0
            found[pid] = (ppid, LiveAgent(tool=tool, pid=pid, start=stat[19]),
                          tmux.is_interpreter(comm))
    if not found:
        return None

    def has_candidate_ancestor(pid: int) -> bool:
        cur = found[pid][0]
        seen = {pid}
        while cur and cur not in seen:
            if cur in found:
                return True
            seen.add(cur)
            pstat = tmux.proc_stat(cur)
            cur = int(pstat[1]) if len(pstat) > 1 and pstat[1].isdigit() else 0
        return False

    outer_pids = [pid for pid in found if not has_candidate_ancestor(pid)]
    if len(outer_pids) != 1:
        return None
    root_pid = outer_pids[0]
    _, root_agent, root_is_interp = found[root_pid]
    if root_is_interp:
        # Prefer a single native child binary of the SAME harness (e.g. npm Codex node wrapper ->
        # codex), stopping if any intervening agent candidate sits between them.
        native_children: list[LiveAgent] = []
        for pid, (ppid, agent, is_interp) in found.items():
            if pid != root_pid and not is_interp and agent.tool == root_agent.tool:
                cur, seen = ppid, {pid}
                while cur and cur not in seen:
                    if cur == root_pid:
                        native_children.append(agent)
                        break
                    if cur in found:
                        break
                    seen.add(cur)
                    pstat = tmux.proc_stat(cur)
                    cur = int(pstat[1]) if len(pstat) > 1 and pstat[1].isdigit() else 0
        if len(native_children) == 1:
            return native_children[0]
    return root_agent


def _proc_env(pid: int, keys: tuple[str, ...]) -> dict[str, str]:
    pairs = (v.partition("=") for v in tmux.proc_read(pid, "environ").split("\0"))
    return {k: v for k, _, v in pairs if k in keys}


def _cmdline_flag(pid: int, flags: tuple[str, ...]) -> str:
    args = [a for a in tmux.proc_read(pid, "cmdline").split("\0") if a]
    for i, arg in enumerate(args):
        if arg in flags and i + 1 < len(args) and _safe_id(args[i + 1]):
            return args[i + 1]
        for f in flags:
            if arg.startswith(f + "=") and _safe_id(val := arg.split("=", 1)[1]):
                return val
    return ""


def _iter_json_lines(path: Path, omitted: list[bool] | None = None) -> Iterator[dict]:
    """Stream JSON objects in bounded reads, draining >MAX_JSONL_LINE blobs in 64 KiB chunks."""
    with contextlib.suppress(OSError), path.open("rb") as f:
        while raw := f.readline(MAX_JSONL_LINE + 1):
            oversized = len(raw) > MAX_JSONL_LINE
            if oversized and not raw.endswith(b"\n"):
                while tail := f.readline(65_536):
                    if tail.endswith(b"\n"):
                        break
            if oversized:
                if omitted is not None:
                    omitted[0] = True
                continue
            try:
                row = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


_OMIT_MARK = "\n[...cut...]\n"


def _clip_turn(role: str, text: str, cap: int) -> tuple[str, bool]:
    """Bound one turn to `cap` chars. User turns keep their beginning; assistant turns keep
    both opening context and the rolling tail so late tool results/failures survive."""
    if len(text) <= cap:
        return text, False
    if role != "assistant" or cap < 400:
        return text[:cap] + "\n[...cut...]", True
    budget = cap - len(_OMIT_MARK)
    head = budget // 4
    tail = budget - head
    return text[:head].rstrip() + _OMIT_MARK + text[-tail:].lstrip(), True


class _TurnBuffer:
    """Bounded streaming turn collector: keeps first ask, human steering up to HUMAN_TOTAL_CHARS,
    sampled middle assistant turns, and the latest RECENT_TURNS without holding the whole file."""

    def __init__(self) -> None:
        self.truncated = False
        self._active_role: str | None = None
        self._active_text = ""
        self._count = 0
        self._first: tuple[int, str, str] | None = None
        self._users: dict[int, str] = {}
        self._user_chars = 0
        self._recent: deque[tuple[int, str, str]] = deque()
        self._middle: list[tuple[int, str, str]] = []

    def add(self, role: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        text, was_cut = _clip_turn(role, text, TURN_READ_CAP)
        if was_cut:
            self.truncated = True
        if self._active_role == role:
            if role == "assistant":
                if _OMIT_MARK in self._active_text:
                    head, _, tail = self._active_text.partition(_OMIT_MARK)
                    tail_budget = max(200, TURN_READ_CAP - len(head) - len(_OMIT_MARK))
                    tail = (tail + "\n\n" + text)[-tail_budget:].lstrip()
                    self._active_text = head + _OMIT_MARK + tail
                    self.truncated = True
                else:
                    joined = self._active_text + "\n\n" + text
                    self._active_text, cut = _clip_turn("assistant", joined, TURN_READ_CAP)
                    if cut:
                        self.truncated = True
            elif len(self._active_text) < TURN_READ_CAP:
                joined = self._active_text + "\n\n" + text
                if len(joined) > TURN_READ_CAP:
                    joined = joined[:TURN_READ_CAP] + "\n[...cut...]"
                    self.truncated = True
                self._active_text = joined
            else:
                self.truncated = True
            return
        self._flush()
        self._active_role = role
        self._active_text = text

    def _flush(self) -> None:
        if self._active_role is None:
            return
        idx, role, text = self._count, self._active_role, self._active_text
        self._count += 1
        self._active_role = None
        self._active_text = ""
        if idx == 0:
            self._first = (0, role, text)
            return
        if role == "user":
            if len(text) > HUMAN_TURN_CHARS:
                steer = text[:HUMAN_TURN_CHARS] + "\n[...cut...]"
                self.truncated = True
            else:
                steer = text
            if self._user_chars + len(steer) <= HUMAN_TOTAL_CHARS:
                self._users[idx] = steer
                self._user_chars += len(steer)
            else:
                self.truncated = True
        self._recent.append((idx, role, text))
        if len(self._recent) > RECENT_TURNS:
            ev_idx, ev_role, ev_text = self._recent.popleft()
            if ev_idx not in self._users:
                if ev_role == "assistant":
                    cut, was_cut = _clip_turn("assistant", ev_text, 2_000)
                    if was_cut:
                        self.truncated = True
                    self._middle.append((ev_idx, ev_role, cut))
                    if len(self._middle) > MIDDLE_SAMPLE_CAP * 2:
                        self._middle = self._middle[::2]
                        self.truncated = True
                else:
                    self.truncated = True

    def finish(self) -> tuple[list[tuple[str, str]], bool]:
        self._flush()
        chosen: dict[int, tuple[str, str]] = {}
        if self._first is not None:
            chosen[0] = (self._first[1], self._first[2])
        for idx, text in self._users.items():
            chosen[idx] = ("user", text)
        for idx, role, text in self._middle[:MIDDLE_SAMPLE_CAP]:
            chosen.setdefault(idx, (role, text))
        if len(self._middle) > MIDDLE_SAMPLE_CAP:
            self.truncated = True
        for idx, role, text in self._recent:
            chosen[idx] = (role, text)
        if len(chosen) < self._count:
            self.truncated = True
        ordered = [chosen[i] for i in sorted(chosen)]
        return ordered, self.truncated


def _claude_tool_cut(block: dict) -> bool:
    """True when `transcript._tool_line(block)` drops or shortens any tool-call argument."""
    args = block.get("input") if isinstance(block.get("input"), dict) else {}
    if not args:
        return False
    texts = [v.strip() for v in args.values() if isinstance(v, str) and v.strip()]
    if not texts:
        return True
    first = texts[0]
    lines = first.splitlines()
    return len(args) > 1 or len(lines) > 1 or len(lines[0]) > 120


def _claude_turns(path: Path) -> tuple[list[tuple[str, str]], bool]:
    """Stream bounded (role, text) turns from a Claude Code JSONL transcript."""
    buf, omitted = _TurnBuffer(), [False]
    for e in _iter_json_lines(path, omitted):
        if e.get("isSidechain") or e.get("isMeta"):
            continue
        kind = e.get("type")
        if kind not in ("user", "assistant"):
            continue
        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if kind == "user":
            if transcript._typed(e):  # noqa: SLF001 - shared human-prompt predicate
                if text := transcript._words(content):  # noqa: SLF001
                    buf.add("user", text)
            elif isinstance(content, list):
                results = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        cleaned = (transcript._words(block.get("content")) or "").strip()  # noqa: SLF001
                        if cleaned:
                            if len(cleaned) > TOOL_RESULT_CHARS:
                                omitted[0] = True
                            prefix = "[tool error] " if block.get("is_error") else "[tool] "
                            results.append(prefix + cleaned[:TOOL_RESULT_CHARS])
                if results:
                    buf.add("assistant", "\n".join(results))
        else:
            parts: list[str] = []
            if isinstance(content, str) and content.strip():
                parts.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") == "text" and isinstance(block.get("text"), str):
                        if block["text"].strip():
                            parts.append(block["text"].strip())
                    elif line := transcript._tool_line(block):  # noqa: SLF001
                        if _claude_tool_cut(block):
                            omitted[0] = True
                        parts.append(line)
            if parts:
                buf.add("assistant", "\n".join(parts))
    turns, trunc = buf.finish()
    return turns, trunc or omitted[0]


def _codex_turns(rollouts: list[Path]) -> tuple[list[tuple[str, str]], bool]:
    """Stream Codex rollout segments in bounded chunks, tracking oversized omissions."""
    buf, omitted = _TurnBuffer(), [False]
    for log in rollouts:
        for d in _iter_json_lines(log, omitted):
            p = d.get("payload")
            if not isinstance(p, dict):
                continue
            item = p["item"] if isinstance(p.get("item"), dict) else p
            kind, t = d.get("type"), item.get("type")
            if kind == "event_msg" and t in ("UserMessage", "user_message"):
                text = (agent_move._text(item.get("content"))  # noqa: SLF001
                        or agent_move._text(item.get("message")))  # noqa: SLF001
                if text:
                    buf.add("user", text)
            elif kind != "response_item":
                continue
            elif t == "message" and p.get("role") == "assistant":
                if text := agent_move._text(p.get("content")):  # noqa: SLF001
                    buf.add("assistant", text)
            elif t in agent_move.TOOL:
                body = agent_move._text(p.get(agent_move.TOOL[t]))  # noqa: SLF001
                if len(body) > 200:
                    omitted[0] = True
                buf.add("assistant", f"> {p.get('name') or 'tool'} {body[:200]}")
            elif t in ("function_call_output", "custom_tool_call_output"):
                cleaned = agent_move._text(p.get("output")).strip()  # noqa: SLF001
                if cleaned:
                    if len(cleaned) > TOOL_RESULT_CHARS:
                        omitted[0] = True
                    buf.add("assistant", f"[tool] {cleaned[:TOOL_RESULT_CHARS]}")
    turns, trunc = buf.finish()
    return turns, trunc or omitted[0]


def _omp_turns(path: Path) -> tuple[list[tuple[str, str]], bool]:
    """Stream bounded (role, text) turns from an omp JSONL session."""
    buf, omitted = _TurnBuffer(), [False]
    for e in _iter_json_lines(path, omitted):
        if e.get("type") != "message":
            continue
        msg = e.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user" and not msg.get("synthetic") and msg.get("attribution") != "agent":
            if text := transcript._words(msg.get("content")):  # noqa: SLF001
                buf.add("user", text)
        elif role == "assistant" and (text := transcript._words(msg.get("content"))):  # noqa: SLF001
            buf.add("assistant", text)
    turns, trunc = buf.finish()
    return turns, trunc or omitted[0]


def _read_bounded_json(path: Path) -> tuple[object | None, bool]:
    """Read and parse a nonstreaming JSON file up to MAX_JSON_DOC bytes.
    Returns (data, oversized). Oversized files are not decoded so memory stays bounded."""
    try:
        if path.stat().st_size > MAX_JSON_DOC:
            return None, True
        with path.open("rb") as f:
            raw = f.read(MAX_JSON_DOC + 1)
        if len(raw) > MAX_JSON_DOC:
            return None, True
        return json.loads(raw.decode("utf-8", errors="replace")), False
    except (OSError, ValueError):
        return None, False


def _freehand_turns(
    session_dir: Path,
    root: Path | None = None,
) -> tuple[list[tuple[str, str]], list[Path], bool]:
    """Extract turns from a Freehand session folder (items/messages in transcript.json, or
    messages.json fallback), confining every file under `root` and bounding file size."""
    buf = _TurnBuffer()
    used: list[Path] = []
    oversized = False
    tpath = session_dir / "transcript.json"
    if tpath.exists():
        if root is not None:
            _confine_files([tpath], root)
        elif tpath.is_symlink():
            raise ValueError("a session transcript file is a symlink or not a regular file")
        data, too_big = _read_bounded_json(tpath)
        oversized = oversized or too_big
        if data is not None:
            used.append(tpath)
            rows = (data if isinstance(data, list)
                    else (data.get("items") or data.get("messages") or [])
                    if isinstance(data, dict) else [])
            for m in rows if isinstance(rows, list) else []:
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                if role in ("user", "assistant"):
                    text = transcript._words(m.get("content")) or str(m.get("text") or "")  # noqa: SLF001
                    if text.strip():
                        buf.add(role, text)
    turns, trunc = buf.finish()
    if not turns and not oversized and (mpath := session_dir / "messages.json").exists():
        if root is not None:
            _confine_files([mpath], root)
        elif mpath.is_symlink():
            raise ValueError("a session transcript file is a symlink or not a regular file")
        raw, too_big = _read_bounded_json(mpath)
        oversized = oversized or too_big
        if isinstance(raw, list):
            used.append(mpath)
            buf2 = _TurnBuffer()
            for m in raw:
                if isinstance(m, dict) and isinstance(m.get("text"), str):
                    buf2.add("user", m["text"])
            turns, trunc = buf2.finish()
    return turns, used, trunc or oversized


def _gemini_turns(path: Path) -> tuple[list[tuple[str, str]], bool]:
    """Extract turns from a Gemini CLI auto-saved session JSON file (bounded to MAX_JSON_DOC)."""
    data, oversized = _read_bounded_json(path)
    if oversized or not isinstance(data, dict):
        return [], oversized
    buf = _TurnBuffer()
    msgs = data.get("messages")
    for m in msgs if isinstance(msgs, list) else []:
        if not isinstance(m, dict):
            continue
        kind = m.get("type") or m.get("role")
        role = ("user" if kind == "user"
                else "assistant" if kind in ("gemini", "model", "assistant") else None)
        if not role:
            continue
        text = transcript._words(m.get("content")) or str(m.get("text") or "")  # noqa: SLF001
        if text.strip():
            buf.add(role, text)
    return buf.finish()


_XDG_KEYS = ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME")


def _opencode_env_and_bin(agent: LiveAgent | None) -> tuple[str, dict[str, str]]:
    """Resolve OpenCode's executable and XDG/HOME environment from the live source pane.
    Clears daemon-inherited XDG_* variables first so a pane using default storage is not
    redirected to the daemon's XDG directory."""
    env = tmux.safe_env()
    binary = "opencode"
    if agent is None:
        return binary, env
    for key in _XDG_KEYS:
        env.pop(key, None)
    pane_env = _proc_env(agent.pid, (*_XDG_KEYS, "HOME", "PATH"))
    for k, v in pane_env.items():
        if v:
            env[k] = v
    with contextlib.suppress(OSError):
        exe = os.readlink(f"/proc/{agent.pid}/exe")
        if os.path.basename(exe) == "opencode" and os.access(exe, os.X_OK):
            binary = exe
    if binary == "opencode":
        args = [a for a in tmux.proc_read(agent.pid, "cmdline").split("\0") if a]
        if args and os.path.isabs(args[0]) and os.path.basename(args[0]) == "opencode":
            if os.access(args[0], os.X_OK):
                binary = args[0]
        elif found := _which("opencode", env.get("PATH", "")):
            binary = found
    return binary, env


def _opencode_turns(
    session_id: str,
    agent: LiveAgent | None = None,
) -> tuple[list[tuple[str, str]], int, bool]:
    """Read an OpenCode session via the live pane's `opencode export <id>`, bounded to
    MAX_JSON_DOC bytes before decoding so large exports cannot exhaust daemon memory."""
    if not _safe_id(session_id):
        return [], 0, False
    binary, env = _opencode_env_and_bin(agent)
    raw = bytearray()
    oversized = False
    try:
        with subprocess.Popen(
            [binary, "export", session_id], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, start_new_session=True,
        ) as proc:
            def kill() -> None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)

            timer = threading.Timer(5.0, kill)
            timer.start()
            try:
                assert proc.stdout is not None
                while chunk := proc.stdout.read(65_536):
                    raw.extend(chunk)
                    if len(raw) > MAX_JSON_DOC:
                        oversized = True
                        kill()
                        break
                proc.wait(timeout=1.0)
            finally:
                timer.cancel()
                kill()
            if oversized:
                return [], 0, True
            if proc.returncode != 0:
                return [], 0, False
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return [], 0, oversized
    buf = _TurnBuffer()
    msgs = data.get("messages") if isinstance(data, dict) else None
    for m in msgs if isinstance(msgs, list) else []:
        if not isinstance(m, dict):
            continue
        info = m.get("info") if isinstance(m.get("info"), dict) else m
        role = info.get("role")
        if role not in ("user", "assistant"):
            continue
        parts = m.get("parts") if isinstance(m.get("parts"), list) else []
        texts = [p["text"].strip() for p in parts if isinstance(p, dict)
                 and p.get("type") == "text" and not p.get("synthetic")
                 and not p.get("ignored") and isinstance(p.get("text"), str) and p["text"].strip()]
        if texts:
            buf.add(role, "\n".join(texts))
    turns, trunc = buf.finish()
    return turns, len(raw), trunc


def _agy_turns(path: Path) -> tuple[list[tuple[str, str]], bool]:
    """Stream turns from an Antigravity CLI transcript.jsonl (USER_INPUT / PLANNER_RESPONSE)."""
    buf, omitted = _TurnBuffer(), [False]
    for e in _iter_json_lines(path, omitted):
        kind = e.get("type")
        if kind == "USER_INPUT":
            if text := transcript._words(e.get("content")):  # noqa: SLF001
                buf.add("user", text)
        elif kind == "PLANNER_RESPONSE":
            parts: list[str] = []
            if text := transcript._words(e.get("content")):  # noqa: SLF001
                parts.append(text.strip())
            if isinstance(calls := e.get("tool_calls"), list):
                named = [f"> {c['name']}" for c in calls if isinstance(c, dict) and c.get("name")]
                if len(named) > 6:
                    omitted[0] = True
                parts.extend(named[:6])
            if parts:
                buf.add("assistant", "\n".join(parts))
    turns, trunc = buf.finish()
    return turns, trunc or omitted[0]


def _open_fd_match(agent: LiveAgent | None, root: Path, suffix: str) -> Path | None:
    """Find the single regular non-symlink file under `root` ending with `suffix` held open by
    the verified foreground `agent` itself (never child/subagent processes). Returns None if
    zero or multiple distinct files match."""
    if agent is None or not root.is_dir():
        return None
    stat = tmux.proc_stat(agent.pid)
    if stat and (stat[0] in ("T", "t", "Z") or (len(stat) > 19 and stat[19] != agent.start)):
        return None
    root_s = str(root.resolve()) + os.sep
    matches: dict[Path, Path] = {}
    with contextlib.suppress(OSError):
        fds = Path(f"/proc/{agent.pid}/fd")
        for fd in os.listdir(fds):
            with contextlib.suppress(OSError):
                target = os.readlink(fds / fd)
                if target.startswith(root_s) and target.endswith(suffix):
                    p = Path(target)
                    if p.is_file() and not p.is_symlink():
                        with contextlib.suppress(ValueError):
                            _confine_files([p], root)
                            matches[p.resolve()] = p
    return next(iter(matches.values())) if len(matches) == 1 else None


def _resolve_pane_path(pid: int, raw: str) -> Path | None:
    """Resolve `raw` from a live pane process's env against `/proc/<pid>/cwd`, never the daemon's
    working directory. Returns None if a relative path's cwd cannot be read."""
    p = Path(raw)
    if p.is_absolute():
        return p
    try:
        return Path(os.readlink(f"/proc/{pid}/cwd"), p)
    except OSError:
        return None


def _freehand_home(agent: LiveAgent | None) -> Path | None:
    if agent is not None:
        env = _proc_env(agent.pid, ("FREEHAND_HOME", "HOME"))
        if env.get("FREEHAND_HOME"):
            return _resolve_pane_path(agent.pid, env["FREEHAND_HOME"])
        home = _resolve_pane_path(agent.pid, env["HOME"]) if env.get("HOME") else Path.home()
        return (home / ".freehand") if home is not None else None
    return Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand")


def _freehand_sessions_root(agent: LiveAgent | None) -> Path | None:
    fh_home = _freehand_home(agent)
    return (fh_home / "sessions") if fh_home is not None else None


def _resolve_freehand_dir(
    agent: LiveAgent | None,
    pinned_root: Path | None = None,
) -> tuple[str, Path | None, Path | None]:
    """Resolve Freehand's live session ID and confined folder under one pinned `sessions` dir."""
    if agent is None:
        return "", None, None
    raw_root = pinned_root if pinned_root is not None else _freehand_sessions_root(agent)
    if raw_root is None:
        return "", None, None
    root = Path(canonical_account(raw_root))
    if not root.is_dir():
        return "", None, None
    sid = ""
    if found := _open_fd_match(agent, root, ".json"):
        with contextlib.suppress(ValueError):
            rel = found.resolve().relative_to(root.resolve())
            if rel.parts and _safe_id(rel.parts[0]):
                sid = rel.parts[0]
    if not sid:
        sid = _cmdline_flag(agent.pid, ("--resume", "-r"))
    if not _safe_id(sid):
        return "", None, None
    fh_dir = root / sid
    if not fh_dir.is_dir() or fh_dir.is_symlink():
        return "", None, None
    try:
        accounts.confined([fh_dir], root)
    except ValueError:
        return "", None, None
    return sid, fh_dir, root


def _resolve_opencode_session(_agent: LiveAgent | None) -> str:
    """OpenCode has no per-session fd and its startup `--session` argv does not update when the
    user switches conversations in its session picker, so fall back to the live pane's screen."""
    return ""


def _omp_root(agent: LiveAgent | None) -> Path | None:
    if agent is not None:
        env = _proc_env(agent.pid, ("PI_CODING_AGENT_DIR", "HOME"))
        if env.get("PI_CODING_AGENT_DIR"):
            base = _resolve_pane_path(agent.pid, env["PI_CODING_AGENT_DIR"])
            return (base / "sessions") if base is not None else None
        home = _resolve_pane_path(agent.pid, env["HOME"]) if env.get("HOME") else Path.home()
        return (home / ".omp/agent/sessions") if home is not None else None
    return Path(os.environ.get("PI_CODING_AGENT_DIR")
                or Path.home() / ".omp/agent") / "sessions"


def _gemini_tmp(agent: LiveAgent | None) -> Path | None:
    env = _proc_env(agent.pid, plan_usage.GOOGLE_ENV["gemini"][1]) if agent else {}
    raw = str(google_quota._home(env))  # noqa: SLF001 - matches Gemini CLI home
    base = _resolve_pane_path(agent.pid, raw) if agent is not None else Path(raw)
    return (base / ".gemini/tmp") if base is not None else None


def _agy_root(agent: LiveAgent | None) -> Path | None:
    if agent is not None:
        env = _proc_env(agent.pid, ("HOME",))
        home = _resolve_pane_path(agent.pid, env["HOME"]) if env.get("HOME") else Path.home()
        return (home / ".gemini/antigravity-cli/brain") if home is not None else None
    return Path.home() / ".gemini/antigravity-cli/brain"


def _resolve_agy_transcript(
    agent: LiveAgent | None,
    pinned_root: Path | None = None,
) -> tuple[str, Path | None]:
    """Resolve Antigravity's live conversation ID and transcript file under one pinned root."""
    if agent is None:
        return "", None
    raw_root = pinned_root if pinned_root is not None else _agy_root(agent)
    if raw_root is None:
        return "", None
    root = Path(canonical_account(raw_root))
    if found := _open_fd_match(agent, root, "transcript.jsonl"):
        with contextlib.suppress(ValueError):
            rel = found.resolve().relative_to(root.resolve())
            if rel.parts and _safe_id(rel.parts[0]):
                return rel.parts[0], found
    sid = _cmdline_flag(agent.pid, ("--conversation", "--resume", "-r"))
    if _safe_id(sid):
        cand = root / sid / ".system_generated/logs/transcript.jsonl"
        if cand.exists():
            with contextlib.suppress(ValueError):
                _confine_files([cand], root)
                return sid, cand
    return "", None


def source_account(live: LiveAgent, session: expunge.Session | None = None) -> str:
    """Canonical source storage root for `live`, used to bind options/preview/launch/reverify
    across all transcript-reading harnesses so symlink repointing cannot swap accounts."""
    if session is not None:
        return canonical_account(session.root)
    if live.tool == "freehand":
        root = _freehand_sessions_root(live)
        return canonical_account(root) if root is not None else ""
    if live.tool == "antigravity":
        root = _agy_root(live)
        return canonical_account(root) if root is not None else ""
    if live.tool == "omp":
        root = _omp_root(live)
        return canonical_account(root) if root is not None else ""
    if live.tool == "gemini":
        root = _gemini_tmp(live)
        return canonical_account(root) if root is not None else ""
    return ""


def pane_session_id(
    _pane: tmux.Pane,
    live: LiveAgent,
    session: expunge.Session | None = None,
) -> str:
    """Resolve the pane's live conversation ID independently from /proc (never client input).
    Uses the exact same transcript resolvers as `extract_source` so identity and file agree."""
    tool = live.tool
    if tool in ("claude", "codex"):
        return session.session_id if session else ""
    if tool == "omp":
        if (root := _omp_root(live)) and (found := _open_fd_match(live, root, ".jsonl")):
            _, _, tail = found.stem.partition("_")
            return tail or found.stem
        return ""
    if tool == "freehand":
        return _resolve_freehand_dir(live)[0]
    if tool == "opencode":
        return _resolve_opencode_session(live)
    if tool == "gemini":
        if (root := _gemini_tmp(live)) and (found := _open_fd_match(live, root, ".json")):
            return found.stem
        return ""
    if tool == "antigravity":
        return _resolve_agy_transcript(live)[0]
    return ""


def _capture_screen(pane_id: str) -> tuple[str, bool]:
    """Capture visible screen plus up to SCREEN_LINES scrollback rows AND read #{history_size}
    in one atomic tmux command queue, reusing tmux's OSC 8 link and ANSI normalization."""
    out = tmux._run([  # noqa: SLF001 - single atomic tmux queue like capture_pane(mark_dim=True)
        "display-message", "-p", "-t", pane_id, "#{history_size}",
        ";", "capture-pane", "-p", "-J", "-e", "-t", pane_id, "-S", f"-{SCREEN_LINES}",
    ])
    size_s, _, body = out.partition("\n")
    hist = int(size_s.strip()) if size_s.strip().isdigit() else 0
    body = tmux._ANSI.sub("", tmux._materialize_links(body)).rstrip("\n")  # noqa: SLF001
    trimmed = hist > SCREEN_LINES or len(body) > SCREEN_CHARS
    return (body[-SCREEN_CHARS:] if len(body) > SCREEN_CHARS else body), trimmed


def extract_source(
    pane: tmux.Pane,
    tool: str,
    title: str = "",
    session: expunge.Session | None = None,
    prs: list[str] | None = None,
    agent: LiveAgent | None = None,
    *,
    include_screen: bool = True,
    source_root: str = "",
) -> Source:
    """Gather bounded conversation turns (or screen fallback) from the live pane, read-only.
    Always resolves the conversation ID and transcript together from the live foreground agent."""
    cwd = pane.cwd
    harness = tool if tool in HARNESSES else (session.harness if session else tool or "unknown")
    sid = session.session_id if session else ""
    paths: list[Path] = []
    turns: list[tuple[str, str]] = []
    raw_bytes = 0
    truncated = False

    if session and session.harness == "claude":
        logs = sorted(p for p in accounts.files(session, session.root)
                      if p.suffix == ".jsonl" and p.exists())
        if logs:
            _confine_files(logs, session.root)
            latest = max(logs, key=lambda p: p.stat().st_mtime)
            paths = [latest]
            turns, truncated = _claude_turns(latest)
            raw_bytes = latest.stat().st_size
    elif session and session.harness == "codex":
        logs = sorted((p for p in accounts.files(session, session.root)
                       if p.suffix == ".jsonl" and p.exists()), key=lambda p: p.name)
        if logs:
            _confine_files(logs, session.root)
            paths = logs
            turns, truncated = _codex_turns(logs)
            raw_bytes = sum(p.stat().st_size for p in logs)
    elif harness == "omp":
        if (omp_root := _omp_root(agent)) and (found := _open_fd_match(agent, omp_root, ".jsonl")):
            paths = [found]
            turns, truncated = _omp_turns(found)
            raw_bytes = found.stat().st_size
            _, _, tail = found.stem.partition("_")
            sid = tail or found.stem
    elif harness == "freehand":
        pinned = Path(source_root) if source_root else None
        sid, fh_dir, fh_root = _resolve_freehand_dir(agent, pinned_root=pinned)
        if fh_dir is not None and fh_root is not None:
            with contextlib.suppress(ValueError):
                turns, paths, truncated = _freehand_turns(fh_dir, root=fh_root)
                raw_bytes = sum(p.stat().st_size for p in paths)
    elif harness == "opencode":
        sid = _resolve_opencode_session(agent)
        if _safe_id(sid):
            turns, raw_bytes, truncated = _opencode_turns(sid, agent=agent)
    elif harness == "gemini":
        g_tmp = Path(source_root) if source_root else _gemini_tmp(agent)
        if g_tmp and (found := _open_fd_match(agent, g_tmp, ".json")):
            paths = [found]
            turns, truncated = _gemini_turns(found)
            raw_bytes = found.stat().st_size
            sid = found.stem
    elif harness == "antigravity":
        pinned = Path(source_root) if source_root else None
        sid, found = _resolve_agy_transcript(agent, pinned_root=pinned)
        if found:
            paths = [found]
            turns, truncated = _agy_turns(found)
            raw_bytes = found.stat().st_size

    screen_tail = ""
    if not turns and include_screen:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            screen_tail, screen_trimmed = _capture_screen(pane.id)
            truncated = truncated or screen_trimmed
            raw_bytes = max(raw_bytes, len(screen_tail.encode("utf-8", errors="replace")))

    return Source(
        harness=harness,
        session_id=sid,
        cwd=cwd,
        title=_clean_line(title, 120),
        transcript_paths=tuple(paths),
        turns=tuple(turns),
        screen_tail=screen_tail,
        raw_bytes=raw_bytes,
        prs=tuple(dict.fromkeys(prs or ())),
        truncated=truncated,
    )


def select_evidence(source: Source, limit: int = INPUT_CHARS) -> tuple[str, bool]:
    """3-zone extractor: first ask (up to 8k chars), subsequent human steering (up to 4k/turn,
    40k total), recent turns, and sampled middle conclusions. Returns (evidence, truncated)."""
    turns = list(source.turns)
    if not turns:
        body = source.screen_tail.strip() or "(No transcript or screen text captured.)"
        return f"<screen>\n{body[:limit]}\n</screen>", source.truncated or len(body) > limit

    truncated = source.truncated

    def fmt(idx: int, role: str, text: str, cap: int) -> str:
        nonlocal truncated
        cut, was_cut = _clip_turn(role, text, cap)
        if was_cut:
            truncated = True
        return f"[Turn {idx + 1} · {role.upper()}]\n{cut}"

    chosen: dict[int, str] = {}
    used = 0

    # Zone 1: Original ask (turn 0)
    first = fmt(0, turns[0][0], turns[0][1], FIRST_ASK_CHARS)
    chosen[0] = first
    used += len(first)

    # Zone 2: Subsequent human steering messages (bounded per-turn and total)
    human_used = 0
    for i in range(1, len(turns)):
        role, text = turns[i]
        if role != "user":
            continue
        block = fmt(i, role, text, HUMAN_TURN_CHARS)
        if human_used + len(block) > HUMAN_TOTAL_CHARS or used + len(block) > limit:
            truncated = True
            break
        chosen[i] = block
        human_used += len(block)
        used += len(block)

    # Zone 3a: Recent turns (newest first, up to RECENT_TURNS)
    start_recent = max(1, len(turns) - RECENT_TURNS)
    for i in range(len(turns) - 1, start_recent - 1, -1):
        if i in chosen:
            continue
        block = fmt(i, turns[i][0], turns[i][1], RECENT_TURN_CHARS)
        if used + len(block) > limit:
            truncated = True
            continue
        chosen[i] = block
        used += len(block)

    # Zone 3b: Evenly sampled middle assistant conclusions while budget remains
    middle = [i for i in range(1, start_recent) if i not in chosen and turns[i][0] == "assistant"]
    if middle and used < limit - 2_000:
        step = max(1, len(middle) // 12)
        for i in middle[::step]:
            block = fmt(i, turns[i][0], turns[i][1], 2_000)
            if used + len(block) > limit:
                truncated = True
                break
            chosen[i] = block
            used += len(block)

    if len(chosen) < len(turns):
        truncated = True
    ordered = [chosen[i] for i in sorted(chosen)]
    return "<transcript>\n" + "\n\n".join(ordered) + "\n</transcript>", truncated


def git_context(cwd: str) -> dict[str, object]:
    """Read-only git snapshot (branch, head, status, diff stat) with zero hooks, filters, or
    index locks. Distinguishes clean status from failed/timed-out status via `status_ok`."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    env = {**tmux.safe_env(), "GIT_OPTIONAL_LOCKS": "0"}
    if p := tmux.server_path():
        env["PATH"] = p
    base = ["git", "-C", cwd, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]
    deadline = time.monotonic() + GIT_TIMEOUT_S

    def run(*args: str, extra_env: dict[str, str] | None = None) -> str | None:
        left = deadline - time.monotonic()
        if left <= 0.1:
            return None
        try:
            r = subprocess.run(
                [*base, *args], capture_output=True, text=True, errors="replace",
                timeout=left, check=False, env={**env, **(extra_env or {})},
            )
            return r.stdout if r.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            return None

    raw_branch = run("rev-parse", "--abbrev-ref", "HEAD")
    branch = _clean_line((raw_branch or "").strip(), 120)
    if not branch:
        return {}
    raw_head = run("log", "-1", "--pretty=%h %s")
    head = _clean_line((raw_head or "").strip(), 160)
    # Neutralize repo-configured clean/process filters and hooks WITHIN the shared 5s deadline,
    # and skip submodule worktrees so submodule-local filters cannot execute either.
    listed = run("config", "--includes", "--show-scope", "--name-only", "--list", "-z")
    inert: dict[str, str] | None = None
    if listed is not None:
        fields = listed.split("\0")[:-1]
        if len(fields) % 2 == 0:
            off = {"core.fsmonitor": "false", "core.hooksPath": os.devnull}
            for scope, key in zip(fields[::2], fields[1::2], strict=True):
                if scope in ("local", "worktree") and key.startswith("filter."):
                    off[key] = "false" if key.endswith(".required") else ""
            had = int(env.get("GIT_CONFIG_COUNT") or 0)
            inert = {
                "GIT_CONFIG_COUNT": str(had + len(off)),
                "GIT_NO_LAZY_FETCH": "1",
                **{
                    f"GIT_CONFIG_{part}_{n}": text
                    for n, pair in enumerate(off.items(), had)
                    for part, text in zip(("KEY", "VALUE"), pair, strict=True)
                },
            }
    raw_status = (
        run("status", "--short", "--ignore-submodules=all", extra_env=inert)
        if inert is not None else None
    )
    status_ok = raw_status is not None
    status_lines = [_clean_line(line, 160) for line in (raw_status or "").splitlines()[:40]
                    if line.strip()]
    raw_diff = (
        run("diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--stat",
            extra_env=inert)
        if inert is not None else None
    )
    diff_lines = [_clean_line(line, 160) for line in (raw_diff or "").splitlines()[:30]
                  if line.strip()]
    return {
        "branch": branch,
        "head": head,
        "status_ok": status_ok,
        "status": "\n".join(status_lines),
        "diff_stat": "\n".join(diff_lines),
    }


def daemon_vendor() -> str:
    """Human-readable recipient label for the daemon's LLM compactor, for consent disclosure."""
    endpoint = llm_compatible.classifier_endpoint()
    if endpoint is not None:
        host = endpoint.base_url.netloc or endpoint.api
        return f"{host} ({endpoint.model})"
    return f"Google Gemini ({llm._MODEL})"  # noqa: SLF001 - single source of configured model


def compact_vendors(source_harness: str, target_harness: str, compactor: str) -> list[str]:
    """Ordered list of distinct vendors a handoff touches, for the consent screen."""
    src = HARNESSES.get(source_harness)
    dst = HARNESSES.get(target_harness)
    chain = [src.vendor if src else source_harness]
    if compactor == "daemon":
        chain.append(daemon_vendor())
    chain.append(dst.vendor if dst else target_harness)
    return list(dict.fromkeys(chain))


def _compact_daemon(system: str, payload: str) -> dict:
    """Compact using the daemon's configured LLM (Gemini Flash-Lite or compatible endpoint)."""
    out = llm.classify_text(system, payload, kind="handoff")
    if not isinstance(out, dict) or not any(out.get(k) for k in ("goal", "state", "next_step")):
        raise RuntimeError("the daemon's LLM compactor did not return a valid handoff brief")
    return out


def _compact_target(
    target_harness: str,
    target_dir: Path | None,
    path: str | None,
    system: str,
    payload: str,
) -> dict:
    """Compact using a verified isolated target CLI in an empty temp working directory."""
    spec = HARNESSES.get(target_harness)
    if spec is None or not spec.target_compact:
        raise ValueError(f"{target_harness} does not support target-only headless compaction")
    binary = spec.binary
    resolved = _which(binary, path) if path is not None else None
    if path is not None and not resolved:
        raise LookupError(f"{binary} is not on the tmux session's PATH")
    argv = [resolved or binary, *spec.target_compact[1:]]
    env = {"HOME": str(Path.home()), "PATH": path or os.defpath}
    for key in ("USER", "LANG", "LC_ALL", "TERM", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
        if val := os.environ.get(key):
            env[key] = val
    if target_dir and target_harness in accounts.ENV:
        var = accounts.ENV[target_harness]
        if target_dir == accounts.default_dir(target_harness):
            env.pop(var, None)
        else:
            env[var] = str(target_dir)
    combined = f"{system}\n\n---\n\n{payload}\n"
    # Always run inside a fresh empty 0700 temp directory, never the source checkout, so no
    # project hooks, .claude/.codex configs, MCP configs, or repo instructions can load.
    with (
        tempfile.TemporaryDirectory(prefix="tmux-rc-compact-") as isolated_cwd,
        subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=isolated_cwd, text=True, errors="replace", start_new_session=True,
        ) as proc,
    ):
        def kill() -> None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)

        timer = threading.Timer(COMPACT_TIMEOUT_S, kill)
        timer.start()
        try:
            stdout, _ = proc.communicate(combined)
        finally:
            timer.cancel()
            kill()
        if proc.returncode != 0 or not stdout.strip():
            raise RuntimeError(f"{spec.label} headless compaction did not finish cleanly")
    text = llm._unwrap_json_fence(stdout.strip())  # noqa: SLF001
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if 0 <= start < end:
            with contextlib.suppress(ValueError):
                parsed = json.loads(text[start:end + 1])
                if isinstance(parsed, dict):
                    return parsed
    return {"goal": "", "completed": [], "decisions": [], "state": text[:3500],
            "files": [], "next_step": ""}


def _which(binary: str, path: str) -> str | None:
    for entry in path.split(os.pathsep):
        cand = Path(entry) / binary
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _bullets(items: object, cap: int) -> str:
    if not isinstance(items, list):
        return ""
    lines = [f"- {str(x).strip()}" for x in items[:cap] if str(x).strip()]
    return "\n".join(lines)


def _fit_bytes(text: str, limit: int, suffix: str = "\n[...trimmed to fit...]") -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    s_bytes = suffix.encode("utf-8")
    if limit <= len(s_bytes):
        return encoded[:limit].decode("utf-8", errors="ignore")
    return encoded[:limit - len(s_bytes)].decode("utf-8", errors="ignore").rstrip() + suffix


def render_brief(
    source: Source,
    git: dict[str, object],
    sections: dict,
    focus: str = "",
    limit: int = BRIEF_BYTES,
) -> str:
    """Format grounded metadata and compacted sections into an opening prompt (<= limit bytes).
    Grounding status/diff is budgeted separately and mandatory core sections (focus, goal,
    next_step, verification instruction) are reserved so long paths never crowd them out."""
    src_label = HARNESSES[source.harness].label if source.harness in HARNESSES else source.harness
    # Never starts with "-": some CLIs parse a leading dash as a flag (side_by_side.py).
    header = [f"Handoff from {src_label}:", f"- Working directory: {source.cwd}"]
    if source.title:
        header.append(f"- Session title: {source.title}")
    if branch := str(git.get("branch") or ""):
        head = f" ({git['head']})" if git.get("head") else ""
        header.append(f"- Git branch: {branch}{head}")
    if source.prs:
        header.append(f"- Pull requests: {', '.join(source.prs[:6])}")
    if source.transcript_paths:
        shown = ", ".join(_clean_line(str(p), 300) for p in source.transcript_paths[-3:])
        header.append(f"- Source transcript (read-only, pull if needed): {shown}")

    # Budget git status and diff stat separately so they can never crowd out the task/next step.
    grounding_cap = min(GROUNDING_BYTES, limit // 3)
    git_extra: list[str] = []
    status_text = str(git.get("status") or "")
    if status_text:
        git_extra.append(f"- Uncommitted changes (submodules not inspected):\n{status_text}")
    elif branch:
        if git.get("status_ok"):
            git_extra.append("- Uncommitted changes: clean (submodules not inspected)")
        else:
            git_extra.append("- Uncommitted changes: (unavailable; check git status)")
    if diff_stat := str(git.get("diff_stat") or ""):
        git_extra.append(f"- Diff stat (submodules not inspected):\n{diff_stat}")
    header_block = "\n".join(header)
    if git_extra:
        extra_block = _fit_bytes("\n".join(git_extra), grounding_cap, "\n[...git output trimmed]")
        header_block = header_block + "\n" + extra_block

    closing = (
        "Before editing files, verify `git status` and the relevant code on disk, state your "
        "brief plan, and wait for confirmation if anything looks out of sync (the previous "
        "pane may still be open in this folder)."
    )
    closing_bytes = len(("\n\n" + closing).encode("utf-8"))
    body_limit = max(0, limit - closing_bytes)
    req_cap = min(SECTION_REQ_BYTES, max(120, body_limit // 3))

    head_parts: list[str] = [header_block]
    if focus.strip():
        focus_block = f"User focus for this handoff:\n{focus.strip()[:1000]}"
        head_parts.append(_fit_bytes(focus_block, req_cap))
    if goal := str(sections.get("goal") or "").strip():
        head_parts.append(_fit_bytes(f"Goal:\n{goal}", req_cap))

    next_parts: list[str] = []
    if nxt := str(sections.get("next_step") or "").strip():
        next_parts.append(_fit_bytes(f"Immediate next step:\n{nxt}", req_cap))

    optional: list[str] = []
    if done := _bullets(sections.get("completed"), 8):
        optional.append(f"Completed & verified:\n{done}")
    if dec := _bullets(sections.get("decisions"), 8):
        optional.append(f"Decisions & dead ends:\n{dec}")
    if state := str(sections.get("state") or "").strip():
        optional.append(f"Current state:\n{state}")
    if files := _bullets(sections.get("files"), 12):
        optional.append(f"Key files:\n{files}")

    # Always reserve `closing` first, then `next_step` + `head_parts`, then optional sections.
    core_body = "\n\n".join([*head_parts, *next_parts])
    core_bytes = len(core_body.encode("utf-8"))
    if core_bytes > body_limit:
        if next_parts:
            nxt_text = "\n\n".join(next_parts)
            nxt_bytes = len(("\n\n" + nxt_text).encode("utf-8"))
            head_fit = _fit_bytes("\n\n".join(head_parts), max(0, body_limit - nxt_bytes))
            body_text = f"{head_fit}\n\n{nxt_text}" if head_fit else nxt_text
        else:
            body_text = _fit_bytes(core_body, body_limit)
        if limit >= closing_bytes + 20:
            return _fit_bytes(f"{body_text}\n\n{closing}", limit)
        return _fit_bytes(closing, limit)

    remaining = body_limit - core_bytes
    kept_opt: list[str] = []
    for block in optional:
        need = len(("\n\n" + block).encode("utf-8"))
        if need <= remaining:
            kept_opt.append(block)
            remaining -= need
        elif remaining > 120:
            kept_opt.append(_fit_bytes(block, remaining - 2))
            remaining = 0
            break

    body_text = "\n\n".join([*head_parts, *kept_opt, *next_parts])
    if limit >= closing_bytes + 20:
        return _fit_bytes(f"{body_text}\n\n{closing}", limit)
    return _fit_bytes(closing, limit)


def build_preview(
    source: Source,
    target_harness: str,
    target_dir: Path | None = None,
    *,
    compactor: str = "daemon",
    focus: str = "",
    path: str | None = None,
) -> dict:
    """Extract evidence, gather live git facts, compact, and return an editable preview."""
    evidence, truncated = select_evidence(source)
    git = git_context(source.cwd)
    system = _load_prompt("handoff_prompt.txt")
    payload = evidence
    if focus.strip():
        payload = f"<focus>\n{focus.strip()[:1000]}\n</focus>\n\n{evidence}"
    if compactor == "target":
        sections = _compact_target(target_harness, target_dir, path, system, payload)
    elif compactor == "daemon":
        sections = _compact_daemon(system, payload)
    else:
        raise ValueError(f"unknown compactor: {compactor}")
    brief = render_brief(source, git, sections, focus=focus)
    return {
        "brief": brief,
        "bytes": len(brief.encode("utf-8")),
        "source_bytes": source.raw_bytes,
        "source_harness": source.harness,
        "source_turns": len(source.turns),
        "evidence_kind": source.evidence_kind,
        "used_screen": not source.turns,
        "truncated": truncated,
        "compactor": compactor,
        "vendors": compact_vendors(source.harness, target_harness, compactor),
        "title": source.title,
    }


def save_brief(brief: str, meta: dict) -> tuple[str, Path]:
    """Persist the exact launched handoff brief (0600) outside any git repo and prune old ones."""
    root = handoffs_dir()
    hid = secrets.token_hex(8)
    out = root / f"{hid}.md"
    accounts.confined([out], root)
    stored = dict(meta)
    if stored.get("from_account"):
        stored["from_account"] = canonical_account(stored["from_account"])
    header = json.dumps(stored, sort_keys=True)
    content = f"{_HEADER_PREFIX}{header} -->\n\n{brief}\n"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    prune_expired()
    return hid, out


def prune_expired() -> None:
    """Prune briefs and lineage entries older than RETENTION_DAYS (best-effort)."""
    cutoff = time.time() - RETENTION_DAYS * 86400
    with _LOCK, contextlib.suppress(OSError):
        root = accounts.store_path().with_name("handoffs")
        if not root.is_dir():
            return
        for p in root.glob("*.md"):
            if p.is_file() and not p.is_symlink() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
        path = root / "lineage.json"
        if path.is_file() and not path.is_symlink():
            accounts.confined([path], root)
            with contextlib.suppress(ValueError):
                rows = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(rows, list):
                    kept = [r for r in rows if not isinstance(r, dict)
                            or not isinstance(r.get("at"), int | float)
                            or r["at"] >= cutoff]
                    if len(kept) != len(rows):
                        _write_lineage(path, kept)


def _write_lineage(path: Path, rows: list[dict]) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=1)
    tmp.replace(path)


def record_lineage(entry: dict) -> None:
    """Append one handoff lineage record (0600), bounded to LINEAGE_CAP entries."""
    with _LOCK:
        root = handoffs_dir()
        path = root / "lineage.json"
        accounts.confined([path], root)
        rows: list[dict] = []
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                rows = data
        stored = dict(entry)
        if stored.get("from_account"):
            stored["from_account"] = canonical_account(stored["from_account"])
        rows.append(stored)
        _write_lineage(path, rows[-LINEAGE_CAP:])


def lineage(session_id: str | None = None) -> list[dict]:
    """Recent handoff lineage records, optionally filtered by source session id."""
    path = handoffs_dir() / "lineage.json"
    with contextlib.suppress(OSError, ValueError):
        rows = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return [r for r in rows if not session_id or r.get("from_session") == session_id]
    return []


def _brief_meta(path: Path) -> dict:
    """Read the embedded metadata header from a saved handoff brief."""
    with path.open(encoding="utf-8", errors="replace") as f:
        first = f.readline().rstrip("\r\n")
    if not first.startswith(_HEADER_PREFIX) or not first.endswith(" -->"):
        return {}
    body = first[len(_HEADER_PREFIX):-len(" -->")]
    try:
        meta = json.loads(body)
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def canonical_account(path: str | Path | None) -> str:
    """Resolve an account directory to its canonical real path at capture time so later symlink
    repointing cannot reassign ownership of saved briefs or lineage entries."""
    if not path:
        return ""
    try:
        return os.path.realpath(path)
    except OSError:
        return str(path)


def _same_dir(a: str, b: str) -> bool:
    if a == b:
        return True
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return os.path.realpath(a) == os.path.realpath(b)


def _matches_expunge(
    meta: dict,
    session_id: str,
    agent_token: str,
    harness: str = "",
    account: str = "",
) -> bool:
    stored_sid = str(meta.get("from_session") or "")
    if session_id and stored_sid == session_id:
        if harness and meta.get("from_harness") and meta.get("from_harness") != harness:
            return False
        stored_acct = str(meta.get("from_account") or "")
        return not (account and stored_acct and not _same_dir(stored_acct, account))
    # Only match by process token for pre-conversation archives (empty from_session),
    # so expunging conversation B never deletes an earlier brief from conversation A.
    return bool(agent_token and not stored_sid and meta.get("from_agent") == agent_token)


def purge_session(
    session_id: str,
    agent_token: str = "",
    *,
    harness: str = "",
    account: str = "",
) -> int:
    """Delete ALL saved handoff briefs (by embedded header AND lineage) and lineage rows
    belonging to an expunged session (scoped to its harness and account when known) or its
    pre-conversation agent incarnation (`agent_token`). Raises OSError on removal failure."""
    if not session_id and not agent_token:
        return 0
    account = canonical_account(account)
    removed = 0
    with _LOCK:
        root = accounts.store_path().with_name("handoffs")
        if not root.is_dir():
            return 0
        # Scan every saved brief on disk so files evicted from lineage.json are still deleted.
        for p in sorted(root.glob("*.md")):
            if p.is_symlink() or not p.is_file():
                continue
            accounts.confined([p], root)
            if _matches_expunge(_brief_meta(p), session_id, agent_token, harness, account):
                p.unlink()
                removed += 1
        path = root / "lineage.json"
        if path.is_file() and not path.is_symlink():
            accounts.confined([path], root)
            try:
                rows = json.loads(path.read_text(encoding="utf-8"))
            except ValueError:
                rows = None
            if isinstance(rows, list):
                kept = []
                dropped = 0
                for r in rows:
                    if isinstance(r, dict) and _matches_expunge(
                        r, session_id, agent_token, harness, account,
                    ):
                        hid = str(r.get("id") or "")
                        if hid and hid.isalnum():
                            cand = root / f"{hid}.md"
                            if cand.exists() and not cand.is_symlink():
                                accounts.confined([cand], root)
                                cand.unlink()
                                removed += 1
                        dropped += 1
                    else:
                        kept.append(r)
                if dropped:
                    _write_lineage(path, kept)
    return removed


def normalize_brief(brief: str, *, strict: bool = False) -> str:
    """Normalize a handoff brief (non-empty, never leading dash, <= BRIEF_BYTES).
    With `strict=True` (user-edited briefs), raises ValueError instead of silently truncating."""
    cleaned = brief.strip()
    if not cleaned:
        raise ValueError("handoff brief is empty")
    if cleaned.startswith("-"):
        cleaned = "Handoff:\n\n" + cleaned
    if len(cleaned.encode("utf-8")) > BRIEF_BYTES:
        if strict:
            raise ValueError(f"handoff brief exceeds the {BRIEF_BYTES // 1000} kB launch limit")
        cleaned = _fit_bytes(cleaned, BRIEF_BYTES)
    return cleaned


def launch_argv(
    target_harness: str,
    brief: str,
    account_dir: str | None = None,
    model: str | None = None,
    *,
    strict: bool = False,
) -> tuple[list[str], str]:
    """Build (argv, validated_brief) to launch `target_harness` interactively with `brief`."""
    spec = HARNESSES.get(target_harness)
    if spec is None:
        raise ValueError(f"unsupported target harness: {target_harness}")
    prompt_flags = side_by_side.AGENTS[target_harness][0]
    cleaned = normalize_brief(brief, strict=strict)
    argv = [spec.binary]
    if model and (m := model.strip()):
        if m.startswith("-") or any(c.isspace() or not c.isprintable() for c in m):
            raise ValueError("invalid model name")
        argv += ["--model", m]
    argv += [*prompt_flags, cleaned]
    if account_dir and target_harness in accounts.ENV:
        return accounts.command(target_harness, account_dir, argv), cleaned
    return argv, cleaned


def window_title(source_title: str, target_harness: str, account_name: str = "") -> str:
    """Preserve the original session title when present, tagging the new harness."""
    label = HARNESSES[target_harness].label if target_harness in HARNESSES else target_harness
    clean = _clean_line(source_title, 28).strip()
    if clean:
        return f"{clean} ({label})"[:40]
    if account_name:
        return f"{HARNESSES[target_harness].binary} on {account_name}"[:40]
    return f"{label} handoff"[:40]
