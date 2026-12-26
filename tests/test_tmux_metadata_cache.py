"""Caching for tmux server metadata (server_uid, prefix_key, show_env) and binary lookup.

These calls run on hot paths (state encoding, watcher ticks, telemetry) and used to spawn
fresh tmux subprocesses (plus repeated PATH probes) on every call. Each cache must stay
isolated per tmux socket, stay tied to the verified live server + socket inode that
supplied it, and never serve a dead or replaced server.
"""

import os
import shutil
import subprocess
import tempfile
import time
from contextlib import suppress
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import openbus.restore as R
import openbus.server as S
import openbus.tmux as T


def _stat_line(pid: str, comm: str, state: str = "S", start_ticks: str = "123456") -> str:
    # /proc/<pid>/stat: fields 3..22 after ')'; index 0 is state, index 19 is starttime.
    middle = " ".join(["0"] * 18)
    return f"{pid} ({comm}) {state} {middle} {start_ticks} 0\n"


def _seed_live_server(monkeypatch, tmp_path, pid: str = "4242", ticks: str = "9001"):
    """Establish a verified live server identity + socket file for the current socket key."""
    sock = tmp_path / f"tmux-{pid}.sock"
    sock.touch()
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{sock},{pid},0")
    monkeypatch.setattr(
        T, "proc_read",
        lambda p, name: _stat_line(p, "tmux: server", "S", ticks)
        if (p, name) == (pid, "stat") else "",
    )
    prev = T._run
    monkeypatch.setattr(T, "_run", lambda _argv: f"{pid}\t{sock}\n")
    T.server_uid()
    monkeypatch.setattr(T, "_run", prev)
    return sock


def _named_socks(monkeypatch, tmp_path, *names: str) -> dict[str, str]:
    """Create `-L` socket files under TMUX_TMPDIR so _expected_socket_path matches."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    sock_dir = tmp_path / f"tmux-{os.getuid()}"
    sock_dir.mkdir(exist_ok=True)
    out = {}
    for name in names:
        path = sock_dir / name
        path.touch()
        out[name] = str(path)
    return out


def test_server_uid_caches_non_strict_and_verifies_on_strict(monkeypatch, tmp_path):
    clock = [100.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    sock = tmp_path / "a.sock"
    sock.touch()
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{sock},4242,0")
    calls = []
    reply = [f"4242\t{sock}\n"]
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), reply[0])[1])

    stats = {
        "4242": _stat_line("4242", "tmux: server", "S", "9001"),
        "5151": _stat_line("5151", "tmux: server", "S", "9002"),
    }
    monkeypatch.setattr(
        T, "proc_read",
        lambda pid, name: stats.get(pid, "") if name == "stat" else "",
    )

    first = T.server_uid()
    assert first.endswith(":4242")
    assert len(calls) == 1

    # Non-strict calls hit cache without spawning tmux.
    clock[0] += 1.0
    assert T.server_uid() == first
    assert len(calls) == 1

    # strict=True always verifies against the socket and refreshes the cache.
    assert T.server_uid(strict=True) == first
    assert len(calls) == 2
    assert T.server_uid() == first
    assert len(calls) == 2

    # Replacing the socket with a new inode invalidates even while PID 4242 stays alive.
    replacement = tmp_path / "a-new.sock"
    replacement.touch()
    replacement.replace(sock)
    reply[0] = f"5151\t{sock}\n"
    second = T.server_uid()
    assert second.endswith(":5151")
    assert second != first
    assert len(calls) == 3

    # Replacement server 5151 is now cached on non-strict calls.
    assert T.server_uid() == second
    assert len(calls) == 3

    # Exiting 5151 while keeping the socket inode unchanged invalidates immediately.
    stats.pop("5151")
    reply[0] = f"6161\t{sock}\n"
    third = T.server_uid()
    assert third.endswith(":6161")
    assert len(calls) == 4


def test_server_uid_does_not_cache_when_socket_swaps_mid_call(monkeypatch, tmp_path):
    """If the socket inode changes between the pre-call stat and the post-call stat,
    server_uid() must not cache the answering PID under the replacement socket's inode."""
    sock = tmp_path / "race.sock"
    sock.touch()
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{sock},4242,0")
    monkeypatch.setattr(
        T, "proc_read",
        lambda pid, name: _stat_line(pid, "tmux: server", "S", "9001")
        if (pid, name) == ("4242", "stat") else "",
    )
    calls = []

    def racing_run(argv):
        calls.append(argv)
        if len(calls) == 1:
            replacement = tmp_path / "race-new.sock"
            replacement.touch()
            replacement.replace(sock)
            return f"4242\t{sock}\n"
        return f"5151\t{sock}\n"

    monkeypatch.setattr(T, "_run", racing_run)

    first = T.server_uid()
    assert first.endswith(":4242")
    assert T._server_uid_cache[T._socket_key()][1] is None
    # Next call must re-query tmux rather than serving 4242 under the swapped inode.
    second = T.server_uid()
    assert second.endswith(":5151")
    assert len(calls) == 2


