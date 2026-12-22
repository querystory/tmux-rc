"""Explicit Vertex/Gemini context caching in openbus/llm.py."""

import json
import logging
import threading
from datetime import UTC, datetime, timedelta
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
        self.update_attempts: list[tuple[str, object]] = []
        self.gets: list[str] = []
        self.deletes: list[str] = []
        self.generates: list[dict] = []
        self.create_hook = None
        self.update_hook = None
        self.get_hook = None
        self.generate_hook = None
        self._seq = 0
        self._lock = threading.Lock()
        self.caches = SimpleNamespace(
            create=self._create, update=self._update, get=self._get, delete=self._delete,
        )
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
        with self._lock:
            self.update_attempts.append((name, config))
        if self.update_hook is not None:
            res = self.update_hook(name=name, config=config)
            if res is not None:
                return res
        with self._lock:
            self.updates.append((name, config))
        return SimpleNamespace(name=name)

    def _get(self, *, name):
        with self._lock:
            self.gets.append(name)
        if self.get_hook is not None:
            return self.get_hook(name=name)
        return SimpleNamespace(name=name)

    def _delete(self, *, name):
        with self._lock:
            self.deletes.append(name)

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


def _warm_cache(
    clock: _Clock,
    system: str = _LONG_SYSTEM,
    *,
    use_once: bool = True,
    cached_reads: int | None = None,
) -> None:
    """Drive a prompt through the 3-hit gate + background create (+ optional cached hits)."""
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(system, f"warm-{i}") == {"activity": "idle"}
        clock.advance(1)
    llm._wait_prompt_caches()
    reads = (1 if use_once else 0) if cached_reads is None else cached_reads
    for i in range(reads):
        assert llm.classify_text(system, f"warm-hit-{i}") == {"activity": "idle"}
        clock.advance(1)


