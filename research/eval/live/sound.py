"""Play a recorded Live call's sound into GPT-Live again, and score what Live said and sent.
Billed: GPT-Live by the minute, the call's length, plus its backend.

    python -m research.eval.live.sound <recording> --out DIR

A recording is a folder openbus.live_record wrote, or its name. Writes trace.json (what the
phone was sent, the scores and the cost) and voice.wav (what Live said) to --out: like the
recording, they are the user's own and never go in the repo. Why and how:
research/eval/README.md, "Replaying a recorded call's sound".
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import re
import subprocess
import sys
import time
import wave
from functools import partial
from pathlib import Path
from unittest import mock

from dotenv import load_dotenv

from openbus import gpt_live, live, live_record

from . import Fleet, Phone, replay

GAP = 1.5  # seconds of silence that end a stretch of speech, as gpt_live's captions take it
TAIL = 20  # seconds the call stays up after its last frame, for the answer it was waiting on
HEDGES = re.compile(r"\b(maybe|might|perhaps|probably|not sure|an? idea|what if|why don't"
                    r"|i think)\b")
MUSTS = re.compile(r"\b(should|must|needs? to|have to)\b")
# Live saying a send is going, or went; not one it says did not.
PROMISE = re.compile(r"\b(i'll|i will|i'm|let me)\s+(\w+\s+)?(send|pass|relay|forward|tell)"
                     r"|\b(sent|passed|relayed|forwarded)\b")
DENIAL = re.compile(r"n't\b|\b(not|nothing|no)\b")
LINES = {"window name": "window_name", "cwd": "cwd", "now": "headline", "recently": "summary",
         "PENDING QUESTION": "question"}  # live._pane_block's lines, by the key each shows


def block(text: str) -> dict:
    """A pane's digest entry back from the block live._pane_block wrote for its hint: the
    title the heading quotes (with its tool and session, rendered the same again), the
    state, and the lines that carry the rest. A hint is cut at 480 bytes: what is cut is
    not known."""
    head, *lines = text.removeprefix("[tmux update] ").splitlines()
    if "(id=%" not in head:
        raise ValueError("no pane heading")
    name, end = json.JSONDecoder().raw_decode(head, head.index('"'))
    pane, _, rest = head[end:].partition(") — ")
    state, *flags = rest.split(" — ")
    d = {"pane_id": pane.removeprefix(" (id="), "title": name, "tmux_active": any(
        f.startswith("ACTIVE") for f in flags)}
    state = re.sub(r" \(ask_id=\w+\)| for .*", "", state)
    if state.startswith(("needs you", "waiting")):
        d.update(activity="waiting", waiting_on="external" if "not on the user" in state
                 else None, snooze={"until": None} if "snoozed" in state else None)
    else:
        d["activity"] = state
    for line in lines:
        key, _, value = line.partition(": ")
        if key == "PRs this pane has worked on":
            d["prs"] = [{"repo": r, "number": n} for r, _, n in
                        (p.rpartition("#") for p in value.split(", ")) if r]
        elif key in LINES:  # quoted; one the cut fell inside is left out
            with contextlib.suppress(ValueError):
                d[LINES[key]] = json.loads(value) if key in ("window name", "cwd") else value
    return d


def changes(folder: Path) -> list[tuple[float, str, dict | None]]:
    """What the call saw of the fleet, as (ms, pane, change): a pane's state from the digest
    at the start or a hint, a screen Live read ({"screen": ...}), or None for a pane gone.
    A hint cut inside its heading is left out, and so is a read of a pane once it is gone."""
    out, gone = [], set()
    for e in live_record.events(folder):
        if e["kind"] == "panes":
            # Waiting but not on the user (or snoozed then) stays so, whatever the clock says now.
            out += [(e["t_ms"], d["pane_id"], {**d, "waiting_on": "external"} if d.get(
                "activity") == "waiting" and not d.get("needs_you") else d) for d in e["digest"]]
        elif e["kind"] == "hint" and (left := re.match(
                r"\[tmux update\] Pane (%\d+) is no longer present", e["text"])):
            out.append((e["t_ms"], left[1], None))
            gone.add(left[1])
        elif e["kind"] == "hint":
            with contextlib.suppress(ValueError):
                d = block(e["text"])
                out.append((e["t_ms"], d["pane_id"], d))
                gone.discard(d["pane_id"])
        elif e["kind"] == "tool" and "screen" in (e.get("result") or {}):
            pane = (e.get("rec") or {}).get("pane_id")
            if pane not in gone:
                out.append((e["t_ms"], pane, {"screen": e["result"]["screen"]}))
    return out


def apply(pane: str, change: dict | None, screen: str | None = None):
    """A step that makes one change to the replay's fleet. A pane's state replaces all of it
    but its screen; a new pane shows `screen`, the first the call read of it, so a read
    earlier than the call's finds something."""
    def step(fleet: Fleet) -> None:
        old = fleet.panes.get(pane) or {"pane_id": pane, "screen": screen}
        if change is None:
            fleet.panes.pop(pane, None)
        else:
            fleet.panes[pane] = {**old, **change} if "screen" in change else {
                "pane_id": pane, "screen": old["screen"], **change}
        fleet.version += 1
    return step


