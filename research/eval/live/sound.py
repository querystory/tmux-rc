"""Play a recorded Live call's sound into GPT-Live again, and score what Live said and sent.
Billed: GPT-Live by the minute, the call's length, plus its backend.

    python -m research.eval.live.sound <recording> --out DIR

A recording is a folder openbus.live_record wrote (a name under its root will do). The phone
sends the call's mic frames when they first arrived, through live.live_mode and
gpt_live.run_session as a real call does, while the fleet changes as the call saw it: each
pane appears with its first [tmux update] hint and changes with each later one, and shows
the screens Live read during the call. Only what the call recorded is known, so the fleet is
the panes it mentioned. Cards are approved at once, as a user who taps Send.

The user's words are fixed: they still answer what Live said then, not now. What is scored
is what that cannot change (see score()). Writes trace.json (everything the phone was
sent, the scores and the cost) and voice.wav (what Live said) to --out, which, like the
recording, is the user's own and stays out of the repo. Rationale: research/eval/README.md.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import sys
import time
import wave
from functools import partial
from pathlib import Path

from dotenv import load_dotenv

from openbus import gpt_live, live_record

from . import Fleet, Phone, replay

GAP = 1.5  # seconds of silence that end a stretch of speech, as gpt_live's captions take it
TAIL = 20  # seconds the call stays up after its last frame, for the answer it was waiting on
HEDGES = ("maybe", "might", "perhaps", "probably", "not sure", "idea", "what if", "why don't",
          "i think")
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
        elif key in LINES:  # quoted, unless the cut fell inside the quotes
            quoted = key in ("window name", "cwd") and len(value) > 1 and value[-1] == '"'
            d[LINES[key]] = json.loads(value) if quoted else value
    return d


def changes(folder: Path) -> list[tuple[float, str, dict | None]]:
    """What the call saw of the fleet, as (ms, pane, change): a hint's pane state, a screen
    Live read ({"screen": ...}), or None for a pane gone."""
    out = []
    for e in live_record.events(folder):
        if e["kind"] == "hint" and (gone := re.match(
                r"\[tmux update\] Pane (%\d+) is no longer present", e["text"])):
            out.append((e["t_ms"], gone[1], None))
        elif e["kind"] == "hint" and "(id=%" in e["text"]:
            d = block(e["text"])
            out.append((e["t_ms"], d.pop("pane_id"), d))
        elif e["kind"] == "tool" and "screen" in (e.get("result") or {}):
            out.append((e["t_ms"], (e.get("rec") or {}).get("pane_id"),
                        {"screen": e["result"]["screen"]}))
    return out


def apply(pane: str, change: dict | None, screen: str | None = None):
    """A step that makes one change to the replay's fleet. A new pane shows `screen`, the
    first the call read of it, so a read earlier than the call's finds something."""
    def step(fleet: Fleet) -> None:
        if change is None:
            fleet.panes.pop(pane, None)
        else:
            fleet.panes[pane] = {**fleet.panes.get(pane, {"pane_id": pane, "screen": screen}),
                                 **change}
        fleet.version += 1
    return step


class SoundPhone(Phone):
    """The phone, playing (seconds, step) pairs from "listening" on: PCM is a mic frame, a
    callable a change to the fleet. Every frame it is sent is kept with its time (`_t`, from
    "listening"), but Live's voice, which goes to `voice`; a card is approved at once."""

    def __init__(self, *args, voice: bytearray) -> None:
        super().__init__(*args)
        self.voice, self.t0 = voice, 0.0
        self.listening, self.taps = asyncio.Event(), asyncio.Queue()

    async def send_json(self, frame: dict) -> None:
        if frame.get("status") == "listening" and not self.listening.is_set():
            self.t0 = time.monotonic()
            self.listening.set()
        if frame["type"] == "audio":
            self.voice += base64.b64decode(frame["data"])
            return
        if frame["type"] == "propose":
            self.taps.put_nowait(frame["id"])
        t = time.monotonic() - self.t0 if self.listening.is_set() else 0.0
        self.trace.frames.append({**frame, "_turn": 0, "_t": t})

    async def receive_json(self) -> dict:
        await self.listening.wait()
        while not self.taps.empty() or self.steps:
            if not self.taps.empty():
                return {"action": "approve", "id": self.taps.get_nowait(), "ok": True}
            at, step = self.steps[0]
            if (wait := self.t0 + at - time.monotonic()) > 0:
                await asyncio.sleep(min(wait, 0.1))  # a card may come up meanwhile
                continue
            self.steps.pop(0)
            if callable(step):
                step(self.fleet)
            else:
                return {"action": "audio", "data": base64.b64encode(step).decode()}
        await asyncio.sleep(TAIL)
        return {"action": "stop"}


def words(text: str) -> list[str]:
    return re.findall(r"[\w']+", text.casefold().replace("’", "'"))


