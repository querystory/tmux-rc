"""What each Claude Code or Codex session spent, from the transcripts the CLIs keep: the share
of an account's plan usage each one drove. See docs/design/plan-usage.md, "Which sessions".
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

from .expunge import codex_names

# List $ per 1M tokens (input, output, cache read) by model family: a weight to compare work
# by, not a bill. A cache write costs 1.25x input, 2x when kept for an hour.
PRICE = {"opus": (4, 20, .2), "sonnet": (2, 10, .1), "haiku": (.1, .5, .01), "fable": (8, 40, .2),
         "gpt": (1.25, 10, .125)}


def cost(model: str, usage: dict) -> float:
    i, o, r = next((v for k, v in PRICE.items() if k in model), PRICE["opus"])

    def n(key: str, of: dict = usage) -> int:
        return of.get(key) or 0
    hour = n("ephemeral_1h_input_tokens", usage.get("cache_creation") or {})
    return (n("input_tokens") * i + n("output_tokens") * o + n("cache_read_input_tokens") * r
            + (n("cache_creation_input_tokens") * 1.25 + hour * .75) * i) / 1e6


def transcripts(config: str | Path) -> Iterator[tuple[Path, str]]:
    """(file, session id) under one Claude config dir, the sessions' own first: a helper's may
    start from its session's calls. A workflow's helpers sit in folders of their own."""
    root = Path(config, "projects")
    for f in root.glob("*/*.jsonl"):
        yield f, f.stem
    for f in root.glob("*/*/subagents/**/*.jsonl"):
        yield f, f.parts[len(root.parts) + 1]


def session_of(name: str) -> str:
    """The session a transcript's file name names: Claude's <id>.jsonl, or Codex's
    rollout-<start>-<thread>[_<segment>].jsonl."""
    return name.removesuffix(".jsonl").partition("_")[0][-36:]


def rollouts(config: str | Path) -> Iterator[tuple[Path, str]]:
    """(file, thread id) under one Codex home, archived threads' too."""
    for f in [*Path(config, "sessions").glob("*/*/*/rollout-*.jsonl"),
              *Path(config, "archived_sessions").glob("rollout-*.jsonl")]:
        yield f, session_of(f.name)


def records(f, needles: tuple[bytes, ...]) -> Iterator[dict]:
    """The records on the rest of this binary file's lines that hold a needle: parsing only
    those is most of the speed. A last line still being written is left unread, so f.tell()
    is then where the next read starts."""
    for line in f:
        whole = line.endswith(b"\n")
        if whole and not any(n in line for n in needles):
            continue
        try:
            record = json.loads(line)
        except ValueError:
            if whole:
                continue
            f.seek(-len(line), 1)
            return
        if isinstance(record, dict):
            yield record


def call(record: dict) -> tuple[str, float, float] | None:
    """(id, epoch seconds, dollars) of the Claude model call this record reports, or None. A
    call has one record per content block, all under its id: the last stands for it."""
    if record.get("type") != "assistant":
        return None
    try:
        m = record["message"]
        if not m["usage"]:
            return None
        return (m.get("id") or record["requestId"],
                datetime.fromisoformat(record["timestamp"]).timestamp(),
                cost(m.get("model") or "", m["usage"]))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def claude(record: dict, about: dict) -> tuple[str, float, float] | None:
    """A Claude transcript's call, noting its titles, where it ran and whether it ran headless
    (`claude -p` and the SDKs have an sdk-* entrypoint)."""
    if record.get("type") in ("custom-title", "ai-title"):
        about[record["type"]] = record.get("customTitle") or record.get("aiTitle")
    if c := call(record):
        about.setdefault("cwd", record.get("cwd"))
        about["headless"] = str(record.get("entrypoint", "")).startswith("sdk")
    return c


def codex(record: dict, about: dict) -> tuple[str, float, float] | None:
    """A Codex rollout's model call (a token_count event), noting from its first record where
    it ran, the thread that started it and whether `codex exec` ran it. A count repeated is
    the same call, skipped; one copied into a resumed thread's rollout keeps its id, the
    thread's running total."""
    p = record.get("payload")
    if not isinstance(p, dict):
        return None
    if record.get("type") == "session_meta":
        about.update(cwd=p.get("cwd"), parent=p.get("parent_thread_id"),
                     headless=p.get("originator") == "codex_exec" or p.get("source") == "exec",
                     thread=p.get("id"))
        return None
    try:
        info = p["info"]
        u, total = info["last_token_usage"], info["total_token_usage"]["total_tokens"]
        if total == about.get("total"):
            return None
        about["total"] = total
        cached = u.get("cached_input_tokens") or 0
        usage = {"input_tokens": (u.get("input_tokens") or 0) - cached,
                 "cache_read_input_tokens": cached, "output_tokens": u.get("output_tokens")}
        return (f"{about.get('thread')}:{total}",
                datetime.fromisoformat(record["timestamp"]).timestamp(), cost("gpt", usage))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


