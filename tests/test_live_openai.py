"""The OpenAI Realtime adapter against a scripted WebSocket: every wire event we depend on
maps to the provider-neutral Event live.py consumes, the three sends carry exactly what
the protocol needs (24 kHz audio, a reply-less context item, a tool result that asks for
the follow-up turn at the right moment), and the resampler is length- and value-correct.
The real API is exercised by research/live-eval/harness_openai.py."""

import asyncio
import base64
import json
import struct

import pytest

import openbus.live_providers as P


class _WS:
    """Scripted server: `script` is what the server sends; `sent` collects what we send."""

    def __init__(self, script=()):
        self.script = [json.dumps(m) for m in script]
        self.sent = []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.script:
            raise StopAsyncIteration
        return self.script.pop(0)


def _run(coro):
    return asyncio.run(coro)


async def _drain(session):
    return [e async for e in session.events()]


def _pcm(*samples):
    return struct.pack(f"<{len(samples)}h", *samples)


def test_resampler_length_and_values():
    # 2 in → 3 out; a constant stays constant; a ramp interpolates linearly.
    assert P.resample_16k_to_24k(_pcm(100, 100, 100, 100)) == _pcm(
        100, 100, 100, 100, 100, 100
    )
    ramp = P.resample_16k_to_24k(_pcm(0, 300, 600, 900))
    assert struct.unpack("<6h", ramp) == (
        0,
        200,
        400,
        600,
        800,
        900,
    )  # last holds (no successor)
    assert len(P.resample_16k_to_24k(b"\0" * 4096 * 2)) == 6144 * 2
    assert (
        P.resample_16k_to_24k(b"\1\0") == b"\1\0"
    )  # too short to interpolate: pass through


@pytest.mark.parametrize(
    "pcm", [b"", b"\xff", _pcm(123), _pcm(123) + b"\xff", _pcm(0, 300) + b"\xff"]
)
def test_resampler_discards_incomplete_samples(pcm):
    normalized = pcm[:len(pcm) & ~1]
    result = P.resample_16k_to_24k(pcm)
    assert result == P.resample_16k_to_24k(normalized)
    assert len(result) % 2 == 0


@pytest.mark.parametrize("pcm", [b"", b"\xff"])
def test_send_audio_skips_frames_without_a_complete_sample(pcm):
    ws = _WS()
    _run(P._OpenAISession(ws).send_audio(pcm))
    assert ws.sent == []


def test_send_audio_resamples_and_base64s():
    ws = _WS()
    _run(P._OpenAISession(ws).send_audio(_pcm(0, 300, 600, 900)))
    (m,) = ws.sent
    assert m["type"] == "input_audio_buffer.append"
    assert base64.b64decode(m["audio"]) == P.resample_16k_to_24k(_pcm(0, 300, 600, 900))


def test_send_context_is_a_system_item_with_no_response():
    ws = _WS()
    _run(P._OpenAISession(ws).send_context("[tmux update] x"))
    assert [m["type"] for m in ws.sent] == [
        "conversation.item.create"
    ]  # no response.create
    item = ws.sent[0]["item"]
    assert item["role"] == "system" and item["content"] == [
        {"type": "input_text", "text": "[tmux update] x"}
    ]


def test_tool_result_requests_follow_up_now_or_after_active_response():
    call = P.ToolCall("call_1", "type_in_pane", {"pane_id": "%1", "text": "y"})
    # Idle: output item then response.create straight away.
    ws = _WS()
    _run(P._OpenAISession(ws).send_tool_result(call, {"status": "done"}))
    assert [m["type"] for m in ws.sent] == [
        "conversation.item.create",
        "response.create",
    ]
    assert ws.sent[0]["item"] == {
        "type": "function_call_output",
        "call_id": "call_1",
        "output": json.dumps({"status": "done"}),
    }
    # Mid-response: deferred until that response's done, else the API rejects it.
    ws = _WS([{"type": "response.created"}, {"type": "response.done", "response": {}}])
    s = P._OpenAISession(ws)

    async def scenario():
        gen = s.events()
        # The script has response.created first; events() consumes it silently and yields
        # nothing until response.done. Interleave: send the tool result after created.
        ws.script = [json.dumps({"type": "response.created"})]
        assert [e async for e in gen] == []  # created consumed, no yield
        assert s._active is True
        await s.send_tool_result(call, {"status": "done"})
        assert [m["type"] for m in ws.sent] == ["conversation.item.create"]  # deferred
        ws.script = [json.dumps({"type": "response.done", "response": {}})]
        kinds = [e.kind async for e in s.events()]
        assert kinds == ["usage", "turn_complete"]
        assert [m["type"] for m in ws.sent][-1] == "response.create"  # released at done
        assert s._active is True  # ...and active again, so nothing else asks meanwhile

    _run(scenario())


