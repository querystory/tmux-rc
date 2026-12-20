"""Explicit Vertex/Gemini context caching in openbus/llm.py."""

import json
import threading
from types import SimpleNamespace

import pytest

from openbus import llm

_LONG_SYSTEM = "You classify fictional garden status cards.\n" * 450
assert len(_LONG_SYSTEM) >= llm._CACHE_MIN_CHARS


class _APIError(Exception):
    def __init__(self, msg: str, *, code: int | None = None, status: str | None = None):
        super().__init__(msg)
        self.code = code
        self.status = status


class _Clock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeGemini:
    """In-memory stub for google.genai.Client (.caches + .models) enforcing Vertex's rule
    that cached_content and system_instruction are mutually exclusive."""

    def __init__(self):
        self.creates: list[tuple[str, object]] = []
        self.updates: list[tuple[str, object]] = []
        self.generates: list[dict] = []
        self.create_hook = None
        self.update_hook = None
        self.generate_hook = None
        self._seq = 0
        self._lock = threading.Lock()
        self.caches = SimpleNamespace(create=self._create, update=self._update)
        self.models = SimpleNamespace(generate_content=self._generate_content)

    def _create(self, *, model, config):
        if self.create_hook is not None:
            res = self.create_hook(model=model, config=config)
            if res is not None:
                return res
        with self._lock:
            self._seq += 1
            name = f"projects/test-project/locations/global/cachedContents/{self._seq}"
            self.creates.append((model, config))
        return SimpleNamespace(name=name)

    def _update(self, *, name, config):
        if self.update_hook is not None:
            res = self.update_hook(name=name, config=config)
            if res is not None:
                return res
        with self._lock:
            self.updates.append((name, config))
        return SimpleNamespace(name=name)

    def _generate_content(self, **kwargs):
        cfg = kwargs["config"]
        # Vertex hard invariant: never send both cached_content and system_instruction.
        assert not (cfg.cached_content and cfg.system_instruction), (
            "GenerateContentConfig must never combine cached_content with system_instruction"
        )
        with self._lock:
            self.generates.append(kwargs)
        if self.generate_hook is not None:
            return self.generate_hook(**kwargs)
        cached = 10_000 if cfg.cached_content else 0
        usage = SimpleNamespace(
            prompt_token_count=10_500,
            cached_content_token_count=cached,
            candidates_token_count=100,
            thoughts_token_count=0,
        )
        return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=usage)