@pytest.mark.parametrize("first_call", ["server_uid", "prefix_key", "show_env"])
def test_symlink_socket_retarget_invalidates_uid_prefix_and_env(monkeypatch, tmp_path, first_call):
    """If $TMUX points to a symlink repointed from live server A to server B while A stays
    alive, whichever cached lookup runs first immediately invalidates and returns B."""
    sock_a, sock_b = tmp_path / "a.sock", tmp_path / "b.sock"
    sock_a.touch()
    sock_b.touch()
    link = tmp_path / "current.sock"
    link.symlink_to(sock_a)
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{link},4100,0")

    stats = {
        "4100": _stat_line("4100", "tmux: server", "S", "8100"),
        "4200": _stat_line("4200", "tmux: server", "S", "8200"),
    }
    monkeypatch.setattr(T, "proc_read", lambda pid, name: stats.get(pid, "")
                        if name == "stat" else "")
    active = ["a"]
    calls = []

    def fake_run(argv):
        calls.append(argv)
        if argv[0] == "display-message":
            return f"4100\t{sock_a}\n" if active[0] == "a" else f"4200\t{sock_b}\n"
        if argv[0] == "show-options":
            return "prefix C-a\n" if active[0] == "a" else "prefix C-x\n"
        if argv[0] == "show-environment":
            return "DEMO=from-A\n" if active[0] == "a" else "DEMO=from-B\n"
        raise AssertionError(f"unexpected call: {argv}")

    monkeypatch.setattr(T, "_run", fake_run)

    uid_a = T.server_uid()
    assert uid_a.endswith(":4100")
    assert T.prefix_key() == "C-a"
    assert T.show_env("demo") == {"DEMO": "from-A"}

    lookups = {
        "server_uid": (T.server_uid, uid_a, lambda v: v.endswith(":4200") and v != uid_a),
        "prefix_key": (T.prefix_key, "C-a", lambda v: v == "C-x"),
        "show_env": (lambda: T.show_env("demo"), {"DEMO": "from-A"},
                     lambda v: v == {"DEMO": "from-B"}),
    }

    # Before retargeting, the selected lookup hits the warm cache with zero tmux calls.
    calls.clear()
    fn, expected_a, check_b = lookups[first_call]
    assert fn() == expected_a
    assert calls == []

    # Repoint the symlink to B while A's process and socket file remain untouched.
    repoint = tmp_path / "current-new.sock"
    repoint.symlink_to(sock_b)
    repoint.replace(link)
    active[0] = "b"

    # Whichever lookup runs first immediately misses cache and returns B's value.
    assert check_b(fn())
    assert len(calls) == 1
    assert T.prefix_key() == "C-x"
    assert T.show_env("demo") == {"DEMO": "from-B"}
    uid_b = T.server_uid()
    assert uid_b.endswith(":4200")
    assert uid_b != uid_a


