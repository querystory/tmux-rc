"""Live scratch index (openbus/scratch_watch.py): incremental watchfiles updates, 60s
pending transitions, eager refresh, copy isolation, fail-safe fallback, and PushManager
integration."""

import asyncio
import json
import os
import shutil
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import watchfiles

from openbus import agent_history, push, scratch, scratch_publish, scratch_watch, server
from openbus.scratch_watch import ScratchIndex
from tests.test_push import Watcher, manager, subscription

pytestmark = pytest.mark.anyio  # an `async def` test runs on its own event loop

SITE = {"title": "Site", "publish": "https://pub.example/site/"}
WORKING = {"pane_id": "%1", "activity": "running", "tool": "claude", "session": "dev",
           "window_name": "ui", "birth": "1"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_scratch_caches(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "agent-history"))  # never this host's
    monkeypatch.setattr(scratch, "_missed", {})
    monkeypatch.setattr(scratch, "_found", {})
    monkeypatch.setattr(agent_history, "get_many", lambda _ids: {})
    monkeypatch.setattr(agent_history, "reconcile", lambda: None)
    monkeypatch.setattr(scratch, "daemon_panes", set)


def _folder(root: Path, name: str, at: float | None = None, meta: dict | None = None,
            page: str | None = "<title>Page</title>") -> Path:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    if page is not None:
        (folder / "index.html").write_text(page)
    if meta is not None:
        (folder / "meta.json").write_text(json.dumps(meta))
    if at is not None:
        for path in folder.iterdir():
            os.utime(path, (at, at))
    return folder


