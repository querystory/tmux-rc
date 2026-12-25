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
import stat
import threading
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path

import watchfiles

from . import scratch, scratch_publish

logger = logging.getLogger(__name__)
DEBOUNCE_MS = 150


def _stat_id(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _root_keys(root: Path) -> tuple[frozenset[str], tuple[str, ...]]:
    raw = str(root).rstrip(os.sep)
    real = os.path.realpath(root).rstrip(os.sep)
    roots = dict.fromkeys((raw, real))
    return frozenset(roots), tuple(r + os.sep for r in roots)


async def _forward_stop(src: asyncio.Event, dst: asyncio.Event) -> None:
    await src.wait()
    dst.set()


def _is_exportable(folder: Path, sub: list[str]) -> bool:
    """Whether `folder / sub` is a real non-hidden file copied by `scratch.export()`."""
    if not sub or sub == ["meta.json"] or any(p.startswith(".") for p in sub):
        return False
    cur = folder
    for part in sub:
        cur = cur / part
        if cur.is_symlink():
            return False
    return cur.is_file()


def _is_visible_dir(folder: Path, sub: list[str]) -> bool:
    """Whether `folder / sub` is a real non-hidden subdirectory (not through any symlink)."""
    if not sub or any(p.startswith(".") for p in sub):
        return False
    cur = folder
    for part in sub:
        cur = cur / part
        if cur.is_symlink():
            return False
    return cur.is_dir()


def _exported_files(folder: Path) -> frozenset[tuple[str, int, int, int]]:
    """`(rel_posix, st_dev, st_ino, st_size)` for files `scratch.export()` copies."""
    kept: set[tuple[str, int, int, int]] = set()
    try:
        for d, dirs, files in folder.walk():
            dirs[:] = [n for n in dirs if not n.startswith(".") and not (d / n).is_symlink()]
            for f in files:
                if f.startswith(".") or (d == folder and f == "meta.json"):
                    continue
                p = d / f
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode):
                    kept.add((p.relative_to(folder).as_posix(), st.st_dev, st.st_ino, st.st_size))
    except OSError:
        return frozenset()
    return frozenset(kept)


