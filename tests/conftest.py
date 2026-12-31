import ctypes
import gc
import os
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import suppress
from pathlib import Path
from shlex import quote

import pytest

from openbus import (
    classify,
    google_quota,
    llm,
    push,
    scratch,
    server,
    session_pins,
    tmux,
    transcript,
    watcher,
)
from tests.helpers import close_panes, executable, listens, until

# no_new_privs (inherited by every child) makes the kernel ignore the setgid bit of
# libutempter's helper, so the tmux servers tests start can't log each pane to utmp/wtmp.
if sys.platform == "linux":
    prctl = ctypes.CDLL(None, use_errno=True).prctl
    prctl.argtypes, prctl.restype = [ctypes.c_int, *[ctypes.c_ulong] * 4], ctypes.c_int
    if prctl(38, 1, 0, 0, 0):  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")


def shard(items, spec):
    """The ith of n round-robin slices (spec "i/n") of the tests sorted by id, in their
    collected order. By id, not by position: some parameters come from a directory listing,
    whose order can differ between runners, and every test must land in exactly one shard."""
    try:
        i, n = map(int, spec.split("/"))
    except ValueError:  # not two numbers: refused below
        i = n = 0
    if not 1 <= i <= n:
        raise pytest.UsageError(f"TEST_SHARD={spec}: want i/n with 1 <= i <= n")
    keep = {t.nodeid for t in sorted(items, key=lambda t: t.nodeid)[i - 1::n]}
    return [t for t in items if t.nodeid in keep]


def pytest_collection_modifyitems(config, items):
    """CI splits the suite across parallel jobs with TEST_SHARD=i/n (.github/workflows/ci.yml)."""
    if (spec := os.environ.get("TEST_SHARD")) is not None:
        kept = shard(items, spec)
        config.hook.pytest_deselected(items=[t for t in items if t not in kept])
        items[:] = kept


class _NoLoginShell:
    """subprocess, but a `shell -lc cmd` runs as `/bin/sh -c cmd`, which reads no startup file
    (zsh -c still reads .zshenv, which may put the dev's agents back on PATH)."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    def run(self, argv, *args, **kwargs):
        if argv[1:2] == ["-lc"]:
            argv = ["/bin/sh", "-c", *argv[2:]]
        return subprocess.run(argv, *args, **kwargs)


def _node_itself(found):
    """The node a version manager's shim `found` runs, or `found` if it can't say."""
    with suppress(OSError, subprocess.SubprocessError, ValueError):
        said = subprocess.run([found, "-p", "process.execPath"], capture_output=True, text=True,
                              timeout=30, check=True, env={**os.environ, "NODE_OPTIONS": ""},
                              ).stdout.removesuffix("\n")
        if os.path.isabs(said) and os.path.isfile(said) and os.access(said, os.X_OK):
            return said
    return found


@pytest.fixture(scope="session", autouse=True)
def _stubs(tmp_path_factory):
    """Stand before the real programs, for everything a test starts, whatever environment the
    app gives it: a gh that fails, so a run of the suite makes no API call, a tmux whose new
    servers ignore the dev's tmux.conf, and a git without the dev's configuration. PATH holds
    only these and the system's folders: the daemon passes its own PATH on (tmux.widened), so
    the agents installed on the dev's machine would otherwise run in place of a test's stubs."""
    bin_dir = tmp_path_factory.mktemp("bin")
    executable(bin_dir / "gh", "#!/bin/sh\nexit 1\n")
    for name, first in {
            "git": "export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null "
                   "XDG_CONFIG_HOME=/dev/null",  # where a personal ignore file is
            # A test with a home of its own keeps the tmux.conf it put there.
            "tmux": f'[ "$HOME" = {quote(str(Path.home()))} ] && set -- -f /dev/null "$@"',
            "node": "", "python3": ""}.items():
        if real := sys.executable if name == "python3" else shutil.which(name):
            if name == "node":  # a version manager's shim needs the PATH dropped below
                real = _node_itself(real)
            executable(bin_dir / name, f'#!/bin/sh\n{first}\nexec {quote(real)} "$@"\n')
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", os.pathsep.join([str(bin_dir), "/usr/bin", "/bin"]))
        for key in [k for k in os.environ if k.startswith("GIT_")]:
            patch.delenv(key)  # a git hook's GIT_DIR would turn every git here on its repository
        for who in ("AUTHOR", "COMMITTER"):
            patch.setenv(f"GIT_{who}_NAME", "Ada")
            patch.setenv(f"GIT_{who}_EMAIL", "ada@example.org")
        # Nor the dev's login profile: a server tmux-rc starts asks `$SHELL -lc` for PATH
        # (tmux.server_env), and a profile can take a second or more, every time. That one
        # call runs as `/bin/sh -c`; $SHELL itself, and so the server and its panes, is untouched.
        patch.setattr(tmux, "subprocess", _NoLoginShell())
        # Nor the agents installed on the dev's machine: a test that wants some names its own.
        patch.setattr(tmux, "AGENT_DIRS", ())
        yield


@pytest.fixture
def fresh_socket(monkeypatch):
    """Call it to point tmux-rc at a socket of this test's own, never the user's server; it
    returns the socket's name. Call it again for another. No server runs there yet."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # no systemd scope in tests
    made = {}

    def fresh():
        name = f"tmuxrc-test-{uuid.uuid4().hex[:8]}"
        monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
        made[name] = Path(tmux._expected_socket_path(tmux._socket_key()))
        return name

    yield fresh
    for name, file in made.items():
        close_panes(name)
        until(lambda file=file: not listens(file), lambda file=file: f"tmux still runs on {file}")
        file.unlink(missing_ok=True)  # tmux leaves it behind