@pytest.fixture
def env(monkeypatch):
    llm._clear_prompt_caches()
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    llm.last_error["msg"] = None
    monkeypatch.setattr(llm, "_bad_ttl_warned", None)
    monkeypatch.delenv("TMUXRC_LLM_CACHE", raising=False)
    monkeypatch.delenv("TMUXRC_LLM_CACHE_TTL_S", raising=False)
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    monkeypatch.delenv("VERTEX_AI_REGION_GEMINI", raising=False)
    for var in ("TMUXRC_LLM_API", "TMUXRC_LLM_BASE_URL", "TMUXRC_LLM_MODEL", "TMUXRC_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    clock = _Clock()
    fake = _FakeGemini()
    monkeypatch.setattr(llm, "_cache_now", clock)
    monkeypatch.setattr(llm, "_client", lambda: fake)
    monkeypatch.setattr(llm, "_totals", dict.fromkeys(llm._totals, 0))
    monkeypatch.setattr(llm._metrics, "info", lambda *_a: None)
    monkeypatch.setattr(llm, "_emit", lambda *_a, **_k: None)
    yield fake, clock
    llm._wait_prompt_caches()
    llm._clear_prompt_caches()
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    llm.last_error["msg"] = None


def test_third_hit_creates_in_background_and_subsequent_calls_reuse(env):
    fake, clock = env
    for i in range(2):
        assert llm.classify_text(_LONG_SYSTEM, f"pane {i}", thinking="minimal") == {
            "activity": "idle",
        }
        clock.advance(5)
    llm._wait_prompt_caches()
    assert len(fake.creates) == 0

    # 3rd hit within 10m runs uncached immediately and kicks off background create at 10m TTL.
    assert llm.classify_text(_LONG_SYSTEM, "pane 2", thinking="minimal") == {"activity": "idle"}
    assert fake.generates[2]["config"].cached_content is None
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1
    model, create_cfg = fake.creates[0]
    assert model == llm._MODEL
    assert create_cfg.system_instruction == _LONG_SYSTEM
    assert create_cfg.contents is None
    assert create_cfg.ttl == f"{llm._CACHE_INITIAL_TTL_S}s"

    # 4th & 5th hits reuse the cache with no extra create/update.
    clock.advance(5)
    assert llm.classify_text(_LONG_SYSTEM, "pane 3", thinking="minimal") == {"activity": "idle"}
    gen_cfg = fake.generates[3]["config"]
    assert gen_cfg.cached_content.endswith("/cachedContents/1")
    assert gen_cfg.system_instruction is None
    assert gen_cfg.response_mime_type == "application/json"
    assert gen_cfg.temperature == 0.0
    assert gen_cfg.thinking_config is not None

    clock.advance(10)
    assert llm.classify_text(_LONG_SYSTEM, "pane 4") == {"activity": "idle"}
    assert len(fake.creates) == 1 and len(fake.updates) == 0
    assert fake.generates[4]["config"].cached_content == gen_cfg.cached_content


def test_sparse_traffic_outside_hit_window_never_creates_cache(env):
    fake, clock = env
    for i in range(5):
        assert llm.classify_text(_LONG_SYSTEM, f"sparse-{i}") == {"activity": "idle"}
        clock.advance(llm._CACHE_HIT_WINDOW_S // 2 + 10)  # <= 2 hits in any 10m window
    llm._wait_prompt_caches()
    assert len(fake.creates) == 0


def test_cache_key_isolates_prompt_model_and_destination(env, monkeypatch):
    fake, clock = env
    other_prompt = _LONG_SYSTEM + "\nExtra variant rules."
    _warm_cache(clock, _LONG_SYSTEM)
    _warm_cache(clock, other_prompt)
    assert len(fake.creates) == 2
    assert fake.generates[3]["config"].cached_content != fake.generates[7]["config"].cached_content

    monkeypatch.setenv("VERTEX_AI_REGION_GEMINI", "us-central1")
    _warm_cache(clock, _LONG_SYSTEM)
    assert len(fake.creates) == 3

    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "example-key")
    _warm_cache(clock, _LONG_SYSTEM)
    assert len(fake.creates) == 4


def test_hung_background_create_never_blocks_panes_or_starves_generation_slots(env, monkeypatch):
    fake, clock = env
    create_started = threading.Event()
    release_hang = threading.Event()
    other_prompt = _LONG_SYSTEM + "\nSeparate prompt key."

    def hang_prompt_a(*, model, config):
        if config.system_instruction == _LONG_SYSTEM:
            create_started.set()
            assert release_hang.wait(5), "hung create was not released"

    fake.create_hook = hang_prompt_a
    # Exhaust a 1-slot cache pool with hung key A while keeping 1 generation slot.
    monkeypatch.setattr(llm, "_cache_slots", threading.BoundedSemaphore(1))
    monkeypatch.setattr(llm, "_slots", threading.BoundedSemaphore(1))
    try:
        for i in range(llm._CACHE_MIN_HITS):
            assert llm.classify_text(_LONG_SYSTEM, f"init-{i}") == {"activity": "idle"}
            clock.advance(1)
        assert create_started.wait(5), "background create should have started"

        # With _cache_slots exhausted and only 1 generation slot, pane reads still succeed
        # immediately uncached (proving hung cache workers consume zero _slots).
        assert llm.classify_text(_LONG_SYSTEM, "single-slot-a") == {"activity": "idle"}
        for i in range(llm._CACHE_MIN_HITS):
            assert llm.classify_text(other_prompt, f"other-{i}") == {"activity": "idle"}

        # 8 concurrent calls for key A complete immediately uncached with no duplicate creates.
        monkeypatch.setattr(llm, "_slots", threading.BoundedSemaphore(8))
        barrier = threading.Barrier(8)
        results = []

        def worker(i: int):
            barrier.wait()
            results.append(llm.classify_text(_LONG_SYSTEM, f"pane-{i}"))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert len(results) == 8 and all(r == {"activity": "idle"} for r in results)
        assert not llm.backing_off()
    finally:
        release_hang.set()
        llm._wait_prompt_caches()

    # Exactly one cache created for key A; key B skipped spawning while _cache_slots was full.
    assert [c[1].system_instruction for c in fake.creates] == [_LONG_SYSTEM]


def test_ttl_ramps_from_initial_to_full_on_update_and_resets_after_idle(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    full_ttl = llm._CACHE_DEFAULT_TTL_S
    margin = llm._CACHE_MARGIN_S

    _warm_cache(clock, cached_reads=0)  # creates 10m cache at t=1002 (expires at 1602)
    assert len(fake.creates) == 1 and len(fake.updates) == 0
    assert fake.creates[0][1].ttl == f"{initial_ttl}s"

    # Active cached reads within the renewal recency window (<= 240s before margin).
    clock.advance(initial_ttl - margin - 30)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"active-{i}") == {"activity": "idle"}
        clock.advance(5)

    # Inside refresh margin -> returns live cache immediately & triggers background 30m update.
    clock.advance(25)
    assert llm.classify_text(_LONG_SYSTEM, "p-refresh") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1 and len(fake.updates) == 1
    assert fake.updates[0][0].endswith("/cachedContents/1")
    assert fake.updates[0][1].ttl == f"{full_ttl}s"

    # Still warm well past original 10m expiry -> no extra update/create.
    clock.advance(initial_ttl + 50)
    assert llm.classify_text(_LONG_SYSTEM, "p-warm") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1 and len(fake.updates) == 1

    # Expired after overnight idle (>= 10m since last hit) -> resets to 3-hit gate.
    clock.advance(full_ttl + 500)
    for i in range(2):
        assert llm.classify_text(_LONG_SYSTEM, f"morning-{i}") == {"activity": "idle"}
        clock.advance(2)
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1
    assert fake.generates[-1]["config"].cached_content is None

    assert llm.classify_text(_LONG_SYSTEM, "morning-2") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 2


def test_stale_initial_burst_plus_lone_late_read_does_not_renew(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S

    # 3 cached reads immediately after creation (t=0) age out before the t=8m renewal window.
    _warm_cache(clock, cached_reads=llm._CACHE_MIN_HITS)
    clock.advance(initial_ttl - margin + 60)  # t=~9m: >240s since the initial burst
    assert llm.classify_text(_LONG_SYSTEM, "lone-late-read") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")
    llm._wait_prompt_caches()
    assert len(fake.update_attempts) == 0 and len(fake.creates) == 1


def test_read_past_expiry_during_inflight_renewal_keeps_renewed_cache(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"recent-{i}") == {"activity": "idle"}
        clock.advance(2)

    update_started = threading.Event()
    release_update = threading.Event()

    def slow_update(**_):
        update_started.set()
        assert release_update.wait(5), "update not released"

    fake.update_hook = slow_update
    clock.advance(20)
    try:
        # Triggers background renewal while returning the still-valid cache.
        assert llm.classify_text(_LONG_SYSTEM, "trigger-renew") == {"activity": "idle"}
        assert update_started.wait(5), "background renewal did not start"

        # A read arriving just after expiry while renewal is in flight runs uncached
        # immediately and must NOT discard the renewal or buy a second cache.
        clock.advance(margin + 5)
        assert llm.classify_text(_LONG_SYSTEM, "past-expiry") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content is None
    finally:
        release_update.set()
        llm._wait_prompt_caches()

    assert len(fake.updates) == 1 and len(fake.creates) == 1
    assert llm.classify_text(_LONG_SYSTEM, "after-renew") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")


def test_concurrent_cache_403_during_inflight_renewal_aborts_recreate(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"recent-{i}") == {"activity": "idle"}
        clock.advance(2)

    update_started = threading.Event()
    release_update = threading.Event()

    def failing_update(**_):
        update_started.set()
        assert release_update.wait(5), "update not released"
        raise _APIError("CachedContent not found", code=404, status="NOT_FOUND")

    fake.update_hook = failing_update
    clock.advance(20)
    try:
        assert llm.classify_text(_LONG_SYSTEM, "trigger-renew") == {"activity": "idle"}
        assert update_started.wait(5)

        # Concurrent generation gets cache-403 -> evicts live cache and arms 1h cooldown.
        def reject_403(**kwargs):
            if kwargs["config"].cached_content:
                raise _APIError(
                    "403 PERMISSION_DENIED on cachedContent",
                    code=403, status="PERMISSION_DENIED",
                )
            return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

        fake.generate_hook = reject_403
        assert llm.classify_text(_LONG_SYSTEM, "concurrent-403") == {"activity": "idle"}
    finally:
        release_update.set()
        llm._wait_prompt_caches()

    # Worker must see the concurrent eviction/cooldown and abort without calling caches.create.
    assert len(fake.creates) == 1
    entry = next(iter(llm._prompt_caches.values()))
    assert entry.live is None


def test_discarded_replacement_created_during_cooldown_is_deleted(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"recent-{i}") == {"activity": "idle"}
        clock.advance(2)

    create_started = threading.Event()
    release_create = threading.Event()
    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("NOT_FOUND", code=404))

    def slow_create(*, model, config):
        create_started.set()
        assert release_create.wait(5), "create not released"

    fake.create_hook = slow_create
    clock.advance(20)
    try:
        assert llm.classify_text(_LONG_SYSTEM, "trigger-recreate") == {"activity": "idle"}
        assert create_started.wait(5)
        # Arm cooldown while the replacement create is already in flight.
        entry = next(iter(llm._prompt_caches.values()))
        llm._evict_cache(entry, "stale", permanent=True)
    finally:
        release_create.set()
        llm._wait_prompt_caches()

    # Replacement must NOT be installed and must be best-effort deleted so storage isn't leaked.
    assert len(fake.creates) == 2
    assert entry.live is None
    assert len(fake.deletes) == 1 and fake.deletes[0].endswith("/cachedContents/2")


def test_discarded_successful_renewal_after_concurrent_403_is_deleted(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"recent-{i}") == {"activity": "idle"}
        clock.advance(2)

    update_started = threading.Event()
    release_update = threading.Event()

    def slow_succeeding_update(*, name, config):
        update_started.set()
        assert release_update.wait(5), "update not released"
        fake.updates.append((name, config))
        return SimpleNamespace(name=name)

    fake.update_hook = slow_succeeding_update
    clock.advance(20)
    try:
        assert llm.classify_text(_LONG_SYSTEM, "trigger-renew") == {"activity": "idle"}
        assert update_started.wait(5)

        # Concurrent generation gets cache-403 -> evicts live cache while renewal is in flight.
        def reject_403(**kwargs):
            if kwargs["config"].cached_content:
                raise _APIError(
                    "403 PERMISSION_DENIED on cachedContent",
                    code=403, status="PERMISSION_DENIED",
                )
            return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

        fake.generate_hook = reject_403
        assert llm.classify_text(_LONG_SYSTEM, "concurrent-403") == {"activity": "idle"}
    finally:
        release_update.set()
        llm._wait_prompt_caches()

    # Renewed cache was concurrently evicted -> must not be reinstalled and must be deleted.
    entry = next(iter(llm._prompt_caches.values()))
    assert entry.live is None
    assert len(fake.updates) == 1
    assert len(fake.deletes) == 1 and fake.deletes[0].endswith("/cachedContents/1")


def test_concurrent_cache_403_during_create_config_skips_caches_create(env, monkeypatch):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"recent-{i}") == {"activity": "idle"}
        clock.advance(2)

    real_types = llm.genai_types()
    config_started = threading.Event()
    release_config = threading.Event()

    def slow_create_config(**kwargs):
        config_started.set()
        assert release_config.wait(5), "config construction not released"
        return real_types.CreateCachedContentConfig(**kwargs)

    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("NOT_FOUND", code=404))
    wrapped_types = SimpleNamespace(
        GenerateContentConfig=real_types.GenerateContentConfig,
        UpdateCachedContentConfig=real_types.UpdateCachedContentConfig,
        CreateCachedContentConfig=slow_create_config,
        ThinkingConfig=real_types.ThinkingConfig,
        Part=real_types.Part,
    )
    monkeypatch.setattr(llm, "genai_types", lambda: wrapped_types)
    clock.advance(20)
    try:
        assert llm.classify_text(_LONG_SYSTEM, "trigger-recreate") == {"activity": "idle"}
        assert config_started.wait(5)

        # Concurrent generation gets cache-403 while CreateCachedContentConfig is being built.
        def reject_403(**kwargs):
            if kwargs["config"].cached_content:
                raise _APIError(
                    "403 PERMISSION_DENIED on cachedContent",
                    code=403, status="PERMISSION_DENIED",
                )
            return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

        fake.generate_hook = reject_403
        assert llm.classify_text(_LONG_SYSTEM, "concurrent-403") == {"activity": "idle"}
    finally:
        release_config.set()
        llm._wait_prompt_caches()

    # Locked check right after config construction must abort before calling caches.create.
    assert len(fake.creates) == 1
    assert len(fake.deletes) == 0


