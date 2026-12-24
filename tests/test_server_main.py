"""The daemon's entry point tunes the process before it serves."""

import sys

import uvicorn

from openbus import server


def test_main_caps_malloc_arenas_before_serving(monkeypatch):
    """Two malloc arenas, set before uvicorn starts any thread: each arena keeps what its
    threads freed, so dozens of threads on glibc's default (8 per core) grow the daemon."""
    calls = []

    class Libc:
        def mallopt(self, *args):
            calls.append(args)

    monkeypatch.setattr(server.ctypes, "CDLL", lambda _name: Libc())
    monkeypatch.setattr(sys, "argv", ["openbus.server"])
    monkeypatch.setattr(sys, "setswitchinterval", lambda _seconds: None)  # process-wide
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kw: calls.append("serve"))
    server.main()
    assert calls == [(-8, 2), "serve"]
