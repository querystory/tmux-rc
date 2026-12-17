"""Cross-harness session handoff: compact any agent session into a grounded, editable brief
and launch any target harness with it, keeping the source pane untouched.

See docs/design/cross-harness-handoff.md. Unlike agent_move.py (which translates native
transcripts between Claude Code and Codex), handoff reads transcripts off disk across all
seven harnesses (with tmux screen capture as fallback), adds deterministic git/PR grounding,
and distills a ~6 KB brief via either the daemon's LLM or the target harness in headless
no-persist mode. Zero tokens are spent on an exhausted source account, and zero private
session writers are needed.
"""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import accounts, agent_move, expunge, llm, llm_compatible, side_by_side, tmux, transcript
from .classify import _load_prompt

BRIEF_BYTES = 10_000  # well below side_by_side.PROMPT_BYTES (12 KB) and tmux's 16 KB argv cap
INPUT_CHARS = 160_000  # ~40-45k tokens max sent to the compactor
FIRST_ASK_CHARS = 8_000
HUMAN_TURN_CHARS = 4_000
HUMAN_TOTAL_CHARS = 40_000
RECENT_TURNS = 12
RECENT_TURN_CHARS = 8_000
TOOL_RESULT_CHARS = 1_000
SCREEN_LINES = 2_000
SCREEN_CHARS = 32_000
GIT_TIMEOUT_S = 5.0
COMPACT_TIMEOUT_S = 90.0
RETENTION_DAYS = 30
LINEAGE_CAP = 500
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Harness:
    key: str
    label: str
    vendor: str
    binary: str
    target_compact: tuple[str, ...] | None  # headless no-persist argv reading stdin, or None


HARNESSES: dict[str, Harness] = {
    "claude": Harness(
        "claude", "Claude Code", "Anthropic", "claude",
        ("claude", "-p", "--no-session-persistence", "--strict-mcp-config",
         "--tools", "", "--output-format", "text"),
    ),
    "codex": Harness(
        "codex", "Codex", "OpenAI", "codex",
        ("codex", "exec", "--ephemeral", "--sandbox", "read-only",
         "--skip-git-repo-check", "--ignore-user-config", "-"),
    ),
    "omp": Harness("omp", "omp", "Anthropic/OpenAI", "omp", None),
    "opencode": Harness("opencode", "OpenCode", "OpenCode", "opencode", None),
    "freehand": Harness("freehand", "Freehand", "Freehand", "freehand", None),
    "gemini": Harness("gemini", "Gemini CLI", "Google", "gemini", ("gemini", "-p", "")),
    "antigravity": Harness(
        "antigravity", "Antigravity", "Google", "agy",
        ("agy", "--print", "--disable-slash-commands", "--output-format", "text"),
    ),
}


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


def handoffs_dir() -> Path:
    """Private 0700 directory for saved handoff briefs and lineage, never inside a git repo."""
    root = accounts.store_path().with_name("handoffs")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _clean_line(text: str, limit: int = 200) -> str:
    """Strip control characters so git/title output stays single-line printable text."""
    return "".join(c for c in text if c == " " or (c.isprintable() and c not in "\r\n\t"))[:limit]


def _read_json_lines(path: Path) -> list[dict]:
    out: list[dict] = []
    with contextlib.suppress(OSError), path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                out.append(row)
    return out


def _claude_turns(path: Path) -> list[tuple[str, str]]:
    """Extract normalized (role, text) turns from a Claude Code JSONL transcript."""
    turns: list[tuple[str, str]] = []
    for e in _read_json_lines(path):
        if e.get("isSidechain") or e.get("isMeta"):
            continue
        kind = e.get("type")
        if kind not in ("user", "assistant"):
            continue
        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if kind == "user":
            if transcript._typed(e):  # noqa: SLF001 - shared human-prompt predicate
                text = transcript._words(content)  # noqa: SLF001
                if text and text.strip():
                    turns.append(("user", text.strip()))
            elif isinstance(content, list):
                results = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        body = transcript._words(block.get("content")) or ""  # noqa: SLF001
                        if body.strip():
                            prefix = "[tool error] " if block.get("is_error") else "[tool] "
                            results.append(prefix + body.strip()[:TOOL_RESULT_CHARS])
                if results:
                    turns.append(("assistant", "\n".join(results)))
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
                        parts.append(line)
            if parts:
                turns.append(("assistant", "\n".join(parts)))
    return _merge_adjacent(turns)


