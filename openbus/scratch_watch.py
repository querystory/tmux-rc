"""In-memory index of the scratch directory kept current by watchfiles (inotify / FSEvents).

Without this, every open gallery tab's `?seen=` poll spawns GNU `find` over thousands of
files and scans hundreds of folders, and Recent scratch / PushManager rescan every folder
every ten seconds. Here one recursive OS watcher notes only the top-level folders whose
contents changed and re-reads just those; if the watcher is not running or stops (e.g.
inotify watch limit reached, or direct unit tests), every method transparently falls back
to scratch's on-disk scans."""

import asyncio
import logging
import os
import threading
from collections.abc import Iterable
from contextlib import suppress
from pathlib import Path

import watchfiles

from . import scratch

logger = logging.getLogger(__name__)
DEBOUNCE_MS = 150


class ScratchIndex:
    """Live, fail-safe index of top-level folders in a scratch directory."""

    def __init__(self, root: Path, *, debounce: int = DEBOUNCE_MS) -> None:
        self.root = Path(root)
        self._debounce = debounce
        self._step = min(50, max(10, debounce))
        raw = str(self.root).rstrip(os.sep)
        real = os.path.realpath(self.root).rstrip(os.sep)
        roots = dict.fromkeys((raw, real))
        self._root_paths = frozenset(roots)
        self._prefixes = tuple(r + os.sep for r in roots)
        self._lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._items: dict[str, dict] = {}
        self._pending: set[str] = set()
        self._revs: dict[str, int] = {}
        self._rev = 0
        self._active = False
        self._stop: asyncio.Event | None = None
        self._ready = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._active

    def start(self) -> asyncio.Task:
        """Start watching in a background asyncio task on the current loop."""
        self._task = asyncio.create_task(self.run())
        return self._task

    async def stop(self) -> None:
        """Stop the background watcher task started by `start()`."""
        if self._stop is not None:
            self._stop.set()
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def wait_ready(self) -> bool:
        """Wait for initial seeding to finish (or fail); returns `self.active`."""
        await self._ready.wait()
        return self.active

    async def run(self) -> None:
        """Watch `self.root` recursively and keep the in-memory index current.

        Starts `watchfiles.awatch` before the initial scan so changes during seeding are
        buffered by the OS watcher and replayed right after. Any watcher error (missing
        root, inotify watch limit) clears `active` so callers fall back to on-disk scans.
        """
        stop = asyncio.Event()
        closed = threading.Event()
        self._stop = stop
        self._ready.clear()
        gen = watchfiles.awatch(
            self.root,
            watch_filter=None,
            debounce=self._debounce,
            step=self._step,
            stop_event=stop,
            recursive=True,
            ignore_permission_denied=True,
        )
        first: asyncio.Task | None = None
        try:
            first = asyncio.create_task(anext(gen))
            # RustNotify opens its OS watches synchronously before awatch's first await.
            await asyncio.sleep(0)
            if first.done():
                first.result()  # propagate immediate startup failure before seeding
            await asyncio.to_thread(self._seed, closed)
            self._ready.set()
            changes = await first
            first = None
            if not await asyncio.to_thread(self._handle_changes, changes):
                return
            async for changes in gen:
                if not await asyncio.to_thread(self._handle_changes, changes):
                    return
        except StopAsyncIteration:
            pass
        except asyncio.CancelledError:
            stop.set()
            raise
        except Exception:
            logger.warning("scratch watcher stopped; falling back to on-disk scans",
                           exc_info=True)
        finally:
            stop.set()
            with self._lock:
                closed.set()
                self._active = False
            scratch.unregister_index(self._root_paths, self)
            self._ready.set()
            if first is not None:
                if not first.done():
                    first.cancel()
                with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await first
            with suppress(Exception):
                await gen.aclose()

    def _seed(self, closed: threading.Event) -> None:
        with self._update_lock:
            if closed.is_set():
                return
            listed = scratch.items(self.root, fresh=True)
            with self._lock:
                if closed.is_set():
                    return
                self._items = {i["name"]: i for i in listed}
                self._pending = {i["name"] for i in listed if i["pending"]}
                self._rev += 1
                self._revs = dict.fromkeys(self._items, self._rev)
                self._active = True
            scratch.register_index(self._root_paths, self)
            if closed.is_set():
                scratch.unregister_index(self._root_paths, self)

    def _folder_for(self, raw_path: str) -> str | None:
        """Top-level non-hidden folder name under `self.root` touched by `raw_path`, or None."""
        for prefix in self._prefixes:
            if raw_path.startswith(prefix):
                rel = raw_path[len(prefix):]
                break
        else:
            return None
        parts = [p for p in rel.split(os.sep) if p]
        if not parts or any(p.startswith(".") for p in parts):
            return None
        return parts[0]

    def _handle_changes(self, changes: set[tuple[watchfiles.Change, str]]) -> bool:
        """Apply one debounced batch from watchfiles. Returns False if root vanished."""
        if (any(change == watchfiles.Change.deleted and path in self._root_paths
                for change, path in changes)
                and not self.root.is_dir()):
            with self._lock:
                self._active = False
                self._items.clear()
                self._pending.clear()
                self._revs.clear()
            return False
        names = {name for _, path in changes if (name := self._folder_for(path))}
        if names:
            self.refresh(names)
        return True

    def refresh(self, names: Iterable[str]) -> None:
        """Re-read only the named top-level folders in place (e.g. right after scratch.act)."""
        valid = [n for n in dict.fromkeys(names) if scratch.folder_name(n)]
        if not valid or not self.active:
            return
        with self._update_lock:
            if not self.active:
                return
            updates = {
                name: scratch.read(self.root, self.root / name, fresh=True) for name in valid
            }
            with self._lock:
                if not self._active:
                    return
                for name, item in updates.items():
                    if item is None:
                        self._items.pop(name, None)
                        self._pending.discard(name)
                        self._revs.pop(name, None)
                    else:
                        self._items[name] = item
                        if item["pending"]:
                            self._pending.add(name)
                        else:
                            self._pending.discard(name)
                        self._rev += 1
                        self._revs[name] = self._rev

    def _refresh_stale_pending(self, only: str | None = None) -> None:
        """Re-read pending folders with assets whose 60s wall-clock window has elapsed."""
        now = scratch.time.time()
        with self._lock:
            if not self._active or not self._pending:
                return
            candidates = (only,) if only is not None else tuple(self._pending)
            stale = [
                n for n in candidates
                if n in self._pending
                and (item := self._items.get(n)) is not None
                and item["page"] is not None
                and now - item["updated"] >= 60
            ]
        if stale:
            self.refresh(stale)

    def try_listing(self) -> list[dict] | None:
        """Gallery items (fresh shallow copies) while active, else None for caller fallback."""
        self._refresh_stale_pending()
        with self._lock:
            if not self._active:
                return None
            listed = [dict(i) for i in self._items.values()]
        return scratch.prepare(listed)

    def listing(self, *, archived: bool = False) -> list[dict]:
        """Gallery items (fresh shallow copies); archive and inactive fallback read disk."""
        if archived:
            return scratch.listing(self.root, archived=True)
        if (listed := self.try_listing()) is not None:
            return listed
        return scratch.items(self.root, fresh=True)

    def changes(self) -> dict[str, float]:
        """{name: newest_mtime} for live folders, from memory while watching."""
        with self._lock:
            if not self._active:
                return scratch.changes(self.root)
            return {name: max(i["updated"], i["named"]) for name, i in self._items.items()}

    def opened(self, visits: list[tuple[str, float]], n: int,
               states: list[dict] = ()) -> list[dict]:
        """Recent scratch pages (scratch.opened), from memory while watching."""
        self._refresh_stale_pending()
        with self._lock:
            if not self._active:
                return scratch.opened(self.root, visits, n, states)
            snap = dict(self._items)
        return scratch.opened(self.root, visits, n, states, cached=snap)

    def revisions(self) -> dict[str, int] | None:
        """{name: rev} while watching, else None (caller falls back to scandir)."""
        self._refresh_stale_pending()
        with self._lock:
            return dict(self._revs) if self._active else None

    def lookup(self, name: str) -> tuple[dict | None] | None:
        """`(copy_or_None,)` while watching, else None (caller falls back to disk)."""
        self._refresh_stale_pending(only=name)
        with self._lock:
            if not self._active:
                return None
            item = self._items.get(name)
            return (dict(item) if item is not None else None,)

    def get(self, name: str) -> dict | None:
        """One folder's card (fresh shallow copy), from memory while watching."""
        if (hit := self.lookup(name)) is not None:
            return hit[0]
        return scratch.read(self.root, self.root / name, fresh=True) if scratch.folder_name(
            name) else None
