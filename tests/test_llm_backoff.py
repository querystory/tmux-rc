"""The shared failure backoff. A failed parse leaves the pane's screen unread so the
watcher retries it (openbus/watcher.py) — which is what lets a stuck card recover, but
also means a sustained outage would retry every pane every tick. The backoff is the
brake; without it a 27-pane server on a 1.5s tick attempts ~18 calls a second."""


import threading
import time
import types

import pytest

import openbus.llm as L


def _reset():
    L._backoff.update(delay=0.0, until=0.0)
    L.last_error["msg"] = None


@pytest.fixture(autouse=True)
def _no_brake_left_over():
    _reset()
    yield
    _reset()


def _answer_with(monkeypatch, generate=lambda **_k: types.SimpleNamespace(
        text="{}", usage_metadata=None)):
    """A client whose calls run `generate`; an empty, unbilled success by default."""
    monkeypatch.setattr(L, "_client", lambda: types.SimpleNamespace(
        models=types.SimpleNamespace(generate_content=generate)))
    monkeypatch.setattr(L, "_record", lambda *args: None)
    monkeypatch.setattr(L, "_emit", lambda *a, **k: None)


def _raise(exc_type_name: str, msg: str):
    exc = type(exc_type_name, (Exception,), {})(msg)
    L._handle_llm_error(exc)


def test_service_health_failures_arm_the_backoff():
    """429 always did. Auth and timeouts did not, and they are the ones that persist:
    expired auth needs a human, and a dead endpoint is not revived by asking again in
    1.5s. Retrying those every tick, for every pane, is the storm Copilot flagged."""
    for name, msg in (
        ("RefreshError", "Reauthentication is needed"),
        ("TimeoutError", "deadline timeout exceeded"),
        ("ClientError", "429 RESOURCE_EXHAUSTED"),
        ("ClientError", "RESOURCE_EXHAUSTED"),
    ):
        _reset()
        _raise(name, msg)
        assert L.backing_off(), f"{name} must arm the backoff"
        assert 0 < L._backoff_remaining() <= 15.0


def test_a_per_pane_content_failure_does_not_pause_every_other_pane():
    """The backoff is SHARED, so arming it is a claim about the service, not about one
    screen. Malformed JSON is the opposite: a property of one pane's content and the
    completion it provoked. Arming on it let a single odd screen stop classification for
    every other pane for up to two minutes — and under this PR the refusals handed to
    those panes are themselves failed parses, so they spin unread until the window ends.
    That pane's own retry is bounded per-pane in the watcher (PARSE_RETRIES) instead."""
    _raise("JSONDecodeError", "Expecting value")
    assert not L.backing_off(), "one pane's junk must not pause the other 26"


def test_backoff_doubles_to_a_cap_then_a_success_clears_it():
    seen = []
    for _ in range(6):
        _raise("TimeoutError", "timeout")
        seen.append(L._backoff["delay"])
    # Caps, so a long outage settles at one try per 2min.
    assert seen == [15.0, 30.0, 60.0, 120.0, 120.0, 120.0]
    # Any success resets it — recovery must be immediate, not wait out the last window.
    L._backoff.update(delay=0.0, until=0.0)
    assert not L.backing_off()


@pytest.mark.parametrize(("exc", "msg", "reason"), [
    ("TimeoutError", "timeout", "timed out"),
    ("ClientError", "429 RESOURCE_EXHAUSTED", "429"),
    # The skip used to say "rate limited (429)" here too, hiding the one remedy that works:
    # running gcloud.
    ("RefreshError", "Reauthentication is needed", "Google auth expired"),
])
def test_an_armed_backoff_skips_the_call_and_says_why(monkeypatch, exc, msg, reason):
    """The brake only works if the guard actually returns before the network call."""
    _raise(exc, msg)
    monkeypatch.setattr(L, "_client", lambda: pytest.fail("must not call Vertex"))
    assert L.classify_text("system", "text") is None
    assert reason in L.last_error["msg"]


