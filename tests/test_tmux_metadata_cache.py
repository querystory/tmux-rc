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
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import openbus.restore as R
import openbus.server as S
import openbus.tmux as T
from tests.helpers import executable, until


def _stat_line(pid: str, comm: str = "tmux: server", state: str = "S", ticks: str = "9001") -> str:
    # /proc/<pid>/stat: fields 3..22 after ')'; index 0 is state, index 19 is starttime.
    middle = " ".join(["0"] * 18)
    return f"{pid} ({comm}) {state} {middle} {ticks} 0\n"


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(T.time, "monotonic", lambda: now[0])
    return now


def _processes(monkeypatch, *pids: str) -> dict[str, str]:
    """The live tmux servers, as /proc shows them: each pid's stat line, to change or drop."""
    stats = {pid: _stat_line(pid) for pid in pids}
    monkeypatch.setattr(T, "proc_read",
                        lambda pid, name: stats.get(pid, "") if name == "stat" else "")
    return stats


def _answers(monkeypatch, reply) -> list[list[str]]:
    """tmux answers `reply(argv)`; every argv it was asked."""
    calls: list[list[str]] = []
    monkeypatch.setattr(T, "_run", lambda argv: (calls.append(argv), reply(argv))[1])
    return calls


def _in_tmux(monkeypatch, sock, pid: str = "4242"):
    """The daemon's own $TMUX names `sock`, served by `pid`."""
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("TMUX", f"{sock},{pid},0")


def _seed_live_server(monkeypatch, tmp_path):
    """Establish a verified live server identity + socket file for the current socket key."""
    sock = tmp_path / "tmux-4242.sock"
    sock.touch()
    _in_tmux(monkeypatch, sock)
    _processes(monkeypatch, "4242")
    _answers(monkeypatch, lambda _argv: f"4242\t{sock}\n")
    T.server_uid()


def _repoint(path, make):
    """Replace `path` atomically with what `make(staged)` creates: a new inode."""
    staged = path.with_name(f"{path.name}.new")
    make(staged)
    staged.replace(path)


def _two_servers(monkeypatch, tmp_path):
    """Live servers on the `-L` sockets alpha and beta, their files where _expected_socket_path
    looks. What display-message answers on the current one."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUX_TMPDIR", str(tmp_path))
    sock_dir = tmp_path / f"tmux-{os.getuid()}"
    sock_dir.mkdir()
    pids = {"alpha": "4100", "beta": "4200"}
    for name in pids:
        (sock_dir / name).touch()
    _processes(monkeypatch, *pids.values())

    def identity(_argv):
        name = os.environ["TMUXRC_TMUX_SOCKET"]
        return f"{pids[name]}\t{sock_dir / name}\n"
    return identity


def test_server_uid_caches_non_strict_and_verifies_on_strict(monkeypatch, tmp_path, clock):
    sock = tmp_path / "a.sock"
    sock.touch()
    _in_tmux(monkeypatch, sock)
    pid = ["4242"]
    calls = _answers(monkeypatch, lambda _argv: f"{pid[0]}\t{sock}\n")
    stats = _processes(monkeypatch, "4242", "5151")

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
    _repoint(sock, Path.touch)
    pid[0] = "5151"
    second = T.server_uid()
    assert second.endswith(":5151")
    assert second != first
    assert len(calls) == 3

    # Replacement server 5151 is now cached on non-strict calls.
    assert T.server_uid() == second
    assert len(calls) == 3

    # Exiting 5151 while keeping the socket inode unchanged invalidates immediately.
    stats.pop("5151")
    pid[0] = "6161"
    third = T.server_uid()
    assert third.endswith(":6161")
    assert len(calls) == 4


def test_server_uid_does_not_cache_when_socket_swaps_mid_call(monkeypatch, tmp_path):
    """If the socket inode changes between the pre-call stat and the post-call stat,
    server_uid() must not cache the answering PID under the replacement socket's inode."""
    sock = tmp_path / "race.sock"
    sock.touch()
    _in_tmux(monkeypatch, sock)
    _processes(monkeypatch, "4242")

    def racing(_argv):
        if len(calls) == 1:
            _repoint(sock, Path.touch)
            return f"4242\t{sock}\n"
        return f"5151\t{sock}\n"

    calls = _answers(monkeypatch, racing)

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
    _in_tmux(monkeypatch, link, "4100")
    _processes(monkeypatch, "4100", "4200")
    replies = {"display-message": f"4100\t{sock_a}\n", "show-options": "prefix C-a\n",
               "show-environment": "DEMO=from-A\n"}
    calls = _answers(monkeypatch, lambda argv: replies[argv[0]])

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
    _repoint(link, lambda staged: staged.symlink_to(sock_b))
    replies.update({"display-message": f"4200\t{sock_b}\n", "show-options": "prefix C-x\n",
                    "show-environment": "DEMO=from-B\n"})

    # Whichever lookup runs first immediately misses cache and returns B's value.
    assert check_b(fn())
    assert len(calls) == 1
    assert T.prefix_key() == "C-x"
    assert T.show_env("demo") == {"DEMO": "from-B"}
    uid_b = T.server_uid()
    assert uid_b.endswith(":4200")
    assert uid_b != uid_a


