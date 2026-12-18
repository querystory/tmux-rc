"""Both installed commands (openbus, and tmux-rc from before the rename) start the app."""
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("name", ["openbus", "tmux-rc"])
def test_each_command_name_runs(name):
    launcher = Path(sys.executable).parent / name
    run = subprocess.run([launcher, "export", "--help"], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "PYTHON_COLORS": "0"}, check=False)
    assert run.returncode == 0, run.stderr
    assert "usage: openbus export" in run.stdout