@pytest.fixture
def env(monkeypatch):
    llm._clear_prompt_caches()
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    llm.last_error["msg"] = None
    monkeypatch.delenv("TMUXRC_LLM_CACHE", raising=False)
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    monkeypatch.delenv("VERTEX_AI_REGION_GEMINI", raising=False)
    monkeypatch.setattr(llm, "_CACHE_TTL_S", 1800)
    monkeypatch.setattr(llm, "_CACHE_MARGIN_S", 120)
    for var in ("TMUXRC_LLM_API", "TMUXRC_LLM_BASE_URL", "TMUXRC_LLM_MODEL", "TMUXRC_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    clock = _Clock()
    fake = _FakeGemini()
    monkeypatch.setattr(llm.time, "monotonic", clock)
    monkeypatch.setattr(llm, "_client", lambda: fake)
    monkeypatch.setattr(llm, "_totals", dict.fromkeys(llm._totals, 0))
    monkeypatch.setattr(llm._metrics, "info", lambda *_a: None)
    monkeypatch.setattr(llm, "_emit", lambda *_a, **_k: None)
    yield fake, clock
    llm._clear_prompt_caches()
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    llm.last_error["msg"] = None


def test_second_hit_creates_and_reuses_cache(env):
    fake, clock = env
    assert llm.classify_text(_LONG_SYSTEM, "pane 1", thinking="minimal") == {"activity": "idle"}
    assert len(fake.creates) == 0
    assert fake.generates[0]["config"].cached_content is None
    assert fake.generates[0]["config"].system_instruction == _LONG_SYSTEM

    clock.advance(5)
    assert llm.classify_text(_LONG_SYSTEM, "pane 2", thinking="minimal") == {"activity": "idle"}
    assert len(fake.creates) == 1
    model, create_cfg = fake.creates[0]
    assert model == llm._MODEL
    assert create_cfg.system_instruction == _LONG_SYSTEM
    assert create_cfg.contents is None
    assert create_cfg.ttl == f"{llm._CACHE_TTL_S}s"

    gen_cfg = fake.generates[1]["config"]
    assert gen_cfg.cached_content.endswith("/cachedContents/1")
    assert gen_cfg.system_instruction is None
    assert gen_cfg.response_mime_type == "application/json"
    assert gen_cfg.temperature == 0.0
    assert gen_cfg.thinking_config is not None

    clock.advance(10)
    assert llm.classify_text(_LONG_SYSTEM, "pane 3") == {"activity": "idle"}
    assert len(fake.creates) == 1
    assert len(fake.updates) == 0
    assert fake.generates[2]["config"].cached_content == gen_cfg.cached_content


def test_cache_key_isolates_prompt_model_and_destination(env, monkeypatch):
    fake, clock = env
    other_prompt = _LONG_SYSTEM + "\nExtra variant rules."
    for prompt in (_LONG_SYSTEM, _LONG_SYSTEM, other_prompt, other_prompt):
        assert llm.classify_text(prompt, "pane") == {"activity": "idle"}
        clock.advance(1)
    assert len(fake.creates) == 2
    assert fake.generates[1]["config"].cached_content != fake.generates[3]["config"].cached_content

    monkeypatch.setenv("VERTEX_AI_REGION_GEMINI", "us-central1")
    for _ in range(2):
        assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
        clock.advance(1)
    assert len(fake.creates) == 3

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "example-key")
    for _ in range(2):
        assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
        clock.advance(1)
    assert len(fake.creates) == 4


