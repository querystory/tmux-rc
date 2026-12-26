"""The last message a Claude or Codex agent wrote, read from its own transcript.

The screen is a lossy rendering of that message: long lines wrap, the top scrolls away,
and a model asked to copy a 40-line script off it reflows it rather than quoting it. The
transcript has the exact text, so code the agent hands the user is lifted from here.
Anything unreadable answers None and the caller falls back to the screen.

The watcher asks on every tick, so a transcript written after the screen settled still
re-parses the card. Each lookup is therefore cached on the stat of what it read, and an
unchanged tick costs a few stat calls."""

import contextlib
import contextvars
import hashlib
import json
import os
import re
import string
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from . import plan_usage, tmux
from .classify import _QUALIFIED_PR_RE, _host_tool, _programs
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


def _home(pane: Pane, tool: str) -> Path:
    """The config dir the pane's agent reads: CLAUDE_CONFIG_DIR / CODEX_HOME, else under
    HOME, from the agent's own environment (an inline override sets it only there)."""
    return plan_usage.home(tool, plan_usage.pane_env(pane.pid, tool) if pane.pid else {})


def _stamp(path: Path | os.DirEntry) -> tuple[int, int]:
    try:
        st = path.stat()
    except OSError:
        return 0, 0
    return st.st_mtime_ns, st.st_size


UNREADABLE = "unreadable"  # a transcript line that isn't a JSON object


# A pane's reply, turn and model each read the same tail as its file stands: one decode.
def _entries(path: Path, _stat: tuple, tail: int = _TAIL) -> tuple[dict, ...]:
    try:
        return _cached_entries(path, _stat, tail)
    except OSError:  # never cached: the next look reads again
        return ()


@lru_cache(maxsize=8)
def _cached_entries(path: Path, _stat: tuple, tail: int = _TAIL) -> tuple[dict, ...]:
    return _read_entries(path, tail)


def _uncached_entries(path: Path, _stat: tuple, tail: int = _TAIL) -> tuple[dict, ...]:
    try:
        return _read_entries(path, tail)
    except OSError:
        return ()


_entries.__wrapped__ = _uncached_entries  # a read past the cache (turns' longer one)
_entries.cache_clear = _cached_entries.cache_clear


def _read_entries(path: Path, tail: int = _TAIL) -> tuple[dict, ...]:
    """The records in the file's last `tail` bytes; OSError when it can't be read."""
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - tail))
        lines = f.read().splitlines()[size > tail:]  # a cut-short first line goes
    entries = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            e = None
        # A line that isn't a record keeps its place: it may be the newest message (_said_at).
        entries.append(e if isinstance(e, dict) else {"type": UNREADABLE})
    return tuple(entries)


def _started(pid: int) -> str | None:
    """When `pid` started (stat field 22): with the pid, a process's identity."""
    fields = tmux.proc_read(pid, "stat").rsplit(")", 1)[-1].split()
    return fields[19] if len(fields) > 19 else None


@lru_cache(maxsize=4096)  # more than an account leaves behind: a look goes through them all
def _registration_cached(path: str, _stat: tuple) -> tuple[dict, int] | None:
    """Claude registers each running process in sessions/<pid>.json: decoded registration and
    its pid. Ancestry is never cached here, so a transient /proc read failure recovers on the
    next scan without waiting for the file to change."""
    try:  # OSError escapes so transient read failures retry; malformed bytes/JSON cache None
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        pid, sid = int(data["pid"]), str(data["sessionId"])
        return (data, pid) if _UUID_RE.fullmatch(sid) else None
    except (ValueError, KeyError, TypeError):
        return None


def _registration(path: str, stat: tuple) -> tuple[dict, int] | None:
    try:
        return _registration_cached(path, stat)
    except OSError:
        return None


_transcripts: dict[tuple[Path, str], Path] = {}  # (config dir, session) -> where it was found
_transcripts_lock = threading.Lock()


