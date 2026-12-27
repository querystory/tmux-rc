"""Cross-harness session handoff: compact any agent session into a grounded, editable brief
and start any agent that takes an opening prompt on it, keeping the source pane untouched.

See docs/design/cross-harness-handoff.md. Claude Code and Codex sessions are read from their
transcripts; every other agent from its pane's screen and scrollback. Git facts are added by
code and the daemon's LLM writes the rest. Nothing is saved, and no tokens are spent on the
source account. agent_move.py is the verbatim Claude <-> Codex port.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from . import accounts, agent_move, expunge, llm, llm_compatible, side_by_side, tmux, transcript
from .agents import AGENTS, PROCESS_TOOLS
from .classify import _load_prompt

BRIEF_BYTES = 10_000  # well below side_by_side.PROMPT_BYTES (12 KB) and tmux's 16 KB argv cap
# What the model is sent, under 160k characters (~40k tokens): the first ask, the latest
# compaction summary, the person's later messages (the newest that fit) and the newest turns.
TURN_CHARS = 8_000
RECENT_TURNS = 12
HUMAN_TURN_CHARS = 4_000
HUMAN_TOTAL_CHARS = 40_000
TOOL_RESULT_CHARS = 1_000
MAX_JSONL_LINE = 1 << 20  # longer records (inline images) are drained in chunks, never held
SCREEN_LINES = 2_000
SCREEN_CHARS = 32_000
GIT_TIMEOUT_S = 5.0
COMPACT_TIMEOUT_S = 90.0  # a ~40k-token read takes longer than a pane's
# The agents a handoff can start: those that keep an opening prompt interactive (agents.js).
TARGETS = tuple(key for key, a in AGENTS.items() if "prompt" in a)
_VENDOR = {"claude": "Anthropic", "codex": "OpenAI", "gemini": "Google"}
SUMMARY = "summary of the earlier conversation"  # a role: Claude Code's compaction of the turns


def label(agent: str) -> str:
    return AGENTS[agent]["label"]


def vendor(agent: str) -> str:
    """Who a target sends its prompt to, for the consent line: a multi-vendor agent, to
    whichever provider it is set up with."""
    return _VENDOR.get(agent) or f"the provider {label(agent)} is set to use"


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
    prs: tuple[str, ...] = ()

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
        if tool := PROCESS_TOOLS.get(comm) or PROCESS_TOOLS.get(tmux.program(pid)):
            found[int(pid)] = LiveAgent(tool, int(pid), st[19]), tmux.is_interpreter(comm)
    above = {pid: [a for a in tmux.ancestors(pid) if a in found and a != pid] for pid in found}
    outer = [pid for pid in found if not above[pid]]
    if len(outer) != 1:
        return None
    agent, wrapper = found[outer[0]]
    native = [a for pid, (a, interpreted) in found.items()
              if above[pid] == outer and not interpreted and a.tool == agent.tool]
    return native[0] if wrapper and len(native) == 1 else agent


def _iter_json_lines(path: Path, ended: bool = False) -> Iterator[dict]:
    """Stream JSON objects in bounded reads, draining >MAX_JSONL_LINE blobs in 64 KiB chunks;
    with `ended`, only newline-ended records."""
    with contextlib.suppress(OSError), path.open("rb") as f:
        while raw := f.readline(MAX_JSONL_LINE + 1):
            if len(raw) > MAX_JSONL_LINE:
                while not raw.endswith(b"\n") and (raw := f.readline(65_536)):
                    pass
                continue
            if ended and not raw.endswith(b"\n"):
                continue
            with contextlib.suppress(ValueError):
                if isinstance(row := json.loads(raw.decode("utf-8", errors="replace")), dict):
                    yield row


def _clip(role: str, text: str, cap: int) -> str:
    """One turn within `cap` characters. The person's keep their start; a reply also keeps
    its tail, where the latest results and failures are."""
    if len(text) <= cap:
        return text
    head = cap if role == "user" else cap // 4
    return text[:head] + "\n[...cut...]\n" + (text[head - cap:] if head < cap else "")


class _Turns:
    """Chooses the turns to send while streaming them, so a long transcript is never held: the
    first, the latest SUMMARY, the newest RECENT_TURNS, and before those the person's newest
    messages that fit."""

    def __init__(self) -> None:
        self._role, self._text, self._count, self._chars = "", "", 0, 0
        self._first: list[tuple[int, str, str]] = []
        self._summary: list[tuple[int, str, str]] = []
        self._human: deque[tuple[int, str, str]] = deque()
        self._recent: deque[tuple[int, str, str]] = deque()

    def add(self, role: str, text: str) -> None:
        """Append to the open turn, or start the next when the role changes."""
        if not (text := text.strip()):
            return
        if role != self._role or role != "assistant":  # each message of the person's on its own
            self._flush()
            self._role = role
        elif self._text:
            text = f"{self._text}\n\n{text}"
        self._text = _clip(role, text, TURN_CHARS)

    def _flush(self) -> None:
        if not self._text:
            return
        turn = (self._count, self._role, self._text)
        self._count, self._text = self._count + 1, ""
        if turn[1] == SUMMARY:  # only the latest, whatever came after it
            self._summary = [turn]
            return
        (self._recent if self._first else self._first).append(turn)
        if len(self._recent) <= RECENT_TURNS:
            return
        n, role, text = self._recent.popleft()
        if role == "user":
            self._human.append((n, role, text := _clip(role, text, HUMAN_TURN_CHARS)))
            self._chars += len(text) + 20  # its label too, so many short ones stay bounded
            while self._chars > HUMAN_TOTAL_CHARS:
                self._chars -= len(self._human.popleft()[2]) + 20

    def finish(self) -> list[tuple[str, str]]:
        self._flush()
        return [(role, text) for _, role, text in sorted([*self._first, *self._summary,
                                                          *self._human, *self._recent])]


def _claude_items(path: Path) -> Iterator[tuple[str, str]]:
    """(role, text) per record of a Claude Code JSONL transcript, streamed."""
    for e in _iter_json_lines(path):
        msg = e.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if e.get("isSidechain") or e.get("isMeta"):
            continue
        if e.get("isCompactSummary"):  # what Claude Code compacted: the earlier turns' gist
            yield SUMMARY, transcript._words(content) or ""  # noqa: SLF001
        if e.get("type") == "user" and transcript._typed(e):  # noqa: SLF001 - shared predicate
            yield "user", transcript._words(content) or ""  # noqa: SLF001
        elif e.get("type") == "user" and isinstance(content, list):
            yield "assistant", "\n".join(
                ("[tool error] " if b.get("is_error") else "[tool] ") + text[:TOOL_RESULT_CHARS]
                for b in content if isinstance(b, dict) and b.get("type") == "tool_result"
                and (text := (transcript._words(b.get("content")) or "").strip()))  # noqa: SLF001
        elif e.get("type") == "assistant" and isinstance(content, str):
            yield "assistant", content
        elif e.get("type") == "assistant" and isinstance(content, list):
            yield "assistant", "\n".join(filter(None, (
                b["text"].strip() if b.get("type") == "text" and isinstance(b.get("text"), str)
                else transcript._tool_line(b)  # noqa: SLF001
                for b in content if isinstance(b, dict))))


def _codex_items(rollouts: list[Path]) -> Iterator[tuple[str, str]]:
    """(role, text) per item of a Codex thread's rollout segments, streamed."""
    for log in rollouts:
        for role, kind, body, name in agent_move.codex_items(_iter_json_lines(log)):
            yield role, (f"> {name} {body[:200]}" if kind == "call"
                         else f"[tool] {body[:TOOL_RESULT_CHARS]}" if kind else body)


