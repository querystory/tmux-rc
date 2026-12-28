"""Move a conversation to the other agent, Claude Code <-> Codex, as one continuous history.

Claude Code -> Codex runs Codex's own importer (its `/import`) headless, through a short-lived
`codex app-server`. Codex -> Claude Code writes a Claude transcript by the rules that importer
follows, so both directions carry the same kind of history: messages verbatim, each tool call
and result as a text note (cut to NOTE_CHARS), reasoning dropped (signed or encrypted, it reads
back only on its own vendor). See docs/design/agent-accounts.md, "Moving a session to another
agent".
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from .accounts import confined, files, store_path
from .expunge import Session
from .side_by_side import _git, _inert
from .transcript import _entries, _stamp, _typed

NOTE_CHARS = 4000  # a tool note's cut, as Codex's importer cuts a tool result
BUDGET = 400_000  # characters a written Claude transcript keeps: about 100k tokens
IMPORT_S = 60.0  # how long Codex's importer may take
PROJECT_NAME = 200  # the longest project folder name Claude Code spells out whole
TOOL = {"function_call": "arguments", "custom_tool_call": "input"}  # a Codex call's input field
GIT_S = 5.0  # how long a handoff note may wait for git
NAMES = {"claude": "Claude Code", "codex": "Codex"}
# What the handoff note lists at most, as it travels in one tmux command (16 KB at most).
FILES, CALLS, LINE, PATHS = 20, 5, 200, 4096  # changed files; open calls; characters a line; paths
ASK_CHARS = 1000  # the person's next step: at most 4 kB of UTF-8


def move(s: Session, to: str, target: Path, cwd: str, agent: str, path: str | None,
         busy: Callable[[str], bool], logs: list[Path] | None = None) -> str:
    """Carry session `s` to agent `to` on the account at `target`; the new session's id.
    `agent` is the target's executable, run on `path` (the tmux session's PATH); `busy`
    says whether a thread id is running on the target (an earlier move's, appended to).
    `logs`: the transcripts() already chosen, for the note to name the same."""
    if not (logs := transcripts(s) if logs is None else logs):
        raise LookupError("this session has no transcript to move yet")
    if to == "codex":
        return to_codex(logs[0], agent, target, cwd, path, busy)
    return to_claude(logs, target, cwd)


def _logs(s: Session) -> list[Path]:
    """What a move carries: Claude's newest copy of the session (another may sit in a second
    project dir), or a Codex thread's rollout, then its later segments."""
    logs = sorted((p for p in files(s, s.root) if p.suffix == ".jsonl" and p.is_file()),
                  key=lambda p: p.name)
    return [max(logs, key=lambda p: p.stat().st_mtime)] if s.harness == "claude" and logs else logs


def transcripts(s: Session) -> list[Path]:
    """_logs, refused if one is a link, which could carry another conversation under this
    one's name, or resolves out of the account."""
    logs = confined(_logs(s), s.root)
    if any(p.is_symlink() for p in logs):
        raise ValueError("a transcript is a link, not the file itself")
    return logs