@pytest.fixture
def private_tmux(fresh_socket):
    """Start a session on this test's own tmux server: takes new-session's arguments, returns
    the pane's id."""
    fresh_socket()
    return lambda *args: tmux.run("new-session", "-d", "-P", "-F", "#{pane_id}", *args)


@pytest.fixture(autouse=True)
def _test_client_host(monkeypatch):
    """TestClient uses a fictional hostname; production never implicitly trusts it."""
    monkeypatch.setenv("TMUXRC_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _no_real_state(monkeypatch, tmp_path):
    """Everything under the dev's ~/.local/state/tmux-rc (history database, accounts, push,
    PR board) belongs to the live daemon. A test that starts the app would otherwise open
    it, and a newer checkout upgrades the history schema the older daemon then refuses.
    Set, not unset: the server's import loads .env, which never overrides a set variable."""
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.setenv("TMUXRC_HISTORY_DB", str(state / "tmux-rc/history.sqlite3"))
    monkeypatch.setattr(scratch, "BINDINGS", state / "tmux-rc/bindings.json")  # set at import


@pytest.fixture(autouse=True)
def _no_llm_brake(monkeypatch):
    """llm's failure brake is process-wide and lasts 15s or more: one test that arms it must not
    make the next test on the same worker, whichever it is, find the model refusing calls."""
    monkeypatch.setattr(llm, "_backoff", {"delay": 0., "until": 0., "armed": 0., "reason": ""})


@pytest.fixture(autouse=True)
def _no_leftover_watcher():
    """Tests put a stand-in on the shared app; the next test, whichever it is, starts without."""
    server.app.state._state.pop("watcher", None)


@pytest.fixture(autouse=True)
def _vertex_project(monkeypatch, tmp_path):
    """Vertex entries are offered only when a project is set. Supply one so the suite does
    not depend on the checkout's .env (a worktree has none) for what it offers."""
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # likewise: never the dev's key
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("TMUXRC_SCRATCH_DIR", raising=False)  # nor the scratch agent shells export
    monkeypatch.delenv("TMUXRC_SUMMARY_LANGUAGE", raising=False)  # nor the dev's summary language
    monkeypatch.delenv("TMUXRC_PR_EXPORT", raising=False)  # nor the dev's pull requests
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "0")  # nor recordings in the dev's state dir
    # Nor the dev's agent-history: its index and binary would have tests grep and reconcile
    # every real transcript, for seconds, as CI (which has neither) never does.
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "agent-history"))
    monkeypatch.setenv("TMUXRC_AGENT_HISTORY", "/nonexistent")
    monkeypatch.setenv("TMUXRC_THUMB_BROWSER", "/nonexistent")  # nor a Chromium per thumbnail


