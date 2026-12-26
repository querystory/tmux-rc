"""stall.watch: the log line that says what froze the daemon."""
import asyncio
import gc
import logging
import time
from types import SimpleNamespace

from openbus import stall


def _watched(work, limit=0.2) -> None:
    async def main():
        watching = asyncio.create_task(stall.watch(limit))
        await asyncio.sleep(limit)
        await work()
        await asyncio.sleep(limit * 2)
        watching.cancel()
    asyncio.run(main())


def _said(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == stall.__name__]


def test_a_blocked_loop_is_named_once_it_is_free(caplog, monkeypatch):
    # faulthandler read the stacks without the interpreter lock, and crashed the daemon
    monkeypatch.setattr("faulthandler.dump_traceback_later", None)

    async def slow_handler():
        time.sleep(0.7)  # noqa: ASYNC251 - the mistake itself

    with caplog.at_level(logging.WARNING):
        _watched(slow_handler)
    said = _said(caplog)
    assert len(said) == 1
    assert said[0].startswith("event loop blocked for ")
    assert "slow_handler (test_stall.py:" in said[0]


def test_ordinary_waiting_says_nothing(caplog):
    with caplog.at_level(logging.WARNING):
        _watched(lambda: asyncio.sleep(0.5))
    assert not _said(caplog)


def test_a_watch_that_cannot_run_says_so_and_ends(caplog, monkeypatch):
    def full(*_):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(stall.threading.Thread, "start", full)
    callbacks = list(gc.callbacks)
    asyncio.run(stall.watch())  # shutdown awaits it: never its error
    assert _said(caplog) == ["the event loop is not watched for stalls"]
    assert gc.callbacks == callbacks


def test_only_a_long_garbage_collection_is_logged(caplog, monkeypatch):
    clock = iter([10, 10.1, 20, 20.5])  # each one's start and end
    monkeypatch.setattr(stall, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    note = stall._collecting(0.2)
    with caplog.at_level(logging.WARNING):
        for phase in ("start", "stop", "start", "stop"):
            note(phase, {"generation": 2})
    assert _said(caplog) == [
        "garbage collection stopped every thread for 0.50s (generation 2)"]