def test_a_request_that_lost_to_a_server_response_is_retried_at_its_done():
    """A typed turn's response.create can race one the server started from voice activity;
    the rejection defers it to that response's done instead of dropping the turn."""
    busy = {"type": "error", "error": {"code": "conversation_already_has_active_response"}}
    ws = _WS([busy, {"type": "response.done", "response": {}}])
    _run(_drain(P._OpenAISession(ws)))
    assert [m["type"] for m in ws.sent] == ["response.create"]


def test_a_typed_turn_carries_its_images_as_data_urls_ahead_of_the_text():
    ws = _WS()
    _run(P._OpenAISession(ws).send_text("read it", [("image/jpeg", b"JPG"), ("image/png", b"PNG")]))
    assert [m["type"] for m in ws.sent] == ["conversation.item.create", "response.create"]
    assert ws.sent[0]["item"] == {"type": "message", "role": "user", "content": [
        {"type": "input_image", "image_url": "data:image/jpeg;base64,SlBH"},
        {"type": "input_image", "image_url": "data:image/png;base64,UE5H"},
        {"type": "input_text", "text": "read it"}]}


def test_gemini_images_land_as_context_before_the_typed_text():
    """Client content, not realtime video: a video frame races the text (measured on 2.5:
    the model answered before it saw the frame). Only Vertex sessions take images."""
    calls = []

    class Live:
        async def send_client_content(self, **kw):
            calls.append(("content", kw))

        async def send_realtime_input(self, **kw):
            calls.append(("realtime", kw))

    _run(P._GeminiSession(Live(), images=True).send_text("read it", [("image/png", b"PNG")]))
    (kind, content), realtime = calls
    assert kind == "content" and content["turn_complete"] is False
    assert content["turns"].parts[0].inline_data.data == b"PNG"
    assert realtime == ("realtime", {"text": "read it"})


def test_a_refused_request_does_not_leave_the_session_waiting():
    """If Realtime refuses our response.create outright, no response is coming: the next
    typed turn must ask again rather than wait for a done that never arrives."""
    ws = _WS()
    s = P._OpenAISession(ws)
    _run(s.send_text("one"))
    ask = ws.sent[-1]["event_id"]
    ws.script = [json.dumps({"type": "error", "error": {"code": "x", "event_id": ask}})]
    _run(s.send_text("two"))  # queued behind the ask that is about to be refused
    _run(_drain(s))
    assert [m["type"] for m in ws.sent].count("response.create") == 2  # one replacement
    assert s._pending is False


def test_events_map_to_neutral_kinds_and_usage_accumulates():
    audio = base64.b64encode(b"\1\2\3\4").decode()
    usage1 = {
        "input_token_details": {
            "text_tokens": 100,
            "audio_tokens": 50,
            "cached_tokens": 40,
            "cached_tokens_details": {"text_tokens": 30, "audio_tokens": 10},
        },
        "output_token_details": {"text_tokens": 10, "audio_tokens": 200},
    }
    usage2 = {
        "input_token_details": {"text_tokens": 120, "audio_tokens": 30},
        "output_token_details": {"text_tokens": 5, "audio_tokens": 100},
    }
    ws = _WS(
        [
            {"type": "session.created"},
            {"type": "response.created"},
            {"type": "response.output_audio.delta", "delta": audio},
            {"type": "response.output_audio_transcript.delta", "delta": "Typing "},
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "transcript": "say yes",
            },
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c9",
                "name": "type_in_pane",
                "arguments": json.dumps({"pane_id": "%1", "text": "y"}),
            },
            {"type": "error", "error": {"message": "benign"}},
            {"type": "response.done", "response": {"usage": usage1}},
            {"type": "input_audio_buffer.speech_started"},
            {"type": "response.done", "response": {"usage": usage2}},
        ]
    )
    evs = _run(_drain(P._OpenAISession(ws)))
    kinds = [e.kind for e in evs]
    assert kinds == [
        "audio",
        "transcript",
        "transcript",
        "tool_call",
        "usage",
        "turn_complete",
        "interrupted",
        "usage",
        "turn_complete",
    ]
    assert evs[0].data == b"\1\2\3\4"
    assert (evs[1].role, evs[1].text) == ("model", "Typing ")
    assert (evs[2].role, evs[2].text) == ("user", "say yes")
    assert evs[3].call == P.ToolCall(
        "c9", "type_in_pane", {"pane_id": "%1", "text": "y"}
    )
    # Per-response usage is SUMMED into connection totals; cached input moves out of the
    # text/audio input buckets into its own two (usage2 reports no cache: all uncached).
    assert evs[4].usage == P.Split(70, 10, 40, 200, 30, 10)
    assert evs[7].usage == P.Split(190, 15, 70, 300, 30, 10)
    assert ws.sent == []  # a benign error is logged, never answered or fatal