def test_server_uid_invalidates_on_zombie_or_recycled_pid_or_ttl(monkeypatch, tmp_path):
    clock = [200.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    sock = tmp_path / "b.sock"
    sock.touch()
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{sock},4242,0")
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), f"4242\t{sock}\n")[1])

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

    # TTL expiration forces a refresh even when process and socket stay alive.
    stat[0] = _stat_line("4242", "tmux: server", "S", "7777")
    T.server_uid()
    assert len(calls) == 7
    clock[0] += T._SERVER_UID_TTL + 0.1
    T.server_uid()
    assert len(calls) == 8


def test_server_uid_isolates_by_socket(monkeypatch, tmp_path):
    clock = [300.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    socks = _named_socks(monkeypatch, tmp_path, "alpha", "beta")
    pids = {"alpha": "4100", "beta": "4200"}
    monkeypatch.setattr(
        T, "_run",
        lambda argv: (
            calls.append(argv),
            f"{pids[os.environ['TMUXRC_TMUX_SOCKET']]}\t{socks[os.environ['TMUXRC_TMUX_SOCKET']]}\n",
        )[1],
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


def test_prefix_and_env_do_not_cache_without_verified_server(monkeypatch):
    calls = []

    def fake_run(argv):
        calls.append(argv)
        return "prefix C-a\n" if argv[0] == "show-options" else "A=1\n"

    monkeypatch.setattr(T, "_run", fake_run)
    assert T.prefix_key() == "C-a"
    assert T.prefix_key() == "C-a"
    assert T.show_env("work") == {"A": "1"}
    assert T.show_env("work") == {"A": "1"}
    # No verified server_uid yet -> every call queries tmux directly.
    assert len(calls) == 4


def test_prefix_key_caches_within_ttl_and_isolates_by_socket(monkeypatch, tmp_path):
    clock = [400.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    reply = ["prefix C-a\n"]
    socks = _named_socks(monkeypatch, tmp_path, "alpha", "beta")
    pids = {"alpha": "4100", "beta": "4200"}
    monkeypatch.setattr(
        T, "proc_read",
        lambda pid, name: _stat_line(pid, "tmux: server", "S", f"8{pid}") if name == "stat" else "",
    )

    def fake_run(argv):
        calls.append(argv)
        if argv[0] == "display-message":
            name = os.environ["TMUXRC_TMUX_SOCKET"]
            return f"{pids[name]}\t{socks[name]}\n"
        return reply[0]

    monkeypatch.setattr(T, "_run", fake_run)

    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    T.server_uid()
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "beta")
    T.server_uid()
    calls.clear()

    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    assert T.prefix_key() == "C-a"
    assert T.prefix_key() == "C-a"
    assert len(calls) == 1

    # Socket switch misses cache.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "beta")
    reply[0] = "prefix C-b\n"
    assert T.prefix_key() == "C-b"
    assert len(calls) == 2

    # Back to alpha still hits within TTL; TTL expiration refreshes.
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", "alpha")
    reply[0] = "prefix C-x\n"
    assert T.prefix_key() == "C-a"
    assert len(calls) == 2
    clock[0] += T._PREFIX_TTL + 0.1
    assert T.prefix_key() == "C-x"
    assert len(calls) == 3


def test_prefix_key_does_not_cache_failure(monkeypatch, tmp_path):
    _seed_live_server(monkeypatch, tmp_path)

    def fail(_argv):
        raise subprocess.CalledProcessError(1, "tmux")

    monkeypatch.setattr(T, "_run", fail)
    assert T.prefix_key() == "C-b"

    monkeypatch.setattr(T, "_run", lambda _argv: "prefix C-a\n")
    assert T.prefix_key() == "C-a"


def test_send_prefix_uses_tmux_send_prefix_never_guesses(monkeypatch):
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv: calls.append(argv) or "")
    monkeypatch.setattr(T, "find_pane", lambda _p: T.Pane("w", "0", "w", "0", "%1", "bash", "t"))
    monkeypatch.setattr(S, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(S.app.state, "watcher", SimpleNamespace(
        states=[], pane_birth=lambda _p: "1", note_input=lambda *_a, **_k: None,
        request_reparse=lambda _p: None,
    ), raising=False)

    client = TestClient(S.app)
    r = client.post("/api/panes/%251/send", json={
        "keys": "C-b", "prefix": True, "enter": False, "literal": False,
    })
    assert r.status_code == 200
    assert calls == [["send-prefix", "-t", "%1"]]


def test_show_env_caches_normalizes_empty_session_and_supports_fresh(monkeypatch, tmp_path):
    clock = [500.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    _seed_live_server(monkeypatch, tmp_path)
    calls = []
    envs = {None: "HOME=/home/demo\n", "work": "TOOL_DIR=/a\n", "other": "TOOL_DIR=/b\n"}

    def fake_run(argv):
        calls.append(argv)
        if argv[0] == "show-environment":
            session = argv[2].lstrip("=") if argv[1] == "-t" else None
            return envs[session]
        return ""

    monkeypatch.setattr(T, "_run", fake_run)

    # Empty string and None share one global cache entry.
    assert T.show_env("") == {"HOME": "/home/demo"}
    assert T.show_env(None) == {"HOME": "/home/demo"}
    assert len(calls) == 1

    got = T.show_env("work")
    assert got == {"TOOL_DIR": "/a"}
    # Mutating the returned dict must not corrupt the cache.
    got["TOOL_DIR"] = "/mutated"
    assert T.show_env("work") == {"TOOL_DIR": "/a"}
    assert T.show_env("other") == {"TOOL_DIR": "/b"}
    assert len(calls) == 3  # global, work, other

    # fresh=True bypasses cache and updates it.
    envs["work"] = "TOOL_DIR=/fresh\n"
    assert T.show_env("work", fresh=True) == {"TOOL_DIR": "/fresh"}
    assert T.show_env("work") == {"TOOL_DIR": "/fresh"}
    assert len(calls) == 4

    # set_env on "work" invalidates only "work", not "other".
    envs["work"] = "TOOL_DIR=/updated\n"
    T.set_env("TOOL_DIR", "/updated", session="work")
    assert T.show_env("other") == {"TOOL_DIR": "/b"}  # still cached
    assert T.show_env("work") == {"TOOL_DIR": "/updated"}  # refreshed
    assert len(calls) == 6  # +set_env +show_env("work")

    # Global set_env (including session="") invalidates global and session caches.
    envs[None] = "HOME=/home/new\n"
    envs["other"] = "TOOL_DIR=/b2\n"
    T.set_env("HOME", "/home/new", session="")
    assert T.show_env() == {"HOME": "/home/new"}
    assert T.show_env("other") == {"TOOL_DIR": "/b2"}

    # After TTL, show_env refreshes.
    before = len(calls)
    envs["work"] = "TOOL_DIR=/after-ttl\n"
    clock[0] += T._SHOW_ENV_TTL + 0.1
    assert T.show_env("work") == {"TOOL_DIR": "/after-ttl"}
    assert len(calls) == before + 1


def test_show_env_does_not_cache_failure(monkeypatch, tmp_path):
    _seed_live_server(monkeypatch, tmp_path)

    def fail(_argv):
        raise subprocess.CalledProcessError(1, "tmux")

    monkeypatch.setattr(T, "_run", fail)
    assert T.show_env("work") == {}

    monkeypatch.setattr(T, "_run", lambda _argv: "FOO=bar\n")
    assert T.show_env("work") == {"FOO": "bar"}


def test_restore_session_accounts_reads_live_env_past_cache(monkeypatch, tmp_path):
    _seed_live_server(monkeypatch, tmp_path)
    env = ["CLAUDE_CONFIG_DIR=/acct-a\n"]
    monkeypatch.setattr(T, "_run", lambda _argv: env[0])
    assert T.show_env("work") == {"CLAUDE_CONFIG_DIR": "/acct-a"}
    env[0] = "CLAUDE_CONFIG_DIR=/acct-b\n"
    assert T.show_env("work") == {"CLAUDE_CONFIG_DIR": "/acct-a"}  # cache is warm
    assert R._session_accounts("work") == {"claude": "/acct-b"}


def test_tmux_bin_caches_expires_recovers_and_defers_for_prefix_wrappers(monkeypatch, tmp_path):
    clock = [600.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: clock[0])
    calls = []
    real_which = shutil.which

    def spy_which(name, path=None):
        calls.append((name, path))
        return real_which(name, path=path)

    monkeypatch.setattr(T.shutil, "which", spy_which)
    T.clear_metadata_cache()

    dir_a, dir_b, dir_first = tmp_path / "a", tmp_path / "b", tmp_path / "first"
    dir_first.mkdir()
    for d, out in ((dir_a, "from-a"), (dir_b, "from-b")):
        d.mkdir()
        exe = d / "tmux"
        exe.write_text(f"#!/bin/sh\necho {out}\n")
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

    # A newly installed preferred binary earlier on PATH is picked up after _TMUX_BIN_TTL.
    combo = f"{dir_first}{os.pathsep}{dir_a}"
    assert T._tmux_bin(combo) == str(dir_a / "tmux")
    preferred = dir_first / "tmux"
    preferred.write_text("#!/bin/sh\necho from-first\n")
    preferred.chmod(0o755)
    assert T._tmux_bin(combo) == str(dir_a / "tmux")  # still cached within TTL
    clock[0] += T._TMUX_BIN_TTL + 0.1
    assert T._tmux_bin(combo) == str(preferred)

    # If a cached executable disappears under the same PATH and the next PATH entry is a
    # broken executable shim, retrying with bare "tmux" skips the broken shim and succeeds
    # via the third working installation in the same _run() call.
    dir_broken = tmp_path / "broken"
    dir_broken.mkdir()
    broken = dir_broken / "tmux"
    broken.write_text("#!/nonexistent/interp\n")
    broken.chmod(0o755)
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("PATH", f"{dir_a}{os.pathsep}{dir_broken}{os.pathsep}{dir_b}")
    assert T._run(["-V"]).strip() == "from-a"
    (dir_a / "tmux").unlink()
    assert T._run(["-V"]).strip() == "from-b"

    # If the cached binary's parent directory is replaced by a regular file (ENOTDIR),
    # the same _run() call falls back to bare "tmux" and reaches the next PATH entry.
    dir_notdir = tmp_path / "notdir"
    dir_notdir.mkdir()
    notdir_bin = dir_notdir / "tmux"
    notdir_bin.write_text("#!/bin/sh\necho from-notdir\n")
    notdir_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{dir_notdir}{os.pathsep}{dir_b}")
    assert T._run(["-V"]).strip() == "from-notdir"
    shutil.rmtree(dir_notdir)
    dir_notdir.write_text("regular file")
    assert T._run(["-V"]).strip() == "from-b"

    # If a cached executable is malformed (no shebang / invalid ELF -> ENOEXEC),
    # _run() falls back once to bare "tmux" and succeeds via the next PATH entry.
    dir_badfmt = tmp_path / "badfmt"
    dir_badfmt.mkdir()
    badfmt_bin = dir_badfmt / "tmux"
    badfmt_bin.write_bytes(b"\x7fELF\x00invalid")
    badfmt_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{dir_badfmt}{os.pathsep}{dir_b}")
    assert T._run(["-V"]).strip() == "from-b"

    # If the cached path fails to start (e.g. broken shim) and shutil.which still picks it,
    # _run falls back once to bare "tmux" so PATH search can reach the next installation.
    monkeypatch.setenv("PATH", f"{dir_broken}{os.pathsep}{dir_b}")
    attempts = []

    def fake_subproc(cmd, **kw):
        attempts.append(cmd[0])
        if cmd[0] != "tmux":
            raise FileNotFoundError(cmd[0])
        return SimpleNamespace(stdout="fallback-ok\n")

    monkeypatch.setattr(T.subprocess, "run", fake_subproc)
    assert T._run(["-V"]).strip() == "fallback-ok"
    assert attempts == [str(dir_broken / "tmux"), "tmux"]

    # Wrapper launches (e.g. systemd-run --scope) pass plain "tmux" so the wrapper resolves
    # PATH fresh instead of pinning a cached executable path.
    seen = []
    monkeypatch.setattr(
        T.subprocess, "run",
        lambda cmd, **kw: (seen.append(cmd), SimpleNamespace(stdout="ok"))[1],
    )
    T._run(["new-session"], prefix=["/usr/bin/systemd-run", "--user", "--scope"])
    assert seen == [["/usr/bin/systemd-run", "--user", "--scope", "tmux", "new-session"]]


def _start_isolated_tmux(monkeypatch, sock: str, cwd: str) -> str:
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", sock)
    clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    # -f /dev/null keeps developer ~/.tmux.conf (e.g. exit-empty off) out of the test server.
    return subprocess.run(
        ["tmux", "-f", "/dev/null", "-L", sock, "new-session", "-d", "-P", "-F", "#{pane_id}",
         "-s", "demo", "-c", cwd, "sleep 30"],
        capture_output=True, text=True, check=True, env=clean_env,
    ).stdout.strip()


def _wait_server_exit(server_pid: str) -> None:
    for _ in range(50):
        if T._tmux_server_birth(server_pid) is None:
            break
        time.sleep(0.05)
    assert T._tmux_server_birth(server_pid) is None


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_real_isolated_tmux_show_env_invalidates_on_server_exit(monkeypatch, tmp_path):
    """End-to-end against an isolated tmux server: server_uid and show_env cache without
    re-forking, and killing the server invalidates show_env on the very first call."""
    sock = f"tmuxrc-env-{os.getpid()}-{tmp_path.name}"
    pane = None
    try:
        pane = _start_isolated_tmux(monkeypatch, sock, str(tmp_path))
        real_run = T._run
        calls = []
        monkeypatch.setattr(
            T, "_run",
            lambda args, **kw: (calls.append(args), real_run(args, **kw))[1],
        )

        uid = T.server_uid(strict=True)
        assert T.server_uid() == uid
        assert sum(a[:1] == ["display-message"] for a in calls) == 1

        T.set_env("DEMO_VAR", "one", session="demo")
        assert T.show_env("demo")["DEMO_VAR"] == "one"
        assert T.show_env("demo")["DEMO_VAR"] == "one"
        assert sum(a[:1] == ["show-environment"] for a in calls) == 1

        T.set_env("DEMO_VAR", "two", session="demo")
        assert T.show_env("demo")["DEMO_VAR"] == "two"
        assert sum(a[:1] == ["show-environment"] for a in calls) == 2

        # Kill the sole pane and call show_env() FIRST (before server_uid()) so it must
        # detect the dead server on its own rather than riding server_uid()'s invalidation.
        server_pid = uid.rpartition(":")[2]
        T.kill_window(pane)
        pane = None
        _wait_server_exit(server_pid)
        assert T.show_env("demo") == {}
        with pytest.raises(subprocess.CalledProcessError):
            T.server_uid(strict=True)
    finally:
        if pane:
            clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
            subprocess.run(["tmux", "-L", sock, "kill-pane", "-t", pane], check=False,
                           env=clean_env)


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_real_isolated_tmux_prefix_key_invalidates_on_server_exit(monkeypatch, tmp_path):
    """prefix_key() caches against a live server and invalidates immediately as the first
    call after that server exits."""
    sock = f"tmuxrc-pfx-{os.getpid()}-{tmp_path.name}"
    pane = None
    try:
        pane = _start_isolated_tmux(monkeypatch, sock, str(tmp_path))
        T._run(["set-option", "-g", "prefix", "C-a"])
        real_run = T._run
        calls = []
        monkeypatch.setattr(
            T, "_run",
            lambda args, **kw: (calls.append(args), real_run(args, **kw))[1],
        )

        uid = T.server_uid(strict=True)
        assert T.prefix_key() == "C-a"
        assert T.prefix_key() == "C-a"
        assert sum(a[:1] == ["show-options"] for a in calls) == 1

        server_pid = uid.rpartition(":")[2]
        T.kill_window(pane)
        pane = None
        _wait_server_exit(server_pid)
        # First call after server exit is prefix_key() — must not return stale "C-a".
        assert T.prefix_key() == "C-b"
    finally:
        if pane:
            clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
            subprocess.run(["tmux", "-L", sock, "kill-pane", "-t", pane], check=False,
                           env=clean_env)


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
def test_real_isolated_tmux_unlinked_socket_replacement(monkeypatch, tmp_path):
    """If server A stays alive while its socket is moved aside and server B binds the same
    socket path, cached prefix_key/show_env/server_uid must never serve A's values or
    store B's reply under A's identity."""
    sock = f"tmuxrc-swap-{os.getpid()}-{tmp_path.name}"
    pane_a: str | None = None
    pane_b: str | None = None
    sock_a_moved: str | None = None
    clean_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        pane_a = _start_isolated_tmux(monkeypatch, sock, str(tmp_path))
        T._run(["set-option", "-g", "prefix", "C-a"])
        T.set_env("DEMO_VAR", "from-A", session="demo")

        uid_a = T.server_uid(strict=True)
        pid_a = uid_a.rpartition(":")[2]
        sock_path = T._run(["display-message", "-p", "#{socket_path}"]).strip()
        assert T.prefix_key() == "C-a"
        assert T.show_env("demo")["DEMO_VAR"] == "from-A"

        # Reserve a unique shorter basename in the same directory so os.rename never hits
        # EXDEV, never collides, and keeps sun_path shorter than sock_path.
        fd, moved = tempfile.mkstemp(dir=os.path.dirname(sock_path), prefix="t")
        os.close(fd)
        try:
            assert len(moved) <= len(sock_path)
            os.rename(sock_path, moved)
        except Exception:
            os.unlink(moved)
            raise
        sock_a_moved = moved
        pane_b = _start_isolated_tmux(monkeypatch, sock, str(tmp_path))
        subprocess.run(["tmux", "-L", sock, "set-option", "-g", "prefix", "C-x"],
                       check=True, env=clean_env)
        subprocess.run(["tmux", "-L", sock, "set-environment", "-t", "=demo",
                        "DEMO_VAR", "from-B"], check=True, env=clean_env)

        # Server A is still alive, yet socket inode changed -> immediate cache invalidation.
        assert T._tmux_server_birth(pid_a) is not None
        assert T.prefix_key() == "C-x"
        assert T.show_env("demo")["DEMO_VAR"] == "from-B"
        # B's reply must not have been stored under A's invalidated identity.
        assert T._prefix_cache == {}
        assert T._env_cache == {}

        uid_b = T.server_uid()
        assert uid_b != uid_a
        assert T.prefix_key() == "C-x"
        assert T.show_env("demo")["DEMO_VAR"] == "from-B"
    finally:
        if pane_b:
            subprocess.run(["tmux", "-L", sock, "kill-pane", "-t", pane_b], check=False,
                           env=clean_env)
        if pane_a:
            target = ["-S", sock_a_moved] if sock_a_moved else ["-L", sock]
            subprocess.run(["tmux", *target, "kill-pane", "-t", pane_a], check=False,
                           env=clean_env)
        if sock_a_moved:
            with suppress(FileNotFoundError):
                os.unlink(sock_a_moved)


def test_a_process_start_follows_a_clock_correction(monkeypatch):
    clock = {"wall": 10_000.0}
    monkeypatch.setattr(T.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(T.time, "clock_gettime", lambda _c: 4_000.0)
    ticks = str(100 * os.sysconf("SC_CLK_TCK"))  # 100 s after boot
    first = T.started_at(ticks)
    clock["wall"] -= 120  # the clock set back two minutes, time since boot unchanged
    assert (first, T.started_at(ticks)) == (6_100.0, 5_980.0)