def test_single_flight_concurrency_creates_once_without_blocking_other_keys(env):
    fake, _ = env
    create_started = threading.Event()
    allow_create = threading.Event()
    other_prompt = _LONG_SYSTEM + "\nSeparate prompt key."

    def gated_create(*, model, config):
        if config.system_instruction == _LONG_SYSTEM:
            create_started.set()
            assert allow_create.wait(5), "timed out waiting for release"

    fake.create_hook = gated_create

    # Prime both keys past the 1st-hit gate.
    assert llm.classify_text(_LONG_SYSTEM, "warm-a") == {"activity": "idle"}
    assert llm.classify_text(other_prompt, "warm-b") == {"activity": "idle"}

    results = []
    barrier = threading.Barrier(8)

    def worker(i: int):
        barrier.wait()
        results.append(llm.classify_text(_LONG_SYSTEM, f"pane-{i}"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()

    assert create_started.wait(5), "first worker should enter caches.create"
    # While key A is blocked in caches.create, key B must complete immediately (global lock free).
    assert llm.classify_text(other_prompt, "pane-b") == {"activity": "idle"}
    allow_create.set()
    for t in threads:
        t.join(5)

    assert len(results) == 8 and all(r == {"activity": "idle"} for r in results)
    creates_a = [c for c in fake.creates if c[1].system_instruction == _LONG_SYSTEM]
    creates_b = [c for c in fake.creates if c[1].system_instruction == other_prompt]
    assert len(creates_a) == 1
    assert len(creates_b) == 1
    cached_a = [g for g in fake.generates if g["contents"][0].startswith("pane-")]
    assert len(cached_a) == 9
    assert all(g["config"].cached_content is not None for g in cached_a)


def test_cold_startup_burst_creates_at_most_one_cache(env):
    fake, _ = env
    barrier = threading.Barrier(8)
    results = []

    def worker(i: int):
        barrier.wait()
        results.append(llm.classify_text(_LONG_SYSTEM, f"cold-{i}"))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert len(results) == 8 and all(r == {"activity": "idle"} for r in results)
    assert len(fake.creates) == 1
    cached = [g for g in fake.generates if g["config"].cached_content is not None]
    uncached = [g for g in fake.generates if g["config"].cached_content is None]
    assert len(uncached) == 1 and len(cached) == 7


def test_ttl_refresh_via_update_and_recreation_after_expiry(env):
    fake, clock = env
    ttl = llm._CACHE_TTL_S
    margin = llm._CACHE_MARGIN_S

    # Create cache at t=1000 (expires at 1000 + ttl).
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}
    assert len(fake.creates) == 1 and len(fake.updates) == 0

    # Inside refresh margin -> caches.update extends TTL without creating a new cache.
    clock.advance(ttl - margin + 10)
    assert llm.classify_text(_LONG_SYSTEM, "p3") == {"activity": "idle"}
    assert len(fake.creates) == 1 and len(fake.updates) == 1
    assert fake.updates[0][0].endswith("/cachedContents/1")
    assert fake.updates[0][1].ttl == f"{ttl}s"

    # Still warm after update -> no extra update/create.
    clock.advance(margin + 50)
    assert llm.classify_text(_LONG_SYSTEM, "p4") == {"activity": "idle"}
    assert len(fake.creates) == 1 and len(fake.updates) == 1

    # Expired after short idle (< ttl since last seen) -> recreates immediately.
    clock.advance(ttl - 10)
    assert llm.classify_text(_LONG_SYSTEM, "p5") == {"activity": "idle"}
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")

    # Expired after overnight idle (>= ttl since last seen) -> waits for 2nd hit again.
    clock.advance(ttl + 500)
    assert llm.classify_text(_LONG_SYSTEM, "morning-1") == {"activity": "idle"}
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content is None

    clock.advance(5)
    assert llm.classify_text(_LONG_SYSTEM, "morning-2") == {"activity": "idle"}
    assert len(fake.creates) == 3
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/3")


def test_update_404_recreates_and_update_503_cools_down_without_backoff(env):
    fake, clock = env
    ttl = llm._CACHE_TTL_S
    margin = llm._CACHE_MARGIN_S

    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}

    # 404 on update (server evicted early) -> falls through to caches.create seamlessly.
    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("NOT_FOUND", code=404))
    clock.advance(ttl - margin + 5)
    assert llm.classify_text(_LONG_SYSTEM, "p3") == {"activity": "idle"}
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")

    # 503 on update -> transient cooldown, falls back uncached without calling create or _backoff.
    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("UNAVAILABLE", code=503))
    clock.advance(ttl - margin + 5)
    assert llm.classify_text(_LONG_SYSTEM, "p4") == {"activity": "idle"}
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content is None
    assert not llm.backing_off()


def test_404_on_generate_evicts_and_retries_once_uncached(env):
    fake, _ = env
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}
    assert len(fake.creates) == 1

    raised = []

    def fail_once_on_cached(**kwargs):
        if kwargs["config"].cached_content and not raised:
            raised.append(kwargs["config"].cached_content)
            raise _APIError("CachedContent not found", code=404, status="NOT_FOUND")
        return SimpleNamespace(text='{"activity": "working"}', usage_metadata=None)

    fake.generate_hook = fail_once_on_cached
    assert llm.classify_text(_LONG_SYSTEM, "p3") == {"activity": "working"}
    assert len(raised) == 1
    assert not llm.backing_off()
    # Last call was the uncached retry with system_instruction.
    assert fake.generates[-1]["config"].cached_content is None
    assert fake.generates[-1]["config"].system_instruction == _LONG_SYSTEM

    # Next call recreates the cache cleanly.
    assert llm.classify_text(_LONG_SYSTEM, "p4") == {"activity": "working"}
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


