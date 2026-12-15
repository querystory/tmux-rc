"""stall.watch: the log line that says what froze the daemon."""
import asyncio
import logging
import re
import time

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
    assert said[0].startswith("event loop blocked for 0.")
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