def test_calls_made_together_get_one_follow_up_once_all_are_answered():
    """A recap asks for a window and the page list at once; the reply is asked for once both
    answers are in, never between them (a half recap, then a second reply)."""
    calls = [{"type": "response.function_call_arguments.done", "call_id": c, "name": n,
              "arguments": "{}"} for c, n in (("c1", "read_pane"), ("c2", "read_scratch"))]
    ws = _WS([*calls, {"type": "response.done", "response": {}}])
    s = P._OpenAISession(ws)
    evs = _run(_drain(s))
    asks = lambda: [e["type"] for e in ws.sent if e["type"] == "response.create"]  # noqa: E731
    _run(s.send_tool_result(evs[0].call, {"status": "ok"}))
    assert asks() == []  # one of the two answered: no reply yet
    _run(s.send_tool_result(evs[1].call, {"status": "ok"}))
    assert asks() == ["response.create"]



def test_a_call_announced_after_another_was_answered_still_holds_the_follow_up():
    """The window read is answered while its response still streams; the page lookup is
    announced after, and the response ends before that lookup is answered: one follow-up,
    once both are in."""
    ws = _WS([{"type": "response.created"}, {"type": "response.function_call_arguments.done",
              "call_id": "c1", "name": "read_pane", "arguments": "{}"}])
    s = P._OpenAISession(ws)
    asks = lambda: [e["type"] for e in ws.sent if e["type"] == "response.create"]  # noqa: E731
    (first,) = _run(_drain(s))
    _run(s.send_tool_result(first.call, {"status": "ok"}))
    ws.script += [json.dumps(e) for e in [
        {"type": "response.function_call_arguments.done", "call_id": "c2",
         "name": "read_scratch", "arguments": "{}"},
        {"type": "response.done", "response": {"output": [{"type": "function_call"}]}}]]
    second = _run(_drain(s))[0]
    assert asks() == []  # the response ended with the page lookup unanswered
    _run(s.send_tool_result(second.call, {"status": "ok"}))
    assert asks() == ["response.create"]
    ws.script += [json.dumps({"type": "response.created"}),
                  json.dumps({"type": "response.done", "response": {}})]
    _run(_drain(s))
    assert asks() == ["response.create"]  # the recap ends; nothing new asks for another


def test_unparseable_tool_arguments_pass_through_for_rejection():
    ws = _WS(
        [
            {
                "type": "response.function_call_arguments.done",
                "call_id": "c",
                "name": "press_key",
                "arguments": "{not json",
            }
        ]
    )
    (ev,) = _run(_drain(P._OpenAISession(ws)))
    assert ev.call.args == "{not json"  # live._handle_tool_call rejects non-dict args


def test_gemini_accepts_the_shared_json_schema_unconverted():
    """The seam keeps ONE tool table in plain JSON Schema, with lowercase `type` values, on
    the stated grounds that google-genai coerces them — which is the whole reason the
    adapter has no conversion step and gpt_live could delete its own. That claim is
    load-bearing and lives in a comment, so it is checked here: google.genai's Type is a
    CaseInSensitiveEnum today, and if a release ever stops coercing, the default Gemini
    connection would fail while BUILDING its config, before any socket opens — a failure
    no OpenAI-side test would see."""
    from google.genai import types

    # Lowercase at the SOURCE, because OpenAI Realtime takes these verbatim and has no
    # tolerance; Gemini is the side that coerces. The shared table is therefore written in
    # the unforgiving format and the forgiving backend adapts, which is the only ordering
    # that lets one table serve both without a conversion step.
    assert P.TOOLS[0]["parameters"]["type"] == "object"
    assert P.TOOLS[0]["parameters"]["properties"]["pane_id"]["type"] == "string"

    declared = [types.FunctionDeclaration(**t) for t in P.TOOLS]
    assert [f.name for f in declared] == [t["name"] for t in P.TOOLS]
    schema = declared[0].parameters
    assert schema.type == types.Type.OBJECT
    assert schema.properties["pane_id"].type == types.Type.STRING
    assert schema.properties["press_enter"].type == types.Type.BOOLEAN
    # press_key's whitelist has to survive the trip too — it is the guardrail that keeps
    # the model from inventing a chord, so an enum dropped in translation is a real hole.
    assert declared[1].parameters.properties["key"].enum == list(P.KEYS)