def test_concurrent_cache_403_during_auth_refresh_skips_caches_create(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"recent-{i}") == {"activity": "idle"}
        clock.advance(2)

    auth_started = threading.Event()
    release_auth = threading.Event()
    calls = []

    def gated_access_token():
        calls.append(1)
        if len(calls) == 2:  # 1st call is for caches.update, 2nd is before caches.create
            auth_started.set()
            assert release_auth.wait(5), "auth refresh not released"
        return "example-token"

    fake._api_client = SimpleNamespace(
        vertexai=True, api_key=None, _access_token=gated_access_token,
    )
    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("NOT_FOUND", code=404))
    clock.advance(20)
    try:
        assert llm.classify_text(_LONG_SYSTEM, "trigger-recreate") == {"activity": "idle"}
        assert auth_started.wait(5)

        def reject_403(**kwargs):
            if kwargs["config"].cached_content:
                raise _APIError(
                    "403 PERMISSION_DENIED on cachedContent",
                    code=403, status="PERMISSION_DENIED",
                )
            return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

        fake.generate_hook = reject_403
        assert llm.classify_text(_LONG_SYSTEM, "concurrent-403") == {"activity": "idle"}
    finally:
        release_auth.set()
        llm._wait_prompt_caches()

    # Locked check after _warm_cache_auth must abort before calling caches.create.
    assert len(fake.creates) == 1
    assert len(fake.deletes) == 0


def test_update_429_does_not_bump_max_until_and_resumes_after_5m(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    entry = next(iter(llm._prompt_caches.values()))
    orig_safe, orig_max = entry.live[1], entry.live[2]

    # Trigger renewal at minute 8 (~480s) and fail with explicit 429 rejection.
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"use-{i}") == {"activity": "idle"}
        clock.advance(2)
    fake.update_hook = lambda **_: (_ for _ in ()).throw(
        _APIError("429 RESOURCE_EXHAUSTED", code=429, status="RESOURCE_EXHAUSTED"),
    )
    clock.advance(20)
    t_429 = clock()
    assert llm.classify_text(_LONG_SYSTEM, "trigger-429") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert entry.live[1] == pytest.approx(orig_safe)
    assert entry.live[2] == pytest.approx(orig_max)
    assert entry.ambiguous_update is None

    # Literal +290s past the 429 (past original expiry, still inside 5m cooldown): stays paused.
    clock.advance(t_429 + 290 - clock())
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"cd-{i}") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content is None
        clock.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1

    # Literal +310s past the 429 (past 5m cooldown, well before 30m): creation resumes cleanly.
    fake.update_hook = None
    clock.advance(t_429 + 310 - clock())
    _warm_cache(clock, use_once=True)
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