def _claude_transcript(claude: Path, sid: str) -> Path | None:
    """The session's transcript, looked for in every project's folder only until found."""
    with _transcripts_lock:
        path = _transcripts.get((claude, sid))
    try:
        exists = path is not None and path.exists()
    except OSError:
        exists = False
    if not exists:
        path = next((claude / "projects").glob(f"*/{sid}.jsonl"), None)
        with _transcripts_lock:
            _transcripts.pop((claude, sid), None)
            if path:
                if len(_transcripts) >= 1024:  # long over: those still asked about come back
                    _transcripts.clear()
                _transcripts[claude, sid] = path
    return path


def _iter_registrations(claude: Path):
    with contextlib.suppress(OSError), os.scandir(claude / "sessions") as files:
        for f in files:
            if f.name.endswith(".json") and (found := _registration(f.path, _stamp(f))):
                yield found


def _scan_sessions(claude: Path) -> dict[int, tuple[tuple[dict, int], ...]]:
    """Index every live Claude registration under `claude/sessions` by each ancestor pid."""
    by_ancestor: dict[int, list[tuple[dict, int]]] = {}
    for reg, pid in _iter_registrations(claude):
        if _started(pid) != str(reg.get("procStart")):
            continue
        for ancestor in set(tmux.ancestors(pid)):
            by_ancestor.setdefault(ancestor, []).append((reg, pid))
    return {k: tuple(v) for k, v in by_ancestor.items()}


class _ScanScope:
    """One tick's shared snapshot of each Claude config dir's sessions/ index."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_dir: dict[Path, dict[int, tuple[tuple[dict, int], ...]]] = {}
        self._inflight: dict[Path, threading.Event] = {}

    def get(self, claude: Path) -> dict[int, tuple[tuple[dict, int], ...]]:
        while True:
            with self._lock:
                if (cached := self._by_dir.get(claude)) is not None:
                    return cached
                wait = self._inflight.get(claude)
                if wait is None:
                    wait = self._inflight[claude] = threading.Event()
                    break
            wait.wait()
        index: dict[int, tuple[tuple[dict, int], ...]] | None = None
        try:
            index = _scan_sessions(claude)
            return index
        finally:
            with self._lock:
                if index is not None:
                    self._by_dir[claude] = index
                self._inflight.pop(claude, None)
            wait.set()


_scan_scope: contextvars.ContextVar[_ScanScope | None] = contextvars.ContextVar(
    "transcript_scan_scope", default=None)


@contextlib.contextmanager
def session_scan():
    """Share each Claude config dir's sessions/ scan across every pane in one watcher tick."""
    token = _scan_scope.set(_ScanScope())
    try:
        yield
    finally:
        _scan_scope.reset(token)


def _rollout_thread(name: str) -> str | None:
    """Thread id from `rollout-<start>-<id>[_<segment>].jsonl`, or None."""
    if not (name.startswith("rollout-") and name.endswith(".jsonl")):
        return None
    stem = name[8:-6].partition("_")[0]
    if len(stem) > 20 and stem[10] == "T" and stem[19] == "-":
        return stem[20:]
    if len(stem) > 37 and stem[-37] == "-" and _UUID_RE.fullmatch(stem[-36:]):
        return stem[-36:]
    return (stem.rsplit("-", 1)[1] or None) if "-" in stem else None


_HISTORY_REFRESH_S = 60.0  # re-stat historical day folders at most once a minute for imports


def _subdirs(path: str | Path) -> list[os.DirEntry]:
    dirs: list[os.DirEntry] = []
    try:
        with os.scandir(path) as entries:
            for e in entries:
                try:
                    if e.is_dir():
                        dirs.append(e)
                except OSError:
                    continue
    except OSError:
        return []
    return dirs


def _day_dirs(sessions: Path) -> list[tuple[Path, tuple[int, int]]]:
    return [(Path(d.path), st)
            for y in _subdirs(sessions) for m in _subdirs(y.path) for d in _subdirs(m.path)
            if (st := _stamp(d)) != (0, 0)]


