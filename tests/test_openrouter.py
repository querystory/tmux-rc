"""One OpenRouter key runs everything, and only where no provider of the user's own is set."""

import asyncio
import contextlib
import json
import math
from types import SimpleNamespace as Ns

import httpx
import pytest
from fastapi import WebSocketDisconnect
from websockets.datastructures import Headers
from websockets.http11 import Response

from openbus import gpt_live as G
from openbus import handoff, live_chat, llm, llm_compatible, quick_read
from openbus import live as L
from openbus import live_providers as P
from tests.test_gpt_live import (  # noqa: F401 - two are fixtures
    Browser,
    Connection,
    Watcher,
    Wire,
    app,
    typed,
)
from tests.test_live_chat import _Browser as ChatBrowser

READERS = {name: {name: "example"} for name in llm_compatible._READERS} | {
    "TMUXRC_NO_LLM": {"TMUXRC_NO_LLM": "1"},
    "TMUXRC_LLM_*": {"TMUXRC_LLM_API": "openai", "TMUXRC_LLM_MODEL": "example-model",
                     "TMUXRC_LLM_BASE_URL": "https://api.example.test/v1"}}


@pytest.fixture(autouse=True)
def keyed(monkeypatch):
    """OPENROUTER_API_KEY alone, as the two lines leave it."""
    for name in (*llm_compatible._READERS, *llm_compatible._ENV, "OPENAI_API_KEY",
                 "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_ENDPOINT",
                 "TMUXRC_NO_LLM", "TMUXRC_LIVE_MODE", "TMUXRC_LIVE_MODELS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "example-router-key")
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    monkeypatch.setattr(llm, "_totals", dict.fromkeys(llm._totals, 0))


def answer(message, **usage):
    message = message if isinstance(message, dict) else {"role": "assistant", "content": message}
    return httpx.Response(200, json={"choices": [{"message": message}], "usage": usage})


@pytest.fixture
def posts(monkeypatch):
    """The panes' calls, each answered by the next of `answers`."""
    seen = Ns(calls=[], answers=[])

    def post(url, *, json, headers, **_):
        seen.calls.append((url, headers, json))
        return seen.answers.pop(0)
    monkeypatch.setattr(llm_compatible.httpx, "post", post)
    return seen


def test_a_pane_read_reaches_the_same_gemini_with_its_prompt_cached_and_its_real_price(posts):
    posts.answers = [answer('{"activity": "idle"}', prompt_tokens=9000, completion_tokens=70,
                            cost=0.00033, prompt_tokens_details={"cached_tokens": 8900})]
    assert llm.classify_text("Return JSON", "$ make") == {"activity": "idle"}
    url, headers, body = posts.calls[0]
    assert url == "https://openrouter.ai/api/v1/chat/completions"
    assert headers == {"Authorization": "Bearer example-router-key"}
    assert body["model"] == f"google/{llm._MODEL}" and "reasoning" not in body
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert llm.usage_totals()["parser_cost"] == 0.00033  # not the rate card's


def test_a_call_keeps_the_model_and_effort_it_asked_for(posts):
    posts.answers = [answer('{"findings": []}')]
    llm.ask("Compare", "pages", kind="compare", model=llm.QUALITY, thinking="low")
    body = posts.calls[0][2]
    assert (body["model"], body["reasoning"]) == (f"google/{llm.QUALITY}", {"effort": "low"})
    assert quick_read.unset() is None and quick_read.cents() >= 1
    assert "openrouter.ai" in handoff.daemon_vendor()  # the consent line names where text goes


@pytest.mark.parametrize("reply, says", [
    (httpx.Response(402, json={}), "openrouter.ai/settings/credits"),
    (httpx.Response(401, json={}), "check OPENROUTER_API_KEY"),
    (httpx.Response(200, json={"error": {"code": 503}}), "openrouter classifier returned HTTP 503"),
])
def test_a_refusal_every_pane_would_get_pauses_them_and_says_what_to_do(posts, reply, says):
    posts.answers = [reply]
    assert llm.classify_text("Return JSON", "$ make") is None
    assert says in llm.last_error["msg"] and llm.backing_off()


@pytest.mark.parametrize("name", READERS)
def test_a_provider_that_reads_the_panes_keeps_everything_off_openrouter(monkeypatch, name):
    def without(key):
        if key:
            monkeypatch.setenv("OPENROUTER_API_KEY", key)
        else:
            monkeypatch.delenv("OPENROUTER_API_KEY")
        return (llm.endpoint(), llm.endpoint(llm.QUALITY), P.models(), L.offered(), L.enabled(),
                quick_read.unset(), handoff.daemon_vendor())

    assert llm.endpoint() and L.enabled()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "example")  # whatever else is set beside it
    for var, value in READERS[name].items():
        monkeypatch.setenv(var, value)
    ignored = without("example-router-key")
    assert llm_compatible.openrouter_key() is None
    assert ignored == without("")  # as if the key were not there at all
    assert "openrouter" not in repr(ignored[:5])


