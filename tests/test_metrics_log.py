"""The cost ledger defaults to the user's own state folder, not a shared /tmp file a second
Unix account could not open."""

import os
import subprocess
import sys

from openbus.config import state_dir


def test_state_dir_honors_xdg_else_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert state_dir() == tmp_path / "xdg/tmux-rc"
    monkeypatch.setenv("XDG_STATE_HOME", "")  # empty means unset (XDG spec)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert state_dir() == tmp_path / ".local/state/tmux-rc"


def test_ledger_defaults_to_the_users_state_folder(tmp_path):
    env = {k: v for k, v in os.environ.items()
           if k not in ("TMUXRC_METRICS_LOG", "XDG_STATE_HOME")}
    subprocess.run([sys.executable, "-c", "import openbus.llm"], check=True,
                   env={**env, "HOME": str(tmp_path)})
    assert (tmp_path / ".local/state/tmux-rc/metrics.jsonl").is_file()
