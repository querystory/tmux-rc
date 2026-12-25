"""The last message a Claude or Codex agent wrote, read from its own transcript.

The screen is a lossy rendering of that message: long lines wrap, the top scrolls away,
and a model asked to copy a 40-line script off it reflows it rather than quoting it. The
transcript has the exact text, so code the agent hands the user is lifted from here.
Anything unreadable answers None and the caller falls back to the screen.

The watcher asks on every tick, so a transcript written after the screen settled still
re-parses the card. Each lookup is therefore cached on the stat of what it read, and an
unchanged tick costs a few stat calls."""

import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import plan_usage, tmux
from .classify import _host_tool, _programs
from .expunge import codex_names, codex_status_line, codex_status_segments, codex_thread
from .tmux import Pane

# The final message sits at the end, but a session's file grows to megabytes (pasted
# images, tool output); reading only its tail keeps this cheap on every parse.
_TAIL = 1 << 20
_READ_MAX = 64 << 20  # the Old sessions reader looks back this far for earlier turns
# Conversation entries: Claude's messages and tool calls, Codex's response items and events
# (all but its token counts).
_SAID = frozenset({"user", "assistant", "response_item", "event_msg"})
_UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


_TICK_LOCK = threading.Lock()
# A context variable, not a global: only the tick's own workers (submitted with a copy of
# its context) see the cache, so an input-driven reparse running meanwhile reads fresh.
_tick_state: ContextVar[dict | None] = ContextVar("transcript_tick_state", default=None)


@contextmanager
def tick_cache():
    """Share discovery scans (Claude session registries, pane environments, resolved
    transcript paths) across all panes read during one watcher tick, by workers run in a
    copy of this context. Elsewhere (independent reads, unit tests) nothing is cached."""
    token = _tick_state.set(
        {"home": {}, "registry": {}, "inflight": {}, "claude": {}, "codex": {}})
    try:
        yield
    finally:
        _tick_state.reset(token)


def _home(pane: Pane, tool: str) -> Path:
    """The config dir the pane's agent reads: CLAUDE_CONFIG_DIR / CODEX_HOME, else under
    HOME, from the agent's own environment (an inline override sets it only there)."""
    state = _tick_state.get()
    key = (pane.pid, tool)
    if state is not None:
        with _TICK_LOCK:
            cached = state["home"].get(key)
        if cached is not None:
            return cached
    resolved = plan_usage.home(tool, plan_usage.pane_env(pane.pid, tool) if pane.pid else {})
    if state is not None:
        with _TICK_LOCK:
            state["home"][key] = resolved
    return resolved