def test_server_uid_invalidates_on_zombie_or_recycled_pid_or_ttl(monkeypatch, tmp_path, clock):
    sock = tmp_path / "b.sock"
    sock.touch()
    _in_tmux(monkeypatch, sock)
    calls = _answers(monkeypatch, lambda _argv: f"4242\t{sock}\n")
    stats = _processes(monkeypatch, "4242")

    T.server_uid()
    assert len(calls) == 1

    # Zombie tmux server must NOT be treated as alive.
    stats["4242"] = _stat_line("4242", state="Z")
    T.server_uid()
    assert len(calls) == 2

    # Back to live, then recycled PID with different start_ticks -> miss.
    stats["4242"] = _stat_line("4242")
    T.server_uid()
    assert len(calls) == 3
    stats["4242"] = _stat_line("4242", ticks="9999")
    T.server_uid()
    assert len(calls) == 4

    # Non-tmux process sharing the PID (or unit test fake PID like "1") -> never cached.
    stats["4242"] = _stat_line("4242", "systemd", ticks="9999")
    T.server_uid()
    T.server_uid()
    assert len(calls) == 6

    # TTL expiration forces a refresh even when process and socket stay alive.
    stats["4242"] = _stat_line("4242", ticks="7777")
    T.server_uid()
    assert len(calls) == 7
    clock[0] += T._SERVER_UID_TTL + 0.1
    T.server_uid()
    assert len(calls) == 8


def test_server_uid_isolates_by_socket(monkeypatch, tmp_path):
    calls = _answers(monkeypatch, _two_servers(monkeypatch, tmp_path))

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
    calls = _answers(monkeypatch, lambda argv: "prefix C-a\n" if argv[0] == "show-options"
                     else "A=1\n")
    assert T.prefix_key() == "C-a"
    assert T.prefix_key() == "C-a"
    assert T.show_env("work") == {"A": "1"}
    assert T.show_env("work") == {"A": "1"}
    # No verified server_uid yet -> every call queries tmux directly.
    assert len(calls) == 4


def test_prefix_key_caches_within_ttl_and_isolates_by_socket(monkeypatch, tmp_path, clock):
    reply = ["prefix C-a\n"]
    identity = _two_servers(monkeypatch, tmp_path)
    calls = _answers(monkeypatch, lambda argv: identity(argv) if argv[0] == "display-message"
                     else reply[0])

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


@pytest.mark.parametrize(("lookup", "failed", "output", "found"), [
    (T.prefix_key, "C-b", "prefix C-a\n", "C-a"),
    (lambda: T.show_env("work"), {}, "FOO=bar\n", {"FOO": "bar"}),
], ids=["prefix_key", "show_env"])
def test_a_failed_lookup_is_not_cached(monkeypatch, tmp_path, lookup, failed, output, found):
    _seed_live_server(monkeypatch, tmp_path)

    def fail(_argv):
        raise subprocess.CalledProcessError(1, "tmux")

    monkeypatch.setattr(T, "_run", fail)
    assert lookup() == failed
    _answers(monkeypatch, lambda _argv: output)
    assert lookup() == found


