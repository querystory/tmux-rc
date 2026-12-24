"""The serving process caps glibc's malloc arenas before its threads start."""

import asyncio
import platform

import pytest

from openbus import server


@pytest.mark.skipif(platform.libc_ver()[0] != "glibc", reason="glibc only")
def test_arenas_are_capped_on_glibc(monkeypatch):
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    monkeypatch.delenv("GLIBC_TUNABLES", raising=False)
    assert server._cap_arenas()


@pytest.mark.parametrize(("name", "value"), [("MALLOC_ARENA_MAX", "1"),
                                             ("GLIBC_TUNABLES", "glibc.malloc.arena_max=1")])
def test_an_operators_limit_stands(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    monkeypatch.setattr(server.ctypes, "CDLL", lambda _name: pytest.fail("set anyway"))
    assert not server._cap_arenas()


def test_the_cap_comes_before_the_watcher(monkeypatch, tmp_path):
    seen = []

    async def nothing(*_args):
        pass

    monkeypatch.setenv("TMUXRC_HISTORY_DB", str(tmp_path / "history.sqlite3"))
    for name in ("TMUXRC_MENTIONS_DIR", "TMUXRC_PEERS"):  # never the developer's notes or peers
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "_cap_arenas", lambda: seen.append("cap"))
    monkeypatch.setattr(server.Watcher, "start", lambda _self: seen.append("start"))
    monkeypatch.setattr(server.Watcher, "stop", nothing)
    monkeypatch.setattr(server, "_advertise_scratch", lambda: None)  # never the live tmux

    async def check():
        async with server.lifespan(server.app):
            pass

    asyncio.run(check())
    assert seen == ["cap", "start"]