def test_ambiguous_update_timeout_recovers_via_readonly_get(env, monkeypatch):
    fake, clock = env
    wall = _Clock(1_800_000_120.0)  # +120s host wall-clock skew
    monkeypatch.setattr(llm.time, "time", wall)
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    full_ttl = llm._CACHE_DEFAULT_TTL_S
    margin = llm._CACHE_MARGIN_S
    stamps: dict[str, object] = {}

    def create_with_ts(*, model, config):
        server_now = datetime.fromtimestamp(wall() - 120.0, tz=UTC)
        stamps["server_create"] = server_now
        fake.creates.append((model, config))
        return SimpleNamespace(
            name=f"projects/test/locations/global/cachedContents/{len(fake.creates)}",
            create_time=server_now,
            expire_time=server_now + timedelta(seconds=initial_ttl),
        )

    fake.create_hook = create_with_ts
    _warm_cache(clock, cached_reads=0)
    entry = next(iter(llm._prompt_caches.values()))
    orig_safe_until = entry.live[1]

    clock.advance(initial_ttl - margin - 20)
    wall.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"use-{i}") == {"activity": "idle"}
        clock.advance(2)
        wall.advance(2)

    fake.update_hook = lambda **_: (_ for _ in ()).throw(TimeoutError("update timed out"))
    clock.advance(20)
    wall.advance(20)
    t_timeout = clock()
    server_at_update = datetime.fromtimestamp(wall() - 120.0, tz=UTC)
    assert llm.classify_text(_LONG_SYSTEM, "trigger-timeout") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert entry.live[1] == pytest.approx(orig_safe_until)
    assert entry.live[2] == pytest.approx(t_timeout + full_ttl)
    assert entry.ambiguous_update is not None

    # Outcome (a): inconclusive caches.get error keeps conservative hold (no update/create).
    fake.get_hook = lambda **_: (_ for _ in ()).throw(TimeoutError("get timed out"))
    clock.advance(llm._CACHE_RETRY_TEMP_S + 10)
    wall.advance(llm._CACHE_RETRY_TEMP_S + 10)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"probe-err-{i}") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content is None
        clock.advance(1)
        wall.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.gets) == 1 and len(fake.update_attempts) == 1 and len(fake.creates) == 1
    assert entry.ambiguous_update is not None

    # Outcome (b): caches.get confirms renewal applied *after* client timeout (client timed
    # out at t_timeout, Gemini applied renewal +5s later -> delta shifts both safe_until and
    # orig_max_until by exact server delta, covering the full confirmed lifetime with 0 dups).
    server_create_exp = stamps["server_create"] + timedelta(seconds=initial_ttl)
    server_applied_at = server_at_update + timedelta(seconds=5)
    server_new_exp = server_applied_at + timedelta(seconds=full_ttl)
    expected_delta = (server_new_exp - server_create_exp).total_seconds()
    orig_max_until = entry.ambiguous_update
    fake.get_hook = lambda *, name: SimpleNamespace(
        name=name,
        create_time=stamps["server_create"],
        update_time=server_applied_at,
        expire_time=server_new_exp,
    )
    clock.advance(llm._CACHE_RETRY_TEMP_S + 10)
    wall.advance(llm._CACHE_RETRY_TEMP_S + 10)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"probe-ok-{i}") == {"activity": "idle"}
        clock.advance(1)
        wall.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.gets) == 2 and len(fake.update_attempts) == 1 and len(fake.creates) == 1
    assert entry.ambiguous_update is None
    assert entry.live[1] == pytest.approx(orig_safe_until + expected_delta)
    assert entry.live[2] == pytest.approx(orig_max_until + expected_delta)
    assert llm.classify_text(_LONG_SYSTEM, "cached-again") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")

    # Outcome (c): caches.get returns 404 -> confirms dead & recreates at short 10m initial TTL.
    llm._clear_prompt_caches()
    fake.creates.clear()
    fake.update_attempts.clear()
    fake.gets.clear()
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    wall.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"c2-use-{i}") == {"activity": "idle"}
        clock.advance(2)
        wall.advance(2)
    clock.advance(20)
    wall.advance(20)
    assert llm.classify_text(_LONG_SYSTEM, "c2-timeout") == {"activity": "idle"}
    llm._wait_prompt_caches()

    fake.get_hook = lambda **_: (_ for _ in ()).throw(_APIError("NOT_FOUND", code=404))
    clock.advance(llm._CACHE_RETRY_TEMP_S + 10)
    wall.advance(llm._CACHE_RETRY_TEMP_S + 10)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"probe-404-{i}") == {"activity": "idle"}
        clock.advance(1)
        wall.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.gets) == 1 and len(fake.update_attempts) == 1 and len(fake.creates) == 2
    assert fake.creates[1][1].ttl == f"{initial_ttl}s"  # short 10m initial TTL, not 30m!


def test_probe_missing_expire_time_holds_conservatively(env, monkeypatch):
    fake, clock = env
    wall = _Clock(1_800_000_000.0)
    monkeypatch.setattr(llm.time, "time", wall)
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S

    def create_with_ts(*, model, config):
        server_now = datetime.fromtimestamp(wall(), tz=UTC)
        fake.creates.append((model, config))
        return SimpleNamespace(
            name="projects/test/locations/global/cachedContents/1",
            create_time=server_now,
            expire_time=server_now + timedelta(seconds=initial_ttl),
        )

    fake.create_hook = create_with_ts
    _warm_cache(clock, cached_reads=0)
    entry = next(iter(llm._prompt_caches.values()))
    assert entry.server_expire is not None
    orig_safe = entry.live[1]

    clock.advance(initial_ttl - margin - 20)
    wall.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"u-{i}") == {"activity": "idle"}
        clock.advance(2)
        wall.advance(2)
    fake.update_hook = lambda **_: (_ for _ in ()).throw(TimeoutError("update timed out"))
    clock.advance(20)
    wall.advance(20)
    assert llm.classify_text(_LONG_SYSTEM, "t-out") == {"activity": "idle"}
    llm._wait_prompt_caches()

    # Name-only caches.get() response (missing expire_time): cannot confirm extension ->
    # keeps conservative hold, does NOT advance safe_until or clear ambiguous_update.
    fake.get_hook = lambda *, name: SimpleNamespace(name=name)
    clock.advance(llm._CACHE_RETRY_TEMP_S + 10)
    wall.advance(llm._CACHE_RETRY_TEMP_S + 10)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"p-{i}") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content is None
        clock.advance(1)
        wall.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.gets) == 1
    assert entry.live[1] == pytest.approx(orig_safe)
    assert entry.ambiguous_update is not None


