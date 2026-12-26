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
BUCKETS = 170  # at most, per answer: about what a phone-width chart can draw
MINUTE = 60_000
STEPS = [m * MINUTE for m in (1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720, 1440)]


def cost(model: str, usage: dict) -> float:
    i, o, r = next((v for k, v in PRICE.items() if k in model), PRICE["opus"])

    def n(key: str, of: dict = usage) -> int:
        return of.get(key) or 0
    hour = n("ephemeral_1h_input_tokens", usage.get("cache_creation") or {})
    return (n("input_tokens") * i + n("output_tokens") * o + n("cache_read_input_tokens") * r
            + (n("cache_creation_input_tokens") * 1.25 + hour * .75) * i) / 1e6


def transcripts(config: str | Path) -> Iterator[tuple[Path, str, bool]]:
    """(file, session id, whether a helper wrote it) under one config dir, the sessions' own
    first. A workflow's helpers sit in folders of their own below subagents/."""
    root = Path(config, "projects")
    for f in root.glob("*/*.jsonl"):
        yield f, f.stem, False
    for f in root.glob("*/*/subagents/**/*.jsonl"):
        yield f, f.parts[len(root.parts) + 1], True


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
    """(id, epoch seconds, dollars) of the model call this record reports. A call has one
    record per content block, all under its id: the last stands for it."""
    m = record.get("message")
    if record.get("type") != "assistant" or not isinstance(m, dict) or not m.get("usage"):
        return None
    stamp = record.get("timestamp")
    return (m.get("id") or record.get("requestId"),
            datetime.fromisoformat(stamp).timestamp() if stamp else 0.0,
            cost(m.get("model") or "", m["usage"]))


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

    def report(self, dirs: list[str], others: list[str], since: int,
               until: int) -> tuple[dict, list[float]]:
        """The sessions that spent on the account signed in at `dirs` from `since` to `until`
        (epoch ms), the biggest first. `others` are the other accounts' dirs: a session moved
        between accounts leaves its earlier calls in both. With them, when each call was made
        (epoch seconds, sorted), for plan_usage.unseen."""
        with self._lock:
            return self._report(dirs, others, since, until)

    def _report(self, dirs: list[str], others: list[str], since: int,
                until: int) -> tuple[dict, list[float]]:
        self._files = {p: f for p, f in self._files.items() if p.exists()}  # expunged: forgotten
        listed = [(d, *t) for d in dirs for t in transcripts(d)]
        fresh = {path for _, path, _, _ in listed if _touched(path) >= since}
        active = {sid for _, path, sid, _ in listed if path in fresh}
        found = []  # (whose, file, path): whose is None for another account's copy
        titles: dict[str, dict[str, str]] = {sid: {} for sid in active}
        for config, path, sid, helper in listed:
            if path not in fresh and (helper or sid not in active):
                continue
            twins = [Path(o, path.relative_to(config)) for o in others]
            for whose, p in [(sid, path), *((None, t) for t in twins if _touched(t) >= since)]:
                with suppress(OSError):  # gone since it was listed
                    file = self._file(p)
                    # A copy goes on from where its original stopped, so a call in several
                    # files was made by the one that ended first; of two that end alike, by
                    # the older. A helper may start from its session's own calls.
                    order = (helper, max((t for t, _ in file.calls.values()), default=0),
                             p.stat().st_ctime)
                    found.append((order, whose, helper, file))
                    if whose:
                        titles[sid] |= file.titles
        step = bucket(until - since)
        rows, seen, times = {}, set(), []
        for _, sid, helper, file in sorted(found, key=lambda f: f[0]):
            for key, (at, usd) in file.calls.items():
                ms = at * 1000
                if key in seen:
                    continue
                seen.add(key)
                if sid is None or not since <= ms < until or not usd:
                    continue
                times.append(at)
                row = rows.setdefault(sid, {
                    "id": sid, "title": titles[sid].get("custom-title") or titles[sid].get(
                        "ai-title"), "total": 0.0, "helpers": 0.0, "calls": 0, "last": 0,
                    "buckets": [0.0] * -(-(until - since) // step)})
                row["total"] += usd
                row["helpers"] += usd * helper
                row["calls"] += 1
                row["last"] = max(row["last"], round(ms))
                row["buckets"][int(ms - since) // step] += usd
        sessions = sorted(rows.values(), key=lambda r: -r["total"])
        total = sum(r["total"] for r in sessions)
        for r in sessions:
            r.update(total=round(r["total"], 4), helpers=round(r["helpers"], 4),
                     buckets=[round(b, 4) for b in r["buckets"]])
        return {"bucket_ms": step, "start": since, "sessions": sessions,
                "total": round(total, 4)}, sorted(times)


def _touched(path: Path) -> float:
    """When the file was last written, epoch ms; 0 when there is none."""
    try:
        return path.stat().st_mtime * 1000
    except OSError:
        return 0


def bucket(span: int) -> int:
    """The shortest round step that cuts this span into at most BUCKETS, else whole days."""
    day = STEPS[-1]
    return next((s for s in STEPS if span <= s * BUCKETS), -(-span // (day * BUCKETS)) * day)