def _omp_turns(path: Path) -> list[tuple[str, str]]:
    """Extract normalized (role, text) turns from an omp JSONL session."""
    turns: list[tuple[str, str]] = []
    for e in _read_json_lines(path):
        if e.get("type") != "message":
            continue
        msg = e.get("message")
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user" and not msg.get("synthetic") and msg.get("attribution") != "agent":
            text = transcript._words(msg.get("content"))  # noqa: SLF001
            if text and text.strip():
                turns.append(("user", text.strip()))
        elif role == "assistant":
            text = transcript._words(msg.get("content"))  # noqa: SLF001
            if text and text.strip():
                turns.append(("assistant", text.strip()))
    return _merge_adjacent(turns)


def _freehand_turns(session_dir: Path) -> list[tuple[str, str]]:
    """Extract turns from a Freehand session folder (messages.json + optional transcript.json)."""
    turns: list[tuple[str, str]] = []
    tpath = session_dir / "transcript.json"
    if tpath.is_file():
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(tpath.read_text(encoding="utf-8", errors="replace"))
            rows = data if isinstance(data, list) else data.get("messages", [])
            for m in rows if isinstance(rows, list) else []:
                if not isinstance(m, dict):
                    continue
                role = m.get("role")
                if role in ("user", "assistant"):
                    text = transcript._words(m.get("content")) or str(m.get("text") or "")  # noqa: SLF001
                    if text.strip():
                        turns.append((role, text.strip()))
    if not turns and (mpath := session_dir / "messages.json").is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(mpath.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, list):
                turns.extend(
                    ("user", m["text"].strip()) for m in raw
                    if isinstance(m, dict) and isinstance(m.get("text"), str) and m["text"].strip()
                )
    return _merge_adjacent(turns)


def _gemini_turns(path: Path) -> list[tuple[str, str]]:
    """Extract turns from a Gemini CLI auto-saved session JSON file."""
    turns: list[tuple[str, str]] = []
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        msgs = data.get("messages") if isinstance(data, dict) else None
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
                turns.append((role, text.strip()))
    return _merge_adjacent(turns)


def _opencode_turns(session_id: str) -> tuple[list[tuple[str, str]], int]:
    """Read an OpenCode session via `opencode export <id>` (no SQLite driver needed)."""
    if not session_id or session_id.startswith("-"):
        return [], 0
    try:
        out = subprocess.run(
            ["opencode", "export", session_id], capture_output=True, text=True,
            errors="replace", timeout=5, check=True, env=tmux.safe_env(),
        ).stdout
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, ValueError):
        return [], 0
    turns: list[tuple[str, str]] = []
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
            turns.append((role, "\n".join(texts)))
    return _merge_adjacent(turns), len(out.encode("utf-8", errors="replace"))


def _agy_turns(path: Path) -> list[tuple[str, str]]:
    """Extract turns from an Antigravity CLI transcript.jsonl."""
    turns: list[tuple[str, str]] = []
    for e in _read_json_lines(path):
        role = e.get("role") or e.get("type")
        if role in ("user", "human"):
            text = transcript._words(e.get("content")) or str(e.get("text") or "")  # noqa: SLF001
            if text.strip():
                turns.append(("user", text.strip()))
        elif role in ("assistant", "model"):
            text = transcript._words(e.get("content")) or str(e.get("text") or "")  # noqa: SLF001
            if text.strip():
                turns.append(("assistant", text.strip()))
    return _merge_adjacent(turns)