def test_cache_now_uses_boottime_and_stays_aligned_across_host_suspend(monkeypatch):
    # Verify _cache_now() uses CLOCK_BOOTTIME when available and falls back to monotonic().
    boottime_calls = []
    monkeypatch.setattr(llm, "_BOOTTIME", 7)
    monkeypatch.setattr(
        llm.time, "clock_gettime", lambda cid: (boottime_calls.append(cid), 42.5)[1],
    )
    assert llm._cache_now() == 42.5
    assert boottime_calls == [7]

    monkeypatch.setattr(llm, "_BOOTTIME", None)
    monkeypatch.setattr(llm.time, "monotonic", lambda: 99.25)
    assert llm._cache_now() == 99.25

    # Simulate a 60s host suspend: monotonic() freezes while CLOCK_BOOTTIME & Gemini advance 60s.
    llm._clear_prompt_caches()
    llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")
    monkeypatch.delenv("TMUXRC_LLM_CACHE", raising=False)
    monkeypatch.delenv("TMUXRC_LLM_CACHE_TTL_S", raising=False)
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    for var in ("TMUXRC_LLM_API", "TMUXRC_LLM_BASE_URL", "TMUXRC_LLM_MODEL", "TMUXRC_LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    boottime = _Clock(1000.0)
    monotonic_clock = _Clock(500.0)
    server_wall = _Clock(1_800_000_000.0)
    monkeypatch.setattr(llm, "_BOOTTIME", 7)
    monkeypatch.setattr(llm.time, "clock_gettime", lambda _cid: boottime())
    monkeypatch.setattr(llm.time, "monotonic", monotonic_clock)
    fake = _FakeGemini()
    monkeypatch.setattr(llm, "_client", lambda: fake)
    monkeypatch.setattr(llm, "_totals", dict.fromkeys(llm._totals, 0))
    monkeypatch.setattr(llm._metrics, "info", lambda *_a: None)
    monkeypatch.setattr(llm, "_emit", lambda *_a, **_k: None)

    initial_ttl = llm._CACHE_INITIAL_TTL_S
    full_ttl = llm._CACHE_DEFAULT_TTL_S
    margin = llm._CACHE_MARGIN_S
    stamps: dict[str, object] = {}

    def create_with_ts(*, model, config):
        now_srv = datetime.fromtimestamp(server_wall(), tz=UTC)
        stamps["create_exp"] = now_srv + timedelta(seconds=initial_ttl)
        fake.creates.append((model, config))
        return SimpleNamespace(
            name="projects/test/locations/global/cachedContents/1",
            create_time=now_srv,
            expire_time=stamps["create_exp"],
        )

    fake.create_hook = create_with_ts
    try:
        for i in range(llm._CACHE_MIN_HITS):
            assert llm.classify_text(_LONG_SYSTEM, f"s-{i}") == {"activity": "idle"}
            if i < llm._CACHE_MIN_HITS - 1:
                boottime.advance(1)
                monotonic_clock.advance(1)
                server_wall.advance(1)
        llm._wait_prompt_caches()
        entry = next(iter(llm._prompt_caches.values()))
        orig_safe, orig_max = entry.live[1], entry.live[2]

        # Active reads, then ambiguous update timeout.
        step = initial_ttl - margin - 20
        boottime.advance(step)
        monotonic_clock.advance(step)
        server_wall.advance(step)
        for i in range(llm._CACHE_MIN_HITS):
            assert llm.classify_text(_LONG_SYSTEM, f"u-{i}") == {"activity": "idle"}
            boottime.advance(2)
            monotonic_clock.advance(2)
            server_wall.advance(2)
        fake.update_hook = lambda **_: (_ for _ in ()).throw(TimeoutError("update timed out"))
        boottime.advance(20)
        monotonic_clock.advance(20)
        server_wall.advance(20)
        server_at_update = datetime.fromtimestamp(server_wall(), tz=UTC)
        assert llm.classify_text(_LONG_SYSTEM, "t-out") == {"activity": "idle"}
        llm._wait_prompt_caches()

        # 60s host suspend: monotonic_clock freezes while boottime & server_wall advance 60s!
        boottime.advance(60)
        server_wall.advance(60)
        # Advance past 5m cooldown (boottime & server_wall advance; monotonic stays 60s behind).
        boottime.advance(llm._CACHE_RETRY_TEMP_S)
        monotonic_clock.advance(llm._CACHE_RETRY_TEMP_S)
        server_wall.advance(llm._CACHE_RETRY_TEMP_S)

        new_exp = server_at_update + timedelta(seconds=full_ttl)
        expected_delta = (new_exp - stamps["create_exp"]).total_seconds()
        fake.get_hook = lambda *, name: SimpleNamespace(
            name=name, update_time=server_at_update, expire_time=new_exp,
        )
        for i in range(llm._CACHE_MIN_HITS):
            assert llm.classify_text(_LONG_SYSTEM, f"probe-{i}") == {"activity": "idle"}
            if i < llm._CACHE_MIN_HITS - 1:
                boottime.advance(1)
                monotonic_clock.advance(1)
                server_wall.advance(1)
        llm._wait_prompt_caches()
        assert entry.live[1] == pytest.approx(orig_safe + expected_delta)
        assert entry.live[2] == pytest.approx(orig_max + expected_delta)
        # Right before server's exact expiry: still cached; right after: stops cleanly!
        rem = new_exp.timestamp() - server_wall()
        boottime.advance(rem - 1.0)
        server_wall.advance(rem - 1.0)
        assert llm.classify_text(_LONG_SYSTEM, "before-exp") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")
        boottime.advance(2.0)
        server_wall.advance(2.0)
        assert llm.classify_text(_LONG_SYSTEM, "after-exp") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content is None
    finally:
        llm._wait_prompt_caches()
        llm._clear_prompt_caches()
        llm._backoff.update(delay=0.0, until=0.0, armed=0.0, reason="")


@pytest.mark.parametrize("probe_exc", [
    _APIError("UNAVAILABLE", code=503),
    _APIError("403 PERMISSION_DENIED on cachedContents.get", code=403, status="PERMISSION_DENIED"),
])
def test_failed_probe_never_blocks_new_cache_creation_after_max_until(env, probe_exc):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    full_ttl = llm._CACHE_DEFAULT_TTL_S
    margin = llm._CACHE_MARGIN_S

    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"u-{i}") == {"activity": "idle"}
        clock.advance(2)
    fake.update_hook = lambda **_: (_ for _ in ()).throw(TimeoutError("update timed out"))
    clock.advance(20)
    t_timeout = clock()
    assert llm.classify_text(_LONG_SYSTEM, "t-out") == {"activity": "idle"}
    llm._wait_prompt_caches()

    # Trigger a failing caches.get() just 1 minute before max_until (t_timeout + full_ttl).
    fake.get_hook = lambda **_: (_ for _ in ()).throw(probe_exc)
    clock.advance(t_timeout + full_ttl - 60 - clock())
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"late-probe-{i}") == {"activity": "idle"}
        clock.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.gets) == 1 and len(fake.creates) == 1

    # Right after max_until (+65s): failed probe must NOT block buying a fresh cache!
    fake.update_hook = None
    fake.get_hook = None
    clock.advance(65)
    assert llm.classify_text(_LONG_SYSTEM, "after-max-until") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 2
    assert llm.classify_text(_LONG_SYSTEM, "fresh-hit") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


def test_update_501_keeps_live_cache_and_pauses_renewal_for_1h(env, caplog):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"use-{i}") == {"activity": "idle"}
        clock.advance(2)

    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("UNIMPLEMENTED", code=501))
    clock.advance(20)
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        assert llm.classify_text(_LONG_SYSTEM, "p-upd-501") == {"activity": "idle"}
        llm._wait_prompt_caches()
    assert len(fake.update_attempts) == 1
    assert len(fake.creates) == 1  # must NOT fall through to caches.create on 501
    assert not llm.backing_off()
    assert "pausing renewal (keeping live cache until expiry)" in caplog.text
    assert "falling back uncached" not in caplog.text

    # Before expiry, existing live cache still serves reads without retrying renewal.
    clock.advance(5)
    assert llm.classify_text(_LONG_SYSTEM, "p-still-live-501") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")
    assert len(fake.update_attempts) == 1 and len(fake.creates) == 1

    # Just before 1h after the 501 (literal +3550s elapsed): still paused.
    clock.advance(3545)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"cd-{i}") == {"activity": "idle"}
        clock.advance(1)
    llm._wait_prompt_caches()
    assert fake.generates[-1]["config"].cached_content is None
    assert len(fake.creates) == 1

    # Past 1h after the 501 (literal +3610s elapsed): cache creation resumes cleanly.
    fake.update_hook = None
    clock.advance(57)
    _warm_cache(clock, use_once=True)
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


