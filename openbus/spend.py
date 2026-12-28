"""What each Claude Code or Codex session spent, from the transcripts the CLIs keep: the share
of an account's plan usage each one drove. See docs/design/plan-usage.md, "Which sessions".
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import suppress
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
                     headless=p.get("originator") == "codex_exec", thread=p.get("id"))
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
        rows, seen, fresh, got = {}, set(), {}, []
        with self._lock:
            self._files = {p: v for p, v in self._files.items() if p.exists()}  # deleted, moved
            listed = [t for d in dirs for t in listing(d)]
            for path, sid in listed:
                with suppress(OSError):  # deleted since it was listed; so too below
                    if path.stat().st_mtime * 1000 >= since:
                        fresh[path] = sid
            active = set(fresh.values())
            for path, sid in listed:
                if path not in fresh and (path.stem != sid or sid not in active):
                    continue  # an idle Claude session's own is read only for its title
                with suppress(OSError):
                    got.append((sid, *self._read(path, needles, read)))
            up = {a.get("thread"): a.get("parent") for _, _, a in got}
            where = {sid: path for path, sid in listed}
            for sid, calls, about in got:
                run, walked = about.get("parent") or sid, {sid}
                while about.get("parent") and run not in walked:  # a helper's helper: its top's
                    walked.add(run)
                    if run not in up and run in where:  # a helper idle since before the range
                        with suppress(OSError):
                            up[run] = self._read(where[run], needles, read)[1].get("parent")
                    run = up.get(run) or run
                cwd, headless = about.get("cwd"), bool(about.get("headless"))
                key = f"cwd:{cwd}" if headless else run
                row = rows.setdefault(key, {"id": key, "title": None, "cwd": cwd, "runs": set(),
                                            "headless": headless, "total": 0.0,
                                            "buckets": [0.0] * -(-(until - start) // step)})
                row["title"] = (row["title"] or names.get(key) or about.get("custom-title")
                                or about.get("ai-title"))
                for k, (at, usd) in calls.items():
                    if k not in seen and since <= at * 1000 < until:
                        row["total"] += usd
                        row["buckets"][int(at * 1000 - start) // step] += usd
                        row["runs"].add(run)  # a helper is its run's
                    seen.add(k)
        sessions = sorted(({**r, "runs": len(r["runs"])} for r in rows.values() if r["total"]),
                          key=lambda r: -r["total"])
        return {"bucket_ms": step, "start": start, "sessions": sessions,
                "total": sum(r["total"] for r in sessions)}