async def _wait_until(pred, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "timed out waiting for ScratchIndex update"
        await asyncio.sleep(0.02)


@pytest.fixture
def site(tmp_path, monkeypatch) -> Path:
    """A folder opted in to publishing, on a host set up to publish."""
    monkeypatch.setenv("TMUXRC_SCRATCH_PUBLISH", "gs://bucket/prefix")
    monkeypatch.setenv("TMUXRC_SCRATCH_PUBLISH_URL", "https://pub.example")
    return _folder(tmp_path / "scratch", "site", 1000, SITE)


@asynccontextmanager
async def _live(index: ScratchIndex):
    """`index`, started and seeded; stopped after."""
    index.start()
    try:
        assert await asyncio.wait_for(index.wait_ready(), 5.0)
        yield index
    finally:
        await index.stop()


def _names(items) -> list[str]:
    return [i["name"] for i in items]


def _pusher(tmp_path: Path, index: ScratchIndex, *states: dict):
    """A PushManager on `index`'s root with a phone subscribed, its sender, and every item it
    settled."""
    watcher = Watcher()
    watcher.states = list(states)
    service, sender = manager(tmp_path, watcher, [100.0])
    service.scratch, service.scratch_index = index.root, index
    service.shoot = lambda _item: None
    settled: list[dict] = []
    service.settled = settled.append
    service.store.upsert(subscription())
    return service, sender, settled


def _dated(path: Path, content: str) -> Path:
    path.write_text(content)
    os.utime(path, (1000, 1000))
    return path


def _replace(path: Path, content: str) -> None:
    """Swap `path` atomically for a new file with the same mtime, staged outside scratch."""
    os.replace(_dated(path.parents[2] / f"{path.name}.staged", content), path)


async def _quiet_watch(*_a, stop_event, **_kw):
    """An awatch that never reports a change."""
    await stop_event.wait()
    return
    yield  # an async generator, as awatch is


def _spy(monkeypatch, module, name: str, seen) -> list:
    """Record `seen(*args)` for each call of `module.name`, which still runs."""
    calls, real = [], getattr(module, name)
    monkeypatch.setattr(module, name,
                        lambda *a, **kw: calls.append(seen(*a)) or real(*a, **kw))
    return calls


async def test_incremental_create_modify_and_delete_skip_untouched_folders(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    _folder(tmp_path, "meadow", 2000, {"title": "Meadow"})

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        assert _names(index.listing()) == ["meadow", "harbor"]

        read_names = _spy(monkeypatch, scratch, "read", lambda _root, folder, *_: folder.name)
        monkeypatch.setattr(scratch, "items",
                            lambda *_, **__: pytest.fail("unexpected full scan"))

        # Repeated listing() uses memory only.
        assert _names(index.listing()) == ["meadow", "harbor"]
        assert read_names == []

        # Creating a new folder re-reads only that folder.
        ridge = _folder(tmp_path, "ridge", 3000, {"title": "Ridge"})
        await _wait_until(lambda: index.get("ridge") is not None)
        assert _names(index.listing()) == ["ridge", "meadow", "harbor"]
        assert set(read_names) == {"ridge"}

        # Modifying a nested asset and adding a thumbnail re-reads only ridge.
        read_names.clear()
        (ridge / "charts").mkdir()
        (ridge / "charts" / "plot.svg").write_text("<svg/>")
        (ridge / "thumb.webp").write_bytes(b"RIFF")
        await _wait_until(lambda: bool((index.get("ridge") or {}).get("thumb")))
        assert set(read_names) == {"ridge"}

        # Top-level dot dirs (.archive, .hidden) and loose files never touch live cards.
        read_names.clear()
        _folder(tmp_path / ".archive", "archived", 4000, {"title": "Archived"})
        _folder(tmp_path / ".hidden", "secret", 4000, {"title": "Hidden"})
        (tmp_path / "loose.html").write_text("loose")
        await asyncio.sleep(0.15)
        assert "harbor" not in read_names and "meadow" not in read_names

        # Deleting ridge removes it without touching harbor or meadow.
        read_names.clear()
        shutil.rmtree(ridge)
        await _wait_until(lambda: index.get("ridge") is None)
        assert _names(index.listing()) == ["meadow", "harbor"]
        assert "harbor" not in read_names and "meadow" not in read_names
    assert not index.active


async def test_pending_folder_transitions_after_sixty_seconds_without_fs_event(
        tmp_path, monkeypatch):
    now = [10_000.0]
    monkeypatch.setattr(scratch.time, "time", lambda: now[0])
    # draft has meta.json + non-HTML asset <60s old (flips to non-pending purely by wall clock)
    draft = _folder(tmp_path, "draft", meta={"title": "Draft"}, page=None)
    (draft / "styles.css").write_text("body{}")
    os.utime(draft / "styles.css", (now[0], now[0]))
    os.utime(draft / "meta.json", (now[0], now[0]))
    # quiet has only meta.json (stays pending forever until a file lands)
    _folder(tmp_path, "quiet", now[0], meta={"title": "Quiet"}, page=None)
    # done is already published
    _folder(tmp_path, "done", now[0] - 100, meta={"title": "Done"})

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        by_name = {i["name"]: i for i in index.listing()}
        assert by_name["draft"]["pending"] and by_name["draft"]["href"] == "draft/"
        assert by_name["quiet"]["pending"] and not by_name["done"]["pending"]
        rev_before = index.revisions()["draft"]

        read_names = _spy(monkeypatch, scratch, "read", lambda _root, folder, *_: folder.name)

        # Still inside the 60s window: zero reads.
        now[0] += 30.0
        assert {i["name"]: i["pending"] for i in index.listing()} == {
            "draft": True, "quiet": True, "done": False}
        assert read_names == []

        # Past 60s without any filesystem event: ONLY draft is re-read and flips.
        now[0] += 35.0
        by_name = {i["name"]: i for i in index.listing()}
        assert read_names == ["draft"]
        assert not by_name["draft"]["pending"]
        assert by_name["draft"]["href"] == "draft/styles.css"
        assert by_name["quiet"]["pending"]
        assert index.revisions()["draft"] > rev_before

        # Subsequent polls do zero reads now that draft is settled.
        read_names.clear()
        assert not index.get("draft")["pending"]
        assert [r["href"] for r in index.opened([], 5) if r["title"] == "Draft"] == [
            "draft/styles.css"]
        assert read_names == []


async def test_archive_and_restore_update_index_without_watcher_events(tmp_path, monkeypatch):
    _folder(tmp_path, "alpha", 1000, {"title": "Alpha"})
    _folder(tmp_path, "beta", 2000, {"title": "Beta"})
    monkeypatch.setattr(watchfiles, "awatch", _quiet_watch)

    async with _live(ScratchIndex(tmp_path)) as index:
        assert _names(index.listing()) == ["beta", "alpha"]
        # No manual index.refresh() and no watcher events: act() refreshes eagerly.
        assert scratch.act(tmp_path, "archive", ["alpha"]) == ["alpha"]
        assert _names(index.listing()) == ["beta"]
        assert _names(index.listing(archived=True)) == ["alpha"]

        assert scratch.act(tmp_path, "unarchive", ["alpha"]) == ["alpha"]
        assert _names(index.listing()) == ["beta", "alpha"]

        await index.stop()
        index.start()  # a stopped index can watch again
        assert await asyncio.wait_for(index.wait_ready(), 5.0)


def test_a_reply_goes_by_the_folder_on_disk_not_the_index(tmp_path, monkeypatch):
    old = scratch.read(tmp_path, _folder(tmp_path, "plan"))
    (tmp_path / "plan").rename(tmp_path / "plan-before")
    new = scratch.read(tmp_path, _folder(tmp_path, "plan"))
    monkeypatch.setattr(scratch, "_active_index",
                        lambda _root: SimpleNamespace(lookup=lambda _name: (old,)))
    assert scratch.named(tmp_path, "plan")["inode"] == old["inode"]  # the index is behind
    asked = []
    to = {"pane_id": "%1"}
    assert scratch.maker(tmp_path, "plan", [], owner=lambda i: asked.append(i["inode"]) or to) == to
    assert asked == [new["inode"]] != [old["inode"]]
    real = scratch.resolve
    def replaced(*args, **kw):  # another folder takes the name during the writer's lookup
        (tmp_path / "plan").rename(tmp_path / "plan-after")
        _folder(tmp_path, "plan")
        return real(*args, **kw)
    monkeypatch.setattr(scratch, "resolve", replaced)
    assert scratch.maker(tmp_path, "plan", [], owner=lambda _i: to) is None
    real_named = scratch.named
    def mid_read(*args, **kw):  # or while its meta.json is read
        monkeypatch.setattr(scratch, "named", real_named)
        (tmp_path / "plan").rename(tmp_path / "plan-later")
        _folder(tmp_path, "plan")
        return real_named(*args, **kw)
    monkeypatch.setattr(scratch, "resolve", real)
    monkeypatch.setattr(scratch, "named", mid_read)
    assert scratch.maker(tmp_path, "plan", [], owner=lambda _i: to) is None


async def test_fallback_when_not_started_or_watcher_fails(tmp_path, monkeypatch):
    _folder(tmp_path, "solo", 1000, {"title": "Solo"})

    # 1. Never started: falls back transparently to on-disk scans.
    idle = ScratchIndex(tmp_path)
    assert not idle.active and idle.revisions() is None
    assert _names(idle.listing()) == ["solo"]
    assert idle.changes() == scratch.changes(tmp_path)
    assert idle.opened([], 5) == scratch.opened(tmp_path, [], 5)
    assert idle.get("solo")["title"] == "Solo"

    # 2. Watcher fails immediately (e.g. inotify watch limit hit).
    async def fail_immediately(*_a, **_kw):
        raise OSError("inotify watch limit reached")
        yield  # pragma: no cover

    monkeypatch.setattr(watchfiles, "awatch", fail_immediately)
    broken = ScratchIndex(tmp_path)
    broken.start()
    assert not await asyncio.wait_for(broken.wait_ready(), 5.0)
    await broken.stop()
    assert not broken.active and broken.revisions() is None
    _folder(tmp_path, "after", 2000, {"title": "After"})
    assert _names(broken.listing()) == ["after", "solo"]

    # 3. Watcher fails mid-stream after seeding.
    gate = asyncio.Event()

    async def fail_later(*_a, **_kw):
        await gate.wait()
        raise OSError("queue overflow")
        yield  # pragma: no cover

    monkeypatch.setattr(watchfiles, "awatch", fail_later)
    flaky = ScratchIndex(tmp_path)
    task = flaky.start()
    assert await asyncio.wait_for(flaky.wait_ready(), 5.0)
    assert flaky.active
    gate.set()
    await task
    assert not flaky.active and flaky.revisions() is None
    _folder(tmp_path, "recovered", 3000, {"title": "Recovered"})
    assert _names(flaky.listing()) == ["recovered", "after", "solo"]
    assert "recovered" in flaky.changes()


async def test_copy_isolation_protects_cached_items(tmp_path):
    _folder(tmp_path, "card", 1000, {"title": "Original", "pane": "%1"})

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        listed = index.listing()
        assert len(listed) == 1
        # Mutate returned dicts as resolve() / page() do.
        listed[0]["title"] = "Corrupted"
        listed[0]["pane"] = None
        listed[0]["extra"] = "junk"
        single = index.get("card")
        single["title"] = "Also corrupted"

        fresh = index.listing()
        assert fresh[0]["title"] == "Original"
        assert fresh[0]["pane"] == "%1"
        assert "extra" not in fresh[0]
        # tag() requires `missed` populated by prepare() / _due().
        assert scratch.tag(fresh) == scratch.tag(scratch.items(tmp_path, fresh=True))


async def test_changes_and_opened_match_scratch_without_rescanning(tmp_path, monkeypatch):
    now = int(time.time())
    for name in ("seen", "edited", "marked"):
        _folder(tmp_path, name, now - 3600, page=f"<title>{name}</title>")
    (tmp_path / "marked" / "meta.json").write_text('{"updating": "more charts"}')
    os.utime(tmp_path / "edited" / "index.html", (now - 2, now - 2))
    os.utime(tmp_path / "marked" / "meta.json", (now - 5, now - 5))
    (tmp_path / "seen" / "thumb.webp").write_bytes(b"")
    assert scratch.annotate(tmp_path / "seen" / "meta.json", tmp_path, "description", "summary")
    visits = [("seen", now - 300), ("edited", now - 3000), ("marked", now - 3000)]
    expected_opened = scratch.opened(tmp_path, visits, 5)

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        monkeypatch.setattr(scratch, "changes", lambda *_: pytest.fail("no scandir"))
        monkeypatch.setattr(scratch, "read", lambda *_: pytest.fail("no find"))
        assert index.changes() == {
            "edited": pytest.approx(now - 2),
            "marked": pytest.approx(now - 5),
            "seen": pytest.approx(now - 3600),
        }
        assert index.opened(visits, 5) == expected_opened


async def test_push_manager_landed_uses_scratch_index_without_scandir(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    _folder(root, "old", 1000, {"title": "Old"})
    _folder(root, "wip", meta={"title": "Wip", "pane": "%1"}, page=None)
    monkeypatch.setattr(push.scratch, "made_in", lambda *_: True)

    async with _live(ScratchIndex(root, debounce=30)) as index:
        service, sender, settled = _pusher(tmp_path, index, WORKING)
        shot: list[dict] = []
        service.shoot = shot.append

        real_scandir = push.os.scandir

        def no_root_scandir(path="."):
            if Path(path) == root:
                pytest.fail("unexpected scandir of scratch root")
            return real_scandir(path)

        monkeypatch.setattr(push.os, "scandir", no_root_scandir)

        service.landed()
        assert sender.payloads == [] and _names(settled) == ["old"]

        # Landing wip's index triggers Ready without scandir.
        (root / "wip" / "index.html").write_text("<title>Wip</title>")
        await _wait_until(lambda: not (index.get("wip") or {}).get("pending", True))
        service.landed()
        assert [p["title"] for p in sender.payloads] == ["Ready: Wip"]
        assert _names(shot) == ["wip"]
        assert _names(settled) == ["old", "wip"]

        # Stopping the index falls back to scandir without re-settling unchanged folders.
        monkeypatch.setattr(push.os, "scandir", real_scandir)
        await index.stop()
        service.landed()
        assert _names(settled) == ["old", "wip"]


async def test_server_recent_scratch_uses_active_index(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    monkeypatch.setitem(server.app.state._state, "watcher", SimpleNamespace(states=[]))
    monkeypatch.setitem(server.app.state._state, "history", None)

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        monkeypatch.setitem(server.app.state._state, "scratch_index", index)
        monkeypatch.setattr(scratch, "changes", lambda *_: pytest.fail("no scandir"))
        monkeypatch.setattr(scratch, "read", lambda *_: pytest.fail("no find"))
        recent = server._recent_scratch(5)
        assert len(recent) == 1 and recent[0]["title"] == "Harbor"


def test_find_binary_path_is_resolved_once(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    assert os.path.isabs(scratch._FIND)
    cmds = _spy(monkeypatch, scratch.subprocess, "run", lambda cmd: cmd)
    assert _names(scratch.items(tmp_path)) == ["harbor"]
    assert cmds and cmds[0][0] == scratch._FIND


async def test_single_folder_reads_and_mutations_use_active_index_without_find(
        tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    _folder(tmp_path, "meadow", 2000, {"title": "Meadow"})

    # Huge debounce proves scratch.act() and scratch.rewrite() refresh eagerly.
    async with _live(ScratchIndex(tmp_path, debounce=5000)):
        find_calls = _spy(monkeypatch, scratch.subprocess, "run", lambda cmd: cmd)

        # Single-folder reads (side_by_side, named, version, items) spawn ZERO find calls.
        card = scratch.read(tmp_path, tmp_path / "harbor")
        assert card and card["title"] == "Harbor"
        card["title"] = "Mutated"
        assert scratch.named(tmp_path, "harbor")["title"] == "Harbor"
        assert scratch.named(tmp_path, "missing") is None
        assert _names(scratch.items(tmp_path)) == ["meadow", "harbor"]
        assert scratch.viewed(tmp_path, "harbor") is not None
        assert find_calls == []

        # rewrite() / annotate() eagerly refreshes just that folder so named() sees it at once.
        assert scratch.annotate(
            tmp_path / "harbor" / "meta.json", tmp_path, "description", "Live desc",
        )
        assert len(find_calls) == 1 and find_calls[0][1] == str(tmp_path / "harbor")
        find_calls.clear()
        assert scratch.named(tmp_path, "harbor")["description"] == "Live desc"
        assert find_calls == []

        # act() eagerly refreshes archived/restored folders without an explicit refresh() call.
        assert scratch.act(tmp_path, "archive", ["harbor"]) == ["harbor"]
        assert scratch.named(tmp_path, "harbor") is None
        assert _names(scratch.items(tmp_path)) == ["meadow"]
        assert find_calls == []

    # Once stopped, the registry is cleared and reads transparently fall back to disk.
    assert scratch._active_index(tmp_path) is None
    assert scratch.named(tmp_path, "meadow")["title"] == "Meadow"
    assert len(find_calls) == 1


def test_opened_and_changes_fallback_do_not_deadlock_while_registered(tmp_path):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    index = ScratchIndex(tmp_path)
    # Simulate the window where index is registered in scratch._INDEXES while inactive.
    scratch.register_index(index._root_paths, index)
    try:
        assert index.changes() == scratch.changes(tmp_path)
        assert [r["title"] for r in index.opened([], 5)] == ["Harbor"]
    finally:
        scratch.unregister_index(index._root_paths, index)


async def test_hidden_symlink_target_edit_refreshes_visible_folder(tmp_path):
    page = tmp_path / "linked"
    page.mkdir()
    target = page / ".source.html"
    target.write_text("<title>Draft One</title>")
    (page / "index.html").symlink_to(".source.html")

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        assert index.get("linked")["title"] == "Draft One"
        target.write_text("<title>Draft Two</title>")
        await _wait_until(lambda: (index.get("linked") or {}).get("title") == "Draft Two")


async def test_recent_ordering_tracks_asset_directory_deletions(tmp_path):
    now = int(time.time())
    older = _folder(tmp_path, "older", now - 3600, page="<title>Older</title>")
    assets = older / "assets"
    assets.mkdir()
    img = assets / "chart.png"
    img.write_bytes(b"png")
    for p in (older, assets, img, older / "index.html"):
        os.utime(p, (now - 3600, now - 3600))
    _folder(tmp_path, "newer", now - 100, page="<title>Newer</title>")

    async with _live(ScratchIndex(tmp_path, debounce=30)) as index:
        assert [r["href"] for r in index.opened([], 5)] == ["newer/", "older/"]
        # Deleting an image inside assets/ bumps assets/ dir mtime without touching index.html.
        img.unlink()
        await _wait_until(lambda: index.changes()["older"] > now - 100)
        assert index.changes() == scratch.changes(tmp_path)
        assert [r["href"] for r in index.opened([], 5)] == ["older/", "newer/"]


async def test_unreadable_draft_keeps_push_waiting_until_finished(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    page = _folder(root, "draft", 1000, {"title": "Draft", "pane": "%1"})
    monkeypatch.setattr(push.scratch, "made_in", lambda *_: True)

    async with _live(ScratchIndex(root, debounce=30)) as index:
        service, sender, _ = _pusher(tmp_path, index)
        service.landed()
        (page / "meta.json").write_text('{"title": "Draft", "updating": "v2"}')
        await _wait_until(lambda: (index.get("draft") or {}).get("revising") == "v2")
        service.landed()
        assert {name for name, _ in service._waiting} == {"draft"}

        # Mid-rewrite: page removed and meta.json half-written -> scratch.read returns None,
        # but the folder still exists on disk so PushManager must keep it in _waiting.
        (page / "index.html").unlink()
        (page / "meta.json").write_text('{"title": "Dr')
        await _wait_until(lambda: index.get("draft") is None)
        assert "draft" in index.revisions()
        service.landed()
        assert {name for name, _ in service._waiting} == {"draft"}

        # Finishing the rewrite triggers the Updated notification.
        (page / "index.html").write_text("<title>Draft v2</title>")
        (page / "meta.json").write_text('{"title": "Draft"}')
        await _wait_until(lambda: (index.get("draft") or {}).get("read"))
        service.landed()
        assert [p["title"] for p in sender.payloads] == ["Updated: Draft"]


async def test_push_manager_checks_pending_pages_across_scan_mode_switch(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    _folder(root, "wip", meta={"title": "Wip", "pane": "%1"}, page=None)
    monkeypatch.setattr(push.scratch, "made_in", lambda *_: True)

    index = ScratchIndex(root, debounce=30)
    service, sender, settled = _pusher(tmp_path, index, WORKING)

    # First scan runs in fallback disk mode while index is inactive: wip is pending.
    service.landed()
    assert {name for name, _ in service._waiting} == {"wip"}

    # Page lands before the index becomes active; next tick switches disk -> index mode.
    (root / "wip" / "index.html").write_text("<title>Wip</title>")
    async with _live(index):
        service.landed()
        assert [p["title"] for p in sender.payloads] == ["Ready: Wip"]
        assert _names(settled) == ["wip"]


async def test_root_replacement_recovers_and_rewatches_new_directory(tmp_path):
    root = tmp_path / "scratch"
    _folder(root, "before", 1000, {"title": "Before"})

    async with _live(ScratchIndex(root, debounce=30)) as index:
        assert _names(index.listing()) == ["before"]

        # Replace the scratch directory with a brand-new inode.
        root.rename(tmp_path / "scratch-old")
        _folder(root, "after", 2000, {"title": "After"})

        # Immediately reflects the replacement directory without serving stale cards.
        assert _names(index.listing()) == ["after"]

        # Watcher restarts on the new inode and picks up further incremental edits.
        await _wait_until(lambda: index.active)
        _folder(root, "newer", 3000, {"title": "Newer"})
        await _wait_until(lambda: index.get("newer") is not None)
        assert _names(index.listing()) == ["newer", "after"]


async def test_act_reports_completed_move_even_if_index_refresh_fails(tmp_path, monkeypatch):
    _folder(tmp_path, "alpha", 1000, {"title": "Alpha"})
    _folder(tmp_path, "beta", 2000, {"title": "Beta"})

    async with _live(ScratchIndex(tmp_path, debounce=5000)) as index:
        monkeypatch.setattr(index, "refresh", lambda _names: (_ for _ in ()).throw(
            RuntimeError("boom")))
        assert scratch.act(tmp_path, "archive", ["alpha"]) == ["alpha"]
        assert not index.active
        assert _names(scratch.listing(tmp_path)) == ["beta"]


async def test_publish_sync_rechecks_disk_under_lock_despite_stale_cache(
        tmp_path, site, monkeypatch):
    root = site.parent
    (tmp_path / "state").mkdir()
    monkeypatch.setattr(scratch_publish, "store", lambda: tmp_path / "state" / "publish.json")
    monkeypatch.setattr(watchfiles, "awatch", _quiet_watch)

    async with _live(ScratchIndex(root)):
        # External writer starts revising the folder while watcher hasn't delivered yet.
        (site / "meta.json").write_text(json.dumps({**SITE, "updating": "v2"}))
        # Cached read is still stale, but _sync must check disk fresh and skip uploading.
        assert not scratch.named(root, "site")["revising"]
        assert scratch_publish._sync(root, "site", tmp_path) is False
        # Enabling publishing also checks disk fresh (index.html deleted before watch batch).
        (site / "index.html").unlink()
        assert scratch_publish._refused(root, "site", on=True) is not None


async def test_unrelated_hidden_edit_does_not_bump_revision_or_republish(tmp_path):
    root = tmp_path / "scratch"
    page = _folder(root, "site", 1000, SITE)
    (page / ".git").mkdir()

    async with _live(ScratchIndex(root, debounce=30)) as index:
        service, _, settled = _pusher(tmp_path, index)
        service.landed()
        assert _names(settled) == ["site"]
        rev_before = index.revisions()["site"]

        # Process a hidden-file batch deterministically and also via the live watcher
        # (followed by a sentinel folder so we wait until the watcher has drained it).
        git_index = page / ".git" / "index"
        git_index.write_text("git state")
        assert index._handle_changes({(watchfiles.Change.modified, str(git_index))})
        _folder(root, "sentinel", 2000, {"title": "Sentinel"})
        await _wait_until(lambda: index.get("sentinel") is not None)
        assert index.revisions()["site"] == rev_before
        service.landed()
        assert _names(settled) == ["site", "sentinel"]


async def _republished(tmp_path, site, swap) -> tuple[str, str]:
    """`swap` something of the settled site: it is settled again. Its listing hash before and
    after."""
    async with _live(ScratchIndex(site.parent, debounce=30)) as index:
        service, _, settled = _pusher(tmp_path, index)
        service.landed()
        assert _names(settled) == ["site"]
        rev_before, listing_before = index.revisions()["site"], index.get("site")["listing"]
        swap()
        await _wait_until(lambda: index.revisions()["site"] > rev_before)
        service.landed()
        assert _names(settled) == ["site", "site"]
        return listing_before, index.get("site")["listing"]


@pytest.mark.parametrize(("name", "was", "now"), [
    ("app.js", "console.log('v1');", "console.log('v2');"), ("thumb.webp", "RIFF1", "RIFF2")])
async def test_a_file_replaced_with_the_same_mtime_republishes(tmp_path, site, name, was, now):
    file = _dated(site / name, was)
    await _republished(tmp_path, site, lambda: _replace(file, now))


async def test_published_file_replaced_by_internal_symlink_republishes(tmp_path, site):
    extra = _dated(site / "extra.js", "export const x = 1;")
    _dated(site / ".target.js", "export const x = 1;")

    def swap():
        # Stage an internal symlink preserving both target and link timestamps, then swap
        # atomically so scratch.read()'s listing hash is unchanged and _exported catches it.
        staged_link = tmp_path / "extra.js.link"
        staged_link.symlink_to(".target.js")
        os.utime(staged_link, (1000, 1000), follow_symlinks=False)
        os.replace(staged_link, extra)

    listing_before, listing_after = await _republished(tmp_path, site, swap)
    assert listing_before == listing_after


async def test_swapping_asset_folder_with_preserved_mtimes_republishes(tmp_path, site):
    assets, staged = site / "assets", tmp_path / "assets-next"
    for folder, content in ((assets, "v1"), (staged, "v2")):  # same filename, size and mtime
        folder.mkdir()
        _dated(folder / "bundle.js", content)

    def swap():  # only directory move events fire
        os.rename(assets, tmp_path / "assets-old")
        os.rename(staged, assets)

    await _republished(tmp_path, site, swap)


async def test_ignored_external_symlink_does_not_bump_revision_or_republish(tmp_path, site):
    assets = site / "assets"
    assets.mkdir()
    _dated(assets / "logo.png", "png")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")

    async with _live(ScratchIndex(site.parent, debounce=30)) as index:
        service, _, settled = _pusher(tmp_path, index)
        service.landed()
        assert _names(settled) == ["site"]
        rev_before = index.revisions()["site"]

        # Create, recreate, and remove a symlink pointing outside the page folder
        # alongside real files in assets/.
        link = assets / "escape.txt"
        link.symlink_to(outside)
        assert index._handle_changes({
            (watchfiles.Change.added, str(link)),
            (watchfiles.Change.modified, str(assets)),
        })
        link.unlink()
        link.symlink_to(outside)
        _folder(site.parent, "sentinel", 2000, {"title": "Sentinel"})
        await _wait_until(lambda: index.get("sentinel") is not None)
        assert index.revisions()["site"] == rev_before
        service.landed()
        assert _names(settled) == ["site", "sentinel"]


async def test_push_manager_publishes_title_change_across_scan_mode_switch(tmp_path):
    root = tmp_path / "scratch"
    page = _folder(root, "site", 1000, {**SITE, "title": "Old Title"})
    index = ScratchIndex(root, debounce=30)
    service, _, settled = _pusher(tmp_path, index)

    # First scan runs in disk mode while index is inactive.
    service.landed()
    assert [i["title"] for i in settled] == ["Old Title"]

    # Title changes in meta.json before the watcher starts and takes over.
    (page / "meta.json").write_text(json.dumps({**SITE, "title": "New Title"}))
    async with _live(index):
        service.landed()
        assert [i["title"] for i in settled] == ["Old Title", "New Title"]


async def test_exported_inventory_skips_unpublished_and_survives_unreadable_meta(
        site, monkeypatch):
    unpub = _folder(site.parent, "plain", 1000, page="<title>Plain</title>")
    script = _dated(site / "app.js", "v1")
    walked = _spy(monkeypatch, scratch_watch, "_exported_files", lambda folder: folder.name)

    async with _live(ScratchIndex(site.parent, debounce=30)) as index:
        # Only the published folder is walked at seed; unpublished is skipped.
        assert walked == ["site"]
        before_exported = index._exported["site"]
        assert {rel for rel, *_ in before_exported} == {"index.html", "app.js"}
        walked.clear()

        # Editing an unpublished folder never walks _exported_files.
        (unpub / "index.html").write_text("<title>Plain v2</title>")
        await _wait_until(lambda: (index.get("plain") or {}).get("title") == "Plain v2")
        assert walked == []

        # Temporarily unreadable meta.json retains the exact saved file-identity set.
        (site / "meta.json").write_text('{"title": "Si')
        await _wait_until(lambda: not (index.get("site") or {}).get("read", True))
        assert index._exported["site"] == before_exported
        assert walked == []

        # Replacing app.js with preserved mtime while meta.json recovers detects the new inode.
        _replace(script, "v2")
        new_st = os.lstat(script)
        (site / "meta.json").write_text(json.dumps(SITE))
        await _wait_until(lambda: (index.get("site") or {}).get("read"))
        assert walked == ["site"]
        after_exported = index._exported["site"]
        assert after_exported != before_exported
        assert ("app.js", new_st.st_dev, new_st.st_ino, new_st.st_size) in after_exported

        # Opting out clears the tracked inventory and stops walking.
        walked.clear()
        (site / "meta.json").write_text('{"title": "Site"}')
        await _wait_until(lambda: not (index.get("site") or {}).get("publish"))
        assert "site" not in index._exported
        assert walked == []


async def test_exported_inventory_skips_when_publishing_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("TMUXRC_SCRATCH_PUBLISH", "")
    monkeypatch.setenv("TMUXRC_SCRATCH_PUBLISH_URL", "")
    root = tmp_path / "scratch"
    pub = _folder(root, "site", 1000, SITE)
    walked: list[str] = []
    monkeypatch.setattr(scratch_watch, "_exported_files",
                        lambda folder: walked.append(folder.name) or frozenset())

    async with _live(ScratchIndex(root, debounce=30)) as index:
        assert walked == [] and index._exported == {}

        (pub / "meta.json").write_text(json.dumps({**SITE, "title": "Site v2"}))
        await _wait_until(lambda: (index.get("site") or {}).get("title") == "Site v2")
        assert walked == [] and index._exported == {}


async def test_push_manager_settles_same_mtime_replacement_on_watcher_handoff(tmp_path):
    root = tmp_path / "scratch"
    page = _folder(root, "site", 1000, SITE)
    script = _dated(page / "app.js", "v1")

    index = ScratchIndex(root, debounce=30)
    service, _, settled = _pusher(tmp_path, index)

    # Disk scan settles the published page initially.
    service.landed()
    assert _names(settled) == ["site"]

    # Atomically replace app.js with preserved mtime before the watcher starts.
    _replace(script, "v2")

    async with _live(index):
        service.landed()
        assert _names(settled) == ["site", "site"]


async def test_push_manager_catches_fresh_page_created_across_scan_mode_switch(
        tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    # Existing folder starts with only a half-written meta.json (not yet in _waiting).
    fast = root / "fast"
    fast.mkdir(parents=True)
    (fast / "meta.json").write_text('{"title": "Fast", "created": "')
    monkeypatch.setattr(push.scratch, "made_in", lambda *_: True)

    index = ScratchIndex(root, debounce=30)
    service, sender, _ = _pusher(tmp_path, index)

    # Disk mode sees "fast" folder already present, unreadable -> not in _waiting or _done.
    service.landed()
    assert service._waiting == {} and sender.payloads == []

    # Before watcher seeds and switches scan mode, fast finishes writing with a fresh stamp.
    made = datetime.now(UTC).isoformat()
    (fast / "meta.json").write_text(f'{{"title": "Fast", "created": "{made}"}}')
    (fast / "index.html").write_text("<title>Fast</title>")
    async with _live(index):
        service.landed()
        assert [p["title"] for p in sender.payloads] == ["Ready: Fast"]