def note(s: Session, cwd: str, path: str | None, logs: list[Path] | None = None,
         ask: str = "") -> str:
    """The moved session's first message: what carried over from `s`, where its full transcript
    is, how `cwd` stands in git (run on `path`), and to check and then wait, as the old pane may
    still be at work there, or do the person's `ask`. It goes on a command line, which any local
    user can read: paths, git's file names, tool names and the ask (as a handoff's brief does),
    never the conversation. The source's id is only ever inside a path, as a whole argument
    would read as that session running (accounts.running). `logs`: the ones moved; else none,
    if the session was deleted since it was read."""
    logs = [p for p in (_logs(s) if logs is None else logs) if os.path.isfile(p)]  # never raises
    agent = NAMES[s.harness]
    shown = logs[:]
    while len(shown) > 1 and len(os.fsencode("\n".join(map(str, shown)))) > PATHS:
        del shown[0]
    # The agent may search the original before the person replies: the sheet's consent covers that,
    # as the notes cut tool output it may need to see where things stand.
    out = ["This is an automatic note.",
           f"This conversation was carried over from {agent}.",
           "Its tool calls and results appear as text notes, cut short.",
           "The full original transcript, to search when the notes are not enough (it is long):"
           if logs else "The original transcript is gone.", *map(str, shown)]
    if len(shown) < len(logs):
        out.append(f"({len(logs) - len(shown)} earlier parts have the same id in their names.)")
    with contextlib.suppress(ValueError):  # no repository, or git is slow: the note goes without
        # quotePath: git then escapes every control and non-ASCII character of a file name.
        # With a PATH, _git needs no word from tmux, so GIT_S bounds it all: other moves wait.
        end, env = time.monotonic() + GIT_S, {"PATH": path or os.environ.get("PATH", os.defpath)}
        env |= _inert(cwd, GIT_S, env)
        head, *changed = _git(cwd, "--no-optional-locks", "-c", "core.quotePath=true", "status",
                              "--porcelain", "--branch", "--untracked-files=normal",
                              "--ignore-submodules=dirty", env=env,
                              wait=end - time.monotonic()).rstrip("\n").split("\n")
        out += [f"Git branch: {_line(head.removeprefix('## '))}",
                f"Uncommitted (git status lines, submodules aside): {len(changed) or 'nothing'}",
                *map(_line, changed[:FILES])]
        if len(changed) > FILES:
            out.append(f"(and {len(changed) - FILES} more)")
    if calls := logs and _open_calls(logs[-1]):
        out.append("Tool calls with no result yet when it was moved, so possibly unfinished: "
                   + ", ".join(map(_line, calls[-CALLS:])))
    out += ["Please check where things stand, then say what is done and what is left."]
    out += (["Then do this, which the person wrote for you:", ask.strip()] if ask.strip() else
            ["Then wait for a reply before you edit anything:",
             f"the {agent} window this came from may still be working in this folder."])
    return "\n".join(out)


def _line(text: str) -> str:
    """Untrusted text as part of one line of the note."""
    return "".join(c if c.isprintable() else "?" for c in text[:LINE])


def _open_calls(log: Path) -> list[str]:
    """The tools called since the person's last message that have no result in `log`'s tail."""
    calls = {}
    for d in _entries(log, _stamp(log)):
        p = d.get("payload") or d.get("message")
        if not isinstance(p, dict) or d.get("isSidechain"):
            continue
        if _typed(d):
            calls.clear()
        content = [p.get("item") or p] if "payload" in d else p.get("content")
        for c in content if isinstance(content, list) else []:
            kind = str(c.get("type")) if isinstance(c, dict) else ""
            if kind in TOOL or kind == "tool_use":
                calls[str(c.get("call_id") or c.get("id"))] = str(c.get("name"))
            elif kind in ("function_call_output", "custom_tool_call_output", "tool_result"):
                calls.pop(str(c.get("call_id") or c.get("tool_use_id")), None)
            elif kind in ("UserMessage", "user_message"):
                calls.clear()
    return list(dict.fromkeys(calls.values()))


def to_codex(transcript: Path, codex: str, home: Path, cwd: str, path: str | None,
             busy: Callable[[str], bool]) -> str:
    """Import a Claude transcript into the Codex account at `home` with Codex's importer; the
    thread's id. Codex's import ledger keys on the staged copy's path, the same every time for
    one source account (a copied session keeps its id on another), so a session moved again
    appends its new turns to the same thread, which must not be running. But the importer
    only extends a thread that still ends as it left it, with a copy that still starts the
    same: once Codex has had a turn of its own, or Claude has compacted again, it imports
    nothing and reports neither success nor failure. The ledger's hash of the last copy then
    tells an unchanged conversation, whose thread is returned, from a changed one, which goes
    to the next numbered path and so to a new thread: from then on, the current one."""
    account = hashlib.sha256(str(transcript.parents[2].resolve()).encode()).hexdigest()[:16]
    ledger, n = _imported(home), 0

    def copy(n: int) -> Path:
        return (store_path().parent / "codex-import" / (f"{account}-{n}" if n else account)
                / ".claude/projects" / transcript.parent.name / transcript.name)
    while str(copy(n + 1)) in ledger:
        n += 1
    last = ledger.get(str(copy(n)), {})
    if last and busy(last["imported_thread_id"]):
        raise LookupError("it is running on that account, or may be: go to that window")
    staged = _place(copy(n))
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as out, transcript.open("rb") as src:
            unchanged = stage_copy(src, out, last)
        thread = _import(staged, codex, home, cwd, path)
        if not thread and last and unchanged:
            thread = last["imported_thread_id"]
        elif not thread and last:  # the same file: the conversation the first try was judged on
            staged = staged.rename(_place(copy(n + 1)))
            thread = _import(staged, codex, home, cwd, path)
    finally:
        staged.unlink(missing_ok=True)
    if not thread:
        raise LookupError("Codex's importer found nothing to import in it")
    return thread


