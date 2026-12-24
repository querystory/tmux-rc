"""Live scratch index (openbus/scratch_watch.py): incremental watchfiles updates, 60s
pending transitions, eager refresh, copy isolation, fail-safe fallback, and PushManager
integration."""

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import watchfiles

from openbus import agent_history, push, scratch, server
from openbus.scratch_watch import ScratchIndex
from tests.test_push import Watcher, manager, subscription


@pytest.fixture(autouse=True)
def _clean_scratch_caches(monkeypatch):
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


def test_incremental_create_modify_and_delete_skip_untouched_folders(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    _folder(tmp_path, "meadow", 2000, {"title": "Meadow"})

    async def scenario():
        index = ScratchIndex(tmp_path, debounce=30)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
            assert [i["name"] for i in index.listing()] == ["meadow", "harbor"]

            read_names: list[str] = []
            real_read = scratch.read

            def spy_read(root, folder, files=None, *, fresh=False):
                read_names.append(folder.name)
                return real_read(root, folder, files, fresh=fresh)

            monkeypatch.setattr(scratch, "read", spy_read)
            monkeypatch.setattr(scratch, "items",
                                lambda *_, **__: pytest.fail("unexpected full scan"))

            # Repeated listing() uses memory only.
            assert [i["name"] for i in index.listing()] == ["meadow", "harbor"]
            assert read_names == []

            # Creating a new folder re-reads only that folder.
            ridge = _folder(tmp_path, "ridge", 3000, {"title": "Ridge"})
            await _wait_until(lambda: index.get("ridge") is not None)
            assert [i["name"] for i in index.listing()] == ["ridge", "meadow", "harbor"]
            assert set(read_names) == {"ridge"}

            # Modifying a nested asset and adding a thumbnail re-reads only ridge.
            read_names.clear()
            (ridge / "charts").mkdir()
            (ridge / "charts" / "plot.svg").write_text("<svg/>")
            (ridge / "thumb.webp").write_bytes(b"RIFF")
            await _wait_until(lambda: bool((index.get("ridge") or {}).get("thumb")))
            assert set(read_names) == {"ridge"}

            # Hidden files (.git, .meta.json.tmp, .archive) never trigger re-reads of live cards.
            read_names.clear()
            (tmp_path / "harbor" / ".git").mkdir()
            (tmp_path / "harbor" / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
            (tmp_path / "harbor" / ".meta.json.tmp").write_text("{}")
            _folder(tmp_path / ".archive", "archived", 4000, {"title": "Archived"})
            (tmp_path / "loose.html").write_text("loose")
            await asyncio.sleep(0.15)
            assert "harbor" not in read_names and "meadow" not in read_names

            # Deleting ridge removes it without touching harbor or meadow.
            read_names.clear()
            shutil.rmtree(ridge)
            await _wait_until(lambda: index.get("ridge") is None)
            assert [i["name"] for i in index.listing()] == ["meadow", "harbor"]
            assert "harbor" not in read_names and "meadow" not in read_names
        finally:
            await index.stop()
        assert not index.active

    asyncio.run(scenario())


def test_pending_folder_transitions_after_sixty_seconds_without_fs_event(tmp_path, monkeypatch):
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

    async def scenario():
        index = ScratchIndex(tmp_path, debounce=30)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
            by_name = {i["name"]: i for i in index.listing()}
            assert by_name["draft"]["pending"] and by_name["draft"]["href"] == "draft/"
            assert by_name["quiet"]["pending"] and not by_name["done"]["pending"]
            rev_before = index.revisions()["draft"]

            read_names: list[str] = []
            real_read = scratch.read
            monkeypatch.setattr(
                scratch, "read",
                lambda r, f, files=None, *, fresh=False: (
                    read_names.append(f.name) or real_read(r, f, files, fresh=fresh)
                ),
            )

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
        finally:
            await index.stop()

    asyncio.run(scenario())


def test_eager_refresh_reflects_archive_and_unarchive_immediately(tmp_path):
    _folder(tmp_path, "alpha", 1000, {"title": "Alpha"})
    _folder(tmp_path, "beta", 2000, {"title": "Beta"})

    async def scenario():
        # Huge debounce proves refresh() updates before watchfiles delivers anything.
        index = ScratchIndex(tmp_path, debounce=5000)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
            assert [i["name"] for i in index.listing()] == ["beta", "alpha"]
            assert scratch.act(tmp_path, "archive", ["alpha"]) == ["alpha"]
            index.refresh(["alpha"])
            assert [i["name"] for i in index.listing()] == ["beta"]
            assert [i["name"] for i in index.listing(archived=True)] == ["alpha"]

            assert scratch.act(tmp_path, "unarchive", ["alpha"]) == ["alpha"]
            index.refresh(["alpha"])
            assert [i["name"] for i in index.listing()] == ["beta", "alpha"]
        finally:
            await index.stop()

    asyncio.run(scenario())


def test_fallback_when_not_started_or_watcher_fails(tmp_path, monkeypatch):
    _folder(tmp_path, "solo", 1000, {"title": "Solo"})

    # 1. Never started: falls back transparently to on-disk scans.
    idle = ScratchIndex(tmp_path)
    assert not idle.active and idle.revisions() is None
    assert [i["name"] for i in idle.listing()] == ["solo"]
    assert idle.changes() == scratch.changes(tmp_path)
    assert idle.opened([], 5) == scratch.opened(tmp_path, [], 5)
    assert idle.get("solo")["title"] == "Solo"

    # 2. Watcher fails immediately (e.g. inotify watch limit hit).
    async def fail_immediately(*_a, **_kw):
        raise OSError("inotify watch limit reached")
        yield  # pragma: no cover

    monkeypatch.setattr(watchfiles, "awatch", fail_immediately)

    async def run_failed():
        broken = ScratchIndex(tmp_path)
        broken.start()
        assert not await asyncio.wait_for(broken.wait_ready(), 5.0)
        await broken.stop()
        assert not broken.active and broken.revisions() is None
        _folder(tmp_path, "after", 2000, {"title": "After"})
        assert [i["name"] for i in broken.listing()] == ["after", "solo"]

    asyncio.run(run_failed())

    # 3. Watcher fails mid-stream after seeding.
    gate = asyncio.Event()

    async def fail_later(*_a, **_kw):
        await gate.wait()
        raise OSError("queue overflow")
        yield  # pragma: no cover

    monkeypatch.setattr(watchfiles, "awatch", fail_later)

    async def run_midstream_crash():
        flaky = ScratchIndex(tmp_path)
        task = flaky.start()
        assert await asyncio.wait_for(flaky.wait_ready(), 5.0)
        assert flaky.active
        gate.set()
        await task
        assert not flaky.active and flaky.revisions() is None
        _folder(tmp_path, "recovered", 3000, {"title": "Recovered"})
        assert [i["name"] for i in flaky.listing()] == ["recovered", "after", "solo"]
        assert "recovered" in flaky.changes()

    asyncio.run(run_midstream_crash())


def test_copy_isolation_protects_cached_items(tmp_path):
    _folder(tmp_path, "card", 1000, {"title": "Original", "pane": "%1"})

    async def scenario():
        index = ScratchIndex(tmp_path, debounce=30)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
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
        finally:
            await index.stop()

    asyncio.run(scenario())


def test_changes_and_opened_match_scratch_without_rescanning(tmp_path, monkeypatch):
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

    async def scenario():
        index = ScratchIndex(tmp_path, debounce=30)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
            monkeypatch.setattr(scratch, "changes", lambda *_: pytest.fail("no scandir"))
            monkeypatch.setattr(scratch, "read", lambda *_: pytest.fail("no find"))
            assert index.changes() == {
                "edited": pytest.approx(now - 2),
                "marked": pytest.approx(now - 5),
                "seen": pytest.approx(now - 3600),
            }
            assert index.opened(visits, 5) == expected_opened
        finally:
            await index.stop()

    asyncio.run(scenario())


def test_push_manager_landed_uses_scratch_index_without_scandir(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    _folder(root, "old", 1000, {"title": "Old"})
    _folder(root, "wip", meta={"title": "Wip", "pane": "%1"}, page=None)
    monkeypatch.setattr(push.scratch, "made_in", lambda *_: True)

    async def scenario():
        index = ScratchIndex(root, debounce=30)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
            clock, watcher = [100.0], Watcher()
            watcher.states = [{"pane_id": "%1", "activity": "running", "tool": "claude",
                               "session": "dev", "window_name": "ui", "birth": "1"}]
            service, sender = manager(tmp_path, watcher, clock)
            service.scratch = root
            service.scratch_index = index
            shot, settled = [], []
            service.shoot = shot.append
            service.settled = lambda item: settled.append(item["name"])
            service.store.upsert(subscription())

            real_scandir = push.os.scandir
            monkeypatch.setattr(push.os, "scandir", lambda *_: pytest.fail("unexpected scandir"))

            service.landed()
            assert sender.payloads == [] and settled == ["old"]

            # Landing wip's index triggers Ready without scandir.
            (root / "wip" / "index.html").write_text("<title>Wip</title>")
            await _wait_until(lambda: not (index.get("wip") or {}).get("pending", True))
            service.landed()
            assert [p["title"] for p in sender.payloads] == ["Ready: Wip"]
            assert [i["name"] for i in shot] == ["wip"]
            assert settled == ["old", "wip"]

            # Stopping the index falls back to scandir without re-settling unchanged folders.
            monkeypatch.setattr(push.os, "scandir", real_scandir)
            await index.stop()
            service.landed()
            assert settled == ["old", "wip"]
        finally:
            await index.stop()

    asyncio.run(scenario())


def test_server_recent_scratch_uses_active_index(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    monkeypatch.setitem(server.app.state._state, "watcher", SimpleNamespace(states=[]))
    monkeypatch.setitem(server.app.state._state, "history", None)

    async def scenario():
        index = ScratchIndex(tmp_path, debounce=30)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)
            monkeypatch.setitem(server.app.state._state, "scratch_index", index)
            monkeypatch.setattr(scratch, "changes", lambda *_: pytest.fail("no scandir"))
            monkeypatch.setattr(scratch, "read", lambda *_: pytest.fail("no find"))
            recent = server._recent_scratch(5)
            assert len(recent) == 1 and recent[0]["title"] == "Harbor"
        finally:
            monkeypatch.setitem(server.app.state._state, "scratch_index", None)
            await index.stop()

    asyncio.run(scenario())


def test_find_binary_path_is_resolved_once(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    assert os.path.isabs(scratch._FIND)
    cmds: list[list[str]] = []
    real_run = scratch.subprocess.run
    monkeypatch.setattr(
        scratch.subprocess, "run",
        lambda cmd, **kw: cmds.append(cmd) or real_run(cmd, **kw),
    )
    assert [i["name"] for i in scratch.items(tmp_path)] == ["harbor"]
    assert cmds and cmds[0][0] == scratch._FIND


def test_single_folder_reads_and_mutations_use_active_index_without_find(tmp_path, monkeypatch):
    _folder(tmp_path, "harbor", 1000, {"title": "Harbor"})
    _folder(tmp_path, "meadow", 2000, {"title": "Meadow"})

    async def scenario():
        # Huge debounce proves scratch.act() and scratch.rewrite() refresh eagerly.
        index = ScratchIndex(tmp_path, debounce=5000)
        index.start()
        try:
            assert await asyncio.wait_for(index.wait_ready(), 5.0)

            real_run = scratch.subprocess.run
            find_calls: list[list[str]] = []

            def spy_run(cmd, **kw):
                find_calls.append(cmd)
                return real_run(cmd, **kw)

            monkeypatch.setattr(scratch.subprocess, "run", spy_run)

            # Single-folder reads (side_by_side, named, version, items) spawn ZERO find calls.
            card = scratch.read(tmp_path, tmp_path / "harbor")
            assert card and card["title"] == "Harbor"
            card["title"] = "Mutated"
            assert scratch.named(tmp_path, "harbor")["title"] == "Harbor"
            assert scratch.named(tmp_path, "missing") is None
            assert [i["name"] for i in scratch.items(tmp_path)] == ["meadow", "harbor"]
            assert scratch.version(tmp_path, "harbor") is not None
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
            assert [i["name"] for i in scratch.items(tmp_path)] == ["meadow"]
            assert find_calls == []
        finally:
            await index.stop()

        # Once stopped, the registry is cleared and reads transparently fall back to disk.
        assert scratch._active_index(tmp_path) is None
        assert scratch.named(tmp_path, "meadow")["title"] == "Meadow"
        assert len(find_calls) == 1

    asyncio.run(scenario())
