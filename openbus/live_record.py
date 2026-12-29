"""Live Mode session recordings: what the phone sent, what the model said back, and when.

A debugging aid for voice quality. Each voice session gets a folder under the state dir
holding mic.wav (the PCM the phone sent, exactly as received), model.wav (the provider's
voice), frames.jsonl (one line per mic frame: arrival, size, forwarded or why dropped,
and audio the phone itself dropped), model_frames.jsonl (each model audio frame's arrival
and size) and events.jsonl (transcripts, handoffs, errors, start/end). A Dive's also hold each
step, card, held request and tap of the user's, and the pictures they were made on, as JPEGs.
`python -m openbus.live_record [folder]` prints one, the newest by default, as a timeline, with
what the user said was wrong first.
Local only and private to the user: it holds their voice, so it never goes near the repo,
scratch or telemetry. TMUXRC_LIVE_RECORD=0 turns it off.

Every write runs on the recorder's own thread, in order, with its timestamp taken on
arrival, so a slow disk can never stall the audio it is meant to diagnose; past BACKLOG
queued writes the rest are dropped and logged. A recorder that fails logs once and goes
quiet: a full disk must never end a conversation.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import shutil
import sys
import threading
import time
import wave
from pathlib import Path

logger = logging.getLogger(__name__)

MIC_RATE = 16000  # what web/m/live.js resamples the mic to
KEEP = 30  # newest sessions kept...
MAX_BYTES = 2 << 30  # ...within this many bytes, pruned when a session starts
PICTURES_BYTES = 40 << 20  # of one Dive's pictures: some 400, then no more
BACKLOG = 2000  # queued writes (~80 s of 40 ms frames) before a stuck disk drops the rest
_active: set[Path] = set()  # folders still being written: never pruned
_claiming = threading.Lock()  # a prune and a new folder's claim, one start at a time


def root() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "tmux-rc/live-audio"


class Recorder:
    """One session's recording. Without a session (off) every call is a no-op. Even the
    folder is claimed on the recorder's thread, so starting one never waits on the disk."""

    def __init__(self, session: str | None = None) -> None:
        self.folder: Path | None = None
        self.t0 = time.monotonic()
        self._files: dict = {}
        self._queue: queue.Queue = queue.Queue()
        self._stopped = False
        self._picture, self._room = ("", ""), PICTURES_BYTES  # the last kept, and its name
        self._pictures = 0
        self.thread = threading.Thread(target=self._drain, name="live-record", daemon=True)
        if session is not None:
            self.thread.start()
            self._put(lambda: self._claim(session))

    def _claim(self, session: str) -> None:
        """Prune, then take the next free folder, one recorder at a time so neither can
        prune the other's new folder or pick the same name."""
        base = root()
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        stem = f"{time.strftime('%Y%m%d-%H%M%S')}-{session[:8]}"
        with _claiming:
            _prune(base)
            n = 1
            while (folder := base / f"{stem}-{n}").exists():
                n += 1
            folder.mkdir(mode=0o700)
            _active.add(folder)
            self.folder = folder

    def _drain(self) -> None:
        while (fn := self._queue.get()) is not None:
            try:
                fn()
            except Exception:  # best-effort: whatever failed, the session goes on
                self._stopped = True  # first of all: nothing more is taken from here on
                logger.warning("[live] recording to %s failed; stopped", self.folder,
                               exc_info=True)
                break
        self._finish()

    def _finish(self) -> None:
        """Flush and finish every file (wave patches its header here)."""
        self._queue.queue.clear()  # after a failure, sound and pictures nobody will write
        files, self._files = self._files, {}
        for f in files.values():
            try:
                f.close()
            except Exception:  # close the rest regardless
                logger.warning("[live] closing a recording failed", exc_info=True)
        _active.discard(self.folder)  # only now may a prune take it

    def _put(self, fn) -> None:
        if not self.on():
            return
        if self._queue.qsize() < BACKLOG:
            self._queue.put(fn)
        else:
            self._stopped = True
            logger.warning("[live] recording to %s fell behind the disk; stopped", self.folder)
            self._queue.put(None)

    def _open(self, name: str, rate: int = 0):
        if name not in self._files:
            if rate:
                w = wave.open(str(self.folder / name), "wb")  # noqa: SIM115 - closed in _finish()
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
            else:
                # Events a line at a time, to be read while the call goes on.
                w = (self.folder / name).open(
                    "a", buffering=1 if name == "events.jsonl" else 1 << 16)
            self._files[name] = w
        return self._files[name]

    def _line(self, name: str, /, **fields) -> None:
        ms = round((time.monotonic() - self.t0) * 1000)  # on arrival, not when written
        self._put(lambda: self._open(name).write(json.dumps({"t_ms": ms, **fields}) + "\n"))

    def event(self, kind: str, /, **fields) -> None:
        self._line("events.jsonl", kind=kind, **fields)

    def on(self) -> bool:
        return self.thread.is_alive() and not self._stopped

    def picture(self, jpeg: str) -> str | None:
        """Keep a picture the user was shown (base64); its file's name, or None if not kept. A
        screen that has not changed since is one file."""
        if not jpeg:
            return None
        if jpeg != self._picture[0]:
            data = base64.b64decode(jpeg)
            if not self.on() or len(data) > self._room:
                return None
            self._room -= len(data)
            self._pictures += 1
            name = f"{self._pictures:04d}.jpg"
            self._picture = jpeg, name
            self._put(lambda: (self.folder / name).write_bytes(data))
        return self._picture[1]

    def mic(self, pcm: bytes, dropped: str | None = None, client_lost_ms=0) -> None:
        """One browser frame as received, and whether it was handed to the provider. Even
        dropped ones are in mic.wav (it is what the phone sent), trimmed to whole samples
        so one odd frame can't shift the rest; `bytes` keeps the true size."""
        self._put(lambda: self._open("mic.wav", MIC_RATE).writeframesraw(pcm[:len(pcm) & ~1]))
        self._line("frames.jsonl", bytes=len(pcm), forwarded=not dropped,
                   **({"dropped": dropped} if dropped else {}),
                   **({"client_lost_ms": client_lost_ms} if client_lost_ms else {}))

    def model(self, pcm: bytes, rate: int) -> None:
        """One frame of the model's voice, and when it arrived: a stall in it shows up as
        plainly as one in the mic's."""
        self._put(lambda: self._open("model.wav", rate).writeframesraw(pcm[:len(pcm) & ~1]))
        self._line("model_frames.jsonl", bytes=len(pcm))

    def close(self) -> None:
        """Finish the files once the queued writes are done, without waiting for them."""
        self._put(None)
        self._stopped = True  # nothing after the end


