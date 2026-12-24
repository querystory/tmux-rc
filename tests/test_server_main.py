"""The serving process caps glibc's malloc arenas before its threads start."""

import asyncio
import os
import platform
import subprocess
import sys

import pytest

from openbus import server

_PROBE = """
import ctypes, sys, threading
from openbus import server
server._cap_arenas()
gate = threading.Barrier(16)
def work():
    gate.wait()  # all at once: each would take an arena of its own
    keep = [bytearray(4096) for _ in range(2000)]
threads = [threading.Thread(target=work) for _ in range(16)]
for t in threads: t.start()
for t in threads: t.join()
ctypes.CDLL(None).malloc_stats()
"""


@pytest.mark.skipif(platform.libc_ver()[0] != "glibc", reason="glibc only")
@pytest.mark.parametrize(("env", "most"), [({}, 2), ({"MALLOC_ARENA_MAX": "1"}, 1),
                                           ({"MALLOC_ARENA_MAX": ""}, 2)])
def test_sixteen_threads_share_the_capped_arenas(env, most):
    """Measured in a fresh process (malloc_stats lists each arena), so the suite's own
    allocator is left alone. MALLOC_ARENA_MAX as .env leaves it: too late for glibc."""
    base = {k: v for k, v in os.environ.items() if k not in ("MALLOC_ARENA_MAX", "GLIBC_TUNABLES")}
    run = subprocess.run([sys.executable, "-c", _PROBE], env={**base, **env}, timeout=60,
                         capture_output=True, text=True, check=True)
    assert 1 <= run.stderr.count("Arena ") <= most


@pytest.mark.parametrize("tunables", ["glibc.malloc.arena_max=1",
                                      "glibc.malloc.tcache_count=0:glibc.malloc.arena_max=4"])
def test_a_tunable_glibc_applied_at_start_stands(monkeypatch, tunables):
    monkeypatch.setenv("GLIBC_TUNABLES", tunables)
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
