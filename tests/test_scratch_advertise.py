"""TMUXRC_SCRATCH_ADVERTISE exports the scratch dir and URL to tmux's global environment,
and does nothing unless opted in. Runs against a private tmux server, never the user's."""

import asyncio
import os
import shutil
import subprocess
import time
import uuid

import pytest

from openbus import server, tmux


def test_advertise_scratch_only_when_opted_in(tmp_path, monkeypatch):
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    # The server copies its starting environment, so keep the caller's own values out.
    keep_out = ("TMUX", *(name for name in os.environ if name.startswith("TMUXRC_SCRATCH")))
    base = ["env", *(f"--unset={name}" for name in keep_out),
            "tmux", "-S", str(tmp_path / "tmux.sock")]

    def run(args):
        return subprocess.run([*base, *args], capture_output=True, text=True, check=True,
                              timeout=10).stdout

    def shown():
        return run(["show-environment", "-g"])

    pane = run(["new-session", "-d", "-P", "-F", "#{pane_id}", "sleep 60"]).strip()
    try:
        monkeypatch.setattr(tmux, "_run", run)
        monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
        monkeypatch.setenv("TMUXRC_SCRATCH_URL", "https://host.example/scratch;")  # ';' kept
        monkeypatch.delenv("TMUXRC_SCRATCH_ADVERTISE", raising=False)
        monkeypatch.setenv("TMUXRC_HOST", "::")  # a wildcard bind is reached on loopback
        monkeypatch.setenv("TMUXRC_PORT", "18999")
        server._advertise_scratch()
        assert "TMUXRC_SCRATCH" not in shown()
        monkeypatch.setenv("TMUXRC_SCRATCH_ADVERTISE", "1")
        server._advertise_scratch()
        assert f"TMUXRC_SCRATCH_DIR={tmp_path}\n" in shown()
        assert "TMUXRC_SCRATCH_URL=https://host.example/scratch;\n" in shown()
        assert "TMUXRC_SCRATCH_LOCAL_URL=http://[::1]:18999/scratch\n" in shown()
        # tmux outlives the daemon: a restart with less configured clears what went away.
        monkeypatch.delenv("TMUXRC_SCRATCH_URL")
        server._advertise_scratch()
        assert "TMUXRC_SCRATCH_URL" not in shown()
        assert f"TMUXRC_SCRATCH_DIR={tmp_path}\n" in shown()
        monkeypatch.setenv("TMUXRC_SCRATCH_URL", "https://host.example/scratch")
        monkeypatch.setattr(server, "_scratch_dir", None)
        server._advertise_scratch()
        assert "TMUXRC_SCRATCH" not in shown()
    finally:
        # Ending the only pane ends this private server; never kill-server.
        run(["kill-pane", "-t", pane])


def test_no_tmux_server_is_quiet_and_the_one_the_daemon_starts_has_it(tmp_path, monkeypatch,
                                                                     caplog):
    """After a reboot the daemon starts before any tmux server: nothing to tell, no
    traceback. A server the daemon then starts has it in its first pane, which no later
    set-environment could reach. A private socket nobody runs a server on."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", f"tr-noserver-{uuid.uuid4().hex[:8]}")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # no systemd scope in tests
    monkeypatch.setenv("TMUXRC_SCRATCH_ADVERTISE", "1")
    monkeypatch.setenv("TMUXRC_SCRATCH_URL", "https://host.example/scratch")
    monkeypatch.setenv("TMUXRC_HOST", "127.0.0.1")
    monkeypatch.setenv("TMUXRC_PORT", "18999")
    for name in ("TMUXRC_MENTIONS_DIR", "TMUXRC_PEERS"):  # startup's live integrations: off
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TMUXRC_NO_LLM", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))  # never the real stores
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    monkeypatch.setattr(tmux, "SERVER_EXTRA", {})  # startup fills it; put back after
    monkeypatch.setattr(server, "History", lambda _path: None)
    monkeypatch.setattr(server.Watcher, "start", lambda _self: None)  # no tick tells tmux
    async def stop(_self):
        pass
    monkeypatch.setattr(server.Watcher, "stop", stop)
    monkeypatch.setattr(server.Watcher, "_pane_event", lambda *_a, **_k: None)  # no telemetry
    assert not tmux.server_running()
    assert server._advertise_scratch() is False  # the watcher tells the next server
    assert "Could not advertise" not in caplog.text
    out = tmp_path / "env"

    async def start():
        async with server.lifespan(server.app):
            return tmux.new_session("work", str(tmp_path),
                                    ["sh", "-c", 'env > "$0"; exec sleep 30', str(out)])

    pane = asyncio.run(start())
    try:
        for _ in range(50):
            if out.exists() and out.read_text():
                break
            time.sleep(0.1)
        env = out.read_text().splitlines()
        want = {f"TMUXRC_SCRATCH_DIR={tmp_path}", "TMUXRC_SCRATCH_URL=https://host.example/scratch",
                "TMUXRC_SCRATCH_LOCAL_URL=http://127.0.0.1:18999/scratch"}
        assert want <= set(env)
        # A server started by hand lacks the seed: the app's watcher tells it on a tick.
        for line in want:
            tmux.run("set-environment", "-gu", line.partition("=")[0])
        server.app.state.watcher._tick()
        assert want <= set(tmux.run("show-environment", "-g").splitlines())
    finally:  # the exact pane it made; the last one takes the server along
        tmux.run("kill-pane", "-t", pane)