def _merge_adjacent(turns: list[tuple[str, str]]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for role, text in turns:
        if not text:
            continue
        if out and out[-1][0] == role:
            out[-1] = (role, out[-1][1] + "\n\n" + text)
        else:
            out.append((role, text))
    return out


def _open_fd_match(pane_pid: str, root: Path, suffix: str) -> Path | None:
    """Find a file under `root` ending with `suffix` held open by any process under `pane_pid`."""
    if not pane_pid or not root.is_dir():
        return None
    root_s = str(root.resolve()) + os.sep
    for pid in tmux.processes(pane_pid):
        with contextlib.suppress(OSError):
            fds = Path(f"/proc/{pid}/fd")
            for fd in os.listdir(fds):
                with contextlib.suppress(OSError):
                    target = os.readlink(fds / fd)
                    if target.startswith(root_s) and target.endswith(suffix):
                        p = Path(target)
                        if p.is_file():
                            return p
    return None


def extract_source(
    pane: tmux.Pane,
    tool: str,
    title: str = "",
    session: expunge.Session | None = None,
    session_id: str = "",
    prs: list[str] | None = None,
) -> Source:
    """Gather conversation turns (or screen fallback) from any of the 7 harnesses, read-only."""
    cwd = pane.cwd
    harness = tool if tool in HARNESSES else (session.harness if session else tool or "unknown")
    sid = session.session_id if session else session_id
    paths: list[Path] = []
    turns: list[tuple[str, str]] = []
    raw_bytes = 0

    if session and session.harness == "claude":
        logs = sorted(p for p in accounts.files(session, session.root)
                      if p.suffix == ".jsonl" and p.is_file())
        if logs:
            latest = max(logs, key=lambda p: p.stat().st_mtime)
            paths = [latest]
            turns = _claude_turns(latest)
            raw_bytes = latest.stat().st_size
    elif session and session.harness == "codex":
        logs = sorted((p for p in accounts.files(session, session.root)
                       if p.suffix == ".jsonl" and p.is_file()), key=lambda p: p.name)
        if logs:
            paths = logs
            turns = [(r, t) for r, t in agent_move.codex_turns(logs)]
            raw_bytes = sum(p.stat().st_size for p in logs)
    elif harness == "omp":
        omp_root = Path(os.environ.get("PI_CODING_AGENT_DIR") or Path.home() / ".omp/agent")
        found = _open_fd_match(pane.pid, omp_root / "sessions", ".jsonl")
        if found:
            paths = [found]
            turns = _omp_turns(found)
            raw_bytes = found.stat().st_size
            if not sid:
                _, _, tail = found.stem.partition("_")
                sid = tail or found.stem
    elif (harness == "freehand" and sid and "/" not in sid and "\\" not in sid
          and sid not in (".", "..")):
        fh_root = Path(os.environ.get("FREEHAND_HOME") or Path.home() / ".freehand") / "sessions"
        fh_dir = fh_root / sid
        if fh_dir.is_dir():
            with contextlib.suppress(ValueError):
                accounts.confined([fh_dir], fh_root)
                cand = (fh_dir / "transcript.json", fh_dir / "messages.json")
                paths = [p for p in cand if p.is_file()]
                turns = _freehand_turns(fh_dir)
                raw_bytes = sum(p.stat().st_size for p in paths)
    elif harness == "opencode" and sid:
        turns, raw_bytes = _opencode_turns(sid)
    elif harness == "gemini":
        g_dir = Path(os.environ.get("GEMINI_CLI_HOME") or Path.home() / ".gemini") / "tmp"
        found = _open_fd_match(pane.pid, g_dir, ".json")
        if found:
            paths = [found]
            turns = _gemini_turns(found)
            raw_bytes = found.stat().st_size
    elif harness == "antigravity":
        agy_dir = Path.home() / ".gemini/antigravity-cli/brain"
        found = _open_fd_match(pane.pid, agy_dir, "transcript.jsonl")
        if found:
            paths = [found]
            turns = _agy_turns(found)
            raw_bytes = found.stat().st_size

    screen_tail = ""
    if not turns:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            screen_tail = tmux.capture_pane(pane.id, lines=SCREEN_LINES)[-SCREEN_CHARS:]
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
    )


def select_evidence(source: Source, limit: int = INPUT_CHARS) -> tuple[str, bool]:
    """3-zone extractor: first ask + all human steering + recent trail & sampled conclusions.
    Returns (formatted_evidence, was_truncated)."""
    turns = list(source.turns)
    if not turns:
        body = source.screen_tail.strip() or "(No transcript or screen text captured.)"
        return f"<screen>\n{body[:limit]}\n</screen>", len(body) > limit

    def fmt(idx: int, role: str, text: str, cap: int) -> str:
        cut = text if len(text) <= cap else text[:cap] + "\n[...cut...]"
        return f"[Turn {idx + 1} · {role.upper()}]\n{cut}"

    chosen: dict[int, str] = {}
    used = 0
    truncated = False

    # Zone 1: Original ask (turn 0)
    first = fmt(0, turns[0][0], turns[0][1], FIRST_ASK_CHARS)
    chosen[0] = first
    used += len(first)
    if len(turns[0][1]) > FIRST_ASK_CHARS:
        truncated = True

    # Zone 2: All subsequent human steering messages (typically ~1% of transcript bytes)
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