CHAT, LIVE, CLAUDE = P.OPENROUTER_CHAT.label, G.ENTRY.label, "Claude Sonnet 5.5"
AZURE = {"AZURE_OPENAI_API_KEY": "example", "AZURE_OPENAI_ENDPOINT": "x.openai.azure.com"}
AZURE_VOICE = {"TMUXRC_LIVE_MODELS": json.dumps([
    {"label": "Azure voice", "model": "m", "backend": "azure-openai"}])}


@pytest.mark.parametrize("env, offered", [
    ({}, [LIVE, CHAT]),
    ({"OPENAI_API_KEY": "example"}, [LIVE, CHAT]),
    ({"OPENAI_API_KEY": " ", "GEMINI_API_KEY": " ", "ANTHROPIC_API_KEY": " "}, [LIVE, CHAT]),
    ({"ANTHROPIC_API_KEY": "example"}, [LIVE, CLAUDE]),
    ({"OPENAI_API_KEY": "example", "ANTHROPIC_API_KEY": "example"}, [LIVE, CLAUDE]),
    (AZURE, [LIVE, CHAT]),  # it does nothing until a table names its deployment
    (AZURE | AZURE_VOICE, ["Azure voice", CHAT, LIVE]),
    (AZURE_VOICE, [LIVE, CHAT])])  # left from keys since removed
def test_a_key_that_reads_no_panes_does_its_own_job_and_openrouter_the_rest(
        monkeypatch, env, offered):
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    assert llm.endpoint().api == "openrouter" and L.enabled()
    assert [m.label for m in L.offered()] == offered
    direct = env.get("OPENAI_API_KEY", "").strip()
    assert L.pick(LIVE) is (G.ENTRY if direct else G.VIA_OPENROUTER)
    monkeypatch.setenv("TMUXRC_LIVE_MODE", "0")
    assert not L.enabled()
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert G.VIA_OPENROUTER not in L.offered() and not llm.endpoint()


