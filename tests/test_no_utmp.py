import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != "linux", reason="no_new_privs is Linux-only")
def test_children_cannot_gain_privileges():
    """Each pane of a libutempter tmux runs a setgid helper that logs it to wtmp, and the suite
    starts thousands; conftest's no_new_privs, inherited by every child, disarms the helper."""
    status = subprocess.run(["cat", "/proc/self/status"], capture_output=True, text=True,
                            check=True).stdout
    assert "NoNewPrivs:\t1" in status


def test_children_see_none_of_the_devs_programs():
    """conftest's PATH is its stubs and the system's folders, so an agent installed on the dev's
    machine (~/.local/bin, nvm) never runs in place of a test's own."""
    assert os.environ["PATH"].split(os.pathsep)[1:] == ["/usr/bin", "/bin"]