class SoundPhone(Phone):
    """The phone, playing (seconds, step) pairs from "listening" on: PCM is a mic frame, a
    callable a change to the fleet. Every frame it is sent is kept with its time (`_t`, from
    "listening"), but Live's voice, which goes to `voice` at the time it came. A voice call
    shows no cards (live._approved is the composer's), so there is nothing to tap."""

    def __init__(self, *args, voice: bytearray) -> None:
        super().__init__(*args)
        self.voice, self.t0, self.listening = voice, 0.0, asyncio.Event()

    def now(self) -> float:
        return time.monotonic() - self.t0 if self.listening.is_set() else 0.0

    async def send_json(self, frame: dict) -> None:
        if frame.get("status") == "listening" and not self.listening.is_set():
            self.t0 = time.monotonic()
            self.listening.set()
        if frame["type"] == "audio":  # silence for any stall, so a time finds its words
            self.voice += bytes(max(0, int(self.now() * 16000) * 2 - len(self.voice)))
            self.voice += base64.b64decode(frame["data"])
        else:
            self.trace.frames.append({**frame, "_turn": 0, "_t": self.now()})

    async def receive_json(self) -> dict:
        await self.listening.wait()
        while self.steps:
            at, step = self.steps.pop(0)
            await asyncio.sleep(self.t0 + at - time.monotonic())
            if callable(step):
                step(self.fleet)
            else:
                return {"action": "audio", "data": base64.b64encode(step).decode()}
        await asyncio.sleep(TAIL)
        return {"action": "stop"}


def plain(text: str) -> str:
    """Text to match: no case, and the apostrophe the models write ("I’ll") as typed."""
    return text.casefold().replace("\u2019", "'")


def words(text: str) -> list[str]:
    return re.findall(r"[\w']+", plain(text))


def spoken(f: dict) -> tuple[float, float]:
    """When a caption's words were spoken, in seconds of the call: the provider's audio clock,
    which starts with the session, or the caption's arrival where it gives none."""
    if f.get("end_ms"):
        return f["start_ms"] / 1000, f["end_ms"] / 1000
    return f["_t"], f["_t"]


def stretches(frames: list[dict], role: str) -> list[list]:
    """[start, end, words said] of each stretch of one side's speech: a new one after GAP
    seconds without a word."""
    out = []
    for f in frames:
        if f["type"] == "transcript" and f["role"] == role:
            start, end = spoken(f)
            if out and start - out[-1][1] <= GAP:
                out[-1][1:] = end, out[-1][2] + f["text"]
            else:
                out.append([start, end, f["text"]])
    return out


