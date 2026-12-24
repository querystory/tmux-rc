import os
import shutil
import subprocess
from pathlib import Path

import pytest

WTMP = Path("/var/log/wtmp")


def test_test_tmux_servers_leave_no_login_records(tmp_path):
    """A tmux built with libutempter logs every pane to wtmp; the suite starts thousands."""
    if not (WTMP.exists() and shutil.which("last") and shutil.which("tmux")):
        pytest.skip("needs tmux, last and /var/log/wtmp")
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    tmux = ["tmux", "-f", "/dev/null", "-S", str(tmp_path / "s")]
    pid = subprocess.run([*tmux, "new-session", "-d", "-P", "-F", "#{pid}", "sleep 5"], env=env,
                         text=True, capture_output=True, check=True).stdout.strip()
    try:
        # Newest first: a fresh server's records are near the top, so a bounded read finds them.
        logins = subprocess.run(["last", "-n", "200", "-f", str(WTMP)], text=True,
                                capture_output=True).stdout
    finally:
        subprocess.run([*tmux, "kill-server"], env=env, capture_output=True, check=False)
    assert f"tmux({pid})" not in logins