def git_context(cwd: str) -> dict[str, str]:
    """Read-only git snapshot (branch, head, status, diff stat) with zero hooks or index locks."""
    if not cwd or not os.path.isdir(cwd):
        return {}
    env = {**tmux.safe_env(), "GIT_OPTIONAL_LOCKS": "0"}
    if p := tmux.server_path():
        env["PATH"] = p
    base = ["git", "-C", cwd, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false"]
    deadline = time.monotonic() + GIT_TIMEOUT_S

    def run(*args: str) -> str:
        left = deadline - time.monotonic()
        if left <= 0.1:
            return ""
        try:
            r = subprocess.run(
                [*base, *args], capture_output=True, text=True, errors="replace",
                timeout=left, check=False, env=env,
            )
            return r.stdout if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    branch = _clean_line(run("rev-parse", "--abbrev-ref", "HEAD").strip(), 120)
    if not branch:
        return {}
    head = _clean_line(run("log", "-1", "--pretty=%h %s").strip(), 160)
    status_lines = [_clean_line(line, 160) for line in run("status", "--short").splitlines()[:40]
                    if line.strip()]
    diff_lines = [_clean_line(line, 160) for line in run("diff", "--stat").splitlines()[:30]
                  if line.strip()]
    return {
        "branch": branch,
        "head": head,
        "status": "\n".join(status_lines),
        "diff_stat": "\n".join(diff_lines),
    }


def daemon_vendor() -> str:
    """Human-readable vendor/model label for the daemon's LLM compactor, for consent disclosure."""
    endpoint = llm_compatible.classifier_endpoint()
    if endpoint is not None:
        return f"{endpoint.api} ({endpoint.model})"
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
    cwd: str,
    path: str | None,
    system: str,
    payload: str,
) -> dict:
    """Compact using the target harness CLI in headless no-persist mode (2-vendor mode)."""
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
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=cwd if os.path.isdir(cwd) else None, text=True,
        errors="replace", start_new_session=True,
    ) as proc:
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
        # Target CLI returned prose/markdown instead of strict JSON: extract first {...} block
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


def render_brief(
    source: Source,
    git: dict[str, str],
    sections: dict,
    focus: str = "",
    limit: int = BRIEF_BYTES,
) -> str:
    """Format grounded metadata and compacted sections into an opening prompt (<= limit bytes)."""
    src_label = HARNESSES[source.harness].label if source.harness in HARNESSES else source.harness
    # Never starts with "-": some CLIs parse a leading dash as a flag (side_by_side.py).
    header = [f"Handoff from {src_label}:", f"- Working directory: {source.cwd}"]
    if source.title:
        header.append(f"- Session title: {source.title}")
    if git.get("branch"):
        head = f" ({git['head']})" if git.get("head") else ""
        header.append(f"- Git branch: {git['branch']}{head}")
    if source.prs:
        header.append(f"- Pull requests: {', '.join(source.prs[:6])}")
    if source.transcript_paths:
        shown = ", ".join(_clean_line(str(p), 300) for p in source.transcript_paths[-3:])
        header.append(f"- Source transcript (read-only, pull if needed): {shown}")
    if git.get("status"):
        header.append(f"- Uncommitted changes:\n{git['status']}")
    elif git.get("branch"):
        header.append("- Uncommitted changes: clean")
    if git.get("diff_stat"):
        header.append(f"- Diff stat:\n{git['diff_stat']}")

    body: list[str] = ["\n".join(header)]
    if focus.strip():
        body.append(f"User focus for this handoff:\n{focus.strip()[:1000]}")
    if goal := str(sections.get("goal") or "").strip():
        body.append(f"Goal:\n{goal}")
    if done := _bullets(sections.get("completed"), 8):
        body.append(f"Completed & verified:\n{done}")
    if dec := _bullets(sections.get("decisions"), 8):
        body.append(f"Decisions & dead ends:\n{dec}")
    if state := str(sections.get("state") or "").strip():
        body.append(f"Current state:\n{state}")
    if files := _bullets(sections.get("files"), 12):
        body.append(f"Key files:\n{files}")
    if nxt := str(sections.get("next_step") or "").strip():
        body.append(f"Immediate next step:\n{nxt}")

    closing = (
        "Before editing files, verify `git status` and the relevant code on disk, state your "
        "brief plan, and wait for confirmation if anything looks out of sync (the previous "
        "pane may still be open in this folder)."
    )
    body.append(closing)
    text = "\n\n".join(body)
    return _fit_bytes(text, limit)