def _stamp(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
    except OSError:
        return 0, 0
    return st.st_mtime_ns, st.st_size


UNREADABLE = "unreadable"  # a transcript line that isn't a JSON object


# Used by turns()/told() when walking older history on demand; sized above typical fleet
# concurrency so subagent/reader lookups do not thrash each other.
@lru_cache(maxsize=64)
def _entries(path: Path, _stat: tuple, tail: int = _TAIL) -> tuple[dict, ...]:
    try:
        with path.open("rb") as f:
            size = f.seek(0, os.SEEK_END)
            f.seek(max(0, size - tail))
            lines = f.read().splitlines()[size > tail:]  # a cut-short first line goes
    except OSError:
        return ()
    entries = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            e = None
        # A line that isn't a record keeps its place: it may be the newest message (_said_at).
        entries.append(e if isinstance(e, dict) else {"type": UNREADABLE})
    return tuple(entries)


_TAIL_CACHE_MAX = 128
_TAIL_LOCK = threading.Lock()
# path -> (ino, start, pos, mtime_ns, size, sha256_digest,
#          reply, reply_off, turn_hash, turn_off, claude_model, model_off, said_at, said_at_off)
_tail_cache: OrderedDict[Path, tuple] = OrderedDict()


def _apply_tail_entry(
    e: object,
    line_off: int,
    reply: str | None,
    reply_off: int,
    last_said: dict | None,
    last_said_off: int,
    claude_model: str | None,
    model_off: int,
    said_at_val: float | None,
    said_at_off: int,
) -> tuple[str | None, int, dict | None, int, str | None, int, float | None, int]:
    if not isinstance(e, dict):
        return reply, reply_off, last_said, last_said_off, claude_model, model_off, None, -1
    etype = e.get("type")
    if "type" in e and not isinstance(etype, str):
        return reply, reply_off, last_said, last_said_off, claude_model, model_off, None, -1
    who, content = _spoken(e)
    if who == "assistant":
        words = _words(content)
        if words:
            reply, reply_off = words, line_off
    elif who == "user":
        reply, reply_off = None, -1
    if (isinstance(etype, str) and etype in _SAID and not e.get("isSidechain")
            and not (isinstance(p := e.get("payload"), dict) and p.get("type") == "token_count")):
        last_said, last_said_off = e, line_off
    if etype == "assistant" and not e.get("isSidechain"):
        msg = e.get("message")
        ran = msg.get("model") if isinstance(msg, dict) else None
        if isinstance(ran, str) and ran and not ran.startswith("<"):
            claude_model, model_off = ran, line_off
    if etype in ("user", "assistant"):
        try:
            said_at_val = datetime.fromisoformat(e["timestamp"]).timestamp()
            said_at_off = line_off
        except (KeyError, TypeError, ValueError):
            said_at_val, said_at_off = None, -1
    return (reply, reply_off, last_said, last_said_off,
            claude_model, model_off, said_at_val, said_at_off)


def _hash_said(path_name: str, entry: dict | None, fallback: str | None) -> str | None:
    if entry is None:
        return fallback
    last = json.dumps(entry, sort_keys=True).encode()
    return f"{path_name}:{hashlib.sha256(last).hexdigest()}"


def _tail_summary(
    path: Path, stamp: tuple[int, int]
) -> tuple[str | None, str | None, str | None, float | None]:
    """Thread-safe incremental byte-offset tailer for a transcript's hot-path fields:
    (reply, turn_hash, claude_model, said_at). Starts at max(0, size - _TAIL) on first
    sighting (or truncation/replacement/overwrite/>_TAIL jump), verifies a SHA-256 digest
    of the entire previously-read region before resuming an append, and expires fields
    whose source records leave the _TAIL window."""
    if stamp == (0, 0):
        return None, None, None, None
    with _TAIL_LOCK:
        cached = _tail_cache.get(path)
        if cached is not None and cached[3] == stamp[0] and cached[4] == stamp[1]:
            _tail_cache.move_to_end(path)
            return cached[6], cached[8], cached[10], cached[12]
    try:
        with path.open("rb") as f:
            st = os.fstat(f.fileno())
            ino, size, mtime_ns = st.st_ino, st.st_size, st.st_mtime_ns
            with _TAIL_LOCK:
                cached = _tail_cache.get(path)
                if (cached is not None and cached[0] == ino
                        and cached[3] == mtime_ns and cached[4] == size):
                    _tail_cache.move_to_end(path)
                    return cached[6], cached[8], cached[10], cached[12]
            is_append = False
            if (cached is not None and cached[0] == ino
                    and cached[1] <= cached[2] < size
                    and (size - cached[1]) <= 2 * _TAIL
                    and (size - cached[2]) <= _TAIL):
                (_, start, pos, _, _, prev_digest,
                 reply, reply_off, turn_hash, turn_off,
                 claude_model, model_off, said_at_val, said_at_off) = cached
                f.seek(start)
                prior = f.read(pos - start)
                hasher = hashlib.sha256(prior)
                if len(prior) == pos - start and hasher.digest() == prev_digest:
                    is_append = True
            if not is_append:
                start = max(0, size - _TAIL)
                pos = start
                reply = turn_hash = claude_model = said_at_val = None
                reply_off = turn_off = model_off = said_at_off = -1
                f.seek(start)
                hasher = hashlib.sha256()
                if start > 0:
                    # Include the skipped boundary line in the continuity hash so an
                    # in-place rewrite turning those bytes into a full record invalidates.
                    hasher.update(f.readline())
                    pos = f.tell()
            last_said: dict | None = None
            last_said_off = turn_off
            trailing_said_at = said_at_val
            trailing_said_at_off = said_at_off
            has_trailing_partial = False
            for raw_line in f:
                line_off = pos
                if not raw_line.endswith(b"\n"):
                    # Incomplete line at EOF: parse for this snapshot without advancing pos
                    # so the completed line is re-read whole once flushed.
                    try:
                        parsed = json.loads(raw_line)
                    except ValueError:
                        parsed = None
                    (reply, reply_off, last_said, last_said_off,
                     claude_model, model_off, trailing_said_at, trailing_said_at_off) = (
                        _apply_tail_entry(
                            parsed, line_off, reply, reply_off, last_said, last_said_off,
                            claude_model, model_off, said_at_val, said_at_off,
                        )
                    )
                    has_trailing_partial = True
                    break
                hasher.update(raw_line)
                pos += len(raw_line)
                try:
                    parsed = json.loads(raw_line)
                except ValueError:
                    parsed = None
                (reply, reply_off, last_said, last_said_off,
                 claude_model, model_off, said_at_val, said_at_off) = _apply_tail_entry(
                    parsed, line_off, reply, reply_off, last_said, last_said_off,
                    claude_model, model_off, said_at_val, said_at_off,
                )
            turn_hash = _hash_said(path.name, last_said, turn_hash)
            turn_off = last_said_off
            ret_said_at = trailing_said_at if has_trailing_partial else said_at_val
            ret_said_at_off = trailing_said_at_off if has_trailing_partial else said_at_off
            # Match cold tail read: drop any field whose source record fell outside _TAIL.
            if size > _TAIL:
                cutoff = size - _TAIL
                if reply_off <= cutoff:
                    reply, reply_off = None, -1
                if turn_off <= cutoff:
                    turn_hash, turn_off = None, -1
                if model_off <= cutoff:
                    claude_model, model_off = None, -1
                if said_at_off <= cutoff:
                    said_at_val, said_at_off = None, -1
                if ret_said_at_off <= cutoff:
                    ret_said_at = None
            # Only persist clean state up to `pos` (before any partial EOF line).
            if not has_trailing_partial:
                digest = hasher.digest()
                with _TAIL_LOCK:
                    _tail_cache[path] = (
                        ino, start, pos, mtime_ns, size, digest,
                        reply, reply_off, turn_hash, turn_off,
                        claude_model, model_off, said_at_val, said_at_off,
                    )
                    _tail_cache.move_to_end(path)
                    while len(_tail_cache) > _TAIL_CACHE_MAX:
                        _tail_cache.popitem(last=False)
    except OSError:
        return None, None, None, None
    return reply, turn_hash, claude_model, ret_said_at


def _started(pid: int) -> str | None:
    """When `pid` started (stat field 22): with the pid, a process's identity."""
    fields = tmux.proc_read(pid, "stat").rsplit(")", 1)[-1].split()
    return fields[19] if len(fields) > 19 else None


@lru_cache(maxsize=256)
def _claude_sessions(home: Path, pane_pid: str | None, _registry: tuple) -> tuple:
    """Claude registers each running process in sessions/<pid>.json; those running under
    this pane name its sessions. Answers (pid, start, registration) for each."""
    found = []
    for reg in (home / "sessions").glob("*.json"):
        try:
            data = json.loads(reg.read_text(encoding="utf-8"))
            pid, sid = int(data["pid"]), str(data["sessionId"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        # A crashed process leaves its file behind and its pid gets reused, so the
        # process must also have started when the registration says.
        started = _started(pid)
        if (started and pane_pid and int(pane_pid) in tmux.ancestors(pid)
                and _UUID_RE.fullmatch(sid) and str(data.get("procStart")) == started):
            found.append((pid, started, data))
    return tuple(found)


@lru_cache(maxsize=256)
def _codex_rollout(home: Path, thread: str, _today: tuple) -> Path | None:
    # A resumed thread continues in rollout-<start>-<id>_<segment>.jsonl, created in
    # today's folder; names sort by date then start time, so the greatest is current.
    return max((home / "sessions").glob(f"*/*/*/rollout-*-{thread}*.jsonl"), default=None)


@lru_cache(maxsize=16)
def _codex_index(home: Path, _names: tuple, _config: tuple) -> tuple[dict, list]:
    """Codex's thread names and status line items under `home`, read again only when
    session_index.jsonl or config.toml changes."""
    return codex_names(home), codex_status_line(home)


def codex_session(pane: Pane, text: str) -> tuple[Path, str] | None:
    """The Codex thread the pane shows, with its config dir, or None. Codex's app-server,
    not the pane's process, holds the rollout, so the thread is the id on the status bar,
    else the thread the pane's title names, as live._codex_pane finds it: a bar cut to a
    phone's width, or configured without `session-id`, shows no id.
    A shell can print a captured footer, so Codex must also be running in the pane; for a
    title, which outlives Codex, in front of it (_host_tool), as no other pane is walked."""
    ids = {s for s in codex_status_segments(text) if _UUID_RE.fullmatch(s)}
    one = len(ids) == 1
    if not (pane.pid and ("codex" in _programs(pane.pid) if one else _host_tool(pane) == "codex")):
        return None
    home = _home(pane, "codex")
    names, shown = _codex_index(home, _stamp(home / "session_index.jsonl"),
                                _stamp(home / "config.toml"))
    sid = ids.pop() if one else codex_thread(names, pane.title, shown, text)
    return (home, sid) if sid else None


def _codex_file(pane: Pane, text: str) -> Path | None:
    if not (found := codex_session(pane, text)):
        return None
    today = found[0] / "sessions" / time.strftime("%Y/%m/%d")
    return _codex_rollout(*found, _stamp(today))


def latest(rollout: Path, thread: str) -> Path:
    """Where a Codex thread goes on: resumed, it continues in a new rollout."""
    home = rollout.parents[4]
    today = home / "sessions" / time.strftime("%Y/%m/%d")
    return _codex_rollout(home, thread, _stamp(today)) or rollout


def _text(blocks) -> str | None:
    # Claude tags text blocks "text"; Codex has written both "Text" and "text".
    texts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") in ("text", "Text")
             and isinstance(b.get("text"), str)] if isinstance(blocks, list) else []
    return "\n\n".join(texts) or None


def _claude_registry(claude: Path) -> tuple:
    """Snapshot of `(name, (mtime_ns, size))` under `<claude>/sessions/*.json`, shared
    single-flight across all concurrent panes in the active watcher tick."""
    state = _tick_state.get()
    owner = False
    inflight: threading.Event | None = None
    if state is not None:
        with _TICK_LOCK:
            cached = state["registry"].get(claude)
            if cached is not None:
                return cached
            inflight = state["inflight"].get(claude)
            if inflight is None:
                inflight = threading.Event()
                state["inflight"][claude] = inflight
                owner = True
        if not owner and inflight is not None:
            inflight.wait()
            with _TICK_LOCK:
                cached = state["registry"].get(claude)
            if cached is not None:
                return cached
    try:
        items = []
        try:
            with os.scandir(claude / "sessions") as it:
                for entry in it:
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        st = entry.stat()
                        items.append((entry.name, (st.st_mtime_ns, st.st_size)))
                    except OSError:
                        items.append((entry.name, (0, 0)))
        except OSError:
            pass
        items.sort()
        reg = tuple(items)
        if state is not None:
            with _TICK_LOCK:
                state["registry"][claude] = reg
        return reg
    finally:
        if owner and state is not None and inflight is not None:
            with _TICK_LOCK:
                state["inflight"].pop(claude, None)
            inflight.set()


def claude_session(pane: Pane) -> dict | None:
    """The registration of the one Claude running under the pane (sessions/<pid>.json:
    pid, sessionId, cwd, status, ...) with its config dir as `home` and its transcript's
    path, None until written, as `transcript`; or None."""
    claude = _home(pane, "claude")
    registry = _claude_registry(claude)
    # Checked afresh: a process can exit (and its pid be reused) and the transcript
    # appear after its registration, all with the registry unchanged. With several still
    # running under the pane (one suspended behind another), which is on screen is unknown.
    live = [reg for pid, started, reg in _claude_sessions(claude, pane.pid, registry)
            if _started(pid) == started]
    if len(live) != 1:
        return None
    path = next((claude / "projects").glob(f"*/{live[0]['sessionId']}.jsonl"), None)
    return {**live[0], "home": str(claude), "transcript": path}


def _claude_file(pane: Pane) -> Path | None:
    state = _tick_state.get()
    key = (pane.id, pane.pid)
    if state is not None:
        with _TICK_LOCK:
            if key in state["claude"]:
                return state["claude"][key]
    found = (reg := claude_session(pane)) and reg["transcript"]
    if state is not None:
        with _TICK_LOCK:
            state["claude"][key] = found
    return found


def said_at(path: Path) -> float | None:
    """When the conversation last moved: the newest user or assistant entry in the
    transcript or its subagents' (a background agent writes only there). Every user entry
    counts, not only a person's: a coordinator's message or a task notification is the
    session in use too. Never a file's mtime, which moves without a message. None when any
    file's is unknown (a message longer than the tail read hides it), not the others' time."""
    files = [path, *path.with_suffix("").glob("subagents/*.jsonl")]
    times = [_said_at(f, _stamp(f)) for f in files]
    return None if None in times else max(times)


def _said_at(path: Path, stamp: tuple) -> float | None:
    return _tail_summary(path, stamp)[3]


def _path(pane: Pane, text: str) -> Path | None:
    return _claude_file(pane) or _codex_file(pane, text)


def _format_model(ran: str | None) -> str | None:
    if not ran or not ran.startswith("claude-"):
        return ran  # Codex shows its model's id as is
    # Claude Code shows claude-opus-5-5 (or a dated claude-haiku-4-5-20251001) as Opus 5.5.
    words: list[str] = []
    for part in ran.split("-")[1:]:
        if part.isdigit() and len(part) == 8:  # a release date, YYYYMMDD
            continue
        if part.isdigit() and words and words[-1][-1].isdigit():
            words[-1] += f".{part}"
        else:
            words.append(part.capitalize())
    return " ".join(words) or None


def pane_state(pane: Pane, text: str) -> tuple[str | None, bool | None, str | None, str | None]:
    """Resolve a pane's transcript once and return (reply, turn_live, turn, model).
    Preserves turn_live()'s independent Codex lookup even when a suspended Claude
    descendant is still registered in the same pane."""
    claude = _claude_file(pane)
    codex = _codex_file(pane, text)
    if claude:
        rep, trn, ran, _ = _tail_summary(claude, _stamp(claude))
        live = _follow(codex)[0] if codex else None
        return rep, live, trn, _format_model(ran)
    if not codex:
        return None, None, None, None
    rep, trn, _, _ = _tail_summary(codex, _stamp(codex))
    live, ran = _follow(codex)
    return rep, live, trn, _format_model(ran)


def last_reply(pane: Pane, text: str) -> str | None:
    """The agent's latest message in its current turn: a new user message clears it, so
    a reply from an earlier turn is never mistaken for what is on screen now."""
    path = _path(pane, text)
    return path and reply(path)


def reply(path: Path) -> str | None:
    """The same, of a transcript: the agent's closing message once it has finished."""
    return _reply(path, _stamp(path))


def told(path: Path) -> str:
    """What the agent told the user in all its turns, whole: links anywhere in one count."""
    return _told(path, _stamp(path))


@lru_cache(maxsize=1024)
def _told(path: Path, _stat: tuple) -> str:
    return "\n".join(said for who, said in turns(path, 50, sys.maxsize, reader=True)
                     if who == "assistant")


def turn(pane: Pane, text: str) -> str | None:
    """Where the agent's conversation stands: its transcript's last message or tool call.
    Only the conversation moving on changes it; bookkeeping (token counts, hook summaries),
    a restart, a resize or a new reading of the same screen leave it be."""
    path = _path(pane, text)
    return path and _turn(path, _stamp(path))


def _turn(path: Path, stamp: tuple) -> str | None:
    return _tail_summary(path, stamp)[1]


# rollout -> (file identity, bytes read, turn open, model)
_READS_LOCK = threading.Lock()
_reads: dict[Path, tuple[int, int, bool | None, str | None]] = {}


def _follow(path: Path) -> tuple[bool | None, str | None]:
    """Whether Codex's rollout has a turn open, and the model its latest turn_context
    names. Read incrementally, since one long turn writes megabytes, far past `_TAIL`."""
    try:
        with path.open("rb") as f:
            ino, size = (st := os.fstat(f.fileno())).st_ino, st.st_size
            with _READS_LOCK:
                seen, pos, live, model = _reads.get(path, (ino, 0, None, None))
            if seen != ino or size < pos:  # replaced (a session copied over it): start over
                pos, live, model = 0, None, None
            f.seek(pos)
            for line in f:  # one record at a time: a rollout can reach hundreds of MB
                if not line.endswith(b"\n"):
                    break  # still being written: read it whole next time
                pos += len(line)
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                event = e.get("payload") if isinstance(e, dict) else None
                if not isinstance(event, dict):
                    continue
                live = {"task_started": True, "task_complete": False,
                        "turn_aborted": False}.get(event.get("type"), live)
                if e.get("type") == "turn_context" and isinstance(event.get("model"), str):
                    model = event["model"] or model
    except OSError:
        return None, None
    with _READS_LOCK:
        _reads[path] = (ino, pos, live, model)
    return live, model


def turn_live(pane: Pane, text: str) -> bool | None:
    """Whether Codex's rollout has a turn open (True), closed (False), or cannot say
    (None): open from task_started to task_complete or turn_aborted. Codex hides its
    "Working" row while a message prints mid-turn, so the screen alone can show a live turn
    as over. Claude's transcript is not read for this: a turn it closes can leave background
    agents working, and whether the pane is busy is the model's read of the screen."""
    path = _codex_file(pane, text)
    return _follow(path)[0] if path else None


def model(pane: Pane, text: str) -> str | None:
    """The model the agent last ran, named as its status line names it. Exact where the
    screen's is a reading, and there when a narrow pane cuts the status line short."""
    claude, codex = _claude_file(pane), None
    ran = (_claude_model(claude, _stamp(claude)) if claude
           else _follow(codex)[1] if (codex := _codex_file(pane, text)) else None)
    return _format_model(ran)


def _claude_model(path: Path, stamp: tuple) -> str | None:
    """The latest assistant record's model, from the tail `_reply` reads too: a reply is
    rarely a megabyte from the end, and none read falls back to the screen."""
    return _tail_summary(path, stamp)[2]


def _reply(path: Path, stamp: tuple) -> str | None:
    return _tail_summary(path, stamp)[0]


_LAST_REPLY = last_reply
_TURN_LIVE = turn_live
_TURN = turn
_MODEL = model


def can_batch_pane() -> bool:
    """True when none of the individual transcript hooks have been patched."""
    return (
        last_reply is _LAST_REPLY
        and turn_live is _TURN_LIVE
        and turn is _TURN
        and model is _MODEL
    )


# Codex has written both {item_completed, item: {type: AgentMessage, content}} and the older
# flat {type: agent_message, message} event shapes.
_CODEX_WHO = {"AgentMessage": "assistant", "agent_message": "assistant",
              "UserMessage": "user", "user_message": "user"}


def _spoken(e: dict) -> tuple[str | None, object]:
    """Who said a Claude or Codex entry, and its content: "user" for a person, "assistant"
    for the agent, "message" for other text sent in. (None, None) for anything else."""
    if e.get("type") == "event_msg" and isinstance(event := e.get("payload"), dict):
        item = event["item"] if isinstance(event.get("item"), dict) else event
        itype = item.get("type")
        return (_CODEX_WHO.get(itype) if isinstance(itype, str) else None,
                item.get("content") or item.get("message"))
    if e.get("type") not in ("user", "assistant") or e.get("isSidechain"):
        return None, None
    msg = e.get("message")
    return ("assistant" if e["type"] == "assistant" else "user" if _typed(e) else "message",
            msg.get("content") if isinstance(msg, dict) else None)


def _words(content) -> str | None:
    return content if isinstance(content, str) else _text(content)


def _typed(e: dict) -> bool:
    """Whether a Claude user entry is a person's (or a headless run's) prompt, as in
    agent-history: reminders, task notifications and peers' messages are user-role too."""
    return (isinstance(e.get("origin"), dict) and e["origin"].get("kind") == "human") \
        or e.get("promptSource") == "sdk"


def turns(path: Path, n: int, chars: int = 2000, reader: bool = False,
          dated: bool = False) -> list[tuple]:
    """A Claude or Codex conversation's last `n` turns, oldest first, each as (who, text): "user"
    for a prompt a person typed, "message" for other text sent in (a peer's message, a
    task notification), "assistant" for the agent's words. Tool calls and results carry
    no text and drop out; one speaker's run of entries is one turn, its last `chars` kept.
    `reader` is the Old sessions reader's form: only the person and the agent, each tool
    call folded to one line of its name and first argument, read back past the usual tail
    (up to _READ_MAX, uncached) until `n` turns are found or the file begins. `dated` reads
    back the same way (a long tool result can bury the request), and keeps
    each message apart, as (who, text, its timestamp as written or None): one speaker's run
    can span hours, and a recap dates each statement by its own message."""
    stamp, tail, out = _stamp(path), _TAIL, None
    while True:
        try:
            more = _turns(_entries(path, stamp) if tail == _TAIL
                          else _entries.__wrapped__(path, stamp, tail), reader, merge=not dated)
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
            if out is None:
                raise
            more = None  # a damaged older record: keep what the shorter read found
        done = more is None or not (reader or dated) or len(more) >= n or \
            tail >= min(stamp[1], _READ_MAX)
        # a longer read finds no fewer, unless the file went (archived) between the reads
        out = out if more is None or (out and len(more) < len(out)) else more
        if done:
            return [(who, text[-chars:] if len(text) <= chars or not reader  # the reader says so
                     else _clip(text, chars) if who == "assistant" else "..." + text[-chars:],
                     *([at] if dated else [])) for who, text, at in out[-n:]]
        tail *= 8


def _clip(text: str, chars: int) -> str:
    """The reader's cut of a long agent turn, which it renders as Markdown: the last `chars`,
    from a line break near the start (else a word's), so no bold or list item begins mid-way,
    with the code span or fence the cut lands in opened again. It says so."""
    tail = text[-chars:]
    line = tail.find("\n")
    tail = tail[line + 1:] if 0 <= line < chars // 4 else (tail.split(None, 1) or [""])[-1]
    opened = _unclosed(text[:len(text) - len(tail)])
    if opened.endswith("`"):  # a span is one only if its paragraph closes it: else a literal
        rest = tail.split("\n\n")[0]
        opened *= opened in "".join(c if c == "`" else " " for c in rest).split()
    return "...\n" + opened + tail


def _unclosed(text: str) -> str:
    """The run that opened the code span or fence `text` ends inside (a fence's with its line
    break), else "", read as Markdown does. A fence is a line starting with three or more
    backticks or tildes (backticks: none after them on that line), closed by a line of only
    as many of the same. A span is closed by a backtick run as long and ends with its
    paragraph; a backslash keeps a backtick outside one literal."""
    fence = span = ""
    for line in text.splitlines():
        mark = line.strip()
        run = mark[:len(mark) - len(mark.lstrip(mark[0]))] if mark[:1] in ("`", "~") else ""
        if fence:
            if run == mark and run[:1] == fence[0] and len(run) >= len(fence):
                fence = ""
            continue
        if len(run) >= 3 and (run[0] == "~" or "`" not in mark[len(run):]):
            fence, span = run, ""
            continue
        if not mark:
            span = ""
        i = 0
        while (i := line.find("`", i)) >= 0:
            j = len(line) - len(line[i:].lstrip("`"))
            if not span and (i - len(line[:i].rstrip("\\"))) % 2:  # an escaped backtick is literal
                j = i + 1
            elif not span:
                span = line[i:j]
            elif span == line[i:j]:
                span = ""
            i = j
    return fence + "\n" * bool(fence) or span


def _turns(entries: tuple[dict, ...], reader: bool, merge: bool = True) -> list[list]:
    out: list[list[str]] = []
    for e in entries:
        who, content = _spoken(e)
        if not who or e.get("isMeta"):
            continue
        text = _words(content)
        if reader and isinstance(content, list):  # in order: a call between two texts stays there
            text = "\n\n".join(filter(None, (_text([x]) or _tool_line(x) for x in content)))
        if not text or (reader and who == "message"):
            continue
        if merge and out and out[-1][0] == who:
            out[-1][1] += "\n\n" + text
        else:
            out.append([who, text, e.get("timestamp")])  # Claude's and Codex's both carry one
    return out


def _tool_line(block) -> str | None:
    """A tool call as one line: its name and the first line of its first text argument."""
    if not isinstance(block, dict) or block.get("type") != "tool_use":
        return None
    args = block.get("input") if isinstance(block.get("input"), dict) else {}
    first = next((v.strip().splitlines()[0] for v in args.values()
                  if isinstance(v, str) and v.strip()), "")
    return f"> {block.get('name') or 'tool'} {first[:120]}".rstrip()