class ScratchIndex:
    """Live, fail-safe index of top-level folders in a scratch directory."""

    def __init__(self, root: Path, *, debounce: int = DEBOUNCE_MS) -> None:
        self.root = Path(root)
        self._debounce = debounce
        self._step = min(50, max(10, debounce))
        self._root_paths, self._prefixes = _root_keys(self.root)
        self._lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._items: dict[str, dict] = {}
        self._pending: set[str] = set()
        self._revs: dict[str, int] = {}
        self._newest: dict[str, float] = {}
        self._exported: dict[str, frozenset[tuple[str, int, int, int]]] = {}
        self._rev = 0
        self._active = False
        self._root_id: tuple[int, int] | None = None
        self._stop: asyncio.Event | None = None
        self._cycle_stop: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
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

    def invalidate(self) -> None:
        """Drop cached state and wake run() to re-watch (e.g. if an eager refresh fails)."""
        self._deactivate(restart=True)

    def _deactivate(self, *, restart: bool = False) -> None:
        """Unregister first so no disk fallback can re-enter this index while inactive."""
        scratch.unregister_index(self._root_paths, self)
        with self._lock:
            self._active = False
            self._items.clear()
            self._pending.clear()
            self._revs.clear()
            self._newest.clear()
            self._exported.clear()
            loop = self._loop
            cycle_stop = self._cycle_stop
        if restart and loop is not None and cycle_stop is not None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(cycle_stop.set)

    def _check_root(self) -> bool:
        """Verify `self.root` still refers to the watched inode; deactivate if replaced."""
        with self._lock:
            if not self._active:
                return False
            expected = self._root_id
        if expected is not None and _stat_id(self.root) != expected:
            self._deactivate(restart=True)
            return False
        return True

    async def run(self) -> None:
        """Watch `self.root` recursively and keep the in-memory index current.

        Starts `watchfiles.awatch` before the initial scan so changes during seeding are
        buffered by the OS watcher and replayed right after. If `self.root` is replaced
        (new inode), deactivates immediately (callers fall back to disk) and re-attaches
        to the replacement directory. Any watcher error (missing root, inotify watch
        limit) clears `active` so callers fall back to on-disk scans.
        """
        user_stop = asyncio.Event()
        self._stop = user_stop
        self._loop = asyncio.get_running_loop()
        self._ready.clear()
        try:
            while not user_stop.is_set():
                if not await self._watch_once(user_stop):
                    return
        except asyncio.CancelledError:
            user_stop.set()
            raise
        finally:
            user_stop.set()
            self._deactivate()
            self._ready.set()

    async def _watch_once(self, user_stop: asyncio.Event) -> bool:
        root_id = _stat_id(self.root)
        if root_id is None:
            return False
        self._root_paths, self._prefixes = _root_keys(self.root)
        cycle_stop = asyncio.Event()
        closed = threading.Event()
        with self._lock:
            self._cycle_stop = cycle_stop
            self._root_id = root_id
        gen = watchfiles.awatch(
            self.root,
            watch_filter=None,
            debounce=self._debounce,
            step=self._step,
            stop_event=cycle_stop,
            recursive=True,
            ignore_permission_denied=True,
        )
        first: asyncio.Task | None = None
        stop_forwarder = asyncio.create_task(_forward_stop(user_stop, cycle_stop))
        restart = False
        try:
            first = asyncio.create_task(anext(gen))
            # RustNotify opens its OS watches synchronously before awatch's first await.
            await asyncio.sleep(0)
            if first.done():
                first.result()  # propagate immediate startup failure before seeding
            if not await asyncio.to_thread(self._seed, closed, root_id):
                restart = not user_stop.is_set() and self.root.is_dir()
                return restart
            self._ready.set()
            changes = await first
            first = None
            if not await asyncio.to_thread(self._handle_changes, changes):
                restart = not user_stop.is_set() and self.root.is_dir()
                return restart
            async for changes in gen:
                if not await asyncio.to_thread(self._handle_changes, changes):
                    restart = not user_stop.is_set() and self.root.is_dir()
                    return restart
            restart = cycle_stop.is_set() and not user_stop.is_set() and self.root.is_dir()
            return restart
        except StopAsyncIteration:
            restart = cycle_stop.is_set() and not user_stop.is_set() and self.root.is_dir()
            return restart
        except asyncio.CancelledError:
            cycle_stop.set()
            raise
        except Exception:
            logger.warning("scratch watcher stopped; falling back to on-disk scans",
                           exc_info=True)
            return False
        finally:
            cycle_stop.set()
            stop_forwarder.cancel()
            with suppress(asyncio.CancelledError):
                await stop_forwarder
            scratch.unregister_index(self._root_paths, self)
            with self._lock:
                closed.set()
                self._active = False
                self._cycle_stop = None
            if not restart:
                self._ready.set()
            if first is not None:
                if not first.done():
                    first.cancel()
                with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await first
            with suppress(Exception):
                await gen.aclose()

    def _seed(self, closed: threading.Event, root_id: tuple[int, int]) -> bool:
        with self._update_lock:
            if closed.is_set() or _stat_id(self.root) != root_id:
                return False
            listed = scratch.items(self.root, fresh=True)
            newest = scratch.changes(self.root)
            exported = (
                {i["name"]: _exported_files(self.root / i["name"])
                 for i in listed if i["publish"]}
                if scratch_publish.configured() else {}
            )
            if closed.is_set() or _stat_id(self.root) != root_id:
                return False
            with self._lock:
                if closed.is_set():
                    return False
                self._items = {
                    i["name"]: {k: v for k, v in i.items() if k != "missed"} for i in listed
                }
                self._pending = {i["name"] for i in listed if i["pending"]}
                self._newest = newest
                self._exported = exported
                self._rev += 1
                # Include unreadable/empty dirs from `newest` so PushManager keeps _waiting
                # while a draft's meta.json is mid-write.
                self._revs = dict.fromkeys(newest.keys() | self._items.keys(), self._rev)
                self._active = True
            scratch.register_index(self._root_paths, self)
            if closed.is_set():
                scratch.unregister_index(self._root_paths, self)
                return False
            return True

    def _path_target(self, change: watchfiles.Change,
                     raw_path: str) -> tuple[str, bool, str] | None:
        """`(folder_name, exportable_file, swapped_dir_prefix)` for `raw_path`, or None.

        Top-level dot entries (`.archive`, `.git`, `.staging`) are ignored. Nested dot
        paths inside a visible folder still trigger a re-read (a page may symlink to one).
        Events on real exportable files (including top-level `thumb.webp`, excluding
        `meta.json` and symlinks) force a revision bump even when mtime/size/inode match,
        and non-modify events on visible subdirectories record a prefix so swapping an
        asset directory bumps whenever it holds exportable files.
        """
        for prefix in self._prefixes:
            if raw_path.startswith(prefix):
                rel = raw_path[len(prefix):]
                break
        else:
            return None
        parts = [p for p in rel.split(os.sep) if p]
        if not parts or parts[0].startswith("."):
            return None
        name, sub = parts[0], parts[1:]
        folder = self.root / name
        if _is_exportable(folder, sub):
            return name, True, ""
        if change != watchfiles.Change.modified and _is_visible_dir(folder, sub):
            return name, False, "/".join(sub) + "/"
        return name, False, ""

    def _handle_changes(self, changes: set[tuple[watchfiles.Change, str]]) -> bool:
        """Apply one debounced batch from watchfiles. Returns False if root was replaced/gone."""
        if not self._check_root():
            return False
        names: set[str] = set()
        visible: set[str] = set()
        swapped_dirs: dict[str, set[str]] = {}
        for change, path in changes:
            if hit := self._path_target(change, path):
                name, is_visible, dir_prefix = hit
                names.add(name)
                if is_visible:
                    visible.add(name)
                if dir_prefix:
                    swapped_dirs.setdefault(name, set()).add(dir_prefix)
        if names:
            self.refresh(names, force_bump=visible, swapped_dirs=swapped_dirs)
        return True

    def refresh(self, names: Iterable[str], *, force_bump: Iterable[str] = (),
                swapped_dirs: Mapping[str, Iterable[str]] | None = None) -> None:
        """Re-read only the named top-level folders in place (e.g. right after scratch.act)."""
        valid = [n for n in dict.fromkeys(names) if scratch.folder_name(n)]
        if not valid or not self._check_root():
            return
        forced = set(force_bump)
        with self._update_lock:
            if not self._check_root():
                return
            publishing = scratch_publish.configured()
            updates: dict[
                str, tuple[dict | None, bool, float, frozenset[tuple[str, int, int, int]] | None]
            ] = {}
            for name in valid:
                folder = self.root / name
                item = scratch.read(self.root, folder, fresh=True)
                present = item is not None or (not folder.is_symlink() and folder.is_dir())
                newest = scratch.folder_newest(folder) if present else 0.0
                exported = (
                    _exported_files(folder)
                    if publishing and present and item is not None and item["publish"]
                    else None
                )
                updates[name] = (item, present, newest, exported)
            with self._lock:
                if not self._active:
                    return
                for name, (item, present, newest, exported) in updates.items():
                    old_item = self._items.get(name)
                    old_exported = self._exported.get(name)
                    if item is None:
                        self._items.pop(name, None)
                        self._pending.discard(name)
                    else:
                        self._items[name] = item
                        if item["pending"]:
                            self._pending.add(name)
                        else:
                            self._pending.discard(name)
                    if present:
                        self._newest[name] = newest
                        exported_changed = False
                        dir_swapped = False
                        file_forced = False
                        if not publishing:
                            self._exported.pop(name, None)
                        elif exported is not None:
                            self._exported[name] = exported
                            exported_changed = (
                                old_exported is not None and exported != old_exported
                            )
                            prefixes = tuple((swapped_dirs or {}).get(name, ()))
                            dir_swapped = bool(prefixes) and any(
                                rel.startswith(prefixes)
                                for rel, *_ in ((old_exported or frozenset()) | exported)
                            )
                            file_forced = name in forced
                        elif item is not None and item["read"]:
                            self._exported.pop(name, None)
                        # If item is None or not item["read"] (meta.json temporarily unreadable),
                        # retain old_exported so the next readable scan still detects file diffs.
                        if (name not in self._revs or item != old_item
                                or exported_changed or file_forced or dir_swapped):
                            self._rev += 1
                            self._revs[name] = self._rev
                    else:
                        self._newest.pop(name, None)
                        self._exported.pop(name, None)
                        self._revs.pop(name, None)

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
        if not self._check_root():
            return None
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
        if self._check_root():
            with self._lock:
                if self._active:
                    return dict(self._newest)
        return scratch.changes(self.root)

    def opened(self, visits: list[tuple[str, float]], n: int,
               states: list[dict] = ()) -> list[dict]:
        """Recent scratch pages (scratch.opened), from memory while watching."""
        if self._check_root():
            self._refresh_stale_pending()
            with self._lock:
                if self._active:
                    snap = dict(self._items)
                    newest = dict(self._newest)
                else:
                    snap = newest = None
            if snap is not None:
                return scratch.opened(self.root, visits, n, states, cached=snap, newest=newest)
        return scratch.opened(self.root, visits, n, states)

    def revisions(self) -> dict[str, int] | None:
        """{name: rev} while watching, else None (caller falls back to scandir)."""
        if not self._check_root():
            return None
        self._refresh_stale_pending()
        with self._lock:
            return dict(self._revs) if self._active else None

    def lookup(self, name: str) -> tuple[dict | None] | None:
        """`(copy_or_None,)` while watching, else None (caller falls back to disk)."""
        if not self._check_root():
            return None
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
