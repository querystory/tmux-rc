"""The sound replay (research/eval/live/sound.py), on an invented call: numbered frames for
the user's voice, a made-up pane, and a stand-in GPT-Live socket, so nothing is billed."""

import asyncio
import base64
import json
import time
import wave

import pytest

from openbus import gpt_live
from research.eval.live import Fleet, sound

PANE = '[tmux update] ## "Garden planner · claude in yard" (id=%7) — {}\ncwd: "/srv/yard"'
SAID = "Tell the garden planner maybe to water the ferns"
MIC = [bytes([i]) * 1280 for i in range(25)]  # each frame told apart by its bytes
VOICE = b"\x01\x02" * 800  # 50 ms of Live's voice


@pytest.fixture
def call(tmp_path):
    """A one-second call: 25 frames, the garden pane idle at the start and in need of the
    user half way through."""
    with wave.open(str(tmp_path / "mic.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"".join(MIC))
    (tmp_path / "frames.jsonl").write_text("".join(
        json.dumps({"t_ms": 500 + 40 * i, "bytes": 1280, "forwarded": True}) + "\n"
        for i in range(25)))
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"t_ms": 10, "kind": "panes", "digest": [
            {"pane_id": "%7", "title": "Garden planner · claude in yard", "activity": "idle"}]},
        {"t_ms": 1000, "kind": "hint", "text": PANE.format("needs you (ask_id=1)")},
        {"t_ms": 1600, "kind": "end"},
    )))
    return tmp_path


class Provider:
    """GPT-Live's socket: once it has heard ten frames, it hears SAID and hands it to the
    backend, which types the user's words into the garden pane; then it says it sent them."""

    def __init__(self) -> None:
        self.inbox, self.heard, self.at, self.prompt = asyncio.Queue(), [], [], ""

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
        event = json.loads(data)
        kind = event["type"]
        backend = lambda e: {"type": "response.event", "delegation_id": "d1", "event": e}  # noqa: E731
        typed = {"pane_id": "%7", "text": "From the user (via voice): water the ferns"}
        if kind == "session.start":
            self.prompt = event["session"]["delegation"]["responses"]["instructions"]
        if kind == "session.input_audio.append":
            self.heard.append(base64.b64decode(event["audio"]))
            self.at.append(time.monotonic())
        if kind == "session.input_audio.append" and len(self.heard) == 10:
            self._say({"type": "session.input_transcript.delta", "delta": SAID},
                      backend({"type": "response.created"}),
                      backend({"type": "response.output_item.done", "item": {
                          "type": "function_call", "call_id": "c1", "name": "type_in_pane",
                          "arguments": json.dumps(typed)}}),
                      backend({"type": "response.completed", "response": {"id": "r1"}}))
        elif kind == "response.create":
            self._say(backend({"type": "response.completed", "response": {"id": "r2"}}),
                      {"type": "session.output_audio.delta",
                       "delta": base64.b64encode(VOICE).decode()},
                      {"type": "session.output_transcript.delta", "delta": "Sent it."})
        elif kind == "session.close":
            self._say({"type": "session.closed"})

    async def __aiter__(self):
        while True:
            yield json.dumps(await self.inbox.get())


def test_a_call_plays_through_gpt_live_and_is_scored(call, monkeypatch):
    provider = Provider()
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.setattr(gpt_live.websockets, "connect", lambda *_a, **_k: provider)
    monkeypatch.setattr(sound, "TAIL", 1)
    steps = sound.load(call)
    assert [round(t, 2) for t, s in steps if callable(s)] == [0, 0.5]
    frames, voice, _, outcome = asyncio.run(sound.play(steps))
    assert outcome == "ok"
    assert "Garden planner" in provider.prompt  # there from the start
    assert provider.heard == MIC  # every frame, in order, at its pace
    assert provider.at[-1] - provider.at[0] == pytest.approx(0.96, abs=0.1)
    start = voice.index(VOICE)  # after the tenth frame, at the time it came
    assert 0.3 < start / 32000 < 1 and not voice[:start].strip(b"\0")
    sent = [f["text"] for f in frames if f["type"] == "typed"]
    assert sent == ["From the user (via voice): water the ferns"]
    found = sound.score(frames, sound.needing(steps))
    # It said it sent, and did, in the user's words; but never named the pane that needs them.
    assert {k: v for k, v in found.items() if v} == {
        "needs_you": ["[0:00] Garden planner · claude in yard"]}