def test_server_expire_time_drives_cache_expiry_on_create_and_update(env, monkeypatch):
    fake, clock = env
    # Host wall clock skewed +120s fast relative to the server's clock.
    wall = _Clock(1_800_000_120.0)
    monkeypatch.setattr(llm.time, "time", wall)
    stamps: dict[str, object] = {}

    def create_with_expire(*, model, config):
        stamps["create_send"] = clock()
        server_now = datetime.fromtimestamp(wall() - 120.0, tz=UTC)
        stamps["server_create"] = server_now
        clock.advance(5)
        wall.advance(5)
        stamps["create_recv"] = clock()
        fake.creates.append((model, config))
        return SimpleNamespace(
            name="projects/test/locations/global/cachedContents/1",
            create_time=server_now,
            expire_time=server_now + timedelta(seconds=400),
        )

    def update_with_expire(*, name, config):
        stamps["update_send"] = clock()
        server_now = datetime.fromtimestamp(wall() - 120.0, tz=UTC)
        clock.advance(3)
        wall.advance(3)
        stamps["update_recv"] = clock()
        fake.updates.append((name, config))
        return SimpleNamespace(
            name=name,
            create_time=stamps["server_create"],
            update_time=server_now,
            expire_time=server_now + timedelta(seconds=1200),
        )

    fake.create_hook = create_with_expire
    fake.update_hook = update_with_expire
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"warm-{i}") == {"activity": "idle"}
        if i < llm._CACHE_MIN_HITS - 1:
            clock.advance(1)
            wall.advance(1)
    llm._wait_prompt_caches()
    entry = next(iter(llm._prompt_caches.values()))
    assert entry.live[1] == pytest.approx(stamps["create_send"] + 400.0)
    assert entry.live[2] == pytest.approx(stamps["create_recv"] + 400.0)

    # Drive 3 cached reads inside the renewal recency window, then enter refresh margin.
    clock.advance(270)
    wall.advance(270)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"use-{i}") == {"activity": "idle"}
        clock.advance(1)
        wall.advance(1)
    clock.advance(20)
    wall.advance(20)
    assert llm.classify_text(_LONG_SYSTEM, "p-renew") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.updates) == 1
    assert entry.live[1] == pytest.approx(stamps["update_send"] + 1200.0)
    assert entry.live[2] == pytest.approx(stamps["update_recv"] + 1200.0)


def test_expiry_handles_reply_delay_and_slow_cred_refresh(env, monkeypatch):
    fake, clock = env
    wall = _Clock(1_800_000_120.0)  # +120s host wall-clock skew
    monkeypatch.setattr(llm.time, "time", wall)
    monkeypatch.setenv("TMUXRC_LLM_CACHE_TTL_S", "60")

    # Case 1: 25s reply delay AFTER Gemini creates a 60s cache (server expires at t0+60s).
    def create_with_reply_delay(*, model, config):
        server_now = datetime.fromtimestamp(wall() - 120.0, tz=UTC)
        exp = server_now + timedelta(seconds=60)
        clock.advance(25)
        wall.advance(25)
        fake.creates.append((model, config))
        return SimpleNamespace(
            name=f"projects/test/locations/global/cachedContents/{len(fake.creates)}",
            create_time=server_now,
            expire_time=exp,
        )

    fake.create_hook = create_with_reply_delay
    t0 = clock() + 2  # 3rd hit happens after two 1s advances
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"c1-{i}") == {"activity": "idle"}
        if i < llm._CACHE_MIN_HITS - 1:
            clock.advance(1)
            wall.advance(1)
    llm._wait_prompt_caches()

    # Reads use the cache up to t0+59s (safe_until = t0+60s).
    clock.advance(t0 + 59.0 - clock())
    assert llm.classify_text(_LONG_SYSTEM, "at-59s") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")

    # At t0+60.5s (past safe_until), reads run uncached; 3+ reads in [61..80s] must NOT
    # buy a duplicate replacement before max_until (t0+85s).
    clock.advance(1.5)
    assert llm.classify_text(_LONG_SYSTEM, "at-60.5s") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content is None
    for s in (61.0, 70.0, 80.0):
        clock.advance(t0 + s - clock())
        assert llm.classify_text(_LONG_SYSTEM, f"at-{s}s") == {"activity": "idle"}
        assert fake.generates[-1]["config"].cached_content is None
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1

    # Past max_until (t0+86s): old cache guaranteed expired -> replacement allowed.
    clock.advance(t0 + 86.0 - clock())
    assert llm.classify_text(_LONG_SYSTEM, "at-86s") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 2

    # Case 2: 70s credential refresh in _api_client._access_token() BEFORE caches.create()
    # on a 60s cache -> full 60s usable through t+129s, stops at t+130.5s, 0 duplicate creates.
    llm._clear_prompt_caches()
    fake.creates.clear()
    auth_calls = []

    def slow_access_token():
        auth_calls.append(1)
        clock.advance(70)
        wall.advance(70)
        return "example-token"

    fake._api_client = SimpleNamespace(
        vertexai=True, api_key=None, _access_token=slow_access_token,
    )

    def create_after_auth(*, model, config):
        server_now = datetime.fromtimestamp(wall() - 120.0, tz=UTC)
        fake.creates.append((model, config))
        return SimpleNamespace(
            name="projects/test/locations/global/cachedContents/1",
            create_time=server_now,
            expire_time=server_now + timedelta(seconds=60),
        )

    fake.create_hook = create_after_auth
    t_auth_start = clock() + 2
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"c2-{i}") == {"activity": "idle"}
        if i < llm._CACHE_MIN_HITS - 1:
            clock.advance(1)
            wall.advance(1)
    llm._wait_prompt_caches()
    assert len(auth_calls) == 1
    assert len(fake.creates) == 1

    # Stays live right through t_auth_start + 129s (70s refresh + 59s cache lifetime)
    # with zero early expiry or duplicate creates.
    clock.advance(t_auth_start + 129.0 - clock())
    assert llm.classify_text(_LONG_SYSTEM, "at-129s") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/1")
    assert len(fake.creates) == 1

    # Stops using the expired cache at t_auth_start + 130.5s (70s refresh + 60.5s).
    clock.advance(1.5)
    assert llm.classify_text(_LONG_SYSTEM, "at-130.5s") == {"activity": "idle"}
    assert fake.generates[-1]["config"].cached_content is None
    llm._wait_prompt_caches()