def _scan_day(day: Path, by_thread: dict[str, Path]) -> bool:
    ok = True
    try:
        with os.scandir(day) as entries:
            for e in entries:
                if not (tid := _rollout_thread(e.name)):
                    continue
                try:
                    if e.is_file(follow_symlinks=True):
                        path = Path(e.path)
                        prev = by_thread.get(tid)
                        if prev is None or path > prev:
                            by_thread[tid] = path
                    elif e.is_symlink():
                        ok = False
                except OSError:
                    ok = False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return ok


class _RolloutIndex:
    """Per-CODEX_HOME index of thread -> latest rollout Path, refreshed incrementally from
    today's folder so a new session never rescans historical dates."""

    def __init__(self, home: Path) -> None:
        self.sessions = home / "sessions"
        self.lock = threading.Lock()
        self.by_thread: dict[str, Path] = {}
        self.dir_stamps: dict[Path, tuple[int, int]] = {}
        self.missing: set[str] = set()
        self.today_rel = ""
        self.today_stamp = (0, 0)
        self.history_checked = 0.0
        self.initialized = False

    def _rebuild(self, today_rel: str) -> None:
        by_thread: dict[str, Path] = {}
        dir_stamps: dict[Path, tuple[int, int]] = {}
        today_dir = self.sessions / today_rel
        today_stamp = (0, 0)
        for day, stamp in _day_dirs(self.sessions):
            if day == today_dir:
                today_stamp = stamp
            if _scan_day(day, by_thread):
                dir_stamps[day] = stamp
        self.by_thread = by_thread
        self.dir_stamps = dir_stamps
        self.missing.clear()
        self.today_rel = today_rel
        self.today_stamp = today_stamp
        self.history_checked = time.monotonic()
        self.initialized = True

    def _refresh_today(self, today_rel: str) -> None:
        if today_rel != self.today_rel:
            if self.today_rel:
                prev_dir = self.sessions / self.today_rel
                prev_stamp = _stamp(prev_dir)
                if prev_stamp != self.today_stamp:
                    if prev_stamp == (0, 0) or _scan_day(prev_dir, self.by_thread):
                        self.dir_stamps[prev_dir] = prev_stamp
                    else:
                        self.dir_stamps.pop(prev_dir, None)
            self.today_rel = today_rel
            self.today_stamp = self.dir_stamps.get(self.sessions / today_rel, (0, 0))
        today_dir = self.sessions / today_rel
        stamp = _stamp(today_dir)
        if stamp != self.today_stamp:
            self.today_stamp = stamp
            if stamp == (0, 0) or _scan_day(today_dir, self.by_thread):
                self.dir_stamps[today_dir] = stamp
            else:
                self.dir_stamps.pop(today_dir, None)

    def _refresh_changed(self, today_dir: Path, *, force_today: bool = False) -> None:
        for day, stamp in _day_dirs(self.sessions):
            if (force_today and day == today_dir) or stamp != self.dir_stamps.get(day):
                if day == today_dir:
                    self.today_stamp = stamp
                if _scan_day(day, self.by_thread):
                    self.dir_stamps[day] = stamp
                else:
                    self.dir_stamps.pop(day, None)
        self.history_checked = time.monotonic()

    def get(self, thread: str) -> Path | None:
        today_rel = time.strftime("%Y/%m/%d")
        today_dir = self.sessions / today_rel
        with self.lock:
            if not self.initialized:
                self._rebuild(today_rel)
                checked_all = True
            else:
                self._refresh_today(today_rel)
                checked_all = False
                if time.monotonic() - self.history_checked >= _HISTORY_REFRESH_S:
                    want_today = thread not in self.by_thread and thread not in self.missing
                    self._refresh_changed(today_dir, force_today=want_today)
                    checked_all = True
            path = self.by_thread.get(thread)
            if path is None and thread not in self.missing and not checked_all:
                self._refresh_changed(today_dir, force_today=True)
                path = self.by_thread.get(thread)
            if path is not None:
                self.missing.discard(thread)
            else:
                if len(self.missing) >= 1024:
                    self.missing.clear()
                self.missing.add(thread)
        if path is not None:
            try:
                exists = path.exists()
            except OSError:
                return None
            if not exists:
                with self.lock:
                    if self.by_thread.get(thread) == path:
                        self._rebuild(time.strftime("%Y/%m/%d"))
                        path = self.by_thread.get(thread)
                        if path is None:
                            self.missing.add(thread)
                    else:
                        path = self.by_thread.get(thread)
        return path