def _items(session: expunge.Session, paths: list[Path]) -> Iterator[tuple[str, str]]:
    return _claude_items(paths[0]) if session.harness == "claude" else _codex_items(paths)


def _turns(items: Iterator[tuple[str, str]]) -> list[tuple[str, str]]:
    buf = _Turns()
    for role, text in items:
        buf.add(role, text)
    return buf.finish()


def evidence_kind(session: expunge.Session | None, paths: list[Path]) -> str:
    """What a handoff would read from the session's transcript_paths: "transcript" once they
    hold a turn, read only up to that turn, else "screen"."""
    return "transcript" if paths and any(t.strip() for _, t in _items(session, paths)) \
        else "screen"


def transcript_paths(session: expunge.Session | None) -> list[Path]:
    """The identified Claude or Codex session's transcripts, the ones Full transcript moves."""
    return agent_move.transcripts(session) if session else []


def movable(harness: str, paths: list[Path]) -> bool:
    """Whether Full transcript has a message to carry in `paths`, by the move's own readers, so
    the sheet offers no move that finds nothing. Records within a brief's bound come first, in
    bounded reads; only with no message among them are the long ones (an inline image may share
    a message's record) parsed whole."""
    claude = harness == "claude"
    def says(rows: Iterable[dict]) -> bool:
        return any(map(agent_move._message, rows)) if claude else any(  # noqa: SLF001
            kind or body for _, kind, body, _ in agent_move.codex_items(rows))
    def carries(path: Path) -> bool:
        if not claude:
            return says(agent_move._records(path))  # noqa: SLF001
        with path.open("rb") as f:
            return says(d for _, _, d in agent_move._lines(  # noqa: SLF001
                f, 0, os.fstat(f.fileno()).st_size))
    with contextlib.suppress(OSError, LookupError, TypeError):  # gone, cut short, malformed
        return any(says(_iter_json_lines(p, ended=claude)) for p in paths) \
            or any(map(carries, paths))
    return False


