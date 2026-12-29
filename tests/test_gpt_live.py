"""The Live/Responses boundary must not duplicate terminal actions or lose billing."""

import asyncio
import base64
import contextlib
import json
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import WebSocketDisconnect
from fastapi.testclient import TestClient

from openbus import dive, live_record, server
from openbus import gpt_live as G
from openbus import live as L
from tests.test_live_mode import _ScriptedWS


class Watcher:
    def __init__(self):
        self.snapshots = {"%1": [{"text": "$ "}]}

    def digest(self):
        return [
            {
                "pane_id": "%1",
                "window_index": "1",
                "label": "shell",
                "tool": "shell",
                "activity": "idle",
                "tmux_active": True,
            }
        ]

    def request_reparse(self, pane):
        pass

    def state_version(self):
        return 1

    async def wait_for_state_change(self, *a, **kw):
        await asyncio.Event().wait()


class Wire:
    def __init__(self, events=()):
        self.events = list(events)
        self.sent = []
        self.continued = asyncio.Event()

    async def send(self, data):
        event = json.loads(data)
        self.sent.append(event)
        if event["type"] == "response.create":
            self.continued.set()

    async def __aiter__(self):
        for event in self.events:
            yield json.dumps(event)


class Connection(Wire):
    """What websockets.connect opens: `first` is the provider's first message."""

    def __init__(self, first=None):
        super().__init__()
        self.first = first or {"type": "session.started"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def recv(self):
        return json.dumps(self.first)


class Browser:
    def __init__(self):
        self.messages = []

    async def send_json(self, message):
        self.messages.append(message)


def session(events=(), *, closed=True, made=None):
    meter = L._Meter("test", "test", G.ENTRY)
    meter.usage = G.Usage(G.BACKEND)
    events = [*events, {"type": "session.closed"}] if closed else events
    return G.Session(Wire(events), Browser(), Watcher(), meter, made)


async def drain(s):
    """Read a session to its end: the provider's own session.closed, which nothing asked for."""
    with pytest.raises(G.ProviderError, match="session_closed_by_provider"):
        await s.receive()


@pytest.fixture
def connect(monkeypatch):
    """A keyed OpenAI whose socket is the one given."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")

    def to(wire):
        monkeypatch.setattr(G.websockets, "connect", lambda *a, **kw: wire)
        return wire
    return to


@pytest.fixture
def app(monkeypatch):
    """The live-mode routes, turned on, over the fake watcher."""
    monkeypatch.setenv("TMUXRC_LIVE_MODE", "1")
    monkeypatch.setitem(server.app.state._state, "watcher", Watcher())
    monkeypatch.setattr(L._Meter, "finish", lambda s: None)
    return TestClient(server.app)


@pytest.fixture
def typed(monkeypatch):
    """The keys sent to panes, which reach no pane and no telemetry."""
    keys = []
    monkeypatch.setattr(L.tmux, "send_keys", lambda *a, **k: keys.append(a))
    monkeypatch.setattr(L.tmux, "server_uid", lambda: "test")
    monkeypatch.setattr(L.telemetry, "emit_action", lambda **kw: None)
    return keys


async def stop(worker):
    """Cancel it and the shared handler's delayed refreshes, which would touch the network."""
    tasks = [worker, *L._tasks]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def response(kind, **fields):
    return {
        "type": "response.event",
        "delegation_id": "delegation-1",
        "event": {"type": kind, **fields},
    }


def call(cid="call-1", args=None):
    return {
        "type": "function_call",
        "call_id": cid,
        "name": "type_in_pane",
        "arguments": json.dumps(args or {"pane_id": "%1", "text": "echo hello"}),
    }


def test_shared_audio_forwarder_reaches_the_adapter():
    """The adapter borrows live._forward_client wholesale rather than growing a second mic
    path, so it has to answer to the seam's verb BY NAME: a method spelled anything else
    is an AttributeError on the first spoken frame, and no test of the adapter's own
    methods would ever reach it. Odd-length frames are dropped rather than forwarded —
    half a PCM16 sample shifts every sample after it."""
    script = [
        {"action": "audio", "data": base64.b64encode(b"\x01\x02\x03\x04").decode()},
        {"action": "audio", "data": base64.b64encode(b"\x01").decode()},  # odd: dropped
        {"action": "stop"},
    ]

    class Mic(Browser):
        async def receive_json(self):
            return script.pop(0)

    s = session()
    asyncio.run(L._forward_client(Mic(), s, s.meter))
    assert [e["type"] for e in s.ws.sent] == ["session.input_audio.append"]
    assert base64.b64decode(s.ws.sent[0]["audio"]) == b"\x01\x02\x03\x04"


def test_typed_turn_goes_to_the_backend():
    """GPT-Live's frontend takes no text, so a typed turn is a backend user item and a
    continue; the frontend then voices the result like any other."""
    s = session()
    asyncio.run(s.send_text("find it"))
    assert [e["type"] for e in s.ws.sent] == ["response.item.create", "response.create"]
    assert s.ws.sent[0]["item"]["content"] == [{"type": "input_text", "text": "find it"}]


def test_a_pasted_image_goes_to_the_backend_with_its_turn():
    """The live-delegation guide routes images to the Responses backend, which is where
    typed turns already go: one user item, image first, then the continue."""
    s = session()
    assert s.images
    asyncio.run(s.send_text("read it", [("image/png", b"PNG")]))
    assert [e["type"] for e in s.ws.sent] == ["response.item.create", "response.create"]
    assert s.ws.sent[0]["item"]["content"] == [
        {"type": "input_image", "image_url": "data:image/png;base64,UE5H"},
        {"type": "input_text", "text": "read it"}]


def test_tools_come_from_the_shared_table_unconverted():
    """One table, every provider. live_providers.TOOLS is already plain JSON Schema — the
    seam chose that format precisely because no backend needs it translated — so the
    adapter only wraps each entry, and the google-genai enum walk this used to do is gone
    rather than rewritten."""
    defs = G.tool_definitions()
    shared = L.live_providers.tools()
    assert [d["name"] for d in defs] == [t["name"] for t in shared]
    for d, t in zip(defs, shared, strict=True):
        assert d["type"] == "function" and d["parameters"] == t["parameters"]


def test_the_paid_smoke_script_still_builds_a_meter():
    """research/live-eval/smoke_gpt_live.py is billable and opt-in, so nothing in CI runs it
    — which is exactly why a constructor change can rot it unseen. Compile it and check the
    one call the seam changed, rather than discovering the TypeError with a live session and
    a bill attached."""
    path = Path(__file__).resolve().parent.parent / "research" / "live-eval" / "smoke_gpt_live.py"
    source = path.read_text(encoding="utf-8")
    compile(source, str(path), "exec")
    assert 'live._Meter("gpt-live-smoke", "smoke", gpt_live.ENTRY)' in source


def test_usage_duration_snapshots_backend_cache_and_duplicate_completion():
    usage = G.Usage(G.BACKEND)
    for seconds in (12, 24, 24):
        usage.update({"type": "session.usage.updated", "usage": {"seconds": seconds}})
    event = response(
        "response.completed",
        response={
            "id": "r1",
            "usage": {
                "input_tokens": 1000,
                "output_tokens": 100,
                "input_tokens_details": {"cached_tokens": 800},
            },
        },
    )
    usage.update(event)
    usage.update(event)
    assert usage.in_tokens == 1000 and usage.out_tokens == 100
    assert usage.cost() == pytest.approx(
        0.02 + (200 * 0.2 + 800 * 0.02 + 100 * 1.2) / 1e6
    )
    assert not usage.final
    usage.update({"type": "session.closed", "usage": {"seconds": 25}})
    assert usage.seconds == 25 and usage.final


def test_a_handoff_and_the_backends_reply_are_recorded_and_end_the_turn(monkeypatch, tmp_path):
    """A recording shows when the voice handed off and what the backend answered. Live has
    no spoken turn boundary, so a response with no tool call to continue ends the turn:
    the audit's turns count what the session did, never 0."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "1")
    s = session([
        {"type": "session.delegation.created", "delegation": {"id": "delegation-1"}},
        response("response.created", response={"id": "r1"}),
        response("response.output_item.done", item=call()),
        response("response.completed", response={"id": "r1", "output": []}),
        response("response.completed", response={"id": "r1", "output": []}),  # repeated
        response("response.created", response={"id": "r2"}),
        response("response.output_text.delta", delta="Typed it "),
        response("response.output_text.delta", delta="in the shell."),
        response("response.completed", response={"id": "r2", "output": []}),
    ])
    s.meter.rec = live_record.start("abcdef01", G.ENTRY)
    asyncio.run(drain(s))
    assert s.meter.turns == 1  # the call's continuation is the same turn, a repeat no turn
    s.meter.rec.close()
    s.meter.rec.thread.join()
    [folder] = (tmp_path / "tmux-rc/live-audio").iterdir()
    events = [json.loads(x) for x in (folder / "events.jsonl").read_text().splitlines()]
    handoff, first, reply = (e for e in events if e["kind"] in ("handoff", "backend"))
    assert handoff["provider_event"]["delegation"] == {"id": "delegation-1"}
    assert (first["text"], reply["text"]) == ("", "Typed it in the shell.")
    assert reply["outcome"] == "response.completed" and reply["t_ms"] >= handoff["t_ms"]


def test_custom_backend_requires_explicit_rates(monkeypatch):
    for name in ("INPUT", "CACHED", "OUTPUT"):
        monkeypatch.delenv(f"TMUXRC_GPT_LIVE_{name}_PER_M", raising=False)
    with pytest.raises(G.ProviderError, match="set_tmuxrc_gpt_live_input_per_m"):
        G.Usage("another-model")


def test_completed_calls_survive_empty_response_output_and_all_results_precede_continue(
    monkeypatch, typed,
):
    monkeypatch.setattr(L.telemetry, "emit_live_turn", lambda **kw: None)

    async def run():
        s = session(
            [
                response("response.created", response={"id": "r1"}),
                response("response.function_call_arguments.done", arguments="{}"),
                response("response.output_item.done", item=call()),
                response(
                    "response.output_item.done",
                    item=call("call-2", {"pane_id": "%99", "text": "bad"}),
                ),
                response("response.completed", response={"id": "r1", "output": []}),
            ]
        )
        await drain(s)
        worker = asyncio.create_task(s.execute())
        await asyncio.wait_for(s.ws.continued.wait(), 1)
        await stop(worker)
        return s

    s = asyncio.run(run())
    assert typed == [("%1", "echo hello", True, True)]
    assert [e["type"] for e in s.ws.sent] == [
        "response.item.create",
        "response.item.create",
        "response.create",
    ]
    assert json.loads(s.ws.sent[1]["item"]["output"])["status"] == "rejected"
    assert not any(m["type"] == "turn_complete" for m in s.browser.messages)


@pytest.mark.parametrize("terminal", ["response.failed", "response.incomplete"])
def test_unsuccessful_responses_never_execute_collected_calls(terminal, monkeypatch):
    monkeypatch.setattr(L.telemetry, "emit_live_turn", lambda **kw: None)
    s = session(
        [
            response("response.output_item.done", item=call()),
            response(terminal, response={"id": "r1", "output": []}),
        ]
    )
    asyncio.run(drain(s))
    assert s.work.empty()
    assert s.browser.messages[-1]["type"] == "error"


def test_duplicate_tool_call_stops_without_typing():
    async def run():
        s = session()
        s.seen_calls.add("call-1")
        s.work.put_nowait(("delegation-1", [call()]))
        with pytest.raises(RuntimeError, match="duplicate input"):
            await s.execute()
        assert not s.ws.sent

    asyncio.run(run())


def test_a_fleet_snapshot_replaces_the_backends_pane_state_instead_of_piling_up():
    """Appended, every snapshot stayed in the backend's conversation and each later request
    re-read them all. Each one now rebuilds its instructions around the panes as they are."""
    async def run():
        s = session()
        for label in ("orchard", "quarry"):
            s.watcher.digest = lambda label=label: [{"pane_id": "%1", "label": label}]
            await s.send_context(f"[tmux update] current pane state: {label}")
        return s.ws.sent

    sent = asyncio.run(run())
    assert not any(e["type"] == "response.item.create" for e in sent)
    prompts = [e["session"]["delegation"]["responses"]["instructions"]
               for e in sent if e["type"] == "session.update"]
    assert len(prompts) == 2 and all(p.endswith(G.BACKEND_PROMPT) for p in prompts)
    assert '"quarry"' in prompts[1] and '"orchard"' not in prompts[1]


def test_a_reconnect_hands_the_backend_what_it_read_and_sent(monkeypatch):
    """A tunnel drop started a new voice session that no longer knew which page it had read;
    the phone's transcript, a line per tool call among it, is in the backend's instructions
    before restore returns (so before the next turn), and stays through later snapshots."""
    pages = iter(["", "orchard-plan"])
    monkeypatch.setattr(G.live, "_scratch_index", lambda w: next(pages))

    async def run():
        s = session()
        assert await s.restore([{"role": "user", "text": "what does the plan page say?"},
                                {"role": "tool", "text": "read_scratch orchard-plan: ok"}]) == 2
        sent = len(s.ws.sent)
        await s.send_context("[tmux update] current pane state: later")  # a new page
        assert await s.restore([{"role": "user", "text": "again"}]) == 0  # once a connection
        return sent, [e["session"]["delegation"]["responses"]["instructions"]
                      for e in s.ws.sent if e["type"] == "session.update"]

    sent, prompts = asyncio.run(run())
    assert sent == 1 and len(prompts) == 2 and "orchard-plan" in prompts[1]
    assert all('Tool call: "read_scratch orchard-plan: ok"' in p for p in prompts)


def test_a_turn_right_after_a_reconnect_reaches_the_backend_after_the_history():
    """The phone resumes and, at once, sends the turn it held: the daemon reads the turn only
    once the restored history is in the backend's instructions, then tells the phone."""
    async def run():
        s = session()
        phone = _ScriptedWS([
            {"action": "resume", "transcript": [{"role": "tool", "text": "read_pane work: ok"}]},
            {"action": "text", "text": "and now?"}, {"action": "stop"}])
        await L._client_actions(phone, s, s.meter, lambda: None)
        return phone.sent, [e["type"] for e in s.ws.sent]

    phone, provider = asyncio.run(run())
    assert provider == ["session.update", "response.item.create", "response.create"]
    assert phone[0] == {"type": "restored"}


def test_a_repeated_snapshot_still_updates_state_it_does_not_show(monkeypatch):
    """A scratch page or an inactive pane's screen is in the backend's prompt but not in
    the snapshot text, so a repeat of that text must still carry a change to either."""
    pages = iter(["", "orchard-plan"])
    monkeypatch.setattr(G.live, "_scratch_index", lambda w: next(pages))

    async def run():
        s = session()
        for _ in range(2):
            await s.send_context("[tmux update] current pane state: same")
        return [e for e in s.ws.sent if e["type"] == "session.update"]

    updates = asyncio.run(run())
    assert len(updates) == 2
    assert "orchard-plan" in updates[1]["session"]["delegation"]["responses"]["instructions"]


def test_context_is_quiet_bounded_deduplicated_and_backend_keeps_full_screen():
    async def run():
        s = session()
        s.watcher.digest = lambda: [{"pane_id": "%1", "label": "界" * 1000}]
        text = "[tmux update] " + "界" * 4000
        await s.send_context(text)
        await s.send_context(text)
        s.watcher.digest = list
        await s.send_context(text)
        return s, text

    s, text = asyncio.run(run())
    assert s.ws.sent[0]["item"]["content"][0]["text"] == text
    assert sum(e["type"] == "response.item.create" for e in s.ws.sent) == 1
    hints = [e for e in s.ws.sent if e["type"] == "session.thinking.append"]
    assert len(hints) == 2  # one change, one removal; no repeat
    assert len(hints[0]["content"].encode()) <= 480
    assert "no longer present" in hints[1]["content"]
    assert all(e.get("delegation_id") is None for e in hints)
    assert not any(e["type"] == "response.create" for e in s.ws.sent)


def test_panes_as_they_stand_at_the_start_are_never_hinted():
    # A hint per pane on a big fleet froze GPT-Live's captions and buried its instructions.
    async def run():
        s = session()
        await s.send_context("[tmux update] current pane state: a")
        quiet = list(s.ws.sent)
        s.watcher.digest = lambda: [*Watcher().digest(), {"pane_id": "%2", "label": "orchard"}]
        await s.send_context("[tmux update] current pane state: b")
        return quiet, s.ws.sent[len(quiet):]

    quiet, later = asyncio.run(run())
    assert not any(e["type"] == "session.thinking.append" for e in quiet)
    assert [e["content"] for e in later if e["type"] == "session.thinking.append"] == [
        '[tmux update] ## "orchard" (id=%2) — unknown']


def test_many_panes_changing_at_once_send_one_hint():
    """A call reconnected after a restart saw every pane change at once, and a hint each ended
    it (too_many_pending_appends). A pane that needs the user leads; the rest is counted."""
    gone = "[tmux update] Pane %1 is no longer present."

    def pane(i, size=1, **more):
        return {"pane_id": f"%{i}", "label": "x" * size, **more}

    async def hints(*digest, fail=False):
        s = session()
        s.watcher.digest = lambda: digest
        if fail:  # a failed send is sent again by the next update
            hint, s._hint = s._hint, None
            with pytest.raises(TypeError):
                await s.send_context("[tmux update] something")
            s._hint = hint
        await s.send_context("[tmux update] something")
        return [e["content"].split("\n\n") for e in s.ws.sent
                if e["type"] == "session.thinking.append"]

    assert asyncio.run(hints(pane(2), pane(3), fail=True)) == [[
        '[tmux update] ## "x" (id=%2) — unknown', '[tmux update] ## "x" (id=%3) — unknown', gone]]
    [[long, closed]] = asyncio.run(hints(pane(2, 600)))  # all of it fits: nothing counted
    assert len(long.encode()) == 400 and closed == gone
    [[urgent, closed, count]] = asyncio.run(hints(pane(3, 600), pane(2, needs_you=True)))
    assert "(id=%2)" in urgent and closed == gone and count == "[tmux update] 1 more panes changed."
    [[_, count]] = asyncio.run(hints(*[pane(i, 600) for i in range(2, 42)]))
    assert count == "[tmux update] 40 more panes changed."


def test_an_idle_panes_age_ticking_sends_no_hint_and_each_hint_is_recorded():
    """Only news reaches the voice: a pane idle a minute longer is not a change. Each hint
    sent is in the recording, to match against a transcript the provider attributes to
    the user."""
    async def run():
        s = session()
        events = []
        s.meter.rec.event = lambda kind, **fields: events.append((kind, fields))
        pane = {"pane_id": "%1", "label": "orchard tests", "activity": "idle"}
        for idle, headline in ((120, "waiting"), (180, "waiting"), (240, "tests pass")):
            s.watcher.digest = lambda idle=idle, headline=headline: [
                {**pane, "idle_seconds": idle, "headline": headline}]
            await s.send_context("[tmux update] something")
        return s, events

    s, events = asyncio.run(run())
    hints = [e["content"] for e in s.ws.sent if e["type"] == "session.thinking.append"]
    assert len(hints) == 2 and "tests pass" in hints[1]
    assert not any("idle for" in h for h in hints)
    assert [f["text"] for k, f in events if k == "hint"] == hints


def test_continuous_transcripts_keep_roles_and_gaps_without_triggering_tools():
    s = session(
        [
            {
                "type": "session.input_transcript.delta",
                "delta": "hello",
                "start_ms": 0,
                "end_ms": 500,
            },
            {
                "type": "session.output_transcript.delta",
                "delta": "yes",
                "start_ms": 300,
                "end_ms": 600,
            },
            {
                "type": "session.input_transcript.delta",
                "delta": "again",
                "start_ms": 2500,
                "end_ms": 3000,
            },
            {"type": "session.output_audio.delta", "delta": "AAA="},
        ]
    )
    asyncio.run(drain(s))
    said = [m for m in s.browser.messages if m["type"] != "user_speaking"]
    assert [m.get("role") for m in said[:3]] == ["user", "model", "user"]
    assert said[2]["new_segment"]
    assert said[3]["sample_rate"] == 16000
    assert s.work.empty() and not s.ws.sent
    assert list(s.meter.heard) == ["hello", " again"]  # a new utterance starts with a space


def test_each_of_the_users_words_tells_the_phone_they_are_speaking():
    """GPT-Live sends no event when it is talked over, so the user's captions are the sign: the
    phone drops only the backlog it holds past what is playing (test_mobile_live_audio)."""
    said = {"type": "session.input_transcript.delta", "delta": "stop", "start_ms": 0}
    voice = {"type": "session.output_transcript.delta", "delta": "okay", "start_ms": 0}
    s = session([said, {"type": "session.output_audio.delta", "delta": "AAA="}, voice,
                 {**said, "delta": " "}, {**said, "delta": "now"}])
    asyncio.run(drain(s))
    assert [m["type"] for m in s.browser.messages] == [  # the voice's own words cue nothing
        "transcript", "user_speaking", "audio", "transcript", "transcript", "transcript",
        "user_speaking"]


@pytest.mark.parametrize("disconnected", [False, True])
def test_stop_or_phone_disconnect_collects_final_usage(connect, disconnected):
    class Closing(Connection):
        def __init__(self):
            super().__init__()
            self.closed = asyncio.Event()

        async def send(self, data):
            await super().send(data)
            if self.sent[-1]["type"] == "session.close":
                self.closed.set()

        async def __aiter__(self):
            await self.closed.wait()
            yield json.dumps({"type": "session.closed", "usage": {"seconds": 10}})

    class Client(Browser):
        async def receive_json(self):
            if disconnected:
                raise WebSocketDisconnect
            return {"action": "stop"}

    wire = connect(Closing())
    meter = L._Meter("test", "test", G.ENTRY)

    client = Client()

    async def run():
        try:
            await G.run_session(client, Watcher(), meter)
        except WebSocketDisconnect:
            assert disconnected

    asyncio.run(run())
    # frame_ms: a muted phone keeps sending silence at that pace.
    assert {"type": "status", "status": "listening", "frame_ms": 40} in client.messages
    assert meter.usage.final and meter.usage.seconds == 10
    assert wire.sent[0]["type"] == "session.start"
    assert wire.sent[0]["session"]["model"] == "gpt-live-1.2"  # not just the label
    assert wire.sent[-1]["type"] == "session.close"
    assert meter.model.backend == "openai"


def test_picker_key_gating_and_route_selection(monkeypatch, app):
    entry = G.ENTRY
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert all(m["label"] != entry.label for m in server.get_version()["live_models"])
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    assert any(m["label"] == entry.label for m in server.get_version()["live_models"])
    called = []

    async def run(browser, watcher, meter):
        called.append(meter.model)

    monkeypatch.setattr(G, "run_session", run)
    with (
        app.websocket_connect(
            "/api/live-mode?" + urlencode({"model": entry.label})
        ) as ws,
        pytest.raises(WebSocketDisconnect),
    ):
        ws.receive_json()
    assert called == [entry]  # the adapter, carrying the model id the user picked


@pytest.mark.parametrize("error,expected", [
    ({"code": "invalid_api_key", "message": "private terminal context"}, "invalid_api_key"),
    ({"code": "secret context!"}, "unknown_error"), ({}, "unknown_error"),
    ("private terminal context", "unknown_error"), (None, "unknown_error"),
])
def test_provider_errors_expose_only_sanitized_code(error, expected):
    s = session([{"type": "error", "code": "invalid_api_key", "error": error}])
    with pytest.raises(G.ProviderError, match=r"^GPT-Live: " + expected + "$"):
        asyncio.run(s.receive())
    assert not s.ws.sent


def test_startup_error_preserves_code(connect):
    connect(Connection({"type": "error", "error": {
        "code": "model_not_found", "message": "private context"}}))
    with pytest.raises(G.ProviderError, match=r"^GPT-Live: model_not_found$"):
        asyncio.run(G.run_session(Browser(), Watcher(), L._Meter("test", "test", G.ENTRY)))


# Selection is by LABEL against the offered menu now, not by a TMUXRC_LIVE_MODEL default:
# live_providers.find() answers for the table's entries and GPT-Live is routed by its own
# label, only when its key is present. The safety property these cases were written for is
# unchanged — a pick the server never offered must not open a session.
@pytest.mark.parametrize("selection,key", [
    (G.ENTRY.label, False),          # GPT-Live with no key: offered by neither source
    ("No Such Model", False),  # a label from neither source
    ("No Such Model", True),
])
def test_unavailable_model_never_connects(monkeypatch, app, selection, key):
    if key:
        monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    else:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def unexpected(*args):
        pytest.fail("Unavailable model must not connect")

    monkeypatch.setattr(G, "run_session", unexpected)
    monkeypatch.setattr(L, "_run_session", unexpected)
    # Refused BEFORE the accept: a 1008 close carrying the reason, not an accepted socket
    # that then apologises. Nothing was offered, so there is no session to open and no mic
    # to stream — closing first is what makes "never connects" true rather than merely said.
    url = "/api/live-mode?" + urlencode({"model": selection})
    with (
        pytest.raises(WebSocketDisconnect) as refused,
        app.websocket_connect(url) as ws,
    ):
        ws.receive_json()
    assert refused.value.code == 1008


def test_a_dive_notes_what_the_user_says_is_wrong_with_or_without_steps(monkeypatch):
    made, flags, ran, audited = dive.Dive(None), [], [], []
    s = session(made=made)

    async def flag(words):
        flags.append(words)
        return len(flags) < 2  # as when recording is off

    async def run(steps):
        ran.append(steps)
        if ran[2:]:  # why can quote the user, and the audit leaves this machine
            return {"status": "stopped", "reason": 'They said: "hunter2"'}
        return {"status": "ok"}
    monkeypatch.setattr(L, "_audit", lambda _, action, **k: audited.append(
        (action, k["outcome"], k["detail"])))
    made.flag, made.run = flag, run

    async def go():
        for steps, noted in ([], "noted"), (
                [{"do": "back"}], "not noted: calls are not being recorded"):
            assert await s.ui({"steps": steps, "problem": "the export is broken"}, {}) == {
                "status": "ok", "problem": noted}
        assert (await s.ui({"steps": [], "problem": " "}, {}))["status"] == "rejected"
        # A step may type a password, so its arguments stay out of what telemetry may export.
        worker = asyncio.create_task(s.execute())
        steps = [{"do": "type", "ref": 1, "text": "hunter2"}, {"do": "hunter2"}]
        s.work.put_nowait(("delegation-1", [{**call("c1", {"steps": steps}), "name": "ui"}]))
        await asyncio.wait_for(s.ws.continued.wait(), 1)
        audits = audited[:]
        # What the first is told of a correction, only a later response has read.

        async def told(_):
            made.more = 900
            ran.append(made.order)
            return {"status": "stopped"}
        s.orders["d"], made.run = 600, told
        for ids in (("c2", "c3"), ("c4",)):
            s.ws.continued.clear()
            s.work.put_nowait(("d", [{**call(i, {"steps": steps}), "name": "ui"} for i in ids]))
            await asyncio.wait_for(s.ws.continued.wait(), 1)
        assert ran[-3:] == [("d", 600), ("d", 600), ("d", 900)]
        await stop(worker)
        assert "[ui]" in s.meter._transcript()
        assert "hunter2" not in s.meter._transcript()
        assert audits == [("live_ui", "stopped", "type, ?")]
    asyncio.run(go())
    assert flags == ["the export is broken"] * 2
    assert ran[:2] == [[], [{"do": "back"}]]


def test_what_became_of_a_dives_request_goes_to_the_backend_and_the_voice():
    made = dive.Dive(None)
    s = session(made=made)

    async def go():
        end = asyncio.get_running_loop().create_future()
        made.late.add(end)
        await made.ended(end, "Done: send for docs", 1, "done")
        # A phone that comes back leaves its prompt alone: the call never stopped.
        assert await s.restore([{"role": "user", "text": "hello"}]) == 0
    asyncio.run(go())
    told, spoken = s.ws.sent
    assert told["session"]["delegation"]["responses"]["instructions"].endswith(
        "Done: send for docs")
    assert spoken == {"type": "session.commentary.append", "delegation_id": None,
                      "content": "Done: send for docs"}


def test_a_dives_backend_has_what_was_said_and_done_in_order():
    """GPT-Live's own version can end on old words, which had a cancelled press made again."""
    made = dive.Dive(None)

    def said(who, words, start):
        return {"type": f"session.{who}_transcript.delta", "delta": words,
                "start_ms": start, "end_ms": start + 300}

    async def go():
        s = session(made=made)
        phone = s.browser.send_json

        async def taken(message):  # slow or not, words count from when they were said
            assert "Press the" in made.spoken[0][1]
            await phone(message)
        s.browser.send_json = taken

        async def hear(*events):
            s.ws.events = [*events, {"type": "session.closed"}]
            await drain(s)
        await hear(said("input", "Press the", 0), said("output", "Pressing", 200),
                   said("input", " merge button", 400))
        made.past.append(["", "Not done: cancelled"])
        await hear(said("input", " there", 800))
        send = s.ws.send

        async def slow(event):  # and the last words come while the ones before still go out
            s.ws.send = send
            await hear(said("input", "No, go on", 9000))
            await send(event)
        s.ws.send = slow
        await asyncio.sleep(0.5)
        return s.ws.sent[-1]["session"]["delegation"]["responses"]["instructions"]
    assert asyncio.run(go()).endswith("""
User u1: Press the merge button
You, aloud: Pressing
Not done: cancelled
User u2: there
User u3: No, go on""")


def test_a_dive_keeps_its_own_prompt_when_a_pane_changes_as_it_starts(connect, monkeypatch):
    made, wire, news, phone = dive.Dive(None), connect(Connection()), iter(range(9)), Browser()
    phone.receive_json = asyncio.Event().wait
    monkeypatch.setattr(Watcher, "state_version", lambda _: next(news))
    monkeypatch.setattr(L, "_pane_context", lambda *_, **__: "ordinary Live's")

    at_close = []

    async def close(_):  # which waits for the final usage
        at_close.append(made.hung_up)
    monkeypatch.setattr(G.Session, "close", close)

    async def call(*_):  # while its watch reads on
        made.screen = "as it is now"
        return "wss://example.org"
    monkeypatch.setattr(G, "_call", call)

    async def go():
        made.work = [asyncio.ensure_future(asyncio.Event().wait())]
        await G.run_session(phone, Watcher(), L._Meter("test", "test", G.ENTRY), dive=made)
    with pytest.raises(G.ProviderError, match="closed"):
        asyncio.run(go())
    prompts = [e["session"]["delegation"]["responses"]["instructions"] for e in wire.sent
               if e["type"] == "session.update"]
    assert len(prompts) == 1
    assert "as it is now\n\nNow: " in prompts[0]
    assert at_close == [True]


class Backend(Wire):
    """With the provider's room: messages stay in it, results until the reply that reads them."""

    async def send(self, data):
        await super().send(data)
        start = max((n for n, e in enumerate(self.sent) if e["type"] == "response.create"),
                    default=0)
        held = [json.dumps(e["item"]) for n, e in enumerate(self.sent) if "item" in e and (
            n >= start or e["item"]["type"] == "message")]
        assert len(held) <= 128
        assert sum(map(len, held)) <= 4194304


@pytest.mark.parametrize("made", [None, dive.Dive])
def test_a_call_goes_on_however_much_it_showed_and_was_told(monkeypatch, made):
    monkeypatch.setattr(L, "_audit", lambda *_, **__: None)
    s = session(made=made and made(None))
    s.ws = Backend()
    image = {"mime": "image/png", "data": base64.b64encode(b"x" * 1_050_000).decode()}
    turns = [{"action": "text", "text": "read it", "images": [image]}] * 5 + [
        {"action": "text", "text": "and"}] * 150
    shown, ids, text = [], iter(range(999)), [""]

    async def run(_):
        s.dive.shots = shown.pop(0)
        return {"status": "ok", "screen": text[0]}
    if made:
        s.dive.run = run
    monkeypatch.setattr(L, "_read_scratch", lambda *_: {"status": "ok", "text": text[0]})

    async def results(*shots):
        """What the calls of one response give back, each having shown these."""
        shown[:] = map(list, shots)
        before = len(s.ws.sent)
        s.ws.continued.clear()
        s.work.put_nowait(("d", [{**call(f"c{next(ids)}", {"steps": [{"do": "back"}]}),
                                  "name": "ui" if made else "read_scratch"} for _ in shots]))
        await asyncio.wait_for(s.ws.continued.wait(), 5)
        *items, _ = s.ws.sent[before:]
        assert len(items) == len(shots)
        return [e["item"]["output"] for e in items]

    async def go():
        worker = asyncio.create_task(s.execute())
        first = await results([b"page", b"last"])
        for _ in range(150):
            await results([b"x" * 200_000])
        none = await results([])
        taken = []
        for turn in turns:
            phone, before = _ScriptedWS([turn, {"action": "stop"}]), len(s.ws.sent)
            await L._client_actions(phone, s, s.meter, lambda: None)
            refused = [m["message"] for m in phone.sent if m.get("refused")]
            assert all("not sent" in m for m in refused)
            assert [e["type"] for e in s.ws.sent[before:]] == (
                [] if refused else ["response.item.create", "response.create"])
            taken.append(not refused)
        for n in range(20):  # after what the user's own hands do, too
            await s.send_context(f"[tmux update] after your input {n}")
        full = await results([b"x" * 400_000] * 5 + [b"last"])
        both = await results(*[[b"x" * 400_000] * 3] * 2)
        # The longest text a result has: a page's, or a screen's 400 controls of 90 letters.
        text[0] = "\U0001f680" * L.SCRATCH_TEXT_CHARS if made is None else "\u3042" * 36_000
        await results(*[[b"x" * 400_000]] * G.RESULTS)
        before = len(s.ws.sent)
        s.work.put_nowait(("d", [call(f"over{n}") for n in range(G.RESULTS + 1)]))
        with pytest.raises(G.ProviderError, match="too_many_tool_calls"):
            await asyncio.wait_for(worker, 5)
        assert len(s.ws.sent) == before
        return first, none, taken, full, both
    [first], [none], taken, [full], both = asyncio.run(go())
    fit = 1 if made else 2  # of the turns with an image
    assert taken == [n < fit or 5 <= n < 5 + G.MESSAGES - fit for n in range(len(turns))]
    if made:  # each once, with its call; when they are too many, the newest
        assert [part.get("image_url", "")[-8:] for part in first] == ["cGFnZQ==", "bGFzdA==", ""]
        assert len(none) == 1
        assert [part["type"] for part in full] == ["input_text", *["input_image"] * 5, "input_text"]
        assert "No room" in full[0]["text"]
        assert full[5]["image_url"].endswith("bGFzdA==")
        assert [[part["type"] for part in out] for out in both] == [
            ["input_text", "input_image", "input_image", "input_text"]] * 2


def test_a_dives_order_goes_as_far_as_it_was_handed_over_however_slow_the_phone():
    made = dive.Dive(None)

    async def go():
        s = session(made=made)

        async def never(_):
            await asyncio.Event().wait()
        s.browser.send_json = never
        s.ws.events = [
            {"type": "session.input_transcript.delta", "delta": "run it", "start_ms": 400},
            {"type": "session.delegation.created", "offset_ms": 600, "delegation": {"id": "d"}},
            {"type": "session.input_transcript.delta", "delta": " later", "start_ms": 800},
            {"type": "session.closed"}]
        async with asyncio.timeout(1):
            await drain(s)
        return s.orders["d"], made.said_at
    assert asyncio.run(go()) == (600, 800)


def test_a_page_coming_back_to_an_ended_dive_does_not_start_another(monkeypatch, app):
    """Two phones would otherwise end each other's for as long as both kept trying."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.setattr(G, "run_session", None)  # nothing may get that far
    url = "/api/live-mode?mode=dive&session=gone&model=GPT-Live%201.2"
    with pytest.raises(WebSocketDisconnect) as ended, app.websocket_connect(url) as ws:
        ws.receive_json()
    assert (ended.value.code, ended.value.reason) == (1008, "That Dive has ended")


@pytest.mark.parametrize(("at", "done"), [
    ("before", []), ("offer", ["browser"]), ("post", ["browser", "paid"]), ("end", ["browser"])])
def test_a_replaced_dive_stops_wherever_its_start_had_got_to(monkeypatch, app, at, done):
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    calls = []

    async def replaced(here):
        if here == at:
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(
                dive.Line.current.end("Another Dive started")))
            await asyncio.sleep(5)

    class Earlier:
        async def end(self, _):
            if at == "before":
                await dive.Line.current.end("Another Dive started")

    class Made(dive.Dive):
        def __init__(self):
            super().__init__(None)

        async def offer(self):
            await replaced("offer")
            if at == "end":
                await asyncio.sleep(5)

        async def accept(self, _):
            calls.append("accepted")

    @contextlib.asynccontextmanager
    async def surface(*_):
        calls.append("browser")
        yield Made()

    async def post(*_, **__):
        calls.append("paid")
        await replaced("post")
    monkeypatch.setattr(dive, "surface", surface)
    monkeypatch.setattr(dive.Line, "current", Earlier())
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    url = "/api/live-mode?mode=dive&fresh=1&session=new&model=GPT-Live%201.2"
    with pytest.raises(WebSocketDisconnect) as ended, app.websocket_connect(url) as ws:
        if at == "end":  # the user's own
            ws.send_json({"action": "stop"})
        while True:
            assert ws.receive_json()["type"] == "status"
    assert (ended.value.code, ended.value.reason) == (
        (1000, "") if at == "end" else (1008, "Another Dive started"))
    assert calls == done


@pytest.mark.parametrize("stuck", [False, True])
def test_a_dive_cut_off_says_why_and_is_accounted_for_whatever_the_phone_does(
        monkeypatch, app, stuck):
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.setattr(dive, "CLOSE_SECONDS", 0.3)  # for the last word and the close together
    finished, cut = [], []
    monkeypatch.setattr(L._Meter, "finish", lambda _: finished.append(time.monotonic()))

    @contextlib.asynccontextmanager
    async def surface(*_):
        yield dive.Dive(None)

    class Stalled:
        async def close(self, *_):
            await asyncio.sleep(9)
        receive_json = send_json = close

    async def session(line, *_, **__):
        await line.send_json({"type": "status", "status": "listening"})
        if stuck:  # coming back, with what it missed not yet through
            line._to(Stalled())
            await line.telling.acquire()
        cut.append(time.monotonic())
        raise dive.live_providers.Unreachable("The call's sound and picture were cut off")
    monkeypatch.setattr(dive, "surface", surface)
    monkeypatch.setattr(G, "run_session", session)
    told = []
    url = "/api/live-mode?mode=dive&fresh=1&session=new&model=GPT-Live%201.2"
    with pytest.raises(WebSocketDisconnect), app.websocket_connect(url) as ws:
        while True:
            told.append(ws.receive_json())
    assert [m.get("status") or m["message"] for m in told] == ["connecting", "listening", *(
        [] if stuck else ["The call's sound and picture were cut off"])]
    assert finished[0] - cut[0] < 0.55


def test_provider_diagnostic_reaches_browser(monkeypatch, app):
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")

    async def fail(*args):
        raise G.ProviderError({"error": {"code": "invalid_api_key", "message": "private context"}})

    monkeypatch.setattr(G, "run_session", fail)
    with app.websocket_connect("/api/live-mode?model=GPT-Live%201.2") as ws:
        assert ws.receive_json() == {"type": "error", "message": "GPT-Live: invalid_api_key"}


@pytest.mark.parametrize("status,code", [
    (401, "invalid_api_key"), (403, "permission_denied"), (404, "endpoint_not_found"),
    (429, "rate_limit_exceeded"), (503, "handshake_failed"),
])
def test_http_handshake_error_is_sanitized(connect, status, code):
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    class Refused(Connection):
        async def __aenter__(self):
            raise G.websockets.exceptions.InvalidStatus(
                Response(status, "private reason", Headers(), body=b"private body")
            )

    connect(Refused())
    with pytest.raises(G.ProviderError, match=r"^GPT-Live: " + code + "$"):
        asyncio.run(G.run_session(Browser(), Watcher(), L._Meter("test", "test", G.ENTRY)))


@pytest.mark.parametrize("rate", ["bad", "nan", "inf", "-1"])
def test_invalid_backend_rates_have_safe_diagnostics(monkeypatch, rate):
    monkeypatch.setenv("TMUXRC_GPT_LIVE_INPUT_PER_M", rate)
    with pytest.raises(G.ProviderError, match=r"^GPT-Live: set_tmuxrc_gpt_live_input_per_m$"):
        G.Usage(G.BACKEND)


def test_full_tool_queue_reports_overload_without_running_more_actions():
    s = session([
        response("response.output_item.done", item=call()),
        response("response.completed", response={"id": "r1", "output": []}),
    ])
    for _ in range(s.work.maxsize):
        s.work.put_nowait(("delegation-1", [call()]))
    with pytest.raises(G.ProviderError, match=r"^GPT-Live: terminal_queue_full$"):
        asyncio.run(s.receive())
    assert not s.ws.sent
    assert s.work.qsize() == s.work.maxsize


def test_invalid_configuration_still_marks_openai_telemetry(monkeypatch):
    """Even a session that dies in configuration is billed to the right provider — and it
    must be EMITTABLE, which is the part only a real turn boundary used to exercise. The
    adapter rides the seam's one emit path, so its stand-in entry supplies model/provider
    and `details` may carry only fields that path has no parameter for: a `details` key
    shadowing a real parameter is a duplicate-kwarg TypeError, and a bare string left in
    meter.model an AttributeError — both invisible until a live call."""
    emitted = []
    monkeypatch.setattr(L.telemetry, "emit_live_turn", lambda **k: emitted.append(k))
    monkeypatch.setenv("OPENAI_API_KEY", "test-not-a-key")
    monkeypatch.setenv("TMUXRC_GPT_LIVE_INPUT_PER_M", "invalid")
    meter = L._Meter("test", "test", G.ENTRY)
    with pytest.raises(G.ProviderError):
        asyncio.run(G.run_session(Browser(), Watcher(), meter))
    assert meter.model is G.ENTRY  # the adapter must not replace it with a bare id
    assert meter.details == {
        "backend_model": G.BACKEND, "voice_seconds": 0.0, "usage_final": False,
    }
    meter._emit(final=True)
    assert emitted[0]["provider"] == "openai"
    assert emitted[0]["model"] == G.ENTRY.model
    assert emitted[0]["backend_model"] == G.BACKEND


def test_concurrent_snapshot_dedup_survives_post_action_context():
    async def run():
        s = session()
        original_send = s.ws.send

        async def slow_send(data):
            await asyncio.sleep(0)
            await original_send(data)

        s.ws.send = slow_send
        snapshot = "[tmux update] current pane state: same screen"
        action = "[tmux update] shell (%1) after your input: new screen"
        await asyncio.gather(s.send_context(snapshot), s.send_context(snapshot))
        await s.send_context(action)
        await s.send_context(snapshot)
        updates = [e for e in s.ws.sent if e["type"] in ("session.update", "response.item.create")]
        assert len(updates) == 2
        assert not [e for e in s.ws.sent if e["type"] == "session.thinking.append"]

    asyncio.run(run())


def test_provider_eof_is_a_drop():
    s = session(closed=False)
    with pytest.raises(G.ProviderError, match="connection_closed_without_session_closed"):
        asyncio.run(s.receive())
    assert not s.meter.usage.final


def test_an_unasked_session_closed_is_an_error_not_a_stop():
    """A provider ending the session must not look like the user's stop, which deletes the
    parked cards and closes 1000 so the client gives up. Its usage still counts as final."""
    s = session()
    asyncio.run(drain(s))
    assert s.meter.usage.final


def test_provider_eof_propagates_from_running_session(connect):
    class Client(Browser):
        async def receive_json(self):
            await asyncio.Event().wait()

    wire = connect(Connection())
    meter = L._Meter("test", "test", G.ENTRY)
    with pytest.raises(G.ProviderError, match="connection_closed_without_session_closed"):
        asyncio.run(G.run_session(Client(), Watcher(), meter))
    assert not meter.usage.final
    assert wire.sent[-1]["type"] == "session.close"


def test_a_missing_key_is_an_error_not_a_stop(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(L.live_providers.Unreachable, match="OPENAI_API_KEY"):
        asyncio.run(G.run_session(Browser(), Watcher(), L._Meter("test", "test", G.ENTRY)))


def test_one_delegation_types_into_one_pane(monkeypatch, typed):
    """GPT-Live's request is its delegation, not the transcript, which streams meanwhile."""
    monkeypatch.setattr(L, "_labels", lambda w: {"%1": "shell", "%2": "docs"})

    async def run():
        s = session()
        worker = asyncio.create_task(s.execute())
        unencoded = {**call("c0"), "arguments": {"pane_id": "%2", "text": "v"}}  # refused
        for batch in [("delegation-1", [unencoded]),
                      ("delegation-1", [call("c1", {"pane_id": "%1", "text": "w"})]),
                      ("delegation-2", [call("c2", {"pane_id": "%2", "text": "x"})]),
                      ("delegation-1", [call("c3", {"pane_id": "%2", "text": "y"})])]:
            s.work.put_nowait(batch)
            await asyncio.wait_for(s.ws.continued.wait(), 1)  # the batch's continuation
            s.ws.continued.clear()
        await stop(worker)
        return s

    s = asyncio.run(run())
    assert typed == [("%1", "w", True, True), ("%2", "x", True, True)]  # interleaved: A, B, A
    assert json.loads(s.ws.sent[-2]["item"]["output"])["status"] == "rejected"


def test_two_composer_turns_are_two_requests(monkeypatch, typed):
    """A composer turn has no delegation id, so its request is the meter's: a turn typed once
    the last one has finished is a new one and can reach another pane. One typed while an
    earlier turn is still going (its calls, or the continuation they asked for, even after a
    later turn's own reply has ended) shares its request: fail closed."""
    monkeypatch.setattr(L, "_labels", lambda w: {"%1": "shell", "%2": "docs"})

    def composer(kind, **fields):
        return {**response(kind, **fields), "delegation_id": None}

    async def turn(s, n, pane, *, finish=True):
        await s.send_text("now there")
        s.ws.continued.clear()  # the turn's own response.create
        await L._transcript(s.browser, s.meter, "user", "now there")
        s.ws.events = [composer("response.created", response={"id": f"r{n}"}),
                       composer("response.output_item.done", item=call(f"c{n}", {
                           "pane_id": pane, "text": "x"})),
                       composer("response.completed", response={"id": f"r{n}"}),
                       {"type": "session.closed"}]
        await drain(s)
        await asyncio.wait_for(s.ws.continued.wait(), 1)  # its calls ran; asked to go on
        s.ws.continued.clear()
        if finish:  # the continuation ends the turn, calling nothing more
            s.ws.events = [composer("response.completed", response={"id": f"r{n}+"}),
                           {"type": "session.closed"}]
            await drain(s)

    async def run():
        s = session()
        worker = asyncio.create_task(s.execute())
        await turn(s, 1, "%1")
        await turn(s, 2, "%2")  # the first turn is over: a request of its own
        await turn(s, 3, "%1", finish=False)
        await s.send_text("and here")  # before that continuation's response even starts
        assert not s.meter.answered
        s.ws.events = [composer("response.completed", response={"id": "r4"}),  # it answers
                       {"type": "session.closed"}]
        await drain(s)
        await s.send_text("and there")  # the third turn's continuation is still to come
        assert not s.meter.answered
        for n in ("3+", "5"):  # that continuation, then the last turn's reply, end both
            s.ws.events = [composer("response.completed", response={"id": f"r{n}"}),
                           {"type": "session.closed"}]
            await drain(s)
        await s.send_text("now somewhere else")
        assert s.meter.answered
        await stop(worker)

    asyncio.run(run())
    assert [t[0] for t in typed] == ["%1", "%2", "%1"]


def test_a_phone_that_stops_sending_frames_ends_the_session():
    """A muted phone still sends a frame every 40 ms (silence), so frames that stop mean the
    phone is gone, even when a relay holds its socket open: the session ends as if it had
    closed, rather than narrating to nobody. Muted silence and a stop are not that."""
    silence = {"action": "audio", "data": base64.b64encode(bytes(1280)).decode()}

    class Mic(Browser):
        def __init__(self, script):
            super().__init__()
            self.script = script

        async def receive_json(self):
            await asyncio.sleep(0.02)
            if self.script:
                return self.script.pop(0)
            await asyncio.Event().wait()  # a socket that is open but silent

    events = []

    class Rec:
        def mic(self, *a):
            pass

        def event(self, kind, **fields):
            events.append(kind)

    s = session()
    s.meter.rec = Rec()
    asyncio.run(L._forward_client(Mic([silence] * 10 + [{"action": "stop"}]), s, s.meter, 0.1))
    assert len(s.ws.sent) == 10 and not events
    with pytest.raises(WebSocketDisconnect):
        asyncio.run(L._forward_client(Mic([silence, {"action": "viewing", "on": False}]),
                                      s, s.meter, 0.1))
    assert events == ["idle_end"]

    class Stuck(Mic):  # a typed turn whose echo never gets through
        async def send_json(self, message):
            await asyncio.Event().wait()

    with pytest.raises(WebSocketDisconnect):
        asyncio.run(L._forward_client(Stuck([silence, {"action": "text", "text": "hi"}]),
                                      s, s.meter, 0.1))
    assert events == ["idle_end", "transcript", "idle_end"]


def test_a_flushed_backlog_is_paced_within_the_providers_rule(monkeypatch):
    """An uplink that stalls and then flushes its backlog (10 s of audio in 4 s) must not
    reach GPT-Live faster than it allows: 1.2x real time with bursts of at most 5 s. After
    the 3 s allowance input goes at real time, and the frames past it are recorded as late."""
    frame = bytes(1280)  # 40 ms of 16 kHz PCM16 silence
    arrivals = [i * 0.04 for i in range(50)]  # 2 s at real time
    arrivals += [12 + i * 0.016 for i in range(250)]  # 10 s stall, then 10 s in 4 s
    arrivals += [16 + i * 0.04 for i in range(100)]  # real time again
    clock, now = iter(arrivals), [0.0]
    script = [{"action": "audio", "data": base64.b64encode(frame).decode()}] * len(arrivals)

    class Mic(Browser):
        async def receive_json(self):
            if not script:
                return {"action": "stop"}
            now[0] = next(clock)
            return script.pop()

    class Rec:
        def __init__(self):
            self.frames = []

        def mic(self, pcm, dropped=None, lost_ms=None):
            self.frames.append((now[0], dropped))

    monkeypatch.setattr(G.time, "monotonic", lambda: now[0])
    s = session()
    s.meter.rec = Rec()
    asyncio.run(L._forward_client(Mic(), s, s.meter))
    sent = [t for t, dropped in s.meter.rec.frames if not dropped]
    assert {d for _, d in s.meter.rec.frames} == {None, "late"}
    assert len(s.ws.sent) == len(sent)
    for i, start in enumerate(sent):  # every window: 3 s allowance, then under 1.2x
        for j in range(i, len(sent)):
            assert (j - i + 1) * 0.04 <= G.BURST_SECONDS + 1.2 * (sent[j] - start)


def test_an_audio_rate_limit_does_not_end_the_session():
    """GPT-Live keeps the session after input_audio_rate_limit_exceeded (it only dropped
    some audio), so the adapter keeps it too, records it, and tells the phone nothing."""
    limited = {"type": "error", "error": {"type": "invalid_request_error",
                                          "code": "input_audio_rate_limit_exceeded"}}
    voice = {"type": "session.output_audio.delta", "delta": base64.b64encode(bytes(4)).decode()}
    s = session([limited, voice])
    asyncio.run(drain(s))
    assert [m["type"] for m in s.browser.messages] == ["audio"]