def _prune(base: Path) -> None:
    """Keep the newest KEEP - 1 folders within MAX_BYTES, making room for the next one,
    and never one still being written. Folder names start with a timestamp, so name order
    is age order."""
    total = 0
    for i, d in enumerate(sorted((d for d in base.iterdir() if d.is_dir()), reverse=True)):
        total += sum(f.stat().st_size for f in d.iterdir())
        if (i >= KEEP - 1 or total > MAX_BYTES) and d not in _active:
            shutil.rmtree(d, ignore_errors=True)


def start(session: str, model) -> Recorder:
    """A recorder for a new voice session, or a no-op one with TMUXRC_LIVE_RECORD=0."""
    if os.environ.get("TMUXRC_LIVE_RECORD", "1") == "0":
        return Recorder()
    rec = Recorder(session)
    rec.event("start", session=session, label=model.label, model=model.model,
              provider=model.backend, mic_rate=MIC_RATE)
    return rec


def timeline(folder: Path) -> str:
    """A recorded call as text, one moment a line: what the user said was wrong first, each with
    the steps before it, then all of it in order."""
    rows, spoken = [], None  # (kind, line), and the speaker whose words the last line holds
    for raw in (folder / "events.jsonl").read_text().splitlines():
        try:
            e = json.loads(raw)
        except ValueError:  # the line being written as we read
            continue
        at, kind = e.pop("t_ms") // 1000, e.pop("kind")
        if kind == "transcript":
            who, words = e["role"], e["text"]
            if spoken == who and not e.get("new_segment"):
                rows[-1][1] += words
                continue
            spoken, line = who, f"{who.upper()}: {words}"
        elif kind in ("prompt", "screen") or (kind == "handoff" and "provider_event" in e):
            continue  # long, and in the file at the same t_ms
        else:
            spoken = None
            line = f"  {kind} " + " ".join(
                f"{k}={v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}"
                for k, v in e.items()
                if v not in (None, "", [], {}) and k not in ("screen", "said", "delegation_id"))
        rows.append([kind, f"[{at // 60}:{at % 60:02d}] {line}"])
    # A pane's words may hold terminal escapes; a line is one line.
    plain = [(k, "".join(c if c.isprintable() else " " for c in line)) for k, line in rows]
    flags = [i for i, (kind, _) in enumerate(plain) if kind == "flag"]
    out = [str(folder), f"{len(flags)} flagged by the user"]
    for i in flags:
        before = [line for kind, line in plain[:i] if kind in ("step", "card", "card_end", "tap")]
        out += ["", plain[i][1], *(f"    before: {line}" for line in before[-5:])]
    return "\n".join([*out, "", "The call", *(line for _, line in plain)])


if __name__ == "__main__":
    named = [Path(folder) for folder in sys.argv[1:]]
    calls = [(f if f.is_dir() else root() / f) / "events.jsonl" for f in named] or root().glob(
        "*/events.jsonl")
    last = max(calls, key=lambda p: p.stat().st_mtime, default=None)
    print(timeline(last.parent) if last else f"No call is recorded in {root()}")  # noqa: T201 - the command's output
