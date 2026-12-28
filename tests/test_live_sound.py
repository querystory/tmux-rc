"""The sound replay (research/eval/live/sound.py), on an invented call: a synthetic tone for
the user's voice, a made-up pane, and a stand-in GPT-Live socket, so nothing is billed."""

import asyncio
import json
import math
import struct
import wave

import pytest

from openbus import gpt_live
from research.eval.live import sound

PANE = '[tmux update] ## "Garden planner · claude in yard" (id=%7) — {}\ncwd: "/srv/yard"'
SAID = "Tell the garden planner maybe to water the ferns"


@pytest.fixture
def call(tmp_path):
    """A one-second call: 25 frames of a tone, the garden pane idle from the start and in
    need of the user half way through."""
    tone = b"".join(struct.pack("<h", int(8000 * math.sin(i / 8))) for i in range(640))
    with wave.open(str(tmp_path / "mic.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(tone * 25)
    (tmp_path / "frames.jsonl").write_text("".join(
        json.dumps({"t_ms": 500 + 40 * i, "bytes": 1280, "forwarded": True}) + "\n"
        for i in range(25)))
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"t_ms": 10, "kind": "hint", "text": PANE.format("idle")},
        {"t_ms": 1000, "kind": "hint", "text": PANE.format("needs you (ask_id=1)")},
    )))
    return tmp_path


class Provider:
    """GPT-Live's socket: once it has heard ten frames, it hears SAID and hands it to the
    backend, which types the user's words into the garden pane; then it says it sent them."""

    def __init__(self) -> None:
        self.inbox, self.frames = asyncio.Queue(), 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a) -> None:
        pass

    async def recv(self) -> str:
        return json.dumps({"type": "session.started"})

    def _say(self, *events) -> None:
        for e in events:
            self.inbox.put_nowait(e)

    async def send(self, data: str) -> None:
        kind = json.loads(data)["type"]
        self.frames += kind == "session.input_audio.append"
        backend = lambda e: {"type": "response.event", "delegation_id": "d1", "event": e}  # noqa: E731
        typed = {"pane_id": "%7", "text": "From the user (via voice): water the ferns"}
        if kind == "session.input_audio.append" and self.frames == 10:
            self._say({"type": "session.input_transcript.delta", "delta": SAID},
                      backend({"type": "response.created"}),
                      backend({"type": "response.output_item.done", "item": {
                          "type": "function_call", "call_id": "c1", "name": "type_in_pane",
                          "arguments": json.dumps(typed)}}),
                      backend({"type": "response.completed", "response": {"id": "r1"}}))
        elif kind == "response.create":
            self._say(backend({"type": "response.completed", "response": {"id": "r2"}}),
                      {"type": "session.output_transcript.delta", "delta": "Sent it."})
        elif kind == "session.close":
            self._say({"type": "session.closed"})

    async def __aiter__(self):
        while True:
            yield json.dumps(await self.inbox.get())


def test_a_call_plays_through_gpt_live_and_is_scored(call, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.setattr(gpt_live.websockets, "connect", lambda *_a, **_k: Provider())
    monkeypatch.setattr(sound, "TAIL", 1)
    steps = sound.load(call)
    assert [round(t, 2) for t, s in steps if callable(s)] == [0, 0.5]  # before its first frame
    frames, voice, _ = asyncio.run(sound.play(steps))
    sent = [f["text"] for f in frames if f["type"] == "typed"]
    assert sent == ["From the user (via voice): water the ferns"]
    found = sound.score(frames, sound.needing(steps))
    # It said it sent, and did, in the user's words; but never named the pane that needs them.
    assert {k: v for k, v in found.items() if v} == {
        "needs_you": ["[0:00] Garden planner · claude in yard"]}
    assert not voice  # the stand-in has no voice


def frames(*said):
    """Phone frames from (seconds, who, words): "typed" for a delivery, else a caption."""
    return [{"type": "typed", "text": w, "_t": t} if who == "typed" else
            {"type": "transcript", "role": who, "text": w, "_t": t} for t, who, w in said]


@pytest.mark.parametrize("said,kind", [
    ([(1, "model", "I'll send that to the planner.")], "unsent"),
    ([(1, "user", " water the ferns"),
      (2, "typed", "From the user (via voice): water the ferns at noon")], "added"),
    ([(1, "user", " maybe it could rest"), (2, "model", "Done: it should rest.")], "hardened"),
    ([(1, "user", " Tell it to rest"), (2, "typed", "From the user (via voice): rest"),
      (2.2, "user", " and then"), (3.6, "user", " dig")], "early_send"),
    ([(1, "user", " So the first"), (2, "model", "Okay, got that one"), (2.3, "user", " thing"),
      (3.6, "user", " is the hedge")], "cut_in"),
])
def test_each_failure_is_named(said, kind):
    found = sound.score(frames(*said), [])
    assert [k for k, v in found.items() if v] == [kind]


def test_a_denial_or_a_send_is_no_unkept_promise():
    found = sound.score(frames((1, "model", "I sent nothing."),
                               (9, "model", "I'll tell the planner."),
                               (12, "typed", "rest")), [])
    assert not any(found.values())


def test_a_hint_reads_back_as_the_pane_it_described():
    d = sound.block(PANE.format("waiting, but not on the user — pinned by the user")
                    + "\nnow: Pruning\nPRs this pane has worked on: example-org/yard#4, exa")
    assert d == {"pane_id": "%7", "title": "Garden planner · claude in yard",
                 "tmux_active": False, "activity": "waiting", "waiting_on": "external",
                 "snooze": None, "cwd": "/srv/yard", "headline": "Pruning",
                 "prs": [{"repo": "example-org/yard", "number": "4"}]}  # the cut one dropped