def test_404_eviction_does_not_clobber_newer_cache(env):
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}
    entry = next(iter(llm._prompt_caches.values()))
    old_name = entry.live[0]

    # Simulate another thread having already replaced the cache before our stale 404 arrives.
    entry.live = ("projects/test-project/locations/global/cachedContents/99", 9999.0)
    llm._evict_cache(entry, old_name)
    assert entry.live[0].endswith("/cachedContents/99")


def test_400_cache_expired_retries_uncached_and_recreates_without_cooldown(env):
    fake, _ = env
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}

    expired_once = []

    def expire_once(**kwargs):
        if kwargs["config"].cached_content and not expired_once:
            expired_once.append(1)
            raise _APIError("INVALID_ARGUMENT: CachedContent has expired", code=400)
        return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

    fake.generate_hook = expire_once
    assert llm.classify_text(_LONG_SYSTEM, "p3") == {"activity": "idle"}
    assert len(expired_once) == 1
    assert not llm.backing_off()
    assert fake.generates[-1]["config"].cached_content is None

    # Transient expiry must NOT impose a 1h cooldown: next call recreates immediately.
    assert llm.classify_text(_LONG_SYSTEM, "p4") == {"activity": "idle"}
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


def test_400_cache_rejected_on_generate_retries_uncached_and_cools_down(env):
    fake, clock = env
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}

    def reject_cached(**kwargs):
        if kwargs["config"].cached_content:
            raise _APIError("INVALID_ARGUMENT: cached content not supported", code=400)
        return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

    fake.generate_hook = reject_cached
    assert llm.classify_text(_LONG_SYSTEM, "p3") == {"activity": "idle"}
    assert not llm.backing_off()
    assert fake.generates[-1]["config"].cached_content is None

    # During 1h cooldown, stays uncached without trying caches.create again.
    clock.advance(60)
    assert llm.classify_text(_LONG_SYSTEM, "p4") == {"activity": "idle"}
    assert len(fake.creates) == 1
    assert fake.generates[-1]["config"].cached_content is None


@pytest.mark.parametrize(("exc", "cooldown"), [
    (_APIError("INVALID_ARGUMENT: content too small", code=400), llm._CACHE_RETRY_PERM_S),
    (TimeoutError("cache create timed out"), llm._CACHE_RETRY_TEMP_S),
])
def test_create_failure_cools_down_without_arming_backoff(env, exc, cooldown):
    fake, clock = env
    attempts = []

    def fail_create(**_):
        attempts.append(1)
        raise exc

    fake.create_hook = fail_create
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}
    assert len(attempts) == 1
    assert not llm.backing_off()
    assert fake.generates[-1]["config"].system_instruction == _LONG_SYSTEM

    # Inside cooldown: no retry of caches.create, parses keep succeeding uncached.
    clock.advance(cooldown - 10)
    assert llm.classify_text(_LONG_SYSTEM, "p3") == {"activity": "idle"}
    assert len(attempts) == 1

    # After cooldown expires: cache creation can succeed again (after warm-up if > ttl).
    fake.create_hook = None
    clock.advance(20)
    assert llm.classify_text(_LONG_SYSTEM, "p4") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p5") == {"activity": "idle"}
    assert len(fake.creates) == 1
    assert fake.generates[-1]["config"].cached_content is not None


def test_small_prompts_and_opt_out_env_and_one_sentence_skip_cache(env, monkeypatch):
    fake, _ = env
    for _ in range(3):
        assert llm.classify_text("short system prompt", "pane") == {"activity": "idle"}
    assert len(fake.creates) == 0

    for val in ("0", "false", "OFF", "no"):
        monkeypatch.setenv("TMUXRC_LLM_CACHE", val)
        for _ in range(3):
            assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
    assert len(fake.creates) == 0

    monkeypatch.delenv("TMUXRC_LLM_CACHE", raising=False)
    assert llm.one_sentence("Summarize this burst.") == '{"activity": "idle"}'
    assert len(fake.creates) == 0


