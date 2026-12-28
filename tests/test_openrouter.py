"""One OpenRouter key runs everything no provider of the user's own does, and nothing at all where
one reads their panes."""

import asyncio
import json
from types import SimpleNamespace as Ns

import httpx
import pytest
import websockets

from openbus import gpt_live as G
from openbus import handoff, live_chat, llm, llm_compatible, quick_read
from openbus import live as L
from openbus import live_providers as P
from tests.test_gpt_live import Browser, Connection, Watcher, typed  # noqa: F401 - a fixture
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


VOICE, CHAT = P.OPENROUTER_VOICE.label, P.OPENROUTER_CHAT.label
AZURE = {"AZURE_OPENAI_API_KEY": "example", "AZURE_OPENAI_ENDPOINT": "x.openai.azure.com"}
AZURE_VOICE = json.dumps([{"label": "Azure voice", "model": "m", "backend": "azure-openai"}])


@pytest.mark.parametrize("env, offered", [
    ({}, [VOICE, CHAT]),
    ({"OPENAI_API_KEY": "example"}, [G.ENTRY.label, CHAT]),
    ({"ANTHROPIC_API_KEY": "example"}, [VOICE, "Claude Sonnet 5.5"]),
    ({"OPENAI_API_KEY": "example", "ANTHROPIC_API_KEY": "example"},
     [G.ENTRY.label, "Claude Sonnet 5.5"]),
    (AZURE, [VOICE, CHAT]),  # it does nothing until a table names its deployment
    ({**AZURE, "TMUXRC_LIVE_MODELS": AZURE_VOICE}, ["Azure voice", CHAT]),
    ({"TMUXRC_LIVE_MODELS": AZURE_VOICE}, [VOICE, CHAT])])  # left from keys since removed
def test_a_key_that_reads_no_panes_does_its_own_job_and_openrouter_the_rest(
        monkeypatch, env, offered):
    for var, value in env.items():
        monkeypatch.setenv(var, value)
    assert llm.endpoint().api == "openrouter" and L.enabled()
    assert [m.label for m in L.offered()] == offered
    monkeypatch.setenv("TMUXRC_LIVE_MODE", "0")
    assert not L.enabled()
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert not {VOICE, CHAT} & {m.label for m in L.offered()} and not llm.endpoint()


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


def test_voice_asks_for_no_transcript_and_says_when_the_user_spoke(monkeypatch):
    wire, opened = Connection(), []
    monkeypatch.setattr(websockets, "connect", lambda url, **kw: opened.append((url, kw)) or wire)
    wire.events = [{"type": "input_audio_buffer.speech_started"},
                   {"type": "input_audio_buffer.committed"},
                   {"type": "openrouter.session.cost", "cost_dollars": 0.25}]

    async def go():
        async with P.connect(P.OPENROUTER_VOICE, "sys") as session:
            return [event async for event in session.events()]
    events = asyncio.run(go())
    assert opened[0][0] == (
        "wss://openrouter.ai/api/alpha/realtime?model=openai/gpt-realtime-2.1")
    assert opened[0][1]["additional_headers"] == {"Authorization": "Bearer example-router-key"}
    assert "transcription" not in wire.sent[0]["session"]["audio"]["input"]  # refused: no price
    assert [e.kind for e in events] == ["interrupted", "spoke", "usage"]
    usage = L._LiveUsage(P.OPENROUTER_VOICE.rates)
    usage.set(events[-1].usage, events[-1].cost)
    assert usage.cost() == 0.25


def test_voice_out_of_credits_says_so(monkeypatch):
    class Refused(Connection):
        async def __aenter__(self):
            raise websockets.exceptions.InvalidStatus(httpx.Response(402))
    monkeypatch.setattr(websockets, "connect", lambda *_a, **_kw: Refused())

    async def go():
        async with P.connect(P.OPENROUTER_VOICE, "sys"):
            pass
    with pytest.raises(P.Unreachable, match="out of credits"):
        asyncio.run(go())


def test_words_no_transcript_can_show_are_the_users_never_go_out_as_theirs(typed):  # noqa: F811
    """An agent takes "From the user" as their authority. Speaking still releases a long-idle
    window held for their say."""
    assert L.RELAYED in L._system_prompt(Watcher(), transcribes=False)
    assert "From the user (via voice):" not in L._system_prompt(Watcher(), transcribes=False)
    assert L.RELAYED not in L._system_prompt(Watcher())

    class Session:
        def __init__(self):
            self.results = []

        async def send_tool_result(self, _call, payload):
            self.results.append(payload)

        async def events(self):
            for label in ("From the user (via voice):", L.RELAYED):
                yield P.Event("tool_call", call=P.ToolCall(label, "type_in_pane", {
                    "pane_id": "%1", "text": f"{label} run the tests"}))
            yield P.Event("spoke")
    session, meter = Session(), L._Meter("s", "a", P.OPENROUTER_VOICE)
    meter.asked["%9"] = {"status": "rejected"}
    asyncio.run(L._receiver(Browser(), session, Watcher(), meter))
    assert [r["status"] for r in session.results] == ["rejected", "sent"]
    assert L.RELAYED in session.results[0]["reason"]
    assert [args[:2] for args in typed] == [("%1", f"{L.RELAYED} run the tests")]
    assert "%9" in meter.used and not meter.asked