def test_a_burst_of_parallel_failures_doubles_the_delay_once():
    """Panes are read in parallel, so one outage fails every call in flight. Each of
    those started before the first armed the brake, and must not double it again."""
    t0 = time.time()
    for _ in range(8):
        L._handle_llm_error(Exception("429 RESOURCE_EXHAUSTED"), t0)
    assert L._backoff["delay"] == 15.0
    _raise("TimeoutError", "timeout")  # the next attempt, after the window, fails again
    assert L._backoff["delay"] == 30.0


def test_a_hung_call_fails_at_the_overall_deadline(monkeypatch):
    """The HTTP timeout never covered the token refresh or DNS before it; the overall
    deadline does, and its expiry is handled like any Vertex timeout."""
    release = threading.Event()

    def hang(**_kwargs):
        release.wait(5)

    _answer_with(monkeypatch, hang)
    monkeypatch.setattr(L, "_DEADLINE_S", 0.05)
    try:
        started = time.monotonic()
        assert L.classify_text("system", "text") is None
        assert time.monotonic() - started < 2
        assert "timed out" in L.last_error["msg"]
        assert L.backing_off()
    finally:
        release.set()


def test_a_call_in_flight_does_not_lift_a_brake_armed_after_it_started(monkeypatch):
    """Panes are read in parallel: a success that began before another pane's 429 must
    not clear that pane's brake, nor the reason the UI shows for it."""

    def generate(**_kwargs):  # another pane fails meanwhile, as classify_text records it
        L.last_error["msg"] = L._handle_llm_error(Exception("429 RESOURCE_EXHAUSTED"))
        return types.SimpleNamespace(text="{}", usage_metadata=None)

    _answer_with(monkeypatch, generate)
    assert L.classify_text("system", "text") == {}
    assert L.backing_off()
    assert L.last_error["msg"]


def test_a_brake_armed_while_a_call_is_admitted_stays_on(monkeypatch):
    """Copilot: another pane arming between this call's admission check and its start
    stamp made the brake look older than the call, so the call's success lifted it."""
    check, armer = L._backoff_remaining, []

    def remaining():  # another pane fails just after this one passed the check
        wait = check()
        armer.append(threading.Thread(target=L._handle_llm_error,
                                      args=(Exception("429 RESOURCE_EXHAUSTED"),)))
        armer[0].start()
        armer[0].join(0.3)
        return wait

    monkeypatch.setattr(L, "_backoff_remaining", remaining)
    _answer_with(monkeypatch)
    L.classify_text("s", "t")
    armer[0].join(5)
    assert check() > 0, "the call's success lifted a brake armed after it was admitted"


def test_hung_calls_are_capped_not_accumulated(monkeypatch):
    """Each timed-out call leaves its thread running until the hang ends; past the cap a
    call fails fast as a timeout instead of starting yet another thread."""
    release = threading.Event()
    _answer_with(monkeypatch, lambda **_k: release.wait(5))
    monkeypatch.setattr(L, "_DEADLINE_S", 0.01)
    monkeypatch.setattr(L, "_slots", threading.BoundedSemaphore(2))
    started = threading.active_count()
    try:
        for _ in range(4):
            with pytest.raises(TimeoutError):
                L._generate()
        assert threading.active_count() - started == 2
    finally:
        release.set()
        for t in threading.enumerate():
            if t.name == "vertex":
                t.join(5)


def test_lifting_the_brake_waits_for_one_being_armed(monkeypatch):
    """The success path's check-and-reset holds the same lock _arm_backoff does, so a
    failure arming between the check and the reset cannot be erased."""
    _answer_with(monkeypatch)
    done = threading.Event()
    with L._backoff_lock:
        threading.Thread(target=lambda: (L.classify_text("s", "t"), done.set())).start()
        assert not done.wait(0.3), "the reset ran without the lock"
    assert done.wait(5)