def _place(copy: Path) -> Path:
    """`copy`, made ready for a staged file. Nothing but the copy is ever deleted there."""
    confined([copy], copy.parents[3])  # no link out of it, checked before anything is made
    copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Moves run one at a time (server._MOVES), so a copy already here is a crashed move's.
    copy.unlink(missing_ok=True)
    return copy


def _import(copy: Path, codex: str, home: Path, cwd: str, path: str | None) -> str | None:
    """Run Codex's importer on the staged `copy`; the thread it imported into, if any. The
    importer reads only $HOME/.claude/projects and resolves links first, so the app-server
    runs with HOME on the staging dir. Its environment is just these three: never the
    daemon's keys."""
    stage = copy.parents[3]
    env = {"HOME": str(stage), "CODEX_HOME": str(home), "PATH": path or os.defpath}
    items = [{"itemType": "SESSIONS", "description": "tmux-rc move", "cwd": None,
              "details": {"sessions": [{"path": str(copy), "cwd": cwd, "title": None}]}}]
    with subprocess.Popen([codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=env, cwd=stage, text=True,
                          start_new_session=True) as p:
        def kill() -> None:  # the whole group: a wrapper's child may hold stdout open
            with contextlib.suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
        timer = threading.Timer(IMPORT_S, kill)  # ends the read below with EOF
        timer.start()
        try:
            for msg in ({"id": 0, "method": "initialize",
                         "params": {"clientInfo": {"name": "tmux-rc", "version": "0"}}},
                        {"method": "initialized"},
                        {"id": 1, "method": "externalAgentConfig/import",
                         "params": {"migrationItems": items}}):
                p.stdin.write(json.dumps(msg) + "\n")
            p.stdin.flush()
            for line in p.stdout:
                m = json.loads(line)
                if "error" in m:
                    raise LookupError("Codex's importer refused it")  # not its words: a path
                if m.get("method") == "externalAgentConfig/import/completed":
                    results = m["params"]["itemTypeResults"]
                    if any(r.get("failures") for r in results):
                        raise LookupError("Codex's importer could not import it")
                    done = [d["target"] for r in results for d in r["successes"]]
                    return done[-1] if done else None
        finally:
            timer.cancel()
            kill()
    raise TimeoutError("Codex's importer did not finish")


def _imported(home: Path) -> dict[str, dict]:
    """Codex's import ledger by source path: each record names its thread, and the title and
    hash of the copy last imported."""
    try:
        records = json.loads((home / "external_agent_session_imports.json").read_text())["records"]
        return {r["source_path"]: r for r in records if r["imported_thread_id"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _lines(src: BinaryIO, start: int, end: int) -> Iterator[tuple[int, bytes, dict]]:
    """Each line of a Claude transcript from start to end: its offset, the line, and its
    record, or {} for one the running agent was still appending."""
    at = start
    while at < end:
        src.seek(at)  # each time: two of these may take turns on one file
        if not (line := src.readline(end - at)):
            raise LookupError("its transcript changed while it was being read: try again")
        try:
            d = json.loads(line) if line.endswith(b"\n") else {}
        except ValueError:
            d = {}
        yield at, line, d if isinstance(d, dict) else {}
        at += len(line)


def _message(d: dict) -> bool:
    """Whether the importer reads this record: not a subagent's, nor a note Claude Code hid."""
    return d.get("type") in ("user", "assistant") and not (d.get("isSidechain") or d.get("isMeta"))


def stage_copy(src: BinaryIO, out: BinaryIO, last: dict) -> bool:
    """Write what Claude's next turn would read of a transcript, streamed, for the importer:
    every message since the last compaction that has its summary (one still being written has
    none yet, and cutting there would lose the conversation), or all of them, then the
    session's title. A compaction also keeps some messages before it word for word; they go
    where it anchors them, after the summary or before it. Returns whether this is the
    conversation `last`, the ledger's record of the import before, holds: its hash is of
    these messages, alone or with the title it had, or of the whole transcript (as moves once
    copied it) up to where only an idle session's own records follow. A new name, say, then
    does not pass for a new turn (see to_codex)."""
    was, whole, said = last.get("content_sha256"), hashlib.sha256(), hashlib.sha256()
    titles, where, parent, same = {}, {}, {}, False
    start = end = 0
    cut, listed, ends, boundary = {}, {}, {}, None
    for at, line, d in _lines(src, 0, os.fstat(src.fileno()).st_size):
        if line.endswith(b"\n"):
            whole.update(line)
            end = at + len(line)
        same = whole.hexdigest() == was or (same and not _message(d))
        if isinstance(d.get("uuid"), str):
            where.setdefault(d["uuid"], at)
            parent.setdefault(d["uuid"], d.get("parentUuid"))
        if d.get("type") in ("ai-title", "custom-title"):
            titles[d["type"]] = str(d.get("customTitle") or d.get("aiTitle") or "").strip()
        elif d.get("isSidechain"):
            continue
        elif d.get("subtype") == "compact_boundary":
            boundary = d
        elif boundary and d.get("isCompactSummary"):
            cut, boundary = boundary, None
            start = where.get(cut.get("uuid"), 0)
            meta = cut.get("compactMetadata") or {}
            listed = meta.get("preservedMessages") or {}
            ends = meta.get("preservedSegment") or {}
            ids = listed.get("uuids") or [ends.get("headUuid")]
            ends = ends or {**listed, "headUuid": ids[0], "tailUuid": ids[-1]}
            parent.update(zip(ids, [ends.get("anchorUuid"), *ids], strict=False))  # relinked
            if ends.get("anchorUuid") == cut.get("uuid"):  # kept ahead of the summary
                parent[d.get("uuid")] = ends.get("tailUuid")
    kept, u = listed.get("uuids") or [], None if listed else ends.get("tailUuid")
    while u in where and u not in kept:  # older metadata names only the two ends of the chain
        kept.insert(0, u)
        u = None if u == ends.get("headUuid") else parent[u]
    held = (line for u in kept if where.get(u, start) < start
            for _, line, d in itertools.islice(_lines(src, where[u], start), 1) if _message(d))
    rest = (line for _, line, d in _lines(src, start, end) if _message(d))
    lead = (listed or ends).get("anchorUuid") != cut.get("uuid")  # the summary goes first
    for line in itertools.chain(itertools.islice(rest, lead), held, rest):
        said.update(line)
        out.write(line)

    def titled(title: str | None) -> bytes:
        return json.dumps({"type": "custom-title", "customTitle": title}).encode() + b"\n"
    if title := titles.get("custom-title") or titles.get("ai-title"):
        out.write(titled(title))
    untitled = said.hexdigest()
    said.update(titled(last.get("title")))
    return same or was in (untitled, said.hexdigest())


def _text(content) -> str:
    """A message's text: a string, or the text of its parts, an image's place marked."""
    if isinstance(content, str):
        return content
    return "\n".join(filter(None, (t if isinstance(t := c.get("text"), str) and t else (
        "[An image was here; it did not carry over.]" if "image" in str(c.get("type")) else "")
        for c in content if isinstance(c, dict)))) if isinstance(content, list) else ""


def _note(kind: str, body: str, name: str = "") -> str:
    """A tool call or result as text, in Codex's importer's own markup."""
    head = f"{kind}: {name}" if name else kind
    return f"[external_agent_tool_{head}]\n{body[:NOTE_CHARS]}\n[/external_agent_tool_{kind}]"


def codex_items(rows: Iterable[dict]) -> Iterator[tuple[str, str, str, str]]:
    """(role, kind, text, name) per item a Codex thread's records hold: kind "" for a message,
    else a tool's "call" (with its `name`) or "result". The person's messages come from the
    events (the user-role items also carry Codex's injected context); the rest from the
    response items, minus reasoning and other agents' messages."""
    for d in rows:
        p = d.get("payload")
        if not isinstance(p, dict):
            continue
        item = p["item"] if isinstance(p.get("item"), dict) else p
        kind, t = d.get("type"), str(item.get("type"))  # a malformed one matches nothing
        if kind == "event_msg" and t in ("UserMessage", "user_message"):
            yield "user", "", _text(item.get("content")) or _text(item.get("message")), ""
        elif kind != "response_item":
            continue
        elif t == "message" and p.get("role") == "assistant":
            yield "assistant", "", _text(p.get("content")), ""
        elif t in TOOL:
            yield "assistant", "call", _text(p.get(TOOL[t])), str(p.get("name"))
        elif t in ("function_call_output", "custom_tool_call_output"):
            yield "assistant", "result", _text(p.get("output")), ""


def _records(log: Path) -> Iterator[dict]:
    with log.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            with contextlib.suppress(ValueError):
                if isinstance(d := json.loads(line), dict):
                    yield d


def codex_turns(rollouts: list[Path]) -> list[list[str]]:
    """[role, text] per turn of a Codex thread, a role's consecutive items joined."""
    turns: list[tuple[str, list[str]]] = []
    for log in rollouts:
        for role, kind, body, name in codex_items(_records(log)):
            if not (text := _note(kind, body, name) if kind else body):
                continue
            if not turns or turns[-1][0] != role:
                turns.append((role, []))
            turns[-1][1].append(text)
    return [[role, "\n\n".join(parts)] for role, parts in turns]


def budget(turns: list[list[str]], limit: int = BUDGET) -> list[list[str]]:
    """The first turn (the person's first ask) and the newest that fit in `limit` characters,
    with a note where turns were left out; a turn over a quarter of it keeps its start."""
    cap = limit // 4  # any one turn: the first ask and the newest turn always fit
    turns = [[r, t if len(t) <= cap else t[:cap] + "\n[The rest of this turn was cut to fit.]"]
             for r, t in turns]
    kept, size = [], len(turns[0][1]) if turns else 0
    for turn in reversed(turns[1:]):
        size += len(turn[1])
        if size > limit:
            kept.append(["assistant", "[Earlier turns were left out of this move to fit.]"])
            break
        kept.append(turn)
    return turns[:1] + kept[::-1]


def to_claude(rollouts: list[Path], home: Path, cwd: str) -> str:
    """Write a Codex thread as a new Claude transcript under the account at `home`, in the
    project dir Claude Code keeps for `cwd`; the new session's id."""
    turns = budget(codex_turns(rollouts))
    if not turns:
        raise LookupError("this session has no messages to move yet")
    sid, parent, now = str(uuid.uuid4()), None, datetime.now(UTC).isoformat()
    out = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd) / f"{sid}.jsonl"
    if len(out.parent.name) > PROJECT_NAME:  # Claude Code shortens these its own way
        raise LookupError("this folder's path is too long to write a Claude Code session for")
    confined([out], home)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    rows = []
    for role, text in turns:  # the person's, marked as such for agent-history and resume
        rows.append({"type": role, "uuid": (u := str(uuid.uuid4())), "parentUuid": parent,
                     **({"origin": {"kind": "human"}} if role == "user" else {}),
                     "sessionId": sid, "cwd": cwd, "isSidechain": False, "userType": "external",
                     "timestamp": now, "message": {"role": role, "content": text if role == "user"
                                                   else [{"type": "text", "text": text}]}})
        parent = u
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    except OSError:
        out.unlink()  # this move's own file: a half transcript must not stay
        raise
    return sid
