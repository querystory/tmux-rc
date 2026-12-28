"""Live Mode recordings, on synthetic tones: what the phone sent lands in mic.wav at the
rate it was captured, every frame's fate in frames.jsonl, and nothing breaks the session."""

import asyncio
import base64
import itertools
import json
import math
import struct
import threading
import time
import wave

import pytest

import openbus.live as L
from openbus import gpt_live, live_record
from tests.test_live_mode import _FC, _WS, _ScriptedWS, _Watcher
from tests.test_live_mode import _Session as _Answers


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "1")
    return tmp_path / "tmux-rc/live-audio"


def tone(ms: int, rate: int = 16000) -> bytes:
    n = rate * ms // 1000
    return struct.pack(f"<{n}h", *(int(8000 * math.sin(i / 10)) for i in range(n)))


def settle(rec):
    """Wait for every write queued so far, the folder's claim first among them."""
    flushed = threading.Event()
    rec._put(flushed.set)
    flushed.wait()


def done(rec):
    rec.close()
    rec.thread.join()


def lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def recorded(session="abcdef0123456789"):
    """A session's meter, recording."""
    meter = L._Meter(session, None, gpt_live.ENTRY)
    meter.rec = live_record.start(session, gpt_live.ENTRY)
    return meter


class _Session:
    def __init__(self):
        self.audio = []

    async def send_audio(self, pcm):
        self.audio.append(pcm)


def test_a_session_records_what_the_phone_sent_and_each_frame(state):
    meter = recorded()
    frame = tone(40)
    b64 = base64.b64encode(frame).decode()
    session = _Session()
    ws = _ScriptedWS([*[{"action": "audio", "data": b64}] * 24,
                      {"action": "audio", "data": "A"},
                      {"action": "audio", "data": b64, "lost_ms": 120},
                      {"action": "stop"}])
    asyncio.run(L._forward_client(ws, session, meter))
    asyncio.run(L._transcript(ws, meter, "user", "hello there", start_ms=0, end_ms=400))
    meter.rec.model(tone(100, 24000), 24000)
    meter.rec.event("end", reason="stop")
    done(meter.rec)

    [folder] = state.iterdir()
    assert folder.name.endswith("-abcdef01-1")
    assert session.audio == [frame] * 25  # forwarding unchanged
    with wave.open(str(folder / "mic.wav")) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() == 25 * 640  # one second of 40 ms frames: plays at speed
        assert w.readframes(640) == frame
    with wave.open(str(folder / "model.wav")) as w:
        assert (w.getframerate(), w.getnframes()) == (24000, 2400)
    [model] = lines(folder / "model_frames.jsonl")  # its arrival, as a mic frame's
    assert model["bytes"] == 4800 and model["t_ms"] >= 0
    frames = lines(folder / "frames.jsonl")
    assert len(frames) == 26 and frames[0]["bytes"] == 1280 and frames[0]["forwarded"]
    assert frames[24] == {**frames[24], "forwarded": False, "dropped": "undecodable"}
    assert frames[25]["client_lost_ms"] == 120
    assert all(a["t_ms"] <= b["t_ms"] for a, b in itertools.pairwise(frames))
    events = lines(folder / "events.jsonl")
    assert [e["kind"] for e in events] == ["start", "transcript", "end"]
    assert events[0]["model"] == gpt_live.ENTRY.model
    assert events[1] | {"role": "user", "text": "hello there", "end_ms": 400} == events[1]


def test_audio_during_a_reconnect_is_recorded_as_dropped(state):
    meter = recorded("s1")
    ws = _ScriptedWS([{"action": "audio", "data": base64.b64encode(tone(40)).decode()},
                      {"action": "stop"}])
    assert asyncio.run(L._hold(ws, 5, meter)) is False
    done(meter.rec)
    [folder] = state.iterdir()
    assert lines(folder / "frames.jsonl")[0]["dropped"] == "reconnecting"


def test_a_dive_reads_back_with_what_the_user_said_was_wrong_first(state, monkeypatch):
    monkeypatch.setattr(live_record, "PICTURES_BYTES", 10)
    rec = live_record.start("s1", gpt_live.ENTRY)
    jpeg = base64.b64encode(b"sixsix").decode()
    kept = rec.picture(jpeg)
    assert rec.picture(jpeg) == kept  # a still screen is one file
    assert rec.picture(base64.b64encode(b"two").decode()) != kept  # though at the same moment
    assert rec.picture(base64.b64encode(b"5more").decode()) is None  # no room left
    rec.event("transcript", role="user", text="open", new_segment=True)
    rec.event("transcript", role="user", text=" the docs one" + " or" * 300 + " its test")
    rec.event("step", step={"do": "click", "page": 1}, result="ok", picture=kept, reason=None)
    rec.event("prompt", text="long")
    rec.event("flag", words="that is \x1b[31mthe wrong one", screen="long")
    settle(rec)
    [folder] = state.iterdir()
    assert [p.read_bytes() for p in sorted(folder.glob("*.jpg"))] == [b"sixsix", b"two"]
    text = live_record.timeline(folder)  # while the call goes on
    done(rec)
    first, _, rest = text.partition("The call")
    assert "1 flagged" in first
    assert "words=that is  [31mthe wrong one" in first
    assert 'before: [0:00]   step step={"do": "click", "page": 1} result=ok' in first
    assert "USER: open the docs one or" in rest
    assert " or its test\n" in rest  # to the last word
    assert "long" not in text


