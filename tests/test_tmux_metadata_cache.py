"""Caching for tmux server metadata (server_uid, prefix_key, show_env) and binary lookup.

These calls run on hot paths (state encoding, watcher ticks, telemetry) and used to spawn
fresh tmux subprocesses (plus repeated PATH probes) on every call. Each cache must stay
isolated per tmux socket and never serve a dead or replaced server.
"""

import os
import shutil
import subprocess
import time

import pytest

import openbus.tmux as T


def _stat_line(pid: str, comm: str, state: str = "S", start_ticks: str = "123456") -> str:
    # /proc/<pid>/stat: fields 3..22 after ')'; index 0 is state, index 19 is starttime.
    middle = " ".join(["0"] * 18)
    return f"{pid} ({comm}) {state} {middle} {start_ticks} 0\n"


def test_server_uid_caches_while_same_tmux_process_is_alive(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), "4242\n")[1])

    stat = [_stat_line("4242", "tmux: server", "S", "9001")]
    monkeypatch.setattr(
        T, "proc_read",
        lambda pid, name: stat[0] if (pid, name) == ("4242", "stat") else "",
    )

    first = T.server_uid()
    assert first.endswith(":4242")
    assert len(calls) == 1

    # Repeated calls (including strict=True) hit cache without spawning tmux.
    clock[0] += 1.0
    assert T.server_uid() == first
    assert T.server_uid(strict=True) == first
    assert len(calls) == 1

    # Process exits -> immediate cache miss on next call.
    stat[0] = ""
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), "5151\n")[1])
    second = T.server_uid()
    assert second.endswith(":5151")
    assert second != first
    assert len(calls) == 2


def test_server_uid_invalidates_on_zombie_or_recycled_pid_or_ttl(monkeypatch):
    clock = [200.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), "4242\n")[1])

    stat = [_stat_line("4242", "tmux: server", "S", "9001")]
    monkeypatch.setattr(
        T, "proc_read",
        lambda pid, name: stat[0] if (pid, name) == ("4242", "stat") else "",
    )

    T.server_uid()
    assert len(calls) == 1

    # Zombie tmux server must NOT be treated as alive.
    stat[0] = _stat_line("4242", "tmux: server", "Z", "9001")
    T.server_uid()
    assert len(calls) == 2

    # Back to live, then recycled PID with different start_ticks -> miss.
    stat[0] = _stat_line("4242", "tmux: server", "S", "9001")
    T.server_uid()
    assert len(calls) == 3
    stat[0] = _stat_line("4242", "tmux: server", "S", "9999")
    T.server_uid()
    assert len(calls) == 4

    # Non-tmux process sharing the PID (or unit test fake PID like "1") -> never cached.
    stat[0] = _stat_line("4242", "systemd", "S", "9999")
    T.server_uid()
    T.server_uid()
    assert len(calls) == 6

    # TTL expiration forces a refresh even when process stays alive.
    stat[0] = _stat_line("4242", "tmux: server", "S", "7777")
    T.server_uid()
    assert len(calls) == 7
    clock[0] += T._SERVER_UID_TTL + 0.1
    T.server_uid()
    assert len(calls) == 8


def test_server_uid_isolates_by_socket(monkeypatch):
    clock = [300.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    pids = {"alpha": "4100", "beta": "4200"}
    monkeypatch.setattr(
        T, "_run",
        lambda argv: (calls.append(argv), f"{pids[os.environ['TMUXRC_TMUX_SOCKET']]}\n")[1],
    )
    monkeypatch.setattr(
        T, "proc_read",
        lambda pid, name: _stat_line(pid, "tmux: server", "S", f"8{pid}") if name == "stat" else "",
    )

    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    uid_a = T.server_uid()
    assert uid_a.endswith(":4100")
    assert T.server_uid() == uid_a
    assert len(calls) == 1

    # Switching socket must not return alpha's cached uid.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "beta")
    uid_b = T.server_uid()
    assert uid_b.endswith(":4200")
    assert len(calls) == 2

    # Switching back to alpha still hits alpha's cache.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    assert T.server_uid() == uid_a
    assert len(calls) == 2


def test_prefix_key_caches_within_ttl_and_isolates_by_socket(monkeypatch):
    clock = [400.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    reply = ["prefix C-a\n"]
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), reply[0])[1])

    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    assert T.prefix_key() == "C-a"
    assert T.prefix_key() == "C-a"
    assert len(calls) == 1

    # Socket switch misses cache.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "beta")
    reply[0] = "prefix C-b\n"
    assert T.prefix_key() == "C-b"
    assert len(calls) == 2

    # Back to alpha still hits within TTL; after TTL it refreshes.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    reply[0] = "prefix C-x\n"
    assert T.prefix_key() == "C-a"
    assert len(calls) == 2
    clock[0] += T._PREFIX_TTL + 0.1
    assert T.prefix_key() == "C-x"
    assert len(calls) == 3


def test_prefix_key_does_not_cache_failure(monkeypatch):
    def fail(_argv):
        raise subprocess.CalledProcessError(1, "tmux")

    monkeypatch.setattr(T, "_run", fail)
    assert T.prefix_key() == "C-b"

    monkeypatch.setattr(T, "_run", lambda _argv: "prefix C-a\n")
    assert T.prefix_key() == "C-a"


