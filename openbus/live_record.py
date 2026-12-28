"""Live Mode session recordings: what the phone sent, what the model said back, and when.

A debugging aid for voice quality. Each voice session gets a folder under the state dir
holding mic.wav (the PCM the phone sent, exactly as received), model.wav (the provider's
voice), frames.jsonl (one line per mic frame: arrival, size, forwarded or why dropped,
and audio the phone itself dropped), model_frames.jsonl (each model audio frame's arrival
and size) and events.jsonl (transcripts, handoffs, errors, start/end).
Local only and private to the user: it holds their voice, so it never goes near the repo,
scratch or telemetry. TMUXRC_LIVE_RECORD=0 turns it off.

Every write runs on the recorder's own thread, in order, with its timestamp taken on
arrival, so a slow disk can never stall the audio it is meant to diagnose; past BACKLOG
queued writes the rest are dropped and logged. A recorder that fails logs once and goes
quiet: a full disk must never end a conversation.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import threading
import time
import wave
from pathlib import Path

logger = logging.getLogger(__name__)

MIC_RATE = 16000  # what web/m/live.js resamples the mic to
KEEP = 30  # newest sessions kept...
MAX_BYTES = 2 << 30  # ...within this many bytes, pruned when a session starts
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
        self._overflowed = False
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
            if self._files is not None:
                try:
                    fn()
                except Exception:  # best-effort: whatever failed, the session goes on
                    logger.warning("[live] recording to %s failed; stopped", self.folder,
                                   exc_info=True)
                    self._finish()
        self._finish()

    def _finish(self) -> None:
        """Flush and finish every file (wave patches its header here)."""
        files, self._files = self._files or {}, None
        for f in files.values():
            try:
                f.close()
            except Exception:  # close the rest regardless
                logger.warning("[live] closing a recording failed", exc_info=True)
        _active.discard(self.folder)  # only now may a prune take it

    def _put(self, fn) -> None:
        if not self.thread.is_alive() or self._overflowed:
            return
        if self._queue.qsize() < BACKLOG:
            self._queue.put(fn)
        else:
            self._overflowed = True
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
                w = (self.folder / name).open("a", buffering=1 << 16)
            self._files[name] = w
        return self._files[name]

    def _line(self, name: str, **fields) -> None:
        ms = round((time.monotonic() - self.t0) * 1000)  # on arrival, not when written
        self._put(lambda: self._open(name).write(json.dumps({"t_ms": ms, **fields}) + "\n"))

    def event(self, kind: str, **fields) -> None:
        self._line("events.jsonl", kind=kind, **fields)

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
        self._overflowed = True  # nothing after the end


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


def events(folder: Path) -> list[dict]:
    """A recording's events.jsonl, in order; a line still being written is left out."""
    out = []
    for raw in (folder / "events.jsonl").read_text().splitlines():
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def mic_frames(folder: Path) -> list[tuple[int, bytes]]:
    """Each mic frame as the phone sent it: (its arrival in ms, its PCM from mic.wav). mic()
    writes every frame, trimmed to whole samples, in arrival order, so the sizes in
    frames.jsonl cut mic.wav back into them."""
    with wave.open(str(folder / "mic.wav")) as w:
        pcm = w.readframes(w.getnframes())
    out, at = [], 0
    for raw in (folder / "frames.jsonl").read_text().splitlines():
        try:
            f = json.loads(raw)
        except ValueError:
            continue
        size = f["bytes"] & ~1
        out.append((f["t_ms"], pcm[at:at + size]))
        at += size
    if at != len(pcm):  # the WAV header is written last, on close
        raise ValueError(f"{folder}: {at} bytes of frames, {len(pcm)} in mic.wav; unfinished?")
    return out
