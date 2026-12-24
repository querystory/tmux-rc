"""tmux.capture_panes: many panes' screens from a few tmux processes, each exactly what
capture_pane reads alone. Runs a REAL tmux on a private socket with no configuration;
cleanup kills only the panes the test made."""

import os
import shutil
import subprocess
import time
import uuid

import pytest

from openbus import tmux as T

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture
def panes(monkeypatch):
    name = f"batch-test-{uuid.uuid4().hex[:8]}"
    monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
    monkeypatch.delenv("TMUX", raising=False)
    made = []
    for i in range(40):
        made.append(subprocess.run(
            ["tmux", "-L", name, "-f", "/dev/null", "new-session", "-d", "-P", "-F",
             "#{pane_id}", "-s", f"s{i}", "-x", "80", "-y", "20",
             f"printf 'pane {i}\\n%.0s' $(seq {i % 30}); sleep 60"],
            capture_output=True, text=True, check=True).stdout.strip())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and "pane" not in T.capture_pane(made[-1]):
        time.sleep(0.05)
    yield made
    for p in made:  # no kill-server
        subprocess.run(["tmux", "-L", name, "kill-pane", "-t", p], check=False)


@pytest.mark.parametrize("mark_dim", [False, True])
def test_a_batch_reads_what_each_pane_reads_alone(panes, monkeypatch, mark_dim):
    forks = []
    run = T._run
    monkeypatch.setattr(T, "_run", lambda args, *a, **k: forks.append(args) or run(args, *a, **k))
    got = T.capture_panes(panes, mark_dim=mark_dim)
    assert len(forks) <= len(panes) // 4  # a few processes, each under tmux's limit
    monkeypatch.setattr(T, "_run", run)
    assert got == {p: T.capture_pane(p, mark_dim=mark_dim) for p in panes}


def test_a_pane_gone_mid_batch_leaves_the_rest_to_read_alone(panes):
    subprocess.run(["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "kill-pane", "-t",
                    panes[3]], check=True)
    got = T.capture_panes(panes[:10], mark_dim=True)
    assert set(got) >= set(panes[:3]) and panes[3] not in got
    assert all(got[p] == T.capture_pane(p, mark_dim=True) for p in got)