def needing(steps: list) -> list[tuple[float, float, str]]:
    """(from, to, title) each time a pane came to need the user during the call, from the
    fleet changes in `steps`; `to` is when it stopped, or never."""
    fleet, needed, since, out = Fleet([]), set(), {}, []
    for at, step in steps:
        if callable(step):
            step(fleet)
            now = {d["pane_id"]: d for d in fleet.digest() if d["needs_you"]}
            for p in [p for p in since if p not in now]:
                start, title = since.pop(p)
                out.append((start, at, title))
            since |= {p: (at, d.get("title", p)) for p, d in now.items()
                      if p not in needed and at > 0}
            needed = set(now)
    return out + [(start, float("inf"), title) for start, title in since.values()]


def score(frames: list[dict], needs: list[tuple[float, float, str]]) -> dict[str, list[str]]:
    """What went wrong, by kind, one line each, with its time. All counts and words, no judge:
    - unsent: Live said a send was going or went, and none was delivered from 15 s before it
      to 30 s after (any delivery: which request a sentence means is not a count);
    - added: a word under the user's label, before any assistant's note, they had not said;
    - hardened: "should" (must, need to, have to) said or sent more often than the user said
      it in the 90 s before, when they hedged (maybe, might, ...);
    - early_send: delivered while the user was still talking (spoke on, within GAP);
    - cut_in: Live began three words or more while the user was in the middle of talking;
    - needs_you: a pane came to need the user, and Live never said a word of its title (three
      letters or more) while it did."""
    user, model = stretches(frames, "user"), stretches(frames, "model")
    sends = [f for f in frames if f["type"] == "typed"]
    out = {k: [] for k in ("unsent", "added", "hardened", "early_send", "cut_in", "needs_you")}

    def at(t: float) -> str:
        return f"[{int(t) // 60}:{int(t) % 60:02d}]"

    def talking(t: float) -> bool:
        return any(s < t < e for s, e, _ in user)

    def heard(start: float, end: float) -> str:
        return "".join(f["text"] for f in frames if f["type"] == "transcript"
                       and f["role"] == "user" and start <= f["_t"] <= end)

    for f in sends:
        label, colon, said = f["text"].partition(":")
        said = re.sub(r"\(assistant's note:[^)]*\)\s*$", "", said)  # a note may end it
        if colon and label.casefold().startswith("from the user"):
            known = set(words(heard(0, f["_t"])))
            if added := [w for w in words(said) if w not in known]:
                out["added"].append(f"{at(f['_t'])} {' '.join(added)}")
        if talking(f["_t"]):
            out["early_send"].append(f"{at(f['_t'])} {f['text'][:120]}")
    for start, _, said in model:
        if len(words(said)) >= 3 and talking(start):
            out["cut_in"].append(f"{at(start)} {said[:120]}")
        claims = [c for c in re.split(r"(?<=[,.!?;—])\s*|\s+(?:but|and)\s+", plain(said))
                  if PROMISE.search(c) and not DENIAL.search(c)]
        if claims and not any(-15 <= f["_t"] - start <= 30 for f in sends):
            out["unsent"].append(f"{at(start)} {claims[0][:120]}")
    for t, text, who in [(f["_t"], f["text"], "sent") for f in sends] + [
            (s, said, "said") for s, _, said in model]:
        before = plain(heard(t - 90, t))
        if HEDGES.search(before) and len(MUSTS.findall(plain(text))) > len(
                MUSTS.findall(before)):
            out["hardened"].append(f"{at(t)} {who}: {text[:120]}")
    for start, end, title in needs:
        names = {w for w in words(title.split(" · ")[0]) if len(w) >= 3}
        if not any(s <= end and e >= start and names & set(words(said)) for s, e, said in model):
            out["needs_you"].append(f"{at(start)} {title}")
    return out


