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
@pytest.mark.parametrize("cap", [True, False])
def test_sixteen_threads_share_two_arenas(tmp_path, cap):
    """In a fresh process (malloc_stats lists each arena), so the suite's allocator is left
    alone, with no .env or allocator settings of the developer's. Uncapped, the same threads
    take more than two: the probe tells the cap from no cap."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("MALLOC_", "GLIBC_"))}
    env.update(HOME=str(tmp_path), PYTHON_DOTENV_DISABLED="1")
    probe = _PROBE if cap else _PROBE.replace("server._cap_arenas()", "")
    run = subprocess.run([sys.executable, "-c", probe], env=env,
                         cwd=tmp_path, timeout=60, capture_output=True, text=True, check=True)
    arenas = run.stderr.count("Arena ")
    assert 1 <= arenas <= 2 if cap else arenas > 2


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