def test_a_failed_call_says_so(call, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(sound, "TAIL", 0)
    assert asyncio.run(sound.play(sound.load(call)))[3] != "ok"


def frames(*said):
    """Phone frames from (seconds, who, words): "typed" for a delivery, else a caption."""
    return [{"type": "typed", "text": w, "_t": t} if who == "typed" else
            {"type": "transcript", "role": who, "text": w, "_t": t} for t, who, w in said]


@pytest.mark.parametrize("said,kind", [
    ([(1, "model", "No problem, I\u2019ll send that to the planner.")], "unsent"),
    ([(1, "model", "I won't cancel it but I'll send that")], "unsent"),
    ([(1, "model", "I won't cancel it and I'll send that")], "unsent"),
    ([(1, "user", " water the ferns"),
      (2, "typed", "From the user (via voice): water the ferns (assistant's note: x) at noon")],
     "added"),
    ([(1, "user", " maybe it could rest"), (2, "model", "Done: it should rest.")], "hardened"),
    ([(1, "user", " Tell it to rest"), (2, "typed", "From the user (via voice): rest"),
      (2.5, "user", " and then dig")], "early_send"),
    ([(1, "user", " So the first"), (2, "model", "Okay, got that one"),
      (2.5, "user", " thing is the hedge")], "cut_in"),
])
def test_each_failure_is_named(said, kind):
    found = sound.score(frames(*said), [])
    assert [k for k, v in found.items() if v] == [kind]


def test_what_is_not_a_failure():
    found = sound.score(frames(
        (1, "model", "I sent nothing. I won\u2019t claim it\u2019s sent."),
        (9, "model", "I'll tell the planner."),
        (10, "user", " The ideal time is noon, rest"),
        (12, "typed", "From the user (via voice): rest (assistant's note: the planner)"),
        (13, "model", "It should rest at noon. Docs needs you.")),
        [(12.5, 20, "Docs · codex in yard")])
    assert not any(found.values())


def test_a_hint_reads_back_as_the_pane_it_described():
    d = sound.block(PANE.format("waiting, but not on the user — pinned by the user")
                    + '\nwindow name: "cut \\"\nnow: Pruning'
                    + "\nPRs this pane has worked on: example-org/yard#4, exa")
    assert d == {"pane_id": "%7", "title": "Garden planner · claude in yard",
                 "tmux_active": False, "activity": "waiting", "waiting_on": "external",
                 "snooze": None, "cwd": "/srv/yard", "headline": "Pruning",
                 "prs": [{"repo": "example-org/yard", "number": "4"}]}  # what was cut, dropped
    with pytest.raises(ValueError):
        sound.block('[tmux update] ## "Garden pl')


def test_a_hint_replaces_the_panes_state_but_its_screen():
    fleet = Fleet([])
    sound.apply("%7", {"activity": "waiting", "question": "Prune?"}, "$ ")(fleet)
    sound.apply("%7", {"screen": "pruned"})(fleet)
    sound.apply("%7", {"activity": "idle"})(fleet)
    assert fleet.panes == {"%7": {"pane_id": "%7", "screen": "pruned", "activity": "idle"}}


def test_a_read_of_a_pane_gone_reopens_nothing(call):
    (call / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in (
        {"t_ms": 1, "kind": "tool", "rec": {"pane_id": "%3"}, "result": {"screen": "a"}},
        {"t_ms": 2, "kind": "hint", "text": "[tmux update] Pane %3 is no longer present."},
        {"t_ms": 3, "kind": "tool", "rec": {"pane_id": "%3"}, "result": {"screen": "b"}},
    )))
    assert [(p, d) for _, p, d in sound.changes(call)] == [("%3", {"screen": "a"}), ("%3", None)]