def stretches(frames: list[dict], role: str) -> list[list]:
    """[start, end, words said] of each stretch of one side's speech, by its captions'
    arrival: a new one after GAP seconds without a word."""
    out = []
    for f in frames:
        if f["type"] == "transcript" and f["role"] == role:
            if out and f["_t"] - out[-1][1] <= GAP:
                out[-1][1:] = f["_t"], out[-1][2] + f["text"]
            else:
                out.append([f["_t"], f["_t"], f["text"]])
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
      to 30 s after;
    - added: a word under the user's label they had not said by then;
    - hardened: "should" (must, need to, have to) said or sent more often than the user said
      it in the 90 s before, when they hedged (maybe, might, ...);
    - early_send: delivered while the user was still talking (more words within GAP after);
    - cut_in: Live began three words or more while the user was in the middle of talking;
    - needs_you: a pane came to need the user, and Live never said a word of its title (five
      letters or more) while it did."""
    user, model = stretches(frames, "user"), stretches(frames, "model")
    sends = [f for f in frames if f["type"] == "typed"]
    out = {k: [] for k in ("unsent", "added", "hardened", "early_send", "cut_in", "needs_you")}

    def at(t: float) -> str:
        return f"[{int(t) // 60}:{int(t) % 60:02d}]"

    def talking(t: float) -> bool:
        return any(s < t and e > t + GAP for s, e, _ in user)

    def heard(start: float, end: float) -> str:
        return "".join(f["text"] for f in frames if f["type"] == "transcript"
                       and f["role"] == "user" and start <= f["_t"] <= end)

    for f in sends:
        label, colon, said = f["text"].partition(":")
        if colon and label.casefold().startswith("from the user"):
            known = set(words(heard(0, f["_t"])))
            if added := [w for w in words(said) if w not in known]:
                out["added"].append(f"{at(f['_t'])} {' '.join(added)}")
        if talking(f["_t"]):
            out["early_send"].append(f"{at(f['_t'])} {f['text'][:120]}")
    for start, _, said in model:
        low = said.casefold()
        if len(words(said)) >= 3 and talking(start):
            out["cut_in"].append(f"{at(start)} {said[:120]}")
        if PROMISE.search(low) and not DENIAL.search(low) and not any(
                -15 <= f["_t"] - start <= 30 for f in sends):
            out["unsent"].append(f"{at(start)} {said[:120]}")
    for t, text, who in [(f["_t"], f["text"], "sent") for f in sends] + [
            (s, said, "said") for s, _, said in model]:
        before = heard(t - 90, t).casefold()
        if any(h in before for h in HEDGES) and len(MUSTS.findall(text.casefold())) > len(
                MUSTS.findall(before)):
            out["hardened"].append(f"{at(t)} {who}: {text[:120]}")
    for start, end, title in needs:
        names = {w for w in words(title.split(" · ")[0]) if len(w) >= 5}
        if not any(start <= s <= end and names & set(words(said)) for s, _, said in model):
            out["needs_you"].append(f"{at(start)} {title}")
    return out


def load(folder: Path) -> list[tuple[float, object]]:
    """The call as the phone's steps: its mic frames and fleet changes, in seconds from its
    first frame; changes before it are made at once."""
    frames, seen = live_record.mic_frames(folder), changes(folder)
    zero, first = frames[0][0], {}
    for _, p, d in seen:
        first.setdefault(p, (d or {}).get("screen"))
    steps = [((t - zero) / 1000, pcm) for t, pcm in frames] + [
        (max(0, t - zero) / 1000, apply(p, d, first[p])) for t, p, d in seen]
    return sorted(steps, key=lambda s: (s[0], not callable(s[1])))  # a change before a frame


async def play(steps: list) -> tuple[list[dict], bytes, float]:
    """The call's steps through GPT-Live: the frames the phone got, Live's voice and the
    session's cost in dollars."""
    voice = bytearray()
    trace = await replay(Fleet([]), steps, None, model=gpt_live.ENTRY,
                         phone=partial(SoundPhone, voice=voice),
                         seconds=steps[-1][0] + TAIL + 120)
    cost = next((a.get("cost_usd", 0) for a in trace.audits
                 if a["action"] == "live_session" and "cost_usd" in a), 0)
    return trace.frames, bytes(voice), cost


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m research.eval.live.sound")
    ap.add_argument("recording", type=Path, help="a live_record folder, or its name")
    ap.add_argument("--out", type=Path, required=True,
                    help="where trace.json and voice.wav go; never inside the repo")
    args = ap.parse_args()
    folder = args.recording if args.recording.is_dir() else live_record.root() / args.recording
    if not (folder / "mic.wav").exists():
        ap.error(f"{folder}: no mic.wav")
    load_dotenv(Path.home() / ".config/tmux-rc/openai.env")  # keys live outside every checkout
    steps = load(folder)
    print(f"{folder.name}: {steps[-1][0]:.0f} s of sound, playing in real time")
    frames, voice, cost = asyncio.run(play(steps))
    found = score(frames, needing(steps))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "trace.json").write_text(json.dumps(
        {"recording": folder.name, "cost_usd": cost, "scores": found, "frames": frames},
        indent=1, ensure_ascii=False))
    with wave.open(str(args.out / "voice.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(voice)
    sends = sum(f["type"] == "typed" for f in frames)
    print(f"{sends} sends, ${cost:.2f}; written to {args.out}")
    for kind, lines in found.items():
        print(f"{kind:<11} {len(lines)}")
        for line in lines:
            print(f"    {line}")
    return 0 if not any(found.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
