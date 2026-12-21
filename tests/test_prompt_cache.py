"""The parser prompt's explicit Vertex cache (docs/design/llm-caching.md). It may only ever
save money: every way it can fail must leave the read as it was without it."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from openbus import llm
from openbus.classify import parser_prompt


class RefusedError(Exception):
    def __init__(self, code):
        super().__init__(f"{code} from Vertex")
        self.code = code


class Vertex:
    """A client whose caches live in `stored`; `gate` holds up making one."""

    def __init__(self):
        self.models = self.caches = self
        self.stored, self.calls, self.sent = {}, [], []
        self.gate, self.create_error, self.read_error = threading.Event(), None, None
        self.gate.set()

    @staticmethod
    def cache(name, label):
        expires = SimpleNamespace(timestamp=lambda: time.time() + 3600)
        return SimpleNamespace(name=name, display_name=label, expire_time=expires,
                               usage_metadata=SimpleNamespace(total_token_count=1000))

    def create(self, *, model, config):
        self.calls.append("create")
        assert self.gate.wait(5)
        if self.create_error:
            raise self.create_error
        name = f"caches/{len(self.calls)}"
        self.stored[name] = config["display_name"]
        assert config["system_instruction"].startswith(parser_prompt())
        return self.cache(name, config["display_name"])

    def update(self, *, name, config):
        self.calls.append("update")
        return self.cache(name, self.stored[name])

    def generate_content(self, *, model, contents, config):
        self.sent.append((config.cached_content, config.system_instruction))
        if config.cached_content and self.read_error:
            raise self.read_error
        return SimpleNamespace(text='{"ok": true}')


@pytest.fixture
def vertex(monkeypatch):
    fake = Vertex()
    monkeypatch.delenv("TMUXRC_PROMPT_CACHE", raising=False)  # on by default
    monkeypatch.setattr(llm, "_client", lambda: fake)
    monkeypatch.setattr(llm, "_MODEL", "gemini-3.1-flash-lite")  # whatever the shell names
    monkeypatch.setattr(llm, "_CACHE_PER_M_H", 1.0)
    monkeypatch.setattr(llm, "_caches", {})
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    yield fake
    fake.gate.set()
    settle()
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")


def settle():
    for t in threading.enumerate():
        if t.name == "prompt-cache":
            t.join(5)


def read(system=None):
    return llm.classify_text(system or parser_prompt(), "pane")


def uncached():
    return None, parser_prompt()  # after the fixtures: the prompt follows the environment


def test_reads_go_uncached_while_one_cache_is_made_then_use_it(vertex):
    vertex.gate.clear()
    with ThreadPoolExecutor(6) as pool:
        assert list(pool.map(lambda _: read(), range(6))) == [{"ok": True}] * 6
    assert vertex.sent == [uncached()] * 6
    vertex.gate.set()
    settle()
    read()
    assert vertex.calls == ["create"]
    assert vertex.sent[-1] == (*vertex.stored, None)


def test_each_parser_prompt_gets_its_own_cache(vertex):
    hinted = parser_prompt() + "\nThis pane runs Freehand"
    for system in (parser_prompt(), hinted):
        read(system)
        settle()
        read(system)
    assert vertex.calls == ["create", "create"]
    assert [s for s, _ in vertex.sent] == [None, "caches/1", None, "caches/2"]


def test_no_cache_off_vertex_turned_off_or_for_another_prompt(vertex, monkeypatch):
    read("Summarize this session.")
    monkeypatch.setenv("TMUXRC_PROMPT_CACHE", "0")
    read()
    monkeypatch.delenv("TMUXRC_PROMPT_CACHE")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    read()
    settle()
    assert vertex.calls == []


def test_what_the_cache_bills_goes_on_the_ledger(vertex, monkeypatch):
    lines = []
    monkeypatch.setattr(llm._metrics, "info", lambda m: lines.append(json.loads(m)))
    read()
    settle()
    next(iter(llm._caches.values())).update(next=0.0, expires=time.time() + 1800)
    read()
    settle()
    made, renewed = [(d["kind"], d["in"], d["cached"], d["cost"]) for d in lines
                     if d["kind"] == "prompt-cache"]
    # Made: 1000 tokens written at the input rate, and an hour of storage.
    assert made == ("prompt-cache", 1000, 1000, pytest.approx(
        1000 * (llm._IN_PER_M + llm._CACHE_PER_M_H) / 1e6, rel=0.01))
    # Renewed half an hour before expiry: half an hour more storage, nothing written.
    assert renewed == ("prompt-cache", 0, 1000, pytest.approx(
        1000 * llm._CACHE_PER_M_H / 2 / 1e6, rel=0.01))


def test_a_failed_create_is_not_retried_on_every_read(vertex):
    vertex.create_error = RefusedError(403)
    for _ in range(3):
        assert read() == {"ok": True}
        settle()
    assert vertex.calls == ["create"]
    assert vertex.sent == [uncached()] * 3


@pytest.mark.parametrize("code", [400, 403, 404])
def test_a_refused_cache_is_dropped_and_the_same_read_sent_uncached(vertex, code):
    read()
    settle()
    vertex.read_error = RefusedError(code)
    vertex.sent.clear()
    assert [read(), read()] == [{"ok": True}] * 2
    assert vertex.sent == [(*vertex.stored, None), uncached(), uncached()]
    assert not llm.backing_off()
    # Once the retry is due, a new cache is made: the refused one is never used again.
    vertex.read_error = None
    next(iter(llm._caches.values()))["next"] = 0.0
    read()
    settle()
    read()
    assert vertex.calls == ["create", "create"]
    assert vertex.sent[-1] == ("caches/2", None)


def test_a_renewal_running_when_the_cache_is_refused_does_not_bring_it_back(vertex):
    read()
    settle()
    next(iter(llm._caches.values()))["next"] = 0.0
    vertex.read_error = RefusedError(400)
    vertex.gate.clear()  # stands in for the renewal's request: held up below
    update = vertex.update

    def held_update(**kw):
        assert vertex.gate.wait(5)
        return update(**kw)
    vertex.update = held_update
    read()  # starts the renewal, then is refused
    vertex.gate.set()
    settle()
    vertex.read_error = None
    read()
    assert vertex.sent[-1] == uncached()


def test_a_slow_request_is_not_started_twice(vertex):
    vertex.gate.clear()
    read()
    next(iter(llm._caches.values()))["next"] = 0.0  # its retry falls due while it runs
    read()
    vertex.gate.set()
    settle()
    assert vertex.calls == ["create"]


def test_a_refused_cache_is_dropped_even_when_the_retry_fails(vertex):
    read()
    settle()
    vertex.read_error = RefusedError(404)
    send = vertex.generate_content

    def retry_limited(**kw):
        if not kw["config"].cached_content:
            raise RefusedError(429)
        return send(**kw)
    vertex.generate_content = retry_limited
    assert read() is None
    assert next(iter(llm._caches.values()))["name"] is None


def test_a_cache_is_kept_when_the_uncached_retry_is_refused_the_same_way(vertex):
    read()
    settle()
    vertex.read_error = RefusedError(403)
    send = vertex.generate_content

    def denied(**kw):
        if not kw["config"].cached_content:
            raise RefusedError(403)
        return send(**kw)
    vertex.generate_content = denied
    assert read() is None
    assert next(iter(llm._caches.values()))["name"] == "caches/1"


def test_a_rate_limit_is_not_blamed_on_the_cache(vertex):
    read()
    settle()
    vertex.read_error = RefusedError(429)
    vertex.sent.clear()
    assert read() is None
    assert len(vertex.sent) == 1
    assert llm.backing_off()


def test_use_renews_the_cache_and_an_expired_one_is_made_anew(vertex):
    read()
    settle()
    entry = next(iter(llm._caches.values()))
    entry["next"] = 0.0  # half the TTL later
    read()
    settle()
    assert vertex.calls == ["create", "update"]
    assert vertex.sent[-1] == ("caches/1", None)
    entry.update(until=0.0, next=0.0)  # idle past the TTL: expired here and on Vertex
    read()
    settle()
    assert vertex.sent[-1] == uncached()
    assert vertex.calls[-1] == "create"


def test_only_pane_reads_of_the_classifier_model_with_a_known_storage_price(vertex, monkeypatch):
    config = llm.genai_types().GenerateContentConfig(system_instruction=parser_prompt())
    llm.generate(model="another-model", contents=["pane"], config=config, cache=True)
    llm.classify_text(parser_prompt(), "pane", kind="summary")
    monkeypatch.setattr(llm, "_CACHE_PER_M_H", None)
    read()
    settle()
    assert vertex.calls == []


def test_storage_is_priced_only_where_the_price_is_known():
    assert llm._storage_price("gemini-3.1-flash-lite", None) == 1.0
    assert llm._storage_price("another-model", None) is None
    assert llm._storage_price("another-model", "4.5") == 4.5
    assert llm._storage_price("another-model", "0") == 0.0
    for bad in ("typo", "NaN", "1e500", "-1"):
        assert llm._storage_price("gemini-3.1-flash-lite", bad) is None


def test_a_free_storage_price_still_caches(vertex, monkeypatch):
    monkeypatch.setattr(llm, "_CACHE_PER_M_H", 0.0)
    read()
    settle()
    assert vertex.calls == ["create"]


def test_a_renewal_that_omits_the_size_is_charged_at_the_size_made(vertex, monkeypatch):
    lines = []
    monkeypatch.setattr(llm._metrics, "info", lambda m: lines.append(json.loads(m)))
    read()
    settle()
    cache = vertex.cache
    monkeypatch.setattr(vertex, "cache", lambda *a: SimpleNamespace(
        **{**vars(cache(*a)), "usage_metadata": None}))
    next(iter(llm._caches.values())).update(next=0.0, expires=time.time() + 1800)
    read()
    settle()
    assert [d["cached"] for d in lines if d["kind"] == "prompt-cache"] == [1000, 1000]


def test_a_cache_without_usage_details_is_still_used(vertex, monkeypatch):
    cache = vertex.cache
    monkeypatch.setattr(vertex, "cache", lambda *a: SimpleNamespace(
        **{**vars(cache(*a)), "usage_metadata": None}))
    read()
    settle()
    read()
    assert vertex.sent[-1] == ("caches/1", None)


def test_a_prompt_that_will_not_load_leaves_the_read_uncached(vertex, monkeypatch):
    def broken():
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    monkeypatch.setattr(llm.classify, "parser_prompt", broken)
    assert read("any prompt") == {"ok": True}
    assert vertex.sent == [(None, "any prompt")]


def test_a_failed_renewal_keeps_the_cache_in_use_until_its_end(vertex):
    read()
    settle()
    next(iter(llm._caches.values()))["next"] = 0.0
    vertex.update = lambda **_: (_ for _ in ()).throw(TimeoutError())
    read()
    settle()
    read()
    assert vertex.sent[-1] == ("caches/1", None)
    assert vertex.calls == ["create"]


def test_a_cache_made_while_the_old_one_is_refused_is_kept(vertex):
    entry = llm._caches.setdefault(
        llm.hashlib.sha256(parser_prompt().encode()).hexdigest()[:32],
        {"name": "caches/old", "until": 0.0, "next": 0.0})
    vertex.gate.clear()
    read()  # the old cache has run out: a new one is being made
    entry["name"] = None  # a late read of the old one was refused
    vertex.gate.set()
    settle()
    read()
    assert vertex.sent[-1] == ("caches/1", None)
