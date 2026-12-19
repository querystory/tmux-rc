"""Cross-harness session handoff: compact any agent session into a grounded, editable brief
and launch any target harness with it, keeping the source pane untouched.

See docs/design/cross-harness-handoff.md. Claude Code and Codex sessions are read from their
transcripts; every other harness from its pane's screen and scrollback. Git facts are added by
code, and the daemon's LLM or an isolated target CLI writes the rest. Nothing is saved, and no
tokens are spent on the source account. agent_move.py is the verbatim Claude <-> Codex port.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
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
    llm,
    llm_compatible,
    side_by_side,
    tmux,
    transcript,
)
from .classify import _load_prompt

BRIEF_BYTES = 10_000  # well below side_by_side.PROMPT_BYTES (12 KB) and tmux's 16 KB argv cap
# What the compactor is sent, under 160k characters (~40k tokens) in all: the first ask, the
# person's later messages, the newest turns, and a sample of the replies between.
TURN_CHARS = 8_000
RECENT_TURNS = 12
HUMAN_TURN_CHARS = 4_000
HUMAN_TOTAL_CHARS = 40_000
MIDDLE_TURNS = 6
MIDDLE_TURN_CHARS = 2_000
TOOL_RESULT_CHARS = 1_000
MAX_JSONL_LINE = 1 << 20  # longer records (inline images) are drained in chunks, never held
SCREEN_LINES = 2_000
SCREEN_CHARS = 32_000
GIT_TIMEOUT_S = 5.0
COMPACT_TIMEOUT_S = 90.0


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
    cwd: str
    title: str
    transcript_paths: tuple[Path, ...]
    turns: tuple[tuple[str, str], ...]
    screen: str
    raw_bytes: int
    prs: tuple[str, ...] = ()
    truncated: bool = False

    @property
    def evidence_kind(self) -> str:
        return "transcript" if self.turns else "screen"


def _clean_line(text: str, limit: int = 200) -> str:
    """Strip control characters so git/title output stays single-line printable text."""
    return "".join(c for c in text if c == " " or (c.isprintable() and c not in "\r\n\t"))[:limit]


def live_agent(pane: tmux.Pane) -> LiveAgent | None:
    """The agent in the foreground of `pane`, read from /proc (never cached state or a stale
    title): in the pane's own terminal and foreground group, so neither a suspended agent nor
    one in a child PTY counts. An agent's helpers don't either; two side by side are None. An
    interpreter wrapper gives way to its native child (npm's Codex), the session's holder."""
    if not pane.pid or len(shell := tmux.proc_stat(pane.pid)) <= 5:
        return None
    found: dict[int, tuple[LiveAgent, bool]] = {}
    for pid in tmux.processes(pane.pid):
        st = tmux.proc_stat(pid)
        if len(st) <= 19 or st[0] in "TtZ" or st[4] != shell[4] or not st[2] == st[5] == shell[5]:
            continue
        comm = tmux.proc_read(pid, "comm").strip()
        tool = classify.PROCESS_TOOLS.get(comm) or classify.PROCESS_TOOLS.get(tmux.program(pid))
        if tool in HARNESSES:
            found[int(pid)] = LiveAgent(tool, int(pid), st[19]), tmux.is_interpreter(comm)
    above = {pid: [a for a in tmux.ancestors(pid) if a in found and a != pid] for pid in found}
    outer = [pid for pid in found if not above[pid]]
    if len(outer) != 1:
        return None
    agent, wrapper = found[outer[0]]
    native = [a for pid, (a, interpreted) in found.items()
              if above[pid] == outer and not interpreted and a.tool == agent.tool]
    return native[0] if wrapper and len(native) == 1 else agent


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


def _clip(role: str, text: str, cap: int) -> str:
    """One turn within `cap` characters. The person's keep their start; a reply also keeps
    its tail, where the latest results and failures are."""
    if len(text) <= cap:
        return text
    head = cap if role == "user" else cap // 4
    return text[:head] + _OMIT_MARK + (text[head - cap:] if head < cap else "")


class _Turns:
    """Chooses the turns to send while streaming them, so a long transcript is never held: the
    first, the newest RECENT_TURNS, the person's messages and a sample of replies between."""

    def __init__(self) -> None:
        self.truncated = False
        self._role, self._text, self._count, self._human = "", "", 0, 0
        self._kept: list[tuple[int, str, str]] = []
        self._middle: list[tuple[int, str, str]] = []
        self._recent: deque[tuple[int, str, str]] = deque()

    def _cut(self, role: str, text: str, cap: int) -> str:
        self.truncated |= len(text) > cap
        return _clip(role, text, cap)

    def add(self, role: str, text: str) -> None:
        """Append to the open turn, or start the next when the role changes."""
        if not (text := text.strip()):
            return
        if role != self._role:
            self._flush()
            self._role = role
        elif self._text:
            text = f"{self._text}\n\n{text}"
        self._text = self._cut(role, text, TURN_CHARS)

    def _flush(self) -> None:
        if not self._text:
            return
        turn = (self._count, self._role, self._text)
        self._count, self._text = self._count + 1, ""
        (self._recent if turn[0] else self._kept).append(turn)
        if len(self._recent) <= RECENT_TURNS:
            return
        n, role, text = self._recent.popleft()
        if role == "user":
            text = self._cut(role, text, HUMAN_TURN_CHARS)
            self._human += len(text) + 20  # its label too, so many short ones stay bounded
            if self._human <= HUMAN_TOTAL_CHARS:
                self._kept.append((n, role, text))
        else:
            self._middle.append((n, role, self._cut(role, text, MIDDLE_TURN_CHARS)))
            if len(self._middle) > MIDDLE_TURNS * 8:
                self._middle = self._middle[::2]

    def finish(self) -> tuple[list[tuple[str, str]], bool]:
        self._flush()
        step = -(-len(self._middle) // MIDDLE_TURNS) or 1
        chosen = sorted([*self._kept, *self._middle[::step], *self._recent])
        return [(role, text) for _, role, text in chosen], \
            self.truncated or len(chosen) < self._count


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
    buf, omitted = _Turns(), [False]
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
    """Stream bounded (role, text) turns from a Codex thread's rollout segments."""
    buf, omitted = _Turns(), [False]
    for log in rollouts:
        for role, kind, body, name in agent_move.codex_items(_iter_json_lines(log, omitted)):
            if not kind:
                buf.add(role, body)
                continue
            cap = 200 if kind == "call" else TOOL_RESULT_CHARS
            omitted[0] |= len(body) > cap
            if name or body.strip():
                buf.add(role, f"{f'> {name}' if kind == 'call' else '[tool]'} {body[:cap]}")
    turns, trunc = buf.finish()
    return turns, trunc or omitted[0]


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
    pane: tmux.Pane, harness: str, title: str = "", session: expunge.Session | None = None,
    prs: list[str] | None = None,
) -> Source:
    """The pane's conversation, read-only: the transcript of its identified Claude or Codex
    `session`, else (another harness, or no turn saved yet) its screen and scrollback."""
    paths, turns, screen, truncated, size = [], [], "", False, 0
    if session:
        paths = sorted((p for p in accounts.files(session, session.root)
                        if p.suffix == ".jsonl" and p.is_file()), key=lambda p: p.name)
        accounts.confined(paths, session.root)
        if session.harness == "claude":  # a second is a copy in another project dir
            paths = [max(paths, key=lambda p: p.stat().st_mtime)] if paths else []
            turns, truncated = _claude_turns(paths[0]) if paths else ([], False)
        else:
            turns, truncated = _codex_turns(paths)
        size = sum(p.stat().st_size for p in paths)
    if not turns:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            screen, truncated = _capture_screen(pane.id)
        size = len(screen.encode("utf-8", errors="replace"))
    return Source(harness, pane.cwd, _clean_line(title, 120), tuple(paths), tuple(turns), screen,
                  size, tuple(dict.fromkeys(prs or ())), truncated)


def evidence(source: Source) -> str:
    """What the compactor reads, in the tags its prompt marks as untrusted data."""
    if not source.turns:
        screen = source.screen.strip() or "(No transcript or screen text captured.)"
        return f"<screen>\n{screen}\n</screen>"
    body = "\n\n".join(f"[{role.upper()}]\n{text}" for role, text in source.turns)
    return f"<transcript>\n{body}\n</transcript>"


def git_context(cwd: str) -> dict[str, str]:
    """Branch, head, status and diff stat, run like side by side's own looks: no repository
    hook or filter, no locks. {} outside a repository; no `status` if git could not say."""
    if not os.path.isdir(cwd):
        return {}
    deadline = time.monotonic() + GIT_TIMEOUT_S

    def git(*args: str, env: dict | None = None) -> str:
        return side_by_side._git(  # noqa: SLF001 - one way to run git unasked
            cwd, "--no-optional-locks", *args, env=env,
            wait=max(0.1, deadline - time.monotonic()))

    def lines(text: str, n: int) -> str:
        return "\n".join(_clean_line(line, 160) for line in text.splitlines()[:n])

    out: dict[str, str] = {}
    with contextlib.suppress(ValueError):
        out["branch"] = _clean_line(git("rev-parse", "--abbrev-ref", "HEAD").strip(), 120)
        out["head"] = _clean_line(
            git("log", "-1", "--no-show-signature", "--pretty=%h %s").strip(), 160)
        inert = side_by_side._inert(cwd)  # noqa: SLF001
        out["status"] = lines(
            git("status", "--short", "--ignore-submodules=dirty", env=inert), 40)
        out["diff_stat"] = lines(git("diff", "--no-ext-diff", "--no-textconv", "--stat",
                                     "--ignore-submodules=dirty", env=inert), 30)
    return out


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
    resolved = shutil.which(binary, path=path) if path is not None else None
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


def render_brief(source: Source, git: dict[str, str], sections: dict, focus: str = "") -> str:
    """The opening prompt, within BRIEF_BYTES: facts, focus, goal and next step each have a
    reserved share, and the model's other sections fill what is left."""
    label = HARNESSES[source.harness].label
    # Never starts with "-": some CLIs parse a leading dash as a flag (side_by_side.py).
    facts = [f"Handoff from {label}:", f"- Working directory: {source.cwd}"]
    if source.title:
        facts.append(f"- Session title: {source.title}")
    if branch := git.get("branch"):
        facts.append(f"- Git branch: {branch} ({git.get('head') or 'no commits'})")
    if source.prs:
        facts.append(f"- Pull requests: {', '.join(source.prs[:6])}")
    if source.transcript_paths:
        shown = ", ".join(_clean_line(str(p), 300) for p in source.transcript_paths[-3:])
        facts.append(f"- Source transcript (read-only, pull if needed): {shown}")
    state = []
    if branch:
        status = git.get("status")
        state.append("- Uncommitted changes (submodules' own not inspected): "
                     + ("unknown; check git status" if status is None
                        else f"\n{status}" if status else "none"))
    if diff_stat := git.get("diff_stat"):
        state.append(f"- Diff stat:\n{diff_stat}")
    head = [_fit_bytes("\n".join(facts), 1_500) + "\n" + _fit_bytes("\n".join(state), 2_500)]
    if focus.strip():
        head.append(_fit_bytes(f"User focus for this handoff:\n{focus.strip()}", 1_500))
    if goal := str(sections.get("goal") or "").strip():
        head.append(_fit_bytes(f"Goal:\n{goal}", 1_500))
    tail = []
    if step := str(sections.get("next_step") or "").strip():
        tail.append(_fit_bytes(f"Immediate next step:\n{step}", 1_500))
    tail.append("Before editing files, verify `git status` and the relevant code on disk, state "
                "your brief plan, and wait for confirmation if anything looks out of sync (the "
                "previous pane may still be open in this folder).")
    rest = "\n\n".join(f"{name}:\n{text}" for name, text in (
        ("Completed & verified", _bullets(sections.get("completed"), 8)),
        ("Decisions & dead ends", _bullets(sections.get("decisions"), 8)),
        ("Current state", str(sections.get("state") or "").strip()),
        ("Key files", _bullets(sections.get("files"), 12))) if text)
    room = BRIEF_BYTES - len("\n\n".join([*head, *tail]).encode()) - 2
    return "\n\n".join([*head, *([_fit_bytes(rest, room)] if rest else []), *tail])


def build_preview(
    source: Source, target_harness: str, target_dir: Path | None = None, *,
    compactor: str = "daemon", focus: str = "", path: str | None = None,
) -> dict:
    """Compact the source and return the brief for the person to edit."""
    system, payload = _load_prompt("handoff_prompt.txt"), evidence(source)
    if focus.strip():
        payload = f"<focus>\n{focus.strip()}\n</focus>\n\n{payload}"
    sections = (_compact_target(target_harness, target_dir, path, system, payload)
                if compactor == "target" else _compact_daemon(system, payload))
    return {
        "brief": render_brief(source, git_context(source.cwd), sections, focus),
        "source_turns": len(source.turns),
        "used_screen": not source.turns,
        "truncated": source.truncated,
        "vendors": compact_vendors(source.harness, target_harness, compactor),
    }


def launch_argv(target_harness: str, brief: str, account_dir: str | None = None,
                model: str | None = None) -> list[str]:
    """The command that starts `target_harness` on the reviewed `brief`, never cut silently."""
    brief = brief.strip()
    if not brief:
        raise ValueError("handoff brief is empty")
    if brief.startswith("-"):
        brief = f"Handoff:\n\n{brief}"
    if len(brief.encode()) > BRIEF_BYTES:
        raise ValueError(f"handoff brief exceeds the {BRIEF_BYTES // 1000} kB launch limit")
    argv = [HARNESSES[target_harness].binary]
    if model := (model or "").strip():
        if model.startswith("-") or any(c.isspace() or not c.isprintable() for c in model):
            raise ValueError("invalid model name")
        argv += ["--model", model]
    argv += [*side_by_side.AGENTS[target_harness]["prompt"], brief]
    return accounts.command(target_harness, account_dir, argv) if account_dir else argv


def window_title(source_title: str, target_harness: str) -> str:
    """The original session's title, tagged with the agent that has it now."""
    label = HARNESSES[target_harness].label
    clean = _clean_line(source_title, 28).strip()
    return f"{clean} ({label})"[:40] if clean else f"{label} handoff"