def test_off_records_nothing(state, monkeypatch):
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "0")
    rec = live_record.start("s1", gpt_live.ENTRY)
    rec.mic(tone(40))
    assert rec.picture("eA==") is None
    rec.close()
    assert not state.exists()


def test_old_sessions_are_pruned_by_count_and_size(state, monkeypatch):
    state.mkdir(parents=True)
    for i in range(5):
        (state / f"2026010{i}-000000-x-1").mkdir()
        (state / f"2026010{i}-000000-x-1" / "mic.wav").write_bytes(b"\0" * 100)
    monkeypatch.setattr(live_record, "KEEP", 4)
    done(live_record.start("new", gpt_live.ENTRY))
    assert sorted(d.name[:8] for d in state.iterdir())[:3] == ["20260102", "20260103", "20260104"]
    [new] = [d for d in state.iterdir() if not d.name.startswith("2026010")]
    monkeypatch.setattr(live_record, "MAX_BYTES", (new / "events.jsonl").stat().st_size + 100)
    done(live_record.start("new", gpt_live.ENTRY))
    assert len([d for d in state.iterdir() if not d.name.startswith("2026010")]) == 2
    old = [d.name for d in state.iterdir() if d.name.startswith("2026010")]
    assert old == ["20260104-000000-x-1"]


def test_a_session_still_recording_is_never_pruned(state, monkeypatch):
    monkeypatch.setattr(live_record, "KEEP", 1)
    first = live_record.start("one", gpt_live.ENTRY)
    settle(first)
    done(live_record.start("two", gpt_live.ENTRY))
    assert first.folder.exists()
    done(first)


def test_a_failing_disk_never_breaks_the_session(state, caplog, monkeypatch):
    state.parent.mkdir(parents=True)
    state.write_text("")  # a file where the recordings go: no folder can be made
    rec = live_record.start("s1", gpt_live.ENTRY)
    rec.mic(tone(40))  # logged once, then every write is a no-op
    until = time.monotonic() + 5
    while rec.on() and time.monotonic() < until:
        time.sleep(0.01)
    assert not rec.on()  # so nobody is told that it was noted
    rec.event("end")
    done(rec)
    rec.mic(tone(40))  # after the end too
    assert caplog.text.count("recording to") == 1
    assert rec.folder not in live_record._active


def test_a_stuck_disk_drops_writes_instead_of_queueing_forever(state, monkeypatch, caplog):
    monkeypatch.setattr(live_record, "BACKLOG", 3)
    rec = live_record.Recorder("s1")
    gate = threading.Event()
    rec._put(gate.wait)  # the disk hangs on the first write
    for _ in range(10):
        rec.event("x")  # never blocks the caller
    gate.set()
    rec.thread.join()
    assert "fell behind" in caplog.text


def test_sessions_starting_together_each_get_a_folder_none_prunes(state, monkeypatch):
    monkeypatch.setattr(live_record, "KEEP", 2)
    recs = [live_record.start("same", gpt_live.ENTRY) for _ in range(8)]  # 8 threads racing
    for r in recs:
        settle(r)
    assert len({r.folder for r in recs}) == 8
    assert all(r.folder.exists() for r in recs)
    for r in recs:
        done(r)


def test_a_tool_call_is_recorded_with_its_target_text_and_result(state, monkeypatch):
    """Heard and done line up in one file: each call's name, pane, full text and answer."""
    monkeypatch.setattr(L.tmux, "send_keys", lambda *a, **k: None)
    monkeypatch.setattr(L.telemetry, "emit_action", lambda **k: None)
    meter = recorded()
    fc = _FC(args={"pane_id": "%1", "text": "run the tests"})
    asyncio.run(L._handle_tool_call(_WS(), _Answers(), fc, _Watcher(), meter))
    done(meter.rec)
    [folder] = state.iterdir()
    [tool] = [e for e in lines(folder / "events.jsonl") if e["kind"] == "tool"]
    assert tool["tool"] == "type_in_pane"
    assert tool["rec"] | {"pane_id": "%1", "keys": "run the tests"} == tool["rec"]
    assert tool["result"]["status"] == "sent"