def test_send_prefix_uses_tmux_send_prefix_never_guesses(monkeypatch):
    calls = []
    monkeypatch.setattr(T, "_run", lambda argv: calls.append(argv) or "")
    monkeypatch.setattr(T, "find_pane", lambda _p: T.Pane("w", "0", "w", "0", "%1", "bash", "t"))
    monkeypatch.setattr(S, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(S.app.state, "watcher", SimpleNamespace(
        states=[], pane_birth=lambda _p: "1", request_reparse=lambda _p: None,
    ), raising=False)

    client = TestClient(S.app)
    r = client.post("/api/panes/%251/send", json={
        "keys": "C-b", "prefix": True, "enter": False, "literal": False,
    })
    assert r.status_code == 200
    assert calls == [["send-prefix", "-t", "%1"]]


def test_show_env_caches_normalizes_empty_session_and_supports_fresh(monkeypatch, tmp_path,
                                                                        clock):
    _seed_live_server(monkeypatch, tmp_path)
    envs = {None: "HOME=/home/demo\n", "work": "TOOL_DIR=/a\n", "other": "TOOL_DIR=/b\n"}

    def answer(argv):
        if argv[0] == "show-environment":
            session = argv[2].lstrip("=") if argv[1] == "-t" else None
            return envs[session]
        return ""

    calls = _answers(monkeypatch, answer)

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


def test_restore_session_accounts_reads_live_env_past_cache(monkeypatch, tmp_path):
    _seed_live_server(monkeypatch, tmp_path)
    env = ["CLAUDE_CONFIG_DIR=/acct-a\n"]
    monkeypatch.setattr(T, "_run", lambda _argv: env[0])
    assert T.show_env("work") == {"CLAUDE_CONFIG_DIR": "/acct-a"}
    env[0] = "CLAUDE_CONFIG_DIR=/acct-b\n"
    assert T.show_env("work") == {"CLAUDE_CONFIG_DIR": "/acct-a"}  # cache is warm
    assert R._session_accounts("work") == {"claude": "/acct-b"}


def test_tmux_bin_caches_expires_recovers_and_defers_for_prefix_wrappers(monkeypatch, tmp_path,
                                                                            clock):
    calls = []
    real_which = shutil.which

    def spy_which(name, path=None):
        calls.append((name, path))
        return real_which(name, path=path)

    monkeypatch.setattr(T.shutil, "which", spy_which)
    T.clear_metadata_cache()

    dir_a, dir_b, dir_first = tmp_path / "a", tmp_path / "b", tmp_path / "first"
    dir_first.mkdir()
    executable(dir_a / "tmux", "#!/bin/sh\necho from-a\n")
    executable(dir_b / "tmux", "#!/bin/sh\necho from-b\n")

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
    executable(dir_first / "tmux", "#!/bin/sh\necho from-first\n")
    assert T._tmux_bin(combo) == str(dir_a / "tmux")  # still cached within TTL
    clock[0] += T._TMUX_BIN_TTL + 0.1
    assert T._tmux_bin(combo) == str(dir_first / "tmux")

    # If a cached executable disappears under the same PATH and the next PATH entry is a
    # broken executable shim, retrying with bare "tmux" skips the broken shim and succeeds
    # via the third working installation in the same _run() call.
    dir_broken = tmp_path / "broken"
    executable(dir_broken / "tmux", "#!/nonexistent/interp\n")
    monkeypatch.delenv("TMUXRC_TMUX_SOCKET", raising=False)
    monkeypatch.setenv("PATH", f"{dir_a}{os.pathsep}{dir_broken}{os.pathsep}{dir_b}")
    assert T._run(["-V"]).strip() == "from-a"
    (dir_a / "tmux").unlink()
    assert T._run(["-V"]).strip() == "from-b"

    # If the cached binary's parent directory is replaced by a regular file (ENOTDIR),
    # the same _run() call falls back to bare "tmux" and reaches the next PATH entry.
    dir_notdir = tmp_path / "notdir"
    executable(dir_notdir / "tmux", "#!/bin/sh\necho from-notdir\n")
    monkeypatch.setenv("PATH", f"{dir_notdir}{os.pathsep}{dir_b}")
    assert T._run(["-V"]).strip() == "from-notdir"
    shutil.rmtree(dir_notdir)
    dir_notdir.write_text("regular file")
    assert T._run(["-V"]).strip() == "from-b"

    # If a cached executable is malformed (no shebang / invalid ELF -> ENOEXEC),
    # _run() falls back once to bare "tmux" and succeeds via the next PATH entry.
    dir_badfmt = tmp_path / "badfmt"
    executable(dir_badfmt / "tmux", "\x7fELF\x00invalid")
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


def _demo_session(start, cwd) -> str:
    return start("-s", "demo", "-c", str(cwd), "sleep 30")


def _counted(monkeypatch):
    """How many times tmux has run a command, by its name."""
    real, calls = T._run, []
    monkeypatch.setattr(T, "_run", lambda args, **kw: (calls.append(args[0]), real(args, **kw))[1])
    return calls.count


def _end_server(pane: str, uid: str) -> None:
    """Kill the server's sole pane, and wait for it to exit."""
    T.kill_window(pane)
    assert until(lambda: T._tmux_server_birth(uid.rpartition(":")[2]) is None)


def test_real_isolated_tmux_show_env_invalidates_on_server_exit(
        monkeypatch, tmp_path, private_tmux):
    """End-to-end against an isolated tmux server: server_uid and show_env cache without
    re-forking, and killing the server invalidates show_env on the very first call."""
    pane = _demo_session(private_tmux, tmp_path)
    ran = _counted(monkeypatch)
    uid = T.server_uid(strict=True)
    assert T.server_uid() == uid
    assert ran("display-message") == 1

    T.set_env("DEMO_VAR", "one", session="demo")
    assert T.show_env("demo")["DEMO_VAR"] == "one"
    assert T.show_env("demo")["DEMO_VAR"] == "one"
    assert ran("show-environment") == 1

    T.set_env("DEMO_VAR", "two", session="demo")
    assert T.show_env("demo")["DEMO_VAR"] == "two"
    assert ran("show-environment") == 2

    # Call show_env() FIRST (before server_uid()) so it must detect the dead server on its
    # own rather than riding server_uid()'s invalidation.
    _end_server(pane, uid)
    assert T.show_env("demo") == {}
    with pytest.raises(subprocess.CalledProcessError):
        T.server_uid(strict=True)


def test_real_isolated_tmux_prefix_key_invalidates_on_server_exit(
        monkeypatch, tmp_path, private_tmux):
    """prefix_key() caches against a live server and invalidates immediately as the first
    call after that server exits."""
    pane = _demo_session(private_tmux, tmp_path)
    T._run(["set-option", "-g", "prefix", "C-a"])
    ran = _counted(monkeypatch)
    uid = T.server_uid(strict=True)
    assert T.prefix_key() == "C-a"
    assert T.prefix_key() == "C-a"
    assert ran("show-options") == 1

    # First call after server exit is prefix_key() — must not return stale "C-a".
    _end_server(pane, uid)
    assert T.prefix_key() == "C-b"


def test_real_isolated_tmux_unlinked_socket_replacement(tmp_path, private_tmux):
    """If server A stays alive while its socket is moved aside and server B binds the same
    socket path, cached prefix_key/show_env/server_uid must never serve A's values or
    store B's reply under A's identity."""
    pane_a = _demo_session(private_tmux, tmp_path)
    T._run(["set-option", "-g", "prefix", "C-a"])
    T.set_env("DEMO_VAR", "from-A", session="demo")

    uid_a = T.server_uid(strict=True)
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
        _demo_session(private_tmux, tmp_path)
        # Set behind T's back, so nothing but the socket's inode says the server changed.
        sock = ["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"]]
        subprocess.run([*sock, "set-option", "-g", "prefix", "C-x"], check=True)
        subprocess.run([*sock, "set-environment", "-t", "=demo", "DEMO_VAR", "from-B"], check=True)

        # Server A is still alive, yet socket inode changed -> immediate cache invalidation.
        assert T._tmux_server_birth(uid_a.rpartition(":")[2]) is not None
        assert T.prefix_key() == "C-x"
        assert T.show_env("demo")["DEMO_VAR"] == "from-B"
        # B's reply must not have been stored under A's invalidated identity.
        assert T._prefix_cache == {}
        assert T._env_cache == {}

        assert T.server_uid() != uid_a
        assert T.prefix_key() == "C-x"
        assert T.show_env("demo")["DEMO_VAR"] == "from-B"
    finally:  # server A, which private_tmux no longer reaches
        subprocess.run(["tmux", "-S", moved, "kill-pane", "-t", pane_a], check=False)
        with suppress(FileNotFoundError):
            os.unlink(moved)


def test_a_process_start_follows_a_clock_correction(monkeypatch):
    clock = {"wall": 10_000.0}
    monkeypatch.setattr(T.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(T.time, "clock_gettime", lambda _c: 4_000.0)
    ticks = str(100 * os.sysconf("SC_CLK_TCK"))  # 100 s after boot
    first = T.started_at(ticks)
    clock["wall"] -= 120  # the clock set back two minutes, time since boot unchanged
    assert (first, T.started_at(ticks)) == (6_100.0, 5_980.0)
