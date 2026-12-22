"""TMUXRC_SCRATCH_ADVERTISE exports the scratch dir and URL to tmux's global environment,
and does nothing unless opted in. Runs against a private tmux server, never the user's."""

import shutil
import subprocess
import uuid

import pytest

from openbus import server, tmux


def test_advertise_scratch_only_when_opted_in(tmp_path, monkeypatch):
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    # The server copies its starting environment, so keep the caller's own values out.
    keep_out = ("TMUX", "TMUXRC_SCRATCH_DIR", "TMUXRC_SCRATCH_URL", "TMUXRC_SCRATCH_LOCAL_URL",
                "TMUXRC_SCRATCH_ADVERTISE")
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
        monkeypatch.setenv("TMUXRC_SCRATCH_URL", "https://host.example/scratch")
        monkeypatch.delenv("TMUXRC_SCRATCH_ADVERTISE", raising=False)
        monkeypatch.setenv("TMUXRC_HOST", "::")  # a wildcard bind is reached on loopback
        monkeypatch.setenv("TMUXRC_PORT", "18999")
        server._advertise_scratch()
        assert "TMUXRC_SCRATCH" not in shown()
        monkeypatch.setenv("TMUXRC_SCRATCH_ADVERTISE", "1")
        server._advertise_scratch()
        assert f"TMUXRC_SCRATCH_DIR={tmp_path}\n" in shown()
        assert "TMUXRC_SCRATCH_URL=https://host.example/scratch\n" in shown()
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


def test_advertise_scratch_is_quiet_with_no_tmux_server(tmp_path, monkeypatch, caplog):
    """After a reboot the daemon starts before any tmux server: nothing to tell, no
    traceback. A private socket nobody runs a server on."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", f"tr-noserver-{uuid.uuid4().hex[:8]}")
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TMUXRC_SCRATCH_ADVERTISE", "1")
    monkeypatch.setattr(server, "_scratch_dir", str(tmp_path))
    assert not tmux.server_running()
    server._advertise_scratch()
    assert "Could not advertise" not in caplog.text