CALL = {"role": "assistant", "content": None, "reasoning_details": [{"data": "signed"}],
        "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "type_in_pane", "arguments": json.dumps({"pane_id": "%1", "text": "make"})}}]}


class Client:
    """OpenRouter's Chat Completions, answering from a script."""

    def __init__(self, *answers):
        self.answers, self.bodies = list(answers), []

    async def post(self, _route, *, json):
        self.bodies.append(httpx.Request("POST", "http://x", json=json).read())
        return self.answers.pop(0)

    def messages(self, n=-1):
        return json.loads(self.bodies[n])["messages"]


def test_chat_wire_shapes():
    client = Client(answer(CALL, prompt_tokens=100, completion_tokens=9, cost=0.5,
                           prompt_tokens_details={"cached_tokens": 60}), answer("Done.", cost=0.25))
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys", client)
    chat._user("run it", [("image/png", b"PNG")])
    reply, calls, split = asyncio.run(chat._complete())
    assert (reply, split) == ("", P.Split(40, 9, 0, 0, 60, 0))
    assert calls == [P.ToolCall("c1", "type_in_pane", {"pane_id": "%1", "text": "make"})]
    chat._results([(calls[0], {"status": "sent"})])
    assert asyncio.run(chat._complete(tools=False))[0] == "Done."
    body = json.loads(client.bodies[-1])
    assert body["tool_choice"] == "none" and body["tools"][0]["function"].keys() == {
        "name", "description", "parameters"}
    assert body["messages"][1]["content"][0]["image_url"]["url"] == "data:image/png;base64,UE5H"
    assert body["messages"][2] == CALL  # whole: the model's signed reasoning goes back with it
    assert body["messages"][3] == {"role": "tool", "tool_call_id": "c1",
                                   "content": '{"status": "sent"}'}


def test_a_chats_cost_is_what_was_billed_not_the_rate_card():
    client = Client(answer("Hello.", prompt_tokens=100, completion_tokens=9, cost=0.25))
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys", client)
    meter = L._Meter("s", "a", P.OPENROUTER_CHAT, text=True)
    browser = ChatBrowser(meter)

    async def go():
        receiver = asyncio.create_task(L._receiver(browser, chat, Watcher(), meter))
        await chat.send_text("hi")
        await asyncio.wait_for(browser.done.wait(), 5)
        receiver.cancel()
    asyncio.run(go())
    assert meter.usage.cost() == 0.25


def test_chat_out_of_credits_ends_it_in_plain_words():
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys", Client(httpx.Response(402)))

    async def turn():
        await chat.send_text("hi")
        return [event async for event in chat.events()]
    with pytest.raises(P.Unreachable, match="out of credits"):
        asyncio.run(turn())


def heard(words, role="input", at=0):
    return {"type": f"session.{role}_transcript.delta", "delta": words, "start_ms": at,
            "end_ms": at}


def spoken(message):
    """The user's words in a request, or a typed turn as it is."""
    return "".join(json.loads(line.partition("User: ")[2]) for line in message.split("\n")
                   if "User: " in line) or message


def handed(id_, at):
    return {"type": "session.delegation.created", "offset_ms": at,
            "delegation": {"id": id_, "target": "client"}}


def relayed(client, events=(), browser=None):
    meter = L._Meter("test", "test", G.VIA_OPENROUTER)
    meter.usage = G.Usage(G.BACKEND)
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys", client)
    return G.Relayed(Wire(events), browser or Browser(), Watcher(), meter, chat)


def test_a_spoken_request_is_worked_here_and_its_result_goes_back_to_be_said(
        monkeypatch, typed):  # noqa: F811
    """The request is what was said, last words after the handoff included; the tool runs
    through the shared handler, under voice's rules; the result names its delegation."""
    client = Client(answer(CALL, cost=0.5, prompt_tokens=100, prompt_tokens_details={
        "cached_tokens": 60}), answer("It is running. " * 40, cost=0.25))
    s = relayed(client, [handed("d1", 900)])
    s.dialog = [(0, "user", "Tell the shell to ", -math.inf, 400)]  # long quiet
    s.SETTLED_SECONDS = math.inf  # until its last words are in
    monkeypatch.setattr(L, "HEARD_WAIT_SECONDS", math.inf)
    s.spoke, end_turn = asyncio.Queue(), s.meter.end_turn
    s.meter.end_turn = lambda: end_turn() or s.spoke.put_nowait(1)

    async def go():
        worker = asyncio.create_task(s.execute())
        with pytest.raises(G.ProviderError, match="connection_closed"):
            await s.receive()
        s.closing = False  # the script ran out, not the call
        await asyncio.sleep(0.1)
        assert not client.bodies  # its last words may be on their way
        s.said("user", heard("run make.", at=500))
        s.SETTLED_SECONDS = 0
        await asyncio.wait_for(s.spoke.get(), 5)
        await s.send_text("and now?")  # typed: the next request, on the same conversation
        client.answers.append(answer("Passed."))
        await asyncio.wait_for(s.spoke.get(), 5)
        worker.cancel()
        await asyncio.gather(worker, *L._tasks, return_exceptions=True)
    asyncio.run(go())
    assert spoken(client.messages(0)[1]["content"][0]["text"]) == "Tell the shell to run make."
    assert [args[:2] for args in typed] == [("%1", "make")]
    said = [e for e in s.ws.sent if e["type"] == "session.commentary.append"]
    assert [e["delegation_id"] for e in said] == ["d1"] * (len(said) - 1) + [None]
    assert len(said) > 2 and all(len(e["content"]) <= 300 for e in said)
    assert "and now?" in client.messages()[-1]["content"][0]["text"] and len(client.messages()) > 5
    assert s.meter.usage.cost() == 0.75 and s.meter.usage.cached == 60


def test_overlapping_requests_keep_their_own_words_and_order(monkeypatch):
    """Two handoffs before either's captions, a typed turn, then a handoff of nothing new: each
    is worked in its turn on what was said up to it."""
    monkeypatch.setattr(L, "HEARD_WAIT_SECONDS", 0.6)
    client = Client(*[answer("Done.") for _ in range(3)])
    s = relayed(client, [
        handed("d1", 900), handed("d2", 1900), heard("check the "), heard("read ", at=1000),
        heard("shell", at=500), heard("the report", at=1500)])

    async def go():
        with pytest.raises(G.ProviderError, match="connection_closed"):
            await s.receive()
        s.closing = False  # the script ran out, not the call
        await s.send_text("which one was it?")
        s.handed_off(handed("d3", 2900))
        worker = asyncio.create_task(s.execute())
        async with asyncio.timeout(5):
            while len(s.ws.sent) < 4:
                s.ws.wrote.clear()
                await s.ws.wrote.wait()
        worker.cancel()
        with pytest.raises(G.ProviderError, match="terminal_queue_full"):
            for _ in range(17):
                s.handed_off(handed("d4", 3900))
    write = s.ws.send
    s.ws.wrote = asyncio.Event()

    async def sent(data):
        await write(data)
        s.ws.wrote.set()
    s.ws.send = sent
    asyncio.run(go())
    asked = [m["content"][0]["text"] for m in client.messages() if m["role"] == "user"]
    assert [spoken(a) for a in asked] == [
        "check the shell", "read the report", "which one was it?"]
    assert [(e["delegation_id"], e["content"]) for e in s.ws.sent] == [
        ("d1", "Done."), ("d2", "Done."), (None, "Done."), ("d3", s.REPEATED)]


def test_a_request_is_whole_as_said_or_asked_for_again(monkeypatch):
    """Cut off by late captions, it isn't run. Whole, the model gets each caption in the order
    it was spoken, its exact words and times, and judges for itself what a talk-over split."""
    monkeypatch.setattr(L, "HEARD_WAIT_SECONDS", 0.2)
    s = relayed(Client())
    s.said("user", heard("run the check"))

    async def late(_seconds, sleep=asyncio.sleep):
        await sleep(0.5)  # a busy loop wakes past both the deadline and the settling time
    monkeypatch.setattr(G.asyncio, "sleep", late)

    async def go():
        assert await s._request(900, 0) == (s.UNHEARD, False)  # not settled by the deadline
        s.ws.events = [
            heard(" in staging", at=500),  # late, and not the next one's
            *({**heard(words, role, at), "end_ms": end} for role, words, at, end in (
                ("input", "Read /tmp/pro", 1000, None), ("input", "ject/", 2700, 3000),
                ("input", "report", 3000, 5000),
                ("output", "Hm.", 1500, 1650), ("output", " Draft?", 5050, 5160),
                ("input", "No, the final one", 9800, 10000)))]  # on the mark, as real ones are
        with pytest.raises(G.ProviderError, match="connection_closed"):
            await s.receive()
        s.SETTLED_SECONDS = 0
        asked = await s._request(9800, 0)
        assert await s._request(10400, 0) == (s.REPEATED, False)
        s.said("user", heard("thanks", at=10200))  # late, but no request's yet: kept
        assert "thanks" in (await s._request(10400, 0))[0]
        return asked
    assert asyncio.run(go()) == (s.REQUEST + (
        '\n[1000-?] User: "Read /tmp/pro"'
        '\n[1500-1650] Voice assistant: "Hm."'
        '\n[2700-3000] User: "ject/"'
        '\n[3000-5000] User: "report"'
        '\n[5050-5160] Voice assistant: " Draft?"'
        '\n[9800-10000] User: "No, the final one"'), True)


@pytest.mark.parametrize("event", [
    handed("d1", None), handed("d1", -1), handed("d1", float("nan")), heard("run it", at=None)])
def test_words_or_a_handoff_with_no_place_on_the_clock_end_the_call_and_say_so(
        monkeypatch, app, event):  # noqa: F811
    """As the caller gets it. The voice's own caption without one is only left out."""
    class Paced(Connection):
        async def __aiter__(self):
            async for raw in super().__aiter__():
                yield raw
                await asyncio.sleep(0.01)
    wire = Paced()
    wire.events = [{"type": "session.output_transcript.delta", "delta": "Sure.",
                    "start_ms": "0", "end_ms": None},
                   {**heard(" On it.", at=0), "type": "session.output_transcript.delta"}, event]
    monkeypatch.setattr(G.websockets, "connect", lambda *_a, **_kw: wire)
    got = []
    with app.websocket_connect("/api/live-mode") as ws, pytest.raises(WebSocketDisconnect):
        while True:
            got.append(ws.receive_json())
    assert [m["text"] for m in got if m["type"] == "transcript"] == [
        "Sure.", " On it."]
    assert "Start a new call and say it again" in got[-1]["message"]


@pytest.mark.parametrize("lost", [False, True])
def test_a_stuck_phone_holds_up_no_request_and_a_lost_voice_begins_none(
        monkeypatch, typed, lost):  # noqa: F811
    """A whole call, its phone stuck from the first caption: the request is worked in full, a
    typed turn after it. A caption off the clock beside the handoff stops both."""
    class Last(Client):
        async def post(self, *args, **kwargs):
            try:
                return await super().post(*args, **kwargs)
            finally:
                if not self.answers:
                    done.set()
    said = "From the user: run the check in staging"  # verbatim, though the phone never got it
    client = Last(answer({"role": "assistant", "tool_calls": [{
        "id": "c1", "type": "function", "function": {"name": "type_in_pane", "arguments":
            json.dumps({"pane_id": "%1", "text": said})}}]}), answer("Done."), answer("Yes."))
    stuck, typed_it, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Phoneless(Browser):
        async def send_json(self, message):
            if message["type"] == "transcript":
                stuck.set()
                await asyncio.Event().wait()

        async def receive_json(self):
            await stuck.wait()
            await asyncio.sleep(0.1)
            if not lost and not typed_it.is_set():
                typed_it.set()
                return {"action": "text", "text": "which one?"}
            await asyncio.Event().wait()

    class Voice(Connection):
        async def __aiter__(self):
            if stuck.is_set():  # read again, by close()
                yield json.dumps({"type": "session.closed"})
                return
            yield json.dumps(heard("run the check"))
            await stuck.wait()
            yield json.dumps(handed("d1", 900))
            yield json.dumps(heard(" in staging", at=None if lost else 500))
            await done.wait()

    @contextlib.asynccontextmanager
    async def chat(_model, system):
        yield live_chat._OpenRouter(P.OPENROUTER_CHAT, system, client)
    if lost:  # the request could begin the moment the voice is lost
        monkeypatch.setattr(G.Relayed, "SETTLED_SECONDS", 0)
    monkeypatch.setattr(live_chat, "open_session", chat)
    monkeypatch.setattr(G.websockets, "connect", lambda *_a, **_kw: Voice())
    monkeypatch.setattr(G, "backend_instructions", lambda _watcher: "the panes")
    meter = L._Meter("test", "test", G.VIA_OPENROUTER)
    with pytest.raises(P.Unreachable if lost else G.ProviderError):
        asyncio.run(asyncio.wait_for(G.run_session(Phoneless(), Watcher(), meter), 10))
    asked = [m["content"][0]["text"] for m in client.messages() if m["role"] == "user"
             ] if client.bodies else []
    assert [spoken(a) for a in asked] == (
        [] if lost else ["run the check in staging", "which one?"])
    assert [args[:2] for args in typed] == ([] if lost else [("%1", said)])


def test_a_phone_too_far_behind_ends_the_call(monkeypatch):
    s = relayed(Client(), [heard("a"), heard("b", at=1)], G.Phone(Browser()))
    monkeypatch.setattr(G.Phone, "MAX", 2)
    with pytest.raises(G.ProviderError, match="phone_too_slow"):
        asyncio.run(s.receive())
    assert s.closing


def test_pane_state_reaches_the_model_that_does_the_work(monkeypatch):
    s = relayed(Client())
    monkeypatch.setattr(G, "backend_instructions", lambda _watcher: "the panes now")
    asyncio.run(s.send_context("[tmux update] current pane state:\n\nx"))
    asyncio.run(s.send_context("[tmux update] pane %1 screen"))
    assert s.chat.system == "the panes now"
    assert list(s.chat._context) == ["[tmux update] pane %1 screen"]
    s.pane_hints = {}  # every pane is news now
    asyncio.run(s.send_context("[tmux update] pane %1 screen again"))
    assert not s.ws.sent  # a change to the delegation is refused, a hint may return as speech


@pytest.mark.parametrize("code, says", [
    ("credit_balance_exhausted", "platform.openai.com"), ("other_code", "other_code"),
    (b'{"error": {"message": "Requires Moderation", "code": 403}}', "settings/integrations"),
    (b"", "realtime access")])
def test_a_voice_session_starts_in_client_mode_and_its_refusal_is_readable(monkeypatch, code, says):
    class Refused(Connection):
        async def __aenter__(self):
            raise G.websockets.exceptions.InvalidStatus(
                Response(403, "Forbidden", Headers(), body=code))

    handshake = isinstance(code, bytes)
    wire = Refused() if handshake else Connection({"type": "error", "error": {"code": code}})
    opened = []
    monkeypatch.setenv("TMUXRC_GPT_LIVE_INPUT_PER_M", "")  # a direct session's setting
    monkeypatch.setattr(G.websockets, "connect", lambda url, **kw: opened.append((url, kw)) or wire)
    meter = L._Meter("test", "test", G.VIA_OPENROUTER)
    with pytest.raises((P.Unreachable, G.ProviderError), match=says):
        asyncio.run(G.run_session(Browser(), Watcher(), meter))
    url, how = opened[0]
    assert url == "wss://openrouter.ai/api/alpha/realtime?model=openai/gpt-live-1.2"
    assert how["additional_headers"] == {"Authorization": "Bearer example-router-key"}
    if not handshake:
        assert wire.sent[0]["session"]["delegation"] == {"type": "client"}