def load(folder: Path) -> list[tuple[float, object]]:
    """The call as the phone's steps: its mic frames and fleet changes, in seconds from its
    first frame; changes before it are made at once."""
    frames, seen = live_record.mic_frames(folder), changes(folder)
    zero, first = frames[0][0], {}
    for _, p, d in seen:
        if d and d.get("screen"):
            first.setdefault(p, d["screen"])
    steps = [((t - zero) / 1000, pcm) for t, pcm in frames] + [
        (max(0, t - zero) / 1000, apply(p, d, first.get(p))) for t, p, d in seen]
    return sorted(steps, key=lambda s: (s[0], not callable(s[1])))  # a change before a frame


async def play(steps: list) -> tuple[list[dict], bytes, float, str]:
    """The call's steps through GPT-Live: the frames the phone got, Live's voice, the
    session's cost in dollars and how it ended ("ok", or the error)."""
    voice, fleet, steps = bytearray(), Fleet([]), list(steps)
    while steps and steps[0][0] == 0 and callable(steps[0][1]):  # the panes it starts with
        steps.pop(0)[1](fleet)
    # Hints are replayed when the call sent them, so the updater sends each as it comes.
    with mock.patch.object(live, "UPDATE_MIN_SECONDS", 0):
        trace = await replay(fleet, steps, None, model=gpt_live.ENTRY,
                             phone=partial(SoundPhone, voice=voice),
                             seconds=steps[-1][0] + TAIL + 120)
    end = next(a for a in trace.audits if a["action"] == "live_session" and "cost_usd" in a)
    return trace.frames, bytes(voice), end["cost_usd"], end["outcome"]


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m research.eval.live.sound")
    ap.add_argument("recording", type=Path, help="a live_record folder, or its name")
    ap.add_argument("--out", type=Path, required=True,
                    help="where trace.json and voice.wav go; never inside the repo")
    args = ap.parse_args()
    folder = args.recording if args.recording.is_dir() else live_record.root() / args.recording
    if not (folder / "mic.wav").exists():
        ap.error(f"{folder}: no mic.wav")
    if not (folder / "frames.jsonl").exists() or not live_record.mic_frames(folder):
        ap.error(f"{folder}: no mic frames")
    if not any(e["kind"] == "end" for e in live_record.events(folder)):
        ap.error(f"{folder}: the call has no end; still going, or cut short")
    os.umask(0o077)  # as private as the recording
    args.out.mkdir(parents=True, exist_ok=True)
    if not subprocess.run(["git", "-C", args.out, "rev-parse"], capture_output=True).returncode:
        ap.error("--out is in a git checkout; a replay is the user's own, never a repo's")
    files = args.out / "trace.json", args.out / "voice.wav"
    for f in files:  # fresh and private, and writable before the call is billed
        f.unlink(missing_ok=True)
        f.touch()
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")  # keys live outside every checkout
    steps = load(folder)
    start = "" if any(e["kind"] == "panes" for e in live_record.events(folder)) else (
        "; recorded before the panes at a call's start were, so only those it mentioned")
    print(f"{folder.name}: {steps[-1][0]:.0f} s of sound, playing in real time{start}")
    frames, voice, cost, outcome = asyncio.run(play(steps))
    found = score(frames, needing(steps))
    files[0].write_text(json.dumps(
        {"recording": folder.name, "outcome": outcome, "cost_usd": cost, "scores": found,
         "frames": frames}, indent=1, ensure_ascii=False))
    with wave.open(str(files[1]), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(voice)
    sends = sum(f["type"] == "typed" for f in frames)
    print(f"{sends} sends, ${cost:.2f}; written to {args.out}")
    if outcome != "ok":
        print(f"the call failed ({outcome}): {[f for f in frames if f['type'] == 'error']}")
        return 2
    for kind, lines in found.items():
        print(f"{kind:<11} {len(lines)}")
        for line in lines:
            print(f"    {line}")
    return 0 if not any(found.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
