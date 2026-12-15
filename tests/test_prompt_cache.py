"""The parser prompt's explicit Vertex cache (docs/design/llm-caching.md). It may only ever
save money: every way it can fail must leave the read as it was without it."""

import threading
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

    def list(self):
        return [SimpleNamespace(name=n, display_name=d) for n, d in self.stored.items()]

    def create(self, *, model, config):
        self.calls.append("create")
        assert self.gate.wait(5)
        if self.create_error:
            raise self.create_error
        name = f"caches/{len(self.calls)}"
        self.stored[name] = config["display_name"]
        assert config["system_instruction"] == parser_prompt()
        return SimpleNamespace(name=name)

    def update(self, *, name, config):
        self.calls.append("update")

    def generate_content(self, *, model, contents, config):
        self.sent.append((config.cached_content, config.system_instruction))
        if config.cached_content and self.read_error:
            raise self.read_error
        return SimpleNamespace(text='{"ok": true}')


@pytest.fixture
def vertex(monkeypatch):
    fake = Vertex()
    monkeypatch.setenv("TMUXRC_PROMPT_CACHE", "1")
    monkeypatch.setattr(llm, "_client", lambda: fake)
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


UNCACHED = (None, parser_prompt())


def test_reads_go_uncached_while_one_cache_is_made_then_use_it(vertex):
    vertex.gate.clear()
    with ThreadPoolExecutor(6) as pool:
        assert list(pool.map(lambda _: read(), range(6))) == [{"ok": True}] * 6
    assert vertex.sent == [UNCACHED] * 6
    vertex.gate.set()
    settle()
    read()
    assert vertex.calls == ["create"]
    assert vertex.sent[-1] == (*vertex.stored, None)


def test_only_the_bare_parser_prompt_on_vertex_with_the_flag_is_cached(vertex, monkeypatch):
    hinted = parser_prompt() + "\nThis pane runs Freehand"
    read(hinted)
    assert vertex.sent == [(None, hinted)]
    monkeypatch.delenv("TMUXRC_PROMPT_CACHE")
    read()
    monkeypatch.setenv("TMUXRC_PROMPT_CACHE", "1")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    read()
    settle()
    assert vertex.calls == []


def test_a_failed_create_is_not_retried_on_every_read(vertex):
    vertex.create_error = RefusedError(403)
    for _ in range(3):
        assert read() == {"ok": True}
        settle()
    assert vertex.calls == ["create"]
    assert vertex.sent == [UNCACHED] * 3


@pytest.mark.parametrize("code", [400, 403, 404])
def test_a_refused_cache_is_dropped_and_the_same_read_sent_uncached(vertex, code):
    read()
    settle()
    vertex.read_error = RefusedError(code)
    vertex.sent.clear()
    assert [read(), read()] == [{"ok": True}] * 2
    assert vertex.sent == [(*vertex.stored, None), UNCACHED, UNCACHED]
    assert not llm.backing_off()
    # Once the retry is due, a cache gone from the project is made again.
    vertex.stored.clear()
    vertex.read_error = None
    next(iter(llm._caches.values()))["next"] = 0.0
    read()
    settle()
    read()
    assert vertex.calls == ["create", "create"]
    assert vertex.sent[-1] == (*vertex.stored, None)


def test_a_rate_limit_is_not_blamed_on_the_cache(vertex):
    read()
    settle()
    vertex.read_error = RefusedError(429)
    vertex.sent.clear()
    assert read() is None
    assert len(vertex.sent) == 1
    assert llm.backing_off()


def test_a_restart_adopts_the_cache_and_use_renews_it(vertex):
    read()
    settle()
    llm._caches.clear()  # a new daemon
    read()
    settle()
    entry = next(iter(llm._caches.values()))
    entry["next"] = 0.0  # half the TTL later
    read()
    settle()
    assert vertex.calls == ["create", "update", "update"]
    assert vertex.sent[-1] == (*vertex.stored, None)
    entry.update(until=0.0, next=0.0)  # idle past the TTL: expired here and on Vertex
    vertex.stored.clear()
    read()
    settle()
    assert vertex.sent[-1] == UNCACHED
    assert vertex.calls[-1] == "create"