def _fit_bytes(text: str, limit: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    suffix = "\n\n[Brief trimmed to fit launch limit.]"
    keep = max(0, limit - len(suffix.encode("utf-8")))
    return encoded[:keep].decode("utf-8", errors="ignore").rstrip() + suffix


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
        sections = _compact_target(target_harness, target_dir, source.cwd, path, system, payload)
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
        "used_screen": not source.turns,
        "truncated": truncated,
        "compactor": compactor,
        "vendors": compact_vendors(source.harness, target_harness, compactor),
        "title": source.title,
    }


def save_brief(brief: str, meta: dict) -> tuple[str, Path]:
    """Persist the launched handoff brief (0600) outside any git repo and prune old ones."""
    root = handoffs_dir()
    hid = secrets.token_hex(8)
    out = root / f"{hid}.md"
    accounts.confined([out], root)
    header = json.dumps(meta, sort_keys=True)
    content = f"<!-- tmux-rc-handoff {header} -->\n\n{brief}\n"
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    _prune_old(root)
    return hid, out


def _prune_old(root: Path) -> None:
    cutoff = time.time() - RETENTION_DAYS * 86400
    with contextlib.suppress(OSError):
        for p in root.glob("*.md"):
            if p.is_file() and not p.is_symlink() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)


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
        rows.append(entry)
        _write_lineage(path, rows[-LINEAGE_CAP:])


def lineage(session_id: str | None = None) -> list[dict]:
    """Recent handoff lineage records, optionally filtered by source session id."""
    path = handoffs_dir() / "lineage.json"
    with contextlib.suppress(OSError, ValueError):
        rows = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(rows, list):
            return [r for r in rows if not session_id or r.get("from_session") == session_id]
    return []


def purge_session(session_id: str) -> int:
    """Delete saved handoff briefs and lineage rows belonging to an expunged session."""
    if not session_id:
        return 0
    removed = 0
    with _LOCK:
        root = accounts.store_path().with_name("handoffs")
        path = root / "lineage.json"
        if not path.is_file():
            return 0
        kept: list[dict] = []
        with contextlib.suppress(OSError, ValueError):
            rows = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                for r in rows:
                    if r.get("from_session") == session_id:
                        hid = str(r.get("id") or "")
                        if hid and hid.isalnum():
                            (root / f"{hid}.md").unlink(missing_ok=True)
                        removed += 1
                    else:
                        kept.append(r)
                if removed:
                    _write_lineage(path, kept)
    return removed


def launch_argv(
    target_harness: str,
    brief: str,
    account_dir: str | None = None,
    model: str | None = None,
) -> list[str]:
    """Build the argv to launch `target_harness` interactively with `brief`."""
    spec = HARNESSES.get(target_harness)
    if spec is None:
        raise ValueError(f"unsupported target harness: {target_harness}")
    prompt_flags = side_by_side.AGENTS[target_harness][0]
    cleaned = brief.strip()
    if not cleaned:
        raise ValueError("handoff brief is empty")
    if cleaned.startswith("-"):
        cleaned = "Handoff:\n\n" + cleaned
    cleaned = _fit_bytes(cleaned, BRIEF_BYTES)
    argv = [spec.binary]
    if model and (m := model.strip()):
        if m.startswith("-") or any(c.isspace() or not c.isprintable() for c in m):
            raise ValueError("invalid model name")
        argv += ["--model", m]
    argv += [*prompt_flags, cleaned]
    if account_dir and target_harness in accounts.ENV:
        return accounts.command(target_harness, account_dir, argv)
    return argv


def window_title(source_title: str, target_harness: str, account_name: str = "") -> str:
    """Preserve the original session title when present, tagging the new harness."""
    label = HARNESSES[target_harness].label if target_harness in HARNESSES else target_harness
    clean = _clean_line(source_title, 28).strip()
    if clean:
        return f"{clean} ({label})"[:40]
    if account_name:
        return f"{HARNESSES[target_harness].binary} on {account_name}"[:40]
    return f"{label} handoff"[:40]
