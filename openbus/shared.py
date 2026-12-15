"""One run of slow work for everyone who asks for it at once (docs/design/live-view.md, "What a first frame waits behind")."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable


class Shared:
    """`fn` on a worker thread, its result given to every caller waiting for it. A caller
    only ever joins a run that has not started, so its answer is never older than its
    question; runs take turns, so whoever asks during one shares the next."""

    def __init__(self, fn: Callable[[], Any]):
        self.fn, self.next, self.turn = fn, None, asyncio.Lock()

    async def __call__(self) -> Any:
        if self.next is None or self.next.done():  # done: cancelled before it began
            self.next = asyncio.create_task(self._run())
        return await asyncio.shield(self.next)  # one caller hanging up leaves the others theirs

    async def _run(self) -> Any:
        async with self.turn:
            self.next = None
            return await asyncio.to_thread(self.fn)