def test_show_env_caches_within_ttl_and_invalidates_on_set_env(monkeypatch):
    clock = [500.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    envs = {None: "HOME=/home/demo\n", "work": "TOOL_DIR=/a\n", "other": "TOOL_DIR=/b\n"}

    def fake_run(argv):
        calls.append(argv)
        if argv[0] == "show-environment":
            session = argv[2].lstrip("=") if argv[1] == "-t" else None
            return envs[session]
        return ""

    monkeypatch.setattr(T, "_run", fake_run)

    got = T.show_env("work")
    assert got == {"TOOL_DIR": "/a"}
    # Mutating the returned dict must not corrupt the cache.
    got["TOOL_DIR"] = "/mutated"
    assert T.show_env("work") == {"TOOL_DIR": "/a"}
    assert T.show_env("other") == {"TOOL_DIR": "/b"}
    assert len(calls) == 2  # one for work, one for other

    # set_env on "work" invalidates only "work", not "other".
    envs["work"] = "TOOL_DIR=/updated\n"
    T.set_env("TOOL_DIR", "/updated", session="work")
    assert T.show_env("other") == {"TOOL_DIR": "/b"}  # still cached
    assert T.show_env("work") == {"TOOL_DIR": "/updated"}  # refreshed
    assert len(calls) == 4  # +set_env +show_env("work")

    # Global set_env invalidates both global and session caches for this socket.
    envs[None] = "HOME=/home/new\n"
    envs["other"] = "TOOL_DIR=/b2\n"
    T.set_env("HOME", "/home/new")
    assert T.show_env() == {"HOME": "/home/new"}
    assert T.show_env("other") == {"TOOL_DIR": "/b2"}

    # After TTL, show_env refreshes.
    before = len(calls)
    envs["work"] = "TOOL_DIR=/after-ttl\n"
    clock[0] += T._SHOW_ENV_TTL + 0.1
    assert T.show_env("work") == {"TOOL_DIR": "/after-ttl"}
    assert len(calls) == before + 1


def test_show_env_does_not_cache_failure(monkeypatch):
    def fail(_argv):
        raise subprocess.CalledProcessError(1, "tmux")

    monkeypatch.setattr(T, "_run", fail)
    assert T.show_env("work") == {}

    monkeypatch.setattr(T, "_run", lambda _argv: "FOO=bar\n")
    assert T.show_env("work") == {"FOO": "bar"}


def test_tmux_bin_caches_per_path_and_respects_changes(monkeypatch, tmp_path):
    calls = []
    real_which = shutil.which

    def spy_which(name, path=None):
        calls.append((name, path))
        return real_which(name, path=path)

    monkeypatch.setattr(T.shutil, "which", spy_which)
    T._tmux_bin.cache_clear()

    dir_a, dir_b = tmp_path / "a", tmp_path / "b"
    for d in (dir_a, dir_b):
        d.mkdir()
        exe = d / "tmux"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)

    assert T._tmux_bin(str(dir_a)) == str(dir_a / "tmux")
    assert T._tmux_bin(str(dir_a)) == str(dir_a / "tmux")
    assert len(calls) == 1

    # Different PATH resolves the new binary without serving the old cached path.
    assert T._tmux_bin(str(dir_b)) == str(dir_b / "tmux")
    assert len(calls) == 2

    # Missing binary falls back to bare "tmux".
    empty = tmp_path / "empty"
    empty.mkdir()
    assert T._tmux_bin(str(empty)) == "tmux"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_real_isolated_tmux_server_uid_and_env_cache(monkeypatch, tmp_path):
    """End-to-end against an isolated tmux server: server_uid caches without re-forking,
    and killing the server invalidates server_uid and show_env immediately."""
    sock = f"tmuxrc-meta-{os.getpid()}-{tmp_path.name}"
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", sock)
    pane = None
    try:
        pane = T.new_session("demo", str(tmp_path), "sleep 30", env=T.safe_env())
        real_run = T._run
        calls = []
        monkeypatch.setattr(
            T, "_run",
            lambda args, **kw: (calls.append(args), real_run(args, **kw))[1],
        )

        uid = T.server_uid(strict=True)
        assert T.server_uid(strict=True) == uid
        assert T.server_uid() == uid
        assert sum(a[:1] == ["display-message"] for a in calls) == 1

        T.set_env("DEMO_VAR", "one", session="demo")
        assert T.show_env("demo")["DEMO_VAR"] == "one"
        assert T.show_env("demo")["DEMO_VAR"] == "one"
        assert sum(a[:1] == ["show-environment"] for a in calls) == 1

        T.set_env("DEMO_VAR", "two", session="demo")
        assert T.show_env("demo")["DEMO_VAR"] == "two"
        assert sum(a[:1] == ["show-environment"] for a in calls) == 2

        # Killing the sole pane stops the isolated server; cached uid & env must invalidate
        # via /proc liveness even without calling server_running().
        server_pid = uid.rpartition(":")[2]
        T.kill_window(pane)
        pane = None
        for _ in range(50):
            if T._tmux_server_birth(server_pid) is None:
                break
            time.sleep(0.05)
        assert T._tmux_server_birth(server_pid) is None
        with pytest.raises(subprocess.CalledProcessError):
            T.server_uid(strict=True)
        assert T.show_env("demo") == {}
    finally:
        if pane:
            clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
            subprocess.run(["tmux", "-L", sock, "kill-pane", "-t", pane], check=False,
                           env=clean_env)