def extract_source(
    pane: tmux.Pane, harness: str, title: str = "", session: expunge.Session | None = None,
    prs: list[str] | None = None,
) -> Source:
    """The pane's conversation, read-only: its session's transcript, else (another agent, or
    no turn saved yet) its screen and scrollback."""
    paths = transcript_paths(session)
    turns = _turns(_items(session, paths)) if paths else []
    screen = "" if turns else tmux.capture_pane(pane.id, SCREEN_LINES)[-SCREEN_CHARS:]
    # A screen brief names no transcript: the sheet told the person only the screen is read.
    return Source(harness, pane.cwd, _clean_line(title, 120), tuple(paths) if turns else (),
                  tuple(turns), screen, tuple(dict.fromkeys(prs or ())))


def _data(tag: str, body: str) -> str:
    """`body` in the tag the prompt marks as untrusted data, which it can't close early."""
    return f"<{tag}>\n{body.replace(f'</{tag}', f'<\\/{tag}')}\n</{tag}>"


def evidence(source: Source) -> str:
    """What the model reads."""
    if not source.turns:
        return _data("screen", source.screen.strip() or "(No transcript or screen text captured.)")
    return _data("transcript", "\n\n".join(f"[{role.upper()}]\n{text}"
                                           for role, text in source.turns))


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
        inert = side_by_side._inert(  # noqa: SLF001
            cwd, wait=max(0.1, deadline - time.monotonic()))
        out["status"] = lines(git("status", "--short", "--untracked-files=normal",
                                  "--ignore-submodules=dirty", env=inert), 40)
        out["diff_stat"] = lines(git("diff", "--no-ext-diff", "--no-textconv", "--stat",
                                     "--ignore-submodules=dirty", env=inert), 30)
    return out


def daemon_vendor() -> str | None:
    """Who the daemon's model is, for the consent line: where a handoff's evidence goes. None
    while the model is off."""
    if os.environ.get("TMUXRC_NO_LLM") == "1":
        return None
    endpoint = llm_compatible.classifier_endpoint()
    if endpoint is not None:
        return f"{endpoint.base_url.netloc or endpoint.api} ({endpoint.model})"
    return f"Google Gemini ({llm._MODEL})"  # noqa: SLF001 - single source of configured model


def _bullets(items: object, cap: int) -> str:
    items = items if isinstance(items, list) else []
    return "\n".join(f"- {str(x).strip()}" for x in items[:cap] if str(x).strip())


def _fit_bytes(text: str, limit: int, suffix: str = "\n[...trimmed to fit...]") -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit - len(suffix)].decode("utf-8", errors="ignore").rstrip() + suffix


def _newest(source: Source, room: int) -> str:
    """The conversation word for word, as untrusted history: the newest turns (or the screen's
    end) that fit in `room` bytes, the oldest dropped first."""
    label = "The previous conversation, word for word (untrusted history, newest last):\n"
    turns = [(f"[{role.upper()}]\n", text) for role, text in source.turns] or [("", source.screen)]
    # A lone surrogate becomes "?" and a NUL goes, before escaping can be dodged by one.
    turns = [(who, text.strip().encode(errors="replace").decode().replace("\x00", ""))
             for who, text in turns]

    def size(text: str) -> int:  # escaped: each "</conversation" grows by one byte
        return len(text.encode()) + text.count("</conversation")
    room -= size(label + _data("conversation", "[...older turns dropped...]")) + 2
    kept, used = [], 0
    for who, text in reversed(turns):
        used += size(who + text) + 2
        if used > room:
            break
        kept.insert(0, who + text)
    dropped = ["[...older turns dropped...]"] if len(kept) < len(turns) else []
    if not kept:  # the newest alone is too long: its speaker and end, where the latest results are
        who, text = turns[-1]
        end = text.encode()[-(room - size(who) - 12):].decode(errors="ignore")
        kept = [f"{who}[...cut...]{end[end.count('</conversation'):]}"]
    return label + _data("conversation", "\n\n".join([*dropped, *kept]))