@pytest.fixture(autouse=True)
def _no_row_key_store(monkeypatch):
    """The input row's key lives in the dev's state dir: tests key with their own."""
    monkeypatch.setattr(classify, "_row_secret", lambda: b"test row key")


@pytest.fixture(autouse=True)
def _no_agent_transcripts(monkeypatch, tmp_path):
    """The watcher reads agent transcripts from these homes; never the dev's real ones."""
    monkeypatch.setattr(transcript, "_home", lambda pane, tool: tmp_path / tool)


@pytest.fixture(autouse=True)
def _own_session_pins(monkeypatch, tmp_path):
    """Every watcher reads and saves the pinned sessions: never the dev's real ones."""
    monkeypatch.setattr(session_pins, "store", lambda: tmp_path / "session_pins.json")


@pytest.fixture(autouse=True)
def _no_agent_logins(monkeypatch, tmp_path):
    """Logins are read in-process (google_quota): never the dev's keyring or token files."""
    def no_bus(*_, **__):
        raise OSError("no keyring in tests")
    monkeypatch.setattr(google_quota, "open_dbus_connection", no_bus)
    monkeypatch.setattr(google_quota, "_token", lambda path: path.read_bytes()
                        if path.is_relative_to(tmp_path) and path.exists() else None)


@pytest.fixture(autouse=True)
def _no_enter_settle(monkeypatch):
    """send_keys waits before the Return so a TUI doesn't read it as a newline
    (tmux._ENTER_SETTLE_S). Real time in every send would tax the whole suite for a
    delay that is about a terminal's paste heuristic, not about our logic — so it is
    zero by default here. test_send_enter_settle.py opts back in."""
    monkeypatch.setattr(tmux, "_ENTER_SETTLE_S", 0)
    monkeypatch.setattr(gc, "freeze", lambda: None)  # never the suite's heap (server.lifespan)
    monkeypatch.setattr(watcher, "CONFIRM_SECONDS", 0)  # likewise a new question's recapture
    # and a send's wait for the screen to redraw, which a stand-in screen never does
    monkeypatch.setattr(server, "PICKER_SETTLE_S", 0)
    monkeypatch.setattr(watcher, "SUMMARY_UNVIEWED_SECONDS",  # never the dev's setting
                        watcher.SUMMARY_REFRESH_SECONDS)
    # Unit tests never address a real pane. Identity-specific tests override this.
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "1234")
    monkeypatch.setattr(tmux, "at_password_prompt", lambda pane_id: False)
    # Nor list the dev's real server and scan all of /proc for a reboot-restore snapshot
    # (test_restore.py drives restore.Recorder itself, on its own server).
    monkeypatch.setattr(watcher, "Recorder", lambda history: None)
    monkeypatch.setattr(tmux, "_last_paste", {})
    tmux.clear_metadata_cache()
    # No picker is open: a typed message goes (test_push tests the hold itself).
    monkeypatch.setattr(push, "typed_held", lambda watcher, pane_id: None)


@pytest.fixture(autouse=True)
def _no_batched_reads(monkeypatch):
    """A watcher pass batches its screens (tmux.capture_panes); unit tests fake their panes
    and must never reach a real tmux with those ids. Each pane falls back to its own read,
    which the tests stub. tests/test_capture_batch.py runs the real one on its own socket."""
    monkeypatch.setattr(tmux, "capture_panes", lambda *a, **k: {})


@pytest.fixture
def utc(monkeypatch):
    """The local clock set to UTC, for times written with the local offset."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()
