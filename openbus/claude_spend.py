"""What each Claude Code session spent, from the transcripts Claude Code keeps: the share of
an account's plan usage each one drove. See docs/design/plan-usage.md, "Which sessions".
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import struct
import threading
from collections.abc import Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path

# List $ per 1M tokens (input, output, cache read) by model family: a weight to compare work
# by, not a bill. A cache write costs 1.25x input, 2x when kept for an hour.
PRICE = {"opus": (4, 20, .2), "sonnet": (2, 10, .1), "haiku": (.1, .5, .01), "fable": (8, 40, .2)}
BUCKETS = 75  # at most, per answer: bars a phone-width chart can still tell apart
MINUTE = 60_000
STEPS = [m * MINUTE for m in (1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720, 1440)]


def cost(model: str, usage: dict) -> float:
    i, o, r = next((v for k, v in PRICE.items() if k in model), PRICE["opus"])

    def n(key: str, of: dict = usage) -> int:
        return of.get(key) or 0
    hour = n("ephemeral_1h_input_tokens", usage.get("cache_creation") or {})
    return (n("input_tokens") * i + n("output_tokens") * o + n("cache_read_input_tokens") * r
            + (n("cache_creation_input_tokens") * 1.25 + hour * .75) * i) / 1e6


def transcripts(configs: list[str]) -> list[tuple[str, Path, str, bool]]:
    """(config dir, file, session id, whether a helper wrote it) under these dirs, in the
    order that owns a call several of them hold: a copy's earlier calls are its original's, so
    the older file first. The sessions' own come before their helpers', which may start from
    them. A workflow's helpers sit in folders of their own below subagents/."""
    found = []
    for config in configs:
        root = Path(config, "projects")
        found += [(config, f, f.stem, False) for f in root.glob("*/*.jsonl")]
        found += [(config, f, f.parts[len(root.parts) + 1], True)
                  for f in root.glob("*/*/subagents/**/*.jsonl")]
    return sorted(found, key=lambda t: (t[3], _made(t[1]), t[1]))  # the path: alike for every asker


def _made(path: Path) -> float:
    """When the file was created, epoch seconds: Linux has it only from statx(2), which os.stat
    does not read. 0 where nothing says."""
    with suppress(OSError, AttributeError):
        return path.stat().st_birthtime
    with suppress(AttributeError):
        buf = ctypes.create_string_buffer(256)  # struct statx: stx_btime at 80
        if ctypes.CDLL(None).statx(-100, os.fsencode(path), 0, 0x800, buf) == 0:
            seconds, nanos = struct.unpack_from("<qI", buf, 80)
            return seconds + nanos / 1e9
    return 0.0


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
    """(id, epoch seconds, dollars) of the model call this record reports, None for any other
    record or a malformed one. A call has one record per content block, all under its id: the
    last stands for it."""
    if record.get("type") != "assistant":
        return None
    try:
        m = record["message"]
        found = (m.get("id") or record["requestId"],
                 datetime.fromisoformat(record["timestamp"]).timestamp(),
                 cost(m.get("model") or "", m["usage"]))
        return found if isinstance(found[0], str) and math.isfinite(found[2]) else None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return None


class _File:
    """One transcript as far as it has been read."""

    def __init__(self, inode: int):
        self.inode, self.at = inode, 0
        self.calls: dict[str, tuple[float, float]] = {}  # id -> (epoch seconds, dollars)
        self.titles: dict[str, str] = {}

    def read(self, path: Path) -> None:
        with path.open("rb") as f:
            f.seek(self.at)
            for r in records(f, (b'"usage"', b'-title"')):
                if c := call(r):
                    self.calls[c[0]] = c[1:]
                elif r.get("type") in ("custom-title", "ai-title"):
                    self.titles[r["type"]] = r.get("customTitle") or r.get("aiTitle")
            self.at = f.tell()


class Spend:
    """Every transcript asked about, kept as its calls, so a later look reads only what was
    appended since."""

    def __init__(self):
        self._files: dict[Path, _File] = {}
        self._lock = threading.Lock()  # a second viewer waits for the first one's cold read

    def _file(self, path: Path) -> _File:
        stat, kept = path.stat(), self._files.get(path)
        if not kept or kept.inode != stat.st_ino or stat.st_size < kept.at:
            kept = self._files[path] = _File(stat.st_ino)  # new, replaced or cut short
        if stat.st_size > kept.at:
            kept.read(path)
        return kept

    def report(self, dirs: list[str], others: list[str], since: int, until: int) -> dict:
        """The sessions that spent on the account signed in at `dirs` from `since` to `until`
        (epoch ms), the biggest first. `others` are the other accounts' dirs: a session moved
        between accounts leaves its earlier calls in both."""
        with self._lock:
            return self._report(dirs, others, since, until)

    def _report(self, dirs: list[str], others: list[str], since: int, until: int) -> dict:
        self._files = {p: f for p, f in self._files.items() if p.exists()}  # expunged: forgotten
        listed = transcripts([*dirs, *others])
        fresh = {path for _, path, _, _ in listed if touched(path) >= since}
        active = {sid for d, path, sid, _ in listed if d in dirs and path in fresh}
        titles: dict[str, dict[str, str]] = {sid: {} for sid in active}
        step = bucket(until - since)
        start = since - since % step  # on round times, so the bars stand still as now moves on
        rows, seen = {}, set()
        for config, path, sid, helper in listed:
            mine = config in dirs
            # Another account's file only as a copy of a session here; an idle one for its title.
            if sid not in active or not (path in fresh or (mine and not helper)):
                continue
            try:
                file = self._file(path)
            except OSError:  # gone since it was listed
                continue
            if mine:
                titles[sid] |= file.titles
            for key, (at, usd) in file.calls.items():
                ms = at * 1000
                if key in seen:
                    continue
                seen.add(key)
                if not mine or not since <= ms < until or not usd:
                    continue
                row = rows.setdefault(sid, {
                    "id": sid, "total": 0.0, "buckets": [0.0] * -(-(until - start) // step)})
                row["total"] += usd
                row["buckets"][int(ms - start) // step] += usd
        sessions = sorted(rows.values(), key=lambda r: -r["total"])
        for r in sessions:
            r["title"] = titles[r["id"]].get("custom-title") or titles[r["id"]].get("ai-title")
        return {"bucket_ms": step, "start": start, "sessions": sessions,
                "total": sum(r["total"] for r in sessions)}


def touched(path: Path) -> float:
    """When the file was last written, epoch ms; 0 when there is none."""
    try:
        return path.stat().st_mtime * 1000
    except OSError:
        return 0


def bucket(span: int) -> int:
    """The shortest round step that cuts this span into at most BUCKETS, else whole days."""
    day = STEPS[-1]
    return next((s for s in STEPS if span <= s * BUCKETS), -(-span // (day * BUCKETS)) * day)