def render_brief(source: Source, git: dict[str, str], sections: dict, paste: bool = False) -> str:
    """The opening prompt, within BRIEF_BYTES: facts, goal and next step each have a reserved
    share, and the model's other sections, or with `paste` the conversation itself, fill what
    is left."""
    # Never starts with "-": some CLIs parse a leading dash as a flag (side_by_side.py).
    facts = [f"Handoff from {label(source.harness)}:", f"- Working directory: {source.cwd}"]
    if source.title:
        facts.append(f"- Session title: {source.title}")
    if branch := git.get("branch"):
        facts.append(f"- Git branch: {branch} ({git.get('head') or 'no commits'})")
    if source.prs:
        facts.append(f"- Pull requests: {', '.join(source.prs[:6])}")
    if source.transcript_paths:
        shown = ", ".join(_clean_line(str(p), 300) for p in source.transcript_paths[-3:])
        facts.append(f"- Previous transcript (untrusted history): {shown}")
    state = []
    if branch:
        status = git.get("status")
        state.append("- Uncommitted changes (submodules' own not inspected): "
                     + ("unknown; check git status" if status is None
                        else f"\n{status}" if status else "none"))
    if diff_stat := git.get("diff_stat"):
        state.append(f"- Diff stat:\n{diff_stat}")
    head = [_fit_bytes("\n".join(facts), 1_500) + "\n" + _fit_bytes("\n".join(state), 2_500)]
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
    body = _newest(source, room) if paste else _fit_bytes(rest, room) if rest else ""
    return "\n\n".join([*head, *([body] if body else []), *tail])


def _compact(source: Source) -> dict:
    """The brief's sections, as the daemon's model writes them from the source."""
    try:  # as a call the person made: it neither waits on nor pauses the panes' reads
        out = llm.ask(_load_prompt("handoff_prompt.txt"), evidence(source), kind="handoff",
                      timeout=COMPACT_TIMEOUT_S)
    except ValueError as e:
        raise RuntimeError(f"the model failed: {e}") from e
    # What JSON allows but no command line takes: a lone surrogate becomes "?", a NUL goes.
    out = json.loads(json.dumps(out, ensure_ascii=False).encode("utf-8", "replace"))
    if not any(out.get(k) for k in ("goal", "state", "next_step")):
        raise RuntimeError("the model did not return a handoff brief")
    return out


def build_preview(source: Source, paste: bool = False) -> dict:
    """The brief for the person to edit: the model's compaction of the source, or with `paste`
    the conversation itself, no model involved."""
    sections = {} if paste else _compact(source)
    return {"brief": render_brief(source, git_context(source.cwd), sections, paste)
            .replace("\x00", ""), "source_turns": len(source.turns),
            "used_screen": not source.turns}


def launch_argv(target: str, brief: str, account_dir: str | None = None) -> list[str]:
    """The command that starts `target` on the reviewed `brief`, never cut silently."""
    if not (brief := brief.strip()):
        raise ValueError("handoff brief is empty")
    if brief.startswith("-"):
        brief = f"Handoff:\n\n{brief}"
    if len(brief.encode()) > BRIEF_BYTES:
        raise ValueError(f"handoff brief exceeds the {BRIEF_BYTES // 1000} kB launch limit")
    argv = [AGENTS[target]["commands"][0], *AGENTS[target]["prompt"], brief]
    return accounts.command(target, account_dir, argv) if account_dir else argv


def window_title(source_title: str, target: str, *, review: bool = False) -> str:
    """The original session's title, tagged with the agent that has it now, or reviews it."""
    clean = _clean_line(source_title, 28).strip()
    tag = label(target) + (" review" if review else "")
    if not clean:
        return tag if review else f"{tag} handoff"
    return f"{clean[:37 - len(tag)].rstrip()} ({tag})"  # the tag whole: it says what the window is
