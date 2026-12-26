"""What each Claude Code session spent, from the transcripts Claude Code keeps: the share of
an account's plan usage each one drove. See docs/design/plan-usage.md, "Which sessions".
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path

# List $ per 1M tokens (input, output, cache read) by model family: a weight to compare work
# by, not a bill. A cache write costs 1.25x input, 2x when kept for an hour.
PRICE = {"opus": (4, 20, .2), "sonnet": (2, 10, .1), "haiku": (.1, .5, .01), "fable": (8, 40, .2)}


def cost(model: str, usage: dict) -> float:
    i, o, r = next((v for k, v in PRICE.items() if k in model), PRICE["opus"])

    def n(key: str, of: dict = usage) -> int:
        return of.get(key) or 0
    hour = n("ephemeral_1h_input_tokens", usage.get("cache_creation") or {})
    return (n("input_tokens") * i + n("output_tokens") * o + n("cache_read_input_tokens") * r
            + (n("cache_creation_input_tokens") * 1.25 + hour * .75) * i) / 1e6


def transcripts(config: str | Path) -> Iterator[tuple[Path, str]]:
    """(file, session id) under one config dir, the sessions' own first: a helper's may start
    from its session's calls. A workflow's helpers sit in folders of their own."""
    root = Path(config, "projects")
    for f in root.glob("*/*.jsonl"):
        yield f, f.stem
    for f in root.glob("*/*/subagents/**/*.jsonl"):
        yield f, f.parts[len(root.parts) + 1]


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
    """(id, epoch seconds, dollars) of the model call this record reports, or None. A call has
    one record per content block, all under its id: the last stands for it."""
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


def bucket(span: int) -> int:
    """A round step (ms) cutting this span into at most 75 bars a phone can tell apart, or days."""
    return 60_000 * next((m for m in (1, 2, 5, 10, 15, 30, 60, 180, 360, 720)
                          if span <= m * 75 * 60_000), 1440)


class Spend:
    """Every transcript asked about, kept as its calls, so a later look reads only what was
    appended since."""

    def __init__(self):
        self._files: dict[Path, tuple[int, int, dict, dict]] = {}
        self._lock = threading.Lock()  # a second viewer waits for the first one's cold read

    def _read(self, path: Path) -> tuple[dict, dict]:
        """Its calls, id -> (epoch seconds, dollars), and its titles."""
        stat = path.stat()
        inode, at, calls, titles = self._files.get(path, (0, 0, {}, {}))
        if inode != stat.st_ino or stat.st_size < at:  # new, replaced or cut short
            at, calls, titles = 0, {}, {}
        if stat.st_size > at:
            with path.open("rb") as f:
                f.seek(at)
                for r in records(f, (b'"usage"', b'-title"')):
                    if c := call(r):
                        calls[c[0]] = c[1:]
                    if r.get("type") in ("custom-title", "ai-title"):
                        titles[r["type"]] = r.get("customTitle") or r.get("aiTitle")
                at = f.tell()
        self._files[path] = stat.st_ino, at, calls, titles
        return calls, titles

    def report(self, dirs: list[str], since: int, until: int) -> dict:
        """The sessions that spent on the account signed in at `dirs` from `since` to `until`
        (epoch ms), the biggest first."""
        step = bucket(until - since)
        start = since - since % step  # on round times, so the bars stand still as now moves on
        rows, seen, fresh = {}, set(), {}
        with self._lock:
            listed = [t for d in dirs for t in transcripts(d)]
            for path, sid in listed:
                with suppress(OSError):  # deleted since it was listed; so too below
                    if path.stat().st_mtime * 1000 >= since:
                        fresh[path] = sid
            active = set(fresh.values())
            for path, sid in listed:
                if path not in fresh and (path.stem != sid or sid not in active):
                    continue  # an idle session's own is read only for its title
                try:
                    calls, titles = self._read(path)
                except OSError:
                    continue
                row = rows.setdefault(sid, {"id": sid, "total": 0.0, "title": titles.get(
                    "custom-title") or titles.get("ai-title"),
                    "buckets": [0.0] * -(-(until - start) // step)})
                for key, (at, usd) in calls.items():
                    if key not in seen and since <= at * 1000 < until:
                        row["total"] += usd
                        row["buckets"][int(at * 1000 - start) // step] += usd
                    seen.add(key)
        sessions = sorted((r for r in rows.values() if r["total"]), key=lambda r: -r["total"])
        return {"bucket_ms": step, "start": start, "sessions": sessions,
                "total": sum(r["total"] for r in sessions)}