def test_openai_endpoint_shapes(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    url, hdr = P.openai_endpoint(P.LiveModel("x", "gpt-realtime-2.1-mini", "openai"))
    assert url == "wss://api.openai.com/v1/realtime?model=gpt-realtime-2.1-mini"
    assert hdr == {"Authorization": "Bearer sk-test"}
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-test")
    for ep in (
        "https://foo.cognitiveservices.azure.com/",
        "foo.cognitiveservices.azure.com",
        "https://foo.openai.azure.com/openai/v1/",
    ):
        monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", ep)
        url, hdr = P.openai_endpoint(
            P.LiveModel("x", "gpt-realtime-2.1", "azure-openai")
        )
        assert (
            url
            == f"wss://{ep.replace('https://', '').split('/')[0]}"
            "/openai/v1/realtime?model=gpt-realtime-2.1"
        )
        assert hdr == {"api-key": "az-test"}


@pytest.mark.parametrize("ep", [
    "https://example.com",                       # a plain stranger
    "https://foo.openai.azure.com.evil.test",    # the real suffix, buried mid-host
    "https://foo.openai.azure.com@evil.test",    # userinfo hiding the real authority
    "https://openai.azure.com.example.com/x",    # a path can't rescue a wrong host
    "foo.azure.com",                             # an Azure domain, but not a resource host
])
def test_azure_key_never_leaves_for_a_non_resource_host(monkeypatch, ep):
    """The api-key is about to be sent to whatever AZURE_OPENAI_ENDPOINT names, so the name
    is checked against the documented resource domains BEFORE the request exists. It is
    operator config rather than user input, so the realistic failure is a pasted or mistyped
    host — but that failure hands a live credential to a stranger and cannot be undone once
    the request is out. Unreachable, not a retryable error: no attempt count fixes a wrong
    host, and the message has to name the rule."""
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "az-test")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", ep)
    with pytest.raises(P.Unreachable, match="not an Azure resource host"):
        P.openai_endpoint(P.LiveModel("x", "gpt-realtime-2.1", "azure-openai"))


def test_openai_backends_gate_on_their_keys(monkeypatch):
    table = [
        {"label": "GPT", "model": "gpt-realtime-2.1", "backend": "openai"},
        {
            "label": "GPT (Azure)",
            "model": "gpt-realtime-2.1",
            "backend": "azure-openai",
        },
    ]
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps(table))
    for v in ("OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT"):
        monkeypatch.delenv(v, raising=False)
    def voice():
        return [m.label for m in P.models() if m.available() and not m.text]

    assert voice() == []
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")  # key alone is not enough for Azure
    assert voice() == ["GPT"]
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "h")
    assert voice() == ["GPT", "GPT (Azure)"]
    # no rates given → 2.5's card, visibly
    assert next(m for m in P.models() if m.label == "GPT").hint == (
        "OpenAI · $3/$12 per 1M audio"
    )


def test_typed_turn_is_a_user_item_answered_in_voice(monkeypatch):
    """The composer in a voice session: a typed turn is a user item and one response."""
    import websockets

    monkeypatch.setenv("OPENAI_API_KEY", "k")
    ws = _WS([{"type": "response.output_audio_transcript.delta", "delta": "Found it"}])

    class _Open:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return ws

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(websockets, "connect", _Open)

    async def go():
        async with P.connect(P.LiveModel("GPT", "gpt-realtime", "openai"), "p") as s:
            await s.send_text("find my session")
            await s.send_text("and the other one")  # before response.created: waits
            return await _drain(s)

    events = _run(go())
    update, item, respond, second = ws.sent
    assert update["session"]["output_modalities"] == ["audio"]
    assert item["item"] == {"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": "find my session"}]}
    assert respond["type"] == "response.create"
    assert second["item"]["content"][0]["text"] == "and the other one"  # no second create
    assert [(e.kind, e.role, e.text) for e in events] == [("transcript", "model", "Found it")]


def test_handshake_rejection_is_unreachable_not_retryable(monkeypatch):
    import websockets

    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv(
        "AZURE_OPENAI_ENDPOINT", "https://foo.cognitiveservices.azure.com"
    )

    class _Resp:
        status_code = 400

    class _Failing:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise websockets.exceptions.InvalidStatus(_Resp())

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(websockets, "connect", _Failing)
    m = P.LiveModel("GPT (Azure)", "gpt-realtime-2.1", "azure-openai")

    async def go():
        async with P.connect(m, "prompt"):
            pass

    try:
        _run(go())
        raise AssertionError("expected Unreachable")
    except P.Unreachable as e:
        assert (
            str(e)
            == "deployment 'gpt-realtime-2.1' not found on foo.cognitiveservices.azure.com"
        )


def test_a_response_that_called_a_tool_does_not_end_the_turn():
    """Realtime ends a response at its tool call and continues in a new one once the result
    is in. The turn, and so the user's request (live._Meter.asking), ends only with a
    response that called nothing: otherwise the follow-up could reach a second pane."""
    called = {"type": "response.done",
              "response": {"output": [{"type": "function_call", "call_id": "c1"}]}}
    ws = _WS([called, {"type": "response.done", "response": {"output": [{"type": "message"}]}}])
    assert [e.kind for e in _run(_drain(P._OpenAISession(ws)))] == [
        "usage", "usage", "turn_complete"]