_rollouts_lock = threading.Lock()
_rollouts: OrderedDict[Path, _RolloutIndex] = OrderedDict()


def _codex_rollout(home: Path, thread: str) -> Path | None:
    # A resumed thread continues in rollout-<start>-<id>_<segment>.jsonl, created in
    # today's folder; names sort by date then start time, so the greatest is current.
    with _rollouts_lock:
        index = _rollouts.get(home)
        if index is None:
            if len(_rollouts) >= 64:
                _rollouts.popitem(last=False)
            index = _rollouts[home] = _RolloutIndex(home)
        else:
            _rollouts.move_to_end(home)
    return index.get(thread)


def _clear_codex_rollouts() -> None:
    with _rollouts_lock:
        _rollouts.clear()


_codex_rollout.cache_clear = _clear_codex_rollouts


@lru_cache(maxsize=16)
def _codex_index(home: Path, _names: tuple, _config: tuple) -> tuple[dict, list]:
    """Codex's thread names and status line items under `home`, read again only when
    session_index.jsonl or config.toml changes."""
    return codex_names(home), codex_status_line(home)


def _shown(pane: Pane) -> Pane:
    """The pane whose agent `pane` shows. Itself, unless it runs a tmux client attached to
    this server (a viewer, as `scientists attach` is): then the pane that client shows,
    whose agent's transcript is the one on screen. Without this a viewer's turn falls back
    to the screen, which a nested status bar's clock changes every minute."""
    if not pane.pid:
        return pane
    clients = [p for p in tmux.processes(pane.pid)
               if tmux.proc_read(p, "comm").strip() == "tmux: client"]
    if not clients:
        return pane
    try:
        shows = dict(row.split("\t") for row in tmux.run(
            "list-clients", "-F", "#{client_pid}\t#{pane_pid}").splitlines())
    except (OSError, ValueError, subprocess.SubprocessError):  # tmux gone or slow: no viewer
        return pane
    shown = next((shows[c] for c in clients if c in shows), None)
    return replace(pane, pid=shown) if shown else pane


def codex_session(pane: Pane, text: str) -> tuple[Path, str] | None:
    """The Codex thread the pane shows, with its config dir, or None. Codex's app-server,
    not the pane's process, holds the rollout, so the thread is the id on the status bar,
    else the thread the pane's title names, as live._codex_pane finds it: a bar cut to a
    phone's width, or configured without `session-id`, shows no id.
    A shell can print a captured footer, so Codex must also be running in the pane; for a
    title, which outlives Codex, in front of it (_host_tool), as no other pane is walked."""
    pane = _shown(pane)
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
    return _codex_rollout(*found)


def latest(rollout: Path, thread: str) -> Path:
    """Where a Codex thread goes on: resumed, it continues in a new rollout."""
    return _codex_rollout(rollout.parents[4], thread) or rollout


# (transcript, number) -> (file identity, bytes read, how they name it)
_named: dict[tuple[Path, int], tuple[int, int, frozenset[str]]] = {}
_named_lock = threading.Lock()  # panes are read in parallel; never held while reading a file
_WORD = frozenset((string.ascii_letters + string.digits + "_-").encode())
_HEX = frozenset(string.hexdigits.encode())


