"""stall.watch: the log line that says what froze the daemon."""
import asyncio
import logging
import re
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


def test_a_blocked_loop_is_named_once_it_is_free(caplog):
    async def slow_handler():
        time.sleep(0.7)  # noqa: ASYNC251 - the mistake itself

    with caplog.at_level(logging.WARNING):
        _watched(slow_handler)
    said = _said(caplog)
    assert len(said) == 1
    assert said[0].startswith("event loop blocked for ")
    assert "slow_handler (test_stall.py:" in said[0]


def test_a_c_call_holding_the_interpreter_names_its_thread(caplog):
    text = "a" * 26 + "!"

    def backtracking():
        re.match(r"(a+)+$", text)

    async def work():
        await asyncio.to_thread(backtracking)

    with caplog.at_level(logging.WARNING):
        _watched(work)
    assert any("< backtracking (test_stall.py:" in m for m in _said(caplog)), _said(caplog)


def test_ordinary_waiting_says_nothing(caplog):
    with caplog.at_level(logging.WARNING):
        _watched(lambda: asyncio.sleep(0.5))
    assert not _said(caplog)


def test_a_dump_cut_short_or_oddly_named_is_still_read():
    dump = ('Thread 0x1 (most recent call first):\n  File "/a/od"d.py", line 7 in slow\n'
            '  File "/a/b.py", line 9 in call\n\n'
            'Thread 0x2 (most recent call first):\n  File "/a/cu')
    assert stall._busy(dump).startswith('slow (od"d.py:7) < call (b.py:9)')


def test_a_watch_that_cannot_run_says_so_and_ends(caplog, monkeypatch):
    def full(*_):
        raise OSError("no space")

    monkeypatch.setattr(stall.tempfile, "TemporaryFile", full)
    asyncio.run(stall.watch())  # shutdown awaits it: never its error
    assert _said(caplog) == ["the event loop is not watched for stalls"]


def test_only_a_long_garbage_collection_is_logged(caplog, monkeypatch):
    clock = iter([10, 10.1, 20, 20.5])  # each one's start and end
    monkeypatch.setattr(stall, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    note = stall._collecting(0.2)
    with caplog.at_level(logging.WARNING):
        for phase in ("start", "stop", "start", "stop"):
            note(phase, {"generation": 2})
    assert _said(caplog) == [
        "garbage collection stopped every thread for 0.50s (generation 2)"]