# By provider: its sessions' files, the needles a line worth parsing holds, and its reader.
SOURCES = {"claude": (transcripts, (b'"usage"', b'-title"'), claude),
           "codex": (rollouts, (b'"session_meta"', b'"token_count"'), codex)}


def bucket(span: int) -> int:
    """A round step (ms) cutting this span into at most 75 bars a phone can tell apart: a
    round number of minutes, else whole days, so no range asked for can outgrow the bars."""
    return 60_000 * next((m for m in (1, 2, 5, 10, 15, 30, 60, 180, 360, 720)
                          if span <= m * 75 * 60_000), 1440 * -(-span // (1440 * 75 * 60_000)))


class Spend:
    """Every transcript asked about, kept as its calls, so a later look reads only what was
    appended since."""

    def __init__(self):
        self._files: dict[Path, tuple[int, int, dict, dict]] = {}
        self._lock = threading.Lock()  # a second viewer waits for the first one's cold read

    def _read(self, path: Path, needles: tuple[bytes, ...], read) -> tuple[dict, dict]:
        """Its calls, id -> (epoch seconds, dollars), and what `read` noted about it."""
        stat = path.stat()
        inode, at, calls, about = self._files.get(path, (0, 0, {}, {}))
        if inode != stat.st_ino or stat.st_size < at:  # new, replaced or cut short
            at, calls, about = 0, {}, {}
        if stat.st_size > at:
            with path.open("rb") as f:
                f.seek(at)
                for r in records(f, needles):
                    if c := read(r, about):
                        calls[c[0]] = c[1:]
                at = f.tell()
        self._files[path] = stat.st_ino, at, calls, about
        return calls, about

    def report(self, provider: str, dirs: list[str], since: int, until: int) -> dict:
        """The sessions that spent on the account signed in at `dirs` from `since` to `until`
        (epoch ms), the biggest first. A helper counts for the session that started it, and
        what ran with nobody at it (headless) for the folder it ran in, as one row."""
        listing, needles, read = SOURCES[provider]
        names = {k: v for d in dirs for k, v in codex_names(Path(d)).items()
                 if provider == "codex"}
        step = bucket(until - since)
        start = since - since % step  # on round times, so the bars stand still as now moves on
        rows, first = {}, {}
        with self._lock:
            self._files = {p: v for p, v in self._files.items() if p.exists()}  # deleted, moved
            listed = [t for d in dirs for t in listing(d)]
            own = {sid: path for path, sid in listed if session_of(path.name) == sid}

            def about(sid: str) -> dict:
                """What a session's own transcript says, read even if idle since before."""
                try:
                    return self._read(own[sid], needles, read)[1]
                except (KeyError, OSError):  # not here, or deleted since it was listed
                    return {}
            def recent(path: Path) -> bool:
                try:
                    return path.stat().st_mtime * 1000 >= since
                except OSError:
                    return False
            active = {sid for path, sid in listed if recent(path)}
            for path, sid in listed:
                if sid not in active:  # idle since before; an active one's older files still
                    continue           # hold the first of any call a resumed copy repeats
                try:
                    calls, info = self._read(path, needles, read)
                except OSError:
                    continue
                run, walked = sid, {sid}
                while (up := about(run).get("parent")) and up not in walked:  # a helper's top
                    walked.add(run := up)
                top = {**info, **about(run)}  # a helper is its run's, wherever it ran
                cwd, headless = top.get("cwd"), bool(top.get("headless"))
                key = f"cwd:{cwd}" if headless else run
                row = rows.setdefault(key, {
                    "id": key, "cwd": cwd, "runs": set(), "headless": headless, "total": 0.0,
                    "title": None if headless else names.get(run) or top.get("custom-title")
                    or top.get("ai-title"), "buckets": [0.0] * -(-(until - start) // step)})
                for k, (at, usd) in calls.items():
                    if k not in first or at < first[k][0]:  # a call in several files: its first
                        first[k] = at, usd, row, run
            for at, usd, row, run in first.values():
                if since <= at * 1000 < until:
                    row["total"] += usd
                    row["buckets"][int(at * 1000 - start) // step] += usd
                    row["runs"].add(run)
        sessions = sorted(({**r, "runs": len(r["runs"])} for r in rows.values() if r["total"]),
                          key=lambda r: -r["total"])
        return {"bucket_ms": step, "start": start, "sessions": sessions,
                "total": sum(r["total"] for r in sessions)}
