"""One OpenRouter key runs everything, and only where no provider of the user's own is set."""

import asyncio
import json
from types import SimpleNamespace as Ns

import httpx
import pytest
from websockets.datastructures import Headers
from websockets.http11 import Response

from openbus import gpt_live as G
from openbus import handoff, live_chat, llm, llm_compatible, quick_read
from openbus import live as L
from openbus import live_providers as P
from tests.test_gpt_live import (  # noqa: F401 - typed is a fixture
    Browser,
    Connection,
    Watcher,
    Wire,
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


def test_chat_works_through_its_tools(posts):
    posts.answers = [answer(CALL, prompt_tokens=100, completion_tokens=9, cost=0.5,
                            prompt_tokens_details={"cached_tokens": 60}),
                     answer("Done.", cost=0.25)]
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys")
    usage = []

    async def turn():
        await chat.send_text("run it", [("image/png", b"PNG")])
        async for event in chat.events():
            if event.kind == "usage":
                usage.append((event.usage, event.cost))
            elif event.kind == "tool_call":
                assert event.call == P.ToolCall("c1", "type_in_pane",
                                                {"pane_id": "%1", "text": "make"})
                await chat.send_tool_result(event.call, {"status": "sent"})
            elif event.kind == "transcript":
                return event.text
    assert asyncio.run(turn()) == "Done."
    assert usage[-1] == (P.Split(40, 9, 0, 0, 60, 0), 0.75)
    body = posts.calls[-1][2]
    assert body["model"] == P.OPENROUTER_CHAT.model and body["tool_choice"] == "auto"
    assert body["tools"][0]["function"].keys() == {"name", "description", "parameters"}
    usage_tool = next(t for t in body["tools"] if t["function"]["name"] == "read_usage")
    assert "parameters" not in usage_tool["function"]  # Gemini refuses an empty object
    system, asked, called, result = body["messages"]
    assert system["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert asked["content"][0]["image_url"]["url"] == "data:image/png;base64,UE5H"
    assert called == CALL  # whole: the model's signed reasoning goes back with it
    assert result == {"role": "tool", "tool_call_id": "c1", "content": '{"status": "sent"}'}


def test_a_chat_shows_the_price_billed_not_the_rate_cards(posts):
    posts.answers = [answer("Hello.", prompt_tokens=100, completion_tokens=9, cost=0.25)]
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys")
    meter = L._Meter("s", "a", P.OPENROUTER_CHAT, text=True)
    browser = ChatBrowser(meter)

    async def go():
        receiver = asyncio.create_task(L._receiver(browser, chat, Watcher(), meter))
        await chat.send_text("hi")
        await asyncio.wait_for(browser.done.wait(), 5)
        receiver.cancel()
    asyncio.run(go())
    assert meter.usage.cost() == 0.25


def test_chat_out_of_credits_ends_it_in_plain_words(posts):
    posts.answers = [httpx.Response(402)]
    chat = live_chat._OpenRouter(P.OPENROUTER_CHAT, "sys")

    async def turn():
        await chat.send_text("hi")
        return [event async for event in chat.events()]
    with pytest.raises(P.Unreachable, match="out of credits"):
        asyncio.run(turn())


def heard(words, role="input"):
    return {"type": f"session.{role}_transcript.delta", "delta": words}


def handed(id_):
    return {"type": "session.delegation.created", "delegation": {"id": id_, "target": "client"}}


def test_a_call_acts_on_whole_requests_only_though_the_phone_is_stuck(
        monkeypatch, posts, typed):  # noqa: F811
    """The last words land after the handoff, which must wait for them; a handoff with nothing
    new said does nothing; a typed turn is a request of its own. The phone takes no caption."""
    said = "From the user: run the check in staging"
    posts.answers = [
        answer({"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "type_in_pane", "arguments": json.dumps({"pane_id": "%1", "text": said})}}]},
            cost=0.5),
        answer("It is running. " * 40, cost=0.25), answer("The staging one.")]
    monkeypatch.setattr(L, "HEARD_WAIT_SECONDS", 0.6)
    monkeypatch.setattr(G, "backend_instructions", lambda _watcher: "the panes")

    class Phone(Browser):
        async def send_json(self, message):
            if message["type"] == "transcript":
                await asyncio.Event().wait()

        async def receive_json(self):
            await asyncio.Event().wait()

    class Voice(Connection):
        told = asyncio.Queue()

        async def __aiter__(self):
            yield json.dumps(heard("run the "))
            yield json.dumps(handed("d1"))
            for words in ("check in", " stag", "ing"):
                await asyncio.sleep(0.2)
                assert not posts.calls
                yield json.dumps(heard(words))
            while await self.told.get() != "d1":
                pass
            yield json.dumps(handed("d2"))
            while await self.told.get() != "d2":
                pass
            yield json.dumps({"type": "session.closed"})

        async def send(self, data):
            await super().send(data)
            self.told.put_nowait(self.sent[-1].get("delegation_id"))
    wire = Voice()
    monkeypatch.setattr(G.websockets, "connect", lambda *_a, **_kw: wire)
    meter = L._Meter("test", "test", G.VIA_OPENROUTER)
    with pytest.raises(G.ProviderError, match="session_closed_by_provider"):
        asyncio.run(asyncio.wait_for(G.run_session(Phone(), Watcher(), meter), 10))
    assert len(posts.calls) == 2
    assert posts.calls[0][2]["messages"][1]["content"][0]["text"].endswith(
        '\nUser: "run the check in staging"')
    assert [args[:2] for args in typed] == [("%1", said)]
    parts = [e["content"] for e in wire.sent if e["type"] == "session.commentary.append"]
    assert " ".join(parts) == ("It is running. " * 40) + G.Relayed.UNHEARD
    assert all(len(part) <= 300 for part in parts)
    assert meter.usage.cost() == 0.75


@pytest.fixture
def relayed():
    meter = L._Meter("test", "test", G.VIA_OPENROUTER)
    meter.usage = G.Usage(G.BACKEND)
    return G.Relayed(Wire(), Browser(), Watcher(), meter, "the panes")


def test_a_request_keeps_who_said_what_and_a_stalled_loop_cuts_none_short(monkeypatch, relayed):
    async def late(_seconds, sleep=asyncio.sleep):  # each turn of the loop takes far too long
        await sleep(0)
        clock[0] += 10
        if words:
            relayed.said(*words.pop(0))
    clock, words = [0], [("user", "Read /tmp/pro"), ("model", "Sure."), ("user", "ject/a"),
                         ("model", " Draft?"), ("user", "No, the final"), ("user", " one")]
    monkeypatch.setattr(G.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(G.asyncio, "sleep", late)
    assert asyncio.run(relayed._request()) == relayed.REQUEST + (
        '\nUser: "Read /tmp/pro"\nVoice assistant: "Sure."\nUser: "ject/a"'
        '\nVoice assistant: " Draft?"\nUser: "No, the final one"')
    relayed.said("model", "Anything else?")
    assert asyncio.run(relayed._request()) is None  # only the voice spoke


def test_a_pause_parts_two_sentences_and_no_pause_parts_no_word(relayed):
    relayed.ws = Wire([{**heard(words), "start_ms": start, "end_ms": end} for words, start, end in (
        ("Read /tmp/pro", 0, 1700), ("ject/draft", 1700, 2200),
        ("Actually, the final one", 5000, 6000))]
        + [{"type": "session.closed"}])
    with pytest.raises(G.ProviderError, match="session_closed_by_provider"):
        asyncio.run(relayed.receive())
    assert relayed.dialog == [["user", "Read /tmp/project/draft Actually, the final one"]]


def test_requests_made_while_one_is_being_worked_stay_apart_and_in_order(relayed):
    """Nothing takes them from `ready` here until both are made: the worker is busy."""
    async def go():
        collector = asyncio.create_task(relayed.collect())
        relayed.said("user", "Tell the shell to wait.")
        relayed.handed_off("d1")
        await relayed.send_text("which one was it?")  # typed before the first has settled
        got = [await asyncio.wait_for(relayed.ready.get(), 5) for _ in range(2)]
        relayed.said("user", "Tell the writer to stop.")
        relayed.handed_off("d2")
        got.append(await asyncio.wait_for(relayed.ready.get(), 5))
        collector.cancel()
        return got
    assert asyncio.run(go()) == [
        ("d1", relayed.REQUEST + '\nUser: "Tell the shell to wait."', ()),
        (None, "which one was it?", ()),
        ("d2", relayed.REQUEST + '\nUser: "Tell the writer to stop."', ())]


def test_a_typed_turn_is_a_request_and_pane_news_reaches_the_model_that_works(
        monkeypatch, posts, relayed):
    monkeypatch.setattr(G, "backend_instructions", lambda _watcher: "the panes now")
    relayed.pane_hints = {}  # every pane is news
    posts.answers = [answer("Pane 1.")]
    ended = asyncio.Event()
    relayed.meter.end_turn = ended.set

    async def go():
        await relayed.send_context("[tmux update] current pane state:\n\nx")
        assert await relayed.restore([{"role": "user", "text": "the red one"}]) == 1
        await relayed.send_context("[tmux update] pane %1 screen")
        await relayed.send_text("which one?")
        tasks = [asyncio.create_task(t) for t in (relayed.collect(), relayed.execute())]
        await asyncio.wait_for(ended.wait(), 5)
        for task in tasks:
            task.cancel()
    asyncio.run(go())
    system, asked = posts.calls[0][2]["messages"][:2]
    system = system["content"][0]["text"]  # with what a reconnect gave back
    assert system.startswith("the panes now\n\n[Restored") and 'User: "the red one"' in system
    assert asked["content"][0]["text"] == "[tmux update] pane %1 screen\n\nwhich one?"
    # The answer alone: OpenRouter refuses a change to the delegation, and a hint may return
    # as the user's speech.
    assert [(e["type"], e["content"]) for e in relayed.ws.sent] == [
        ("session.commentary.append", "Pane 1.")]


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
    monkeypatch.setattr(G.websockets, "connect", lambda url, **kw: opened.append((url, kw)) or wire)
    meter = L._Meter("test", "test", G.VIA_OPENROUTER)
    with pytest.raises((P.Unreachable, G.ProviderError), match=says):
        asyncio.run(G.run_session(Browser(), Watcher(), meter))
    url, how = opened[0]
    assert url == "wss://openrouter.ai/api/alpha/realtime?model=openai/gpt-live-1.2"
    assert how["additional_headers"] == {"Authorization": "Bearer example-router-key"}
    if not handshake:
        assert wire.sent[0]["session"]["delegation"] == {"type": "client"}


def test_a_busy_backend_takes_only_so_many_requests(relayed):
    async def go():
        for n in range(relayed.PENDING - 1):
            await relayed.send_text(f"typed {n}")
        collector = asyncio.create_task(relayed.collect())
        await asyncio.sleep(0)  # they have moved on to `ready`, and still count
        relayed.handed_off("d1")
        with pytest.raises(asyncio.QueueFull):
            await relayed.send_text("one more")
        with pytest.raises(G.ProviderError, match="terminal_queue_full"):
            relayed.handed_off("d2")
        collector.cancel()
    asyncio.run(go())


def test_work_that_ends_without_a_word_is_said_to_have(monkeypatch, posts, relayed):
    posts.answers = [answer({"role": "assistant", "tool_calls": [{
        "id": "c1", "type": "function", "function": {"name": "read_usage", "arguments": "{}"}}]}),
        answer(""), answer("")]
    ended = asyncio.Event()
    relayed.meter.end_turn = ended.set

    async def go():
        relayed.ready.put_nowait(("d1", "How much is left?", ()))
        worker = asyncio.create_task(relayed.execute())
        await asyncio.wait_for(ended.wait(), 5)
        worker.cancel()
    asyncio.run(go())
    assert not posts.answers
    assert " ".join(e["content"] for e in relayed.ws.sent) == relayed.NO_REPLY


def test_a_stuck_phone_gets_no_stale_speech_and_tools_still_reach_the_app(monkeypatch):
    clock, got, stuck = [0], [], asyncio.Event()

    class Slow:
        app = object()

        async def send_json(self, message):
            got.append(message["n"])
            await stuck.wait()
    monkeypatch.setattr(G.time, "monotonic", lambda: clock[0])

    async def go():
        phone = G.Phone(Slow())
        assert phone.app is Slow.app
        sender = asyncio.create_task(phone.deliver())
        for n, kind in enumerate(("audio", "audio", "transcript", "audio", "typed")):
            clock[0] = n
            await phone.send_json({"type": kind, "n": n})
            await asyncio.sleep(0)
        stuck.set()
        clock[0] = 10
        for _ in range(5):
            await asyncio.sleep(0)
        await phone.send_json({"type": "audio", "n": 5})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sender.cancel()
    asyncio.run(go())
    assert got == [0, 2, 4, 5]


def test_the_chat_fallback_leaves_a_configured_label_to_its_owner(monkeypatch):
    taken = [CHAT, f"{CHAT} (OpenRouter)"]
    monkeypatch.setenv("TMUXRC_LIVE_MODELS", json.dumps([{
        "label": label, "model": "claude-sonnet-5-5", "backend": "anthropic"} for label in taken]))
    assert [L.pick(label, text=True) for label in taken] == [None, None]  # theirs, and keyless
    assert L.pick(None, text=True).model == P.OPENROUTER_CHAT.model
