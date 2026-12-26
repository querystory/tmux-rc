"""The cost ledger defaults to the user's own state folder, not a shared /tmp file a second
Unix account could not open."""

import os
import subprocess
import sys

from openbus.config import state_dir
from openbus.history import History


def test_state_dir_honors_xdg_else_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert state_dir() == tmp_path / "xdg/tmux-rc"
    monkeypatch.setenv("XDG_STATE_HOME", "")  # empty means unset (XDG spec)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert state_dir() == tmp_path / ".local/state/tmux-rc"


def _import_llm(tmp_path, **env):
    base = {k: v for k, v in os.environ.items()
            if k not in ("TMUXRC_METRICS_LOG", "XDG_STATE_HOME")}
    subprocess.run([sys.executable, "-c", "import openbus.llm"], check=True,
                   env={**base, "HOME": str(tmp_path), **env})


def test_ledger_defaults_to_the_users_private_state_folder(tmp_path):
    _import_llm(tmp_path)
    state = tmp_path / ".local/state/tmux-rc"
    assert (state / "llm-metrics.jsonl").stat().st_mode & 0o777 == 0o600
    History(state / "history.sqlite3")  # the folder stays private enough for history


def test_an_unwritable_ledger_does_not_stop_the_import(tmp_path):
    (tmp_path / "file").touch()
    _import_llm(tmp_path, XDG_STATE_HOME=str(tmp_path / "file"))


def test_a_history_folder_the_ledger_makes_on_its_way_is_private(tmp_path):
    # History named straight in the state root: the ledger's folder inside it is made first.
    _import_llm(tmp_path)
    History(tmp_path / ".local/state/history.sqlite3")