def mentions(pane: Pane, session: str, number: int, repo: str) -> bool | None:
    """Whether the conversation of `session`, a Claude or Codex one, names `repo`'s PR `number`
    anywhere in it, a Claude subagent's included (a background agent writes only there): with
    that repository, or as a bare number no other repository is written with (a "#4" beside
    another repo's PR 4 link is that one's). None when no transcript of it can be read. An
    agent's status line is never written there, so a number only that shows is nowhere in it."""
    claude = _home(pane, "claude") / "projects"
    codex, rollout = _home(pane, "codex"), f"rollout-*-{session}*.jsonl"
    files = [*claude.glob(f"*/{session}.jsonl"), *claude.glob(f"*/{session}/subagents/**/*.jsonl"),
             *(codex / "sessions").glob(f"*/*/*/{rollout}"),
             *(codex / "archived_sessions").glob(rollout)]
    read = [_names(path, number) for path in files]
    names = set().union(*filter(None, read))
    if repo.lower() in names or names == {""}:
        return True
    return False if names or (files and None not in read) else None


def _names(path: Path, number: int) -> frozenset[str] | None:
    """How the file names `number`: "" for standing alone, and each repository it is written
    with (a PR link, "owner/name#N"). Each byte is read once: the next look starts where this
    one ended."""
    try:
        with path.open("rb") as f:
            ino, size = (st := os.fstat(f.fileno())).st_ino, st.st_size
            seen, pos, names = _named.get((path, number), (ino, 0, frozenset()))
            if seen != ino or size < pos:  # replaced (a session copied over it): start over
                pos, names = 0, frozenset()
            f.seek(pos)
            while chunk := f.read(1 << 24) + f.readline():
                whole = chunk[:chunk.rfind(b"\n") + 1]  # the last line may still be being written
                if _alone(whole, str(number).encode()):
                    text = whole.decode(errors="replace").replace("\\n", "\n")
                    names |= {"", *(m[2].lower() for m in _QUALIFIED_PR_RE.finditer(text)
                                    if int(m[3]) == number)}
                pos += len(whole)
                if whole != chunk:
                    break
    except OSError:
        return None
    with _named_lock:
        _named.pop((path, number), None)  # to the end: the one looked for longest ago goes first
        if len(_named) >= 1024:
            del _named[next(iter(_named))]
        _named[path, number] = ino, pos, names
    return names


def _alone(data: bytes, number: bytes) -> bool:
    """Whether the number stands by itself in these JSON lines: not part of a longer one, an
    id, a hash, a date or a time, nor the value of a field (a token count)."""
    at = data.find(number)
    while at >= 0:
        end = at + len(number)
        before, after = data[max(0, at - 6):at], data[end:end + 2]
        # A line break or a character such as a curly quote, written as a JSON escape.
        escaped = (before[-2:] in (b"\\n", b"\\t", b"\\r")
                   or (before[:2] == b"\\u" and all(c in _HEX for c in before[2:])
                       and len(before) == 6))
        if not ((after[:1] and after[0] in _WORD)
                or (after[:1] in (b".", b":") and after[1:].isdigit())
                or (before and before[-1] in _WORD and not escaped)
                or (before[-1:] in (b".", b":") and before[-2:-1].isdigit())
                or ((field := before.rstrip(b" ")).endswith(b'":') and field[-3:-2] != b"\\")):
            return True
        at = data.find(number, at + 1)
    return False


def _text(blocks) -> str | None:
    # Claude tags text blocks "text"; Codex has written both "Text" and "text".
    texts = [b["text"] for b in blocks if isinstance(b, dict) and b.get("type") in ("text", "Text")
             and isinstance(b.get("text"), str)] if isinstance(blocks, list) else []
    return "\n\n".join(texts) or None


def claude_session(pane: Pane) -> dict | None:
    """The registration of the one Claude running under the pane (sessions/<pid>.json:
    pid, sessionId, cwd, status, ...) with its config dir as `home` and its transcript's
    path, None until written, as `transcript`; or None."""
    pane = _shown(pane)
    if not pane.pid:
        return None
    try:
        under = int(pane.pid)
    except ValueError:
        return None
    claude = _home(pane, "claude")
    # Checked afresh: a crashed process leaves its file behind and its pid gets reused, and
    # its launcher may have exited since the tick's scan. With several still running under
    # the pane (one suspended behind another), which is on screen is unknown.
    scope = _scan_scope.get()
    candidates = (scope.get(claude).get(under, ()) if scope is not None
                  else _iter_registrations(claude))
    live = [reg for reg, pid in candidates
            if _started(pid) == str(reg.get("procStart"))
            and under in tmux.ancestors(pid)]
    if len(live) != 1:
        return None
    path = _claude_transcript(claude, live[0]["sessionId"])
    return {**live[0], "home": str(claude), "transcript": path}