def test_client_without_caches_attribute_falls_back_silently(env, monkeypatch):
    fake, _ = env
    monkeypatch.setattr(llm, "_client", lambda: SimpleNamespace(models=fake.models))
    for _ in range(3):
        assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
    assert len(fake.creates) == 0
    assert not llm.backing_off()


def test_non_cache_error_on_generate_keeps_cache_and_arms_backoff(env):
    fake, _ = env
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}
    entry = next(iter(llm._prompt_caches.values()))
    live_before = entry.live

    fake.generate_hook = lambda **_: (_ for _ in ()).throw(
        _APIError("429 RESOURCE_EXHAUSTED", code=429, status="RESOURCE_EXHAUSTED"),
    )
    assert llm.classify_text(_LONG_SYSTEM, "p3") is None
    assert len(fake.generates) == 3  # no uncached retry on 429
    assert entry.live == live_before
    assert llm.backing_off()


def test_ask_uses_cache_and_billing_discounts_cached_tokens(env, monkeypatch):
    fake, clock = env
    emitted, metrics_lines = [], []
    monkeypatch.setattr(llm._metrics, "info", lambda line: metrics_lines.append(json.loads(line)))
    monkeypatch.setattr(llm, "_emit", lambda *a, **k: emitted.append((a, k)))

    # classify_text on _MODEL: 1st uncached (0 cached), 2nd cached (10k of 10.5k cached).
    assert llm.classify_text(_LONG_SYSTEM, "p1") == {"activity": "idle"}
    clock.advance(1)
    assert llm.classify_text(_LONG_SYSTEM, "p2") == {"activity": "idle"}
    assert fake.generates[1]["config"].cached_content is not None

    in_rate, out_rate = llm.rates(None)
    uncached_cost = (10_500 / 1e6) * in_rate + (100 / 1e6) * out_rate
    cached_cost = ((500 + 10_000 * 0.1) / 1e6) * in_rate + (100 / 1e6) * out_rate
    assert metrics_lines[0]["cached"] == 0
    assert metrics_lines[0]["cost"] == pytest.approx(round(uncached_cost, 6))
    assert metrics_lines[1]["cached"] == 10_000
    assert metrics_lines[1]["cost"] == pytest.approx(round(cached_cost, 6))
    assert llm.usage_totals()["parser_cost"] == pytest.approx(uncached_cost + cached_cost)
    assert emitted[1][0][3][1] == 10_000  # usage.cached passed to _emit

    # ask() on QUALITY creates its own cache under QUALITY and bills at QUALITY's rates.
    assert llm.ask(_LONG_SYSTEM, "q1", kind="compare", model=llm.QUALITY) == {"activity": "idle"}
    clock.advance(1)
    assert llm.ask(_LONG_SYSTEM, "q2", kind="compare", model=llm.QUALITY) == {"activity": "idle"}
    assert [m for m, _ in fake.creates] == [llm._MODEL, llm.QUALITY]
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")

    q_in, q_out = llm.rates(llm.QUALITY)
    q_cached_cost = ((500 + 10_000 * 0.1) / 1e6) * q_in + (100 / 1e6) * q_out
    assert metrics_lines[-1]["model"] == llm.QUALITY
    assert metrics_lines[-1]["cached"] == 10_000
    assert metrics_lines[-1]["cost"] == pytest.approx(round(q_cached_cost, 6))


def test_compatible_endpoint_never_touches_gemini_cache(env, monkeypatch):
    monkeypatch.setenv("TMUXRC_LLM_API", "openai")
    monkeypatch.setenv("TMUXRC_LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setenv("TMUXRC_LLM_MODEL", "example-model")
    monkeypatch.setattr(llm, "genai_types", lambda: pytest.fail("must not touch google.genai"))
    monkeypatch.setattr(
        llm.llm_compatible, "complete",
        lambda *_a, **_k: ('{"activity": "idle"}', (500, 0, 20)),
    )
    for _ in range(3):
        assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
    assert not llm._prompt_caches