def test_note_cache_failure_logs_effective_remaining_pause(env, caplog):
    _, clock = env
    entry = llm._CacheEntry()
    entry.retry_after = clock() + llm._CACHE_RETRY_PERM_S
    clock.advance(100)
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        llm._note_cache_failure(entry, _APIError("UNAVAILABLE", code=503), "create")
    assert "3500s" in caplog.text


def test_update_404_recreates_and_update_503_cools_down_without_backoff(env):
    fake, clock = env
    initial_ttl = llm._CACHE_INITIAL_TTL_S
    margin = llm._CACHE_MARGIN_S
    _warm_cache(clock, cached_reads=0)
    clock.advance(initial_ttl - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"use-c1-{i}") == {"activity": "idle"}
        clock.advance(2)

    # 404 on background update -> falls through to caches.create at full TTL seamlessly.
    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("NOT_FOUND", code=404))
    clock.advance(20)
    assert llm.classify_text(_LONG_SYSTEM, "p-upd-404") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.update_attempts) == 1
    assert len(fake.creates) == 2
    assert fake.creates[1][1].ttl == f"{llm._CACHE_DEFAULT_TTL_S}s"

    # Drive 3 cached reads on the new cache inside the renewal recency window.
    clock.advance(llm._CACHE_DEFAULT_TTL_S - margin - 20)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"use-c2-{i}") == {"activity": "idle"}
        clock.advance(2)
    # 503 on background update -> transient cooldown, keeps existing cache live, no recreate.
    fake.update_hook = lambda **_: (_ for _ in ()).throw(_APIError("UNAVAILABLE", code=503))
    clock.advance(20)
    assert llm.classify_text(_LONG_SYSTEM, "p-upd-503") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.update_attempts) == 2
    assert len(fake.creates) == 2
    assert not llm.backing_off()

    # Subsequent read before expiry keeps serving cachedContents/2 and does NOT retry update.
    clock.advance(5)
    assert llm.classify_text(_LONG_SYSTEM, "p-still-live") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")
    assert len(fake.update_attempts) == 2 and len(fake.creates) == 2


def test_404_on_established_cache_evicts_retries_uncached_and_rebuilds(env):
    fake, clock = env
    _warm_cache(clock, use_once=True)  # cache has served >= 1 successful call
    assert len(fake.creates) == 1

    raised = []

    def fail_once_on_cached(**kwargs):
        if kwargs["config"].cached_content and not raised:
            raised.append(kwargs["config"].cached_content)
            raise _APIError("CachedContent not found", code=404, status="NOT_FOUND")
        return SimpleNamespace(text='{"activity": "working"}', usage_metadata=None)

    fake.generate_hook = fail_once_on_cached
    assert llm.classify_text(_LONG_SYSTEM, "p-404") == {"activity": "working"}
    assert len(raised) == 1 and not llm.backing_off()
    assert fake.generates[-1]["config"].cached_content is None
    assert fake.generates[-1]["config"].system_instruction == _LONG_SYSTEM

    # Established cache gets 0 cooldown -> next call triggers immediate rebuild.
    assert llm.classify_text(_LONG_SYSTEM, "p-rebuild") == {"activity": "working"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 2
    assert llm.classify_text(_LONG_SYSTEM, "p-reused") == {"activity": "working"}
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


@pytest.mark.parametrize("exc", [
    _APIError("CachedContent not found", code=404, status="NOT_FOUND"),
    _APIError("INVALID_ARGUMENT: CachedContent has expired", code=400),
])
def test_fresh_unused_cache_rejected_triggers_cooldown_to_prevent_loop(env, exc):
    fake, clock = env
    _warm_cache(clock, use_once=False)  # cache created, NEVER successfully used yet
    assert len(fake.creates) == 1

    def fail_cached(**kwargs):
        if kwargs["config"].cached_content:
            raise exc
        return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

    fake.generate_hook = fail_cached
    assert llm.classify_text(_LONG_SYSTEM, "first-use") == {"activity": "idle"}
    assert not llm.backing_off()
    assert fake.generates[-1]["config"].cached_content is None

    # Must NOT immediately recreate while in 300s cooldown (breaks create->404->create loop).
    clock.advance(60)
    assert llm.classify_text(_LONG_SYSTEM, "during-cooldown") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1

    # After cooldown expires, rebuild resumes.
    fake.generate_hook = None
    clock.advance(llm._CACHE_RETRY_TEMP_S)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"after-cd-{i}") == {"activity": "idle"}
        clock.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.creates) == 2


def test_400_expired_on_established_cache_rebuilds_without_cooldown(env):
    fake, clock = env
    _warm_cache(clock, use_once=True)

    expired_once = []

    def expire_once(**kwargs):
        if kwargs["config"].cached_content and not expired_once:
            expired_once.append(1)
            raise _APIError("INVALID_ARGUMENT: CachedContent has expired", code=400)
        return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

    fake.generate_hook = expire_once
    assert llm.classify_text(_LONG_SYSTEM, "p-exp") == {"activity": "idle"}
    assert len(expired_once) == 1 and not llm.backing_off()

    assert llm.classify_text(_LONG_SYSTEM, "p-rebuild") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 2


def test_404_eviction_does_not_clobber_newer_cache(env):
    _, clock = env
    _warm_cache(clock)
    entry = next(iter(llm._prompt_caches.values()))
    old_name = entry.live[0]

    entry.live = ("projects/test-project/locations/global/cachedContents/99", 9999.0, 9999.0)
    llm._evict_cache(entry, old_name)
    assert entry.live[0].endswith("/cachedContents/99")


@pytest.mark.parametrize("exc", [
    _APIError("INVALID_ARGUMENT: cached content not supported", code=400),
    _APIError(
        "403 PERMISSION_DENIED: aiplatform.cachedContents.use denied on cachedContent",
        code=403, status="PERMISSION_DENIED",
    ),
])
def test_permanent_cache_400_and_403_retry_uncached_and_cool_down(env, exc):
    fake, clock = env
    _warm_cache(clock)

    def reject_cached(**kwargs):
        if kwargs["config"].cached_content:
            raise exc
        return SimpleNamespace(text='{"activity": "idle"}', usage_metadata=None)

    fake.generate_hook = reject_cached
    assert llm.classify_text(_LONG_SYSTEM, "p-rej") == {"activity": "idle"}
    assert not llm.backing_off()
    assert fake.generates[-1]["config"].cached_content is None

    # Past 5m transient window (still inside 1h permanent cooldown): >3 hits stay paused.
    clock.advance(llm._CACHE_RETRY_TEMP_S + 60)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"p-cd-{i}") == {"activity": "idle"}
        clock.advance(1)
    llm._wait_prompt_caches()
    assert len(fake.creates) == 1

    # Past 1h permanent cooldown: cache creation resumes cleanly.
    fake.generate_hook = None
    clock.advance(llm._CACHE_RETRY_PERM_S)
    _warm_cache(clock, use_once=True)
    assert len(fake.creates) == 2
    assert fake.generates[-1]["config"].cached_content.endswith("/cachedContents/2")