def _claude_file(pane: Pane) -> Path | None:
    return (reg := claude_session(pane)) and reg["transcript"]


def said_at(path: Path) -> float | None:
    """When the conversation last moved: the newest user or assistant entry in the
    transcript or its subagents' (a background agent writes only there). Every user entry
    counts, not only a person's: a coordinator's message or a task notification is the
    session in use too. Never a file's mtime, which moves without a message. None when any
    file's is unknown (a message longer than the tail read hides it), not the others' time."""
    files = [path, *path.with_suffix("").glob("subagents/*.jsonl")]
    times = [_said_at(f, _stamp(f)) for f in files]
    return None if None in times else max(times)


# path -> (its stamp, its newest message's time or None): every file said_at has read, kept
# until it changes, the least recently asked dropped past _SAID_KEPT. A fleet's sessions
# hold thousands of subagent transcripts, more than an LRU of 1,024 held, so each pass
# decoded them all again; a stamp is a stat.
_said: OrderedDict[str, tuple[tuple, float | None]] = OrderedDict()
_said_lock = threading.Lock()
_SAID_KEPT = 50_000


def _said_at(path: Path, stamp: tuple) -> float | None:
    key = str(path)
    with _said_lock:
        if (hit := _said.get(key)) is not None and hit[0] == stamp:
            _said.move_to_end(key)
            return hit[1]
    try:  # the shared reader, which keeps a read but never a failure
        entries = _cached_entries(path, stamp, _TAIL)  # the same key as _entries uses
    except OSError:  # can't be read now: tried again next time, never kept
        return None
    said = _newest_said(entries)
    with _said_lock:  # a record too big to read stays unknown until the file changes
        _said[key] = stamp, said
        _said.move_to_end(key)
        while len(_said) > _SAID_KEPT:
            _said.popitem(last=False)
    return said


def _newest_said(entries: tuple[dict, ...]) -> float | None:
    for e in reversed(entries):
        if e.get("type") == UNREADABLE:
            return None  # maybe a message, its time unknown: never an older one's
        if e.get("type") in ("user", "assistant", "response_item"):  # the last is Codex's
            try:
                return datetime.fromisoformat(e["timestamp"]).timestamp()
            except (KeyError, TypeError, ValueError):
                return None  # the newest message's time unknown: never an older one's
    return None


def spoke_at(pane: Pane) -> float | None:
    """said_at of the conversation in the pane now."""
    path = _path(pane, tmux.capture_pane(pane.id, 1))
    return path and said_at(path)


def _path(pane: Pane, text: str) -> Path | None:
    return _claude_file(pane) or _codex_file(pane, text)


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


def earlier_replies(pane: Pane, text: str) -> tuple[str, ...]:
    """The few messages before last_reply in the same turn: a draft is still on screen when
    a background agent's notice has had the agent say one thing more."""
    path = _path(pane, text)
    return _replies(path, _stamp(path))[:-1] if path else ()


def turn(pane: Pane, text: str) -> str | None:
    """Where the agent's conversation stands: its transcript's last message or tool call.
    Only the conversation moving on changes it; bookkeeping (token counts, hook summaries),
    a restart, a resize or a new reading of the same screen leave it be."""
    path = _path(pane, text)
    return path and _turn(path, _stamp(path))


@lru_cache(maxsize=256)
def _turn(path: Path, _stat: tuple) -> str | None:
    said = [e for e in _entries(path, _stat) if e.get("type") in _SAID and not e.get("isSidechain")
            and not (isinstance(p := e.get("payload"), dict) and p.get("type") == "token_count")]
    last = json.dumps(said[-1], sort_keys=True).encode() if said else None
    return last and f"{path.name}:{hashlib.sha256(last).hexdigest()}"