def test_unrelated_403_and_429_are_not_retried_and_keep_cache(env):
    fake, clock = env
    _warm_cache(clock)
    entry = next(iter(llm._prompt_caches.values()))
    live_before = entry.live

    # Unrelated generation 403 must NOT retry or evict cache.
    fake.generate_hook = lambda **_: (_ for _ in ()).throw(
        _APIError("403 PERMISSION_DENIED: aiplatform.endpoints.predict",
                  code=403, status="PERMISSION_DENIED"),
    )
    gen_before = len(fake.generates)
    assert llm.classify_text(_LONG_SYSTEM, "p-403") is None
    assert len(fake.generates) == gen_before + 1
    assert entry.live == live_before
    assert not llm.backing_off()

    # 429 must NOT retry, keeps cache, and arms _backoff.
    fake.generate_hook = lambda **_: (_ for _ in ()).throw(
        _APIError("429 RESOURCE_EXHAUSTED", code=429, status="RESOURCE_EXHAUSTED"),
    )
    assert llm.classify_text(_LONG_SYSTEM, "p-429") is None
    assert len(fake.generates) == gen_before + 2
    assert entry.live == live_before
    assert llm.backing_off()


@pytest.mark.parametrize(("exc", "cooldown"), [
    (_APIError("INVALID_ARGUMENT: content too small", code=400), 3600),
    (TimeoutError("cache create timed out"), 600),
    (_APIError("429 RESOURCE_EXHAUSTED", code=429, status="RESOURCE_EXHAUSTED"), 300),
])
def test_create_failure_cools_down_without_arming_backoff(env, exc, cooldown):
    fake, clock = env
    attempts = []

    def fail_create(**_):
        attempts.append(1)
        raise exc

    fake.create_hook = fail_create
    _warm_cache(clock, use_once=False)
    assert len(attempts) == 1 and not llm.backing_off()

    # Just before cooldown ends (exceeding the 3-hit gate): still paused, parses succeed inline.
    clock.advance(cooldown - 10)
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.classify_text(_LONG_SYSTEM, f"p-cd-{i}") == {"activity": "idle"}
        clock.advance(1)
    llm._wait_prompt_caches()
    assert len(attempts) == 1

    # After cooldown expires: cache creation resumes cleanly once hit gate is met.
    fake.create_hook = None
    clock.advance(20)
    _warm_cache(clock, use_once=True)
    assert len(fake.creates) == 1
    assert fake.generates[-1]["config"].cached_content is not None


def test_invalid_ttl_env_warns_once_and_falls_back_cleanly(env, monkeypatch, caplog):
    monkeypatch.setenv("TMUXRC_LLM_CACHE_TTL_S", "30m")
    with caplog.at_level(logging.WARNING, logger="openbus.llm"):
        assert llm._cache_ttl_s() == llm._CACHE_DEFAULT_TTL_S
        assert llm._cache_ttl_s() == llm._CACHE_DEFAULT_TTL_S
    warnings = [r for r in caplog.records if "TMUXRC_LLM_CACHE_TTL_S" in r.message]
    assert len(warnings) == 1

    monkeypatch.setenv("TMUXRC_LLM_CACHE_TTL_S", "")
    assert llm._cache_ttl_s() == llm._CACHE_DEFAULT_TTL_S
    monkeypatch.setenv("TMUXRC_LLM_CACHE_TTL_S", "15")
    assert llm._cache_ttl_s() == 60


def test_small_prompts_opt_out_and_long_one_sentence_skip_cache(env, monkeypatch):
    fake, _ = env
    for _ in range(5):
        assert llm.classify_text("short system prompt", "pane") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 0

    for val in ("0", "false", "OFF", "no"):
        monkeypatch.setenv("TMUXRC_LLM_CACHE", val)
        for _ in range(4):
            assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
    llm._wait_prompt_caches()
    assert len(fake.creates) == 0

    # Repeated long (>16k-char) one_sentence() summaries must NEVER enter cache.
    monkeypatch.delenv("TMUXRC_LLM_CACHE", raising=False)
    for _ in range(4):
        assert llm.one_sentence(_LONG_SYSTEM) == '{"activity": "idle"}'
    llm._wait_prompt_caches()
    assert len(fake.creates) == 0
    for call in fake.generates[-4:]:
        assert call["contents"][0].startswith(_LONG_SYSTEM[:80])
        assert call["config"].system_instruction is None
        assert call["config"].cached_content is None


def test_client_without_caches_attribute_falls_back_silently(env, monkeypatch):
    fake, clock = env
    monkeypatch.setattr(llm, "_client", lambda: SimpleNamespace(models=fake.models))
    _warm_cache(clock, use_once=False)
    assert len(fake.creates) == 0 and not llm.backing_off()


def test_ask_uses_cache_and_billing_discounts_cached_tokens(env, monkeypatch):
    fake, clock = env
    emitted, metrics_lines = [], []
    monkeypatch.setattr(llm._metrics, "info", lambda line: metrics_lines.append(json.loads(line)))
    monkeypatch.setattr(llm, "_emit", lambda *a, **k: emitted.append((a, k)))

    _warm_cache(clock, use_once=True)  # 3 uncached + 1 cached
    assert fake.generates[3]["config"].cached_content is not None

    in_rate, out_rate = llm.rates(None)
    uncached_cost = (10_500 / 1e6) * in_rate + (100 / 1e6) * out_rate
    cached_cost = ((500 + 10_000 * 0.1) / 1e6) * in_rate + (100 / 1e6) * out_rate
    assert metrics_lines[0]["cached"] == 0
    assert metrics_lines[0]["cost"] == pytest.approx(round(uncached_cost, 6))
    assert metrics_lines[3]["cached"] == 10_000
    assert metrics_lines[3]["cost"] == pytest.approx(round(cached_cost, 6))
    assert llm.usage_totals()["parser_cost"] == pytest.approx(3 * uncached_cost + cached_cost)
    assert emitted[3][0][3][1] == 10_000

    # ask() on QUALITY creates its own cache under QUALITY and bills at QUALITY's rates.
    for i in range(llm._CACHE_MIN_HITS):
        assert llm.ask(_LONG_SYSTEM, f"q-{i}", kind="compare", model=llm.QUALITY) == {
            "activity": "idle",
        }
        clock.advance(1)
    llm._wait_prompt_caches()
    assert llm.ask(_LONG_SYSTEM, "q-hit", kind="compare", model=llm.QUALITY) == {
        "activity": "idle",
    }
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
    for _ in range(4):
        assert llm.classify_text(_LONG_SYSTEM, "pane") == {"activity": "idle"}
    assert not llm._prompt_caches