# rollout -> (file identity, bytes read, turn open, model)
_reads: dict[Path, tuple[int, int, bool | None, str | None]] = {}


def _follow(path: Path) -> tuple[bool | None, str | None]:
    """Whether Codex's rollout has a turn open, and the model its latest turn_context
    names. Read incrementally, since one long turn writes megabytes, far past `_TAIL`."""
    try:
        with path.open("rb") as f:
            ino, size = (st := os.fstat(f.fileno())).st_ino, st.st_size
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


def model(pane: Pane, text: str) -> str | None:
    """The model the agent last ran, named as its status line names it. Exact where the
    screen's is a reading, and there when a narrow pane cuts the status line short."""
    claude, codex = _claude_file(pane), None
    ran = (_claude_model(claude, _stamp(claude)) if claude
           else _follow(codex)[1] if (codex := _codex_file(pane, text)) else None)
    return _format_model(ran)


class PaneTranscript(NamedTuple):
    reply: str | None
    turn_live: bool | None
    turn: str | None
    model: str | None


_READERS = (last_reply, turn_live, turn, model)


def read_pane(pane: Pane, text: str) -> PaneTranscript:
    """Resolve the pane's transcript once and read its reply, live turn, turn token and
    model together (Watcher._read_pane asks for all four on every tick)."""
    if (last_reply, turn_live, turn, model) != _READERS:
        return PaneTranscript(last_reply(pane, text), turn_live(pane, text),
                              turn(pane, text), model(pane, text))
    claude = _claude_file(pane)
    codex = _codex_file(pane, text)
    if claude:
        stamp = _stamp(claude)
        return PaneTranscript(_reply(claude, stamp), _follow(codex)[0] if codex else None,
                              _turn(claude, stamp), _format_model(_claude_model(claude, stamp)))
    if not codex:
        return PaneTranscript(None, None, None, None)
    stamp = _stamp(codex)
    live, ran = _follow(codex)
    return PaneTranscript(_reply(codex, stamp), live, _turn(codex, stamp), _format_model(ran))


@lru_cache(maxsize=256)
def _claude_model(path: Path, _stat: tuple) -> str | None:
    """The latest assistant record's model, from the tail `_reply` reads too: a reply is
    rarely a megabyte from the end, and none read falls back to the screen."""
    for e in reversed(_entries(path, _stat)):
        msg = e.get("message")
        ran = msg.get("model") if isinstance(msg, dict) else None
        # Claude stamps messages it wrote itself (an interrupt, an API error)
        # "<synthetic>": no model ran them. A subagent's model is not the pane's.
        if (e.get("type") == "assistant" and not e.get("isSidechain")
                and isinstance(ran, str) and ran and not ran.startswith("<")):
            return ran
    return None


def _reply(path: Path, _stat: tuple) -> str | None:
    return (_replies(path, _stat) or (None,))[-1]


@lru_cache(maxsize=256)
def _replies(path: Path, _stat: tuple) -> tuple[str, ...]:
    """The agent's latest few messages since the user's last one, oldest first."""
    said: list[str] = []
    for e in _entries(path, _stat):
        who, content = _spoken(e)
        if who == "assistant":
            said += filter(None, [_words(content)])
        elif who == "user":
            said = []
    return tuple(said[-5:])  # all a caller reads, and each revision of the file is cached


# Codex has written both {item_completed, item: {type: AgentMessage, content}} and the older
# flat {type: agent_message, message} event shapes.
_CODEX_WHO = {"AgentMessage": "assistant", "agent_message": "assistant",
              "UserMessage": "user", "user_message": "user"}


def _spoken(e: dict) -> tuple[str | None, object]:
    """Who said a Claude or Codex entry, and its content: "user" for a person, "assistant"
    for the agent, "message" for other text sent in. (None, None) for anything else."""
    if e.get("type") == "event_msg" and isinstance(event := e.get("payload"), dict):
        item = event["item"] if isinstance(event.get("item"), dict) else event
        return _CODEX_WHO.get(item.get("type")), item.get("content") or item.get("message")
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
