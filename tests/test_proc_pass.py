"""tmux.proc_pass: one pass over the fleet reads each process's steady /proc files once,
shared with the pool threads it hands work to, and never its stat."""

import contextvars
import os
from concurrent.futures import ThreadPoolExecutor

from openbus import tmux


def test_a_pass_reads_steady_files_once_and_stat_every_time(monkeypatch):
    reads = []
    monkeypatch.setattr(tmux, "_proc_read", lambda pid, name: reads.append(name) or name)
    with tmux.proc_pass(), ThreadPoolExecutor(2) as pool:
        for _ in range(3):
            pool.submit(contextvars.copy_context().run, tmux.proc_read, 1, "comm").result()
            tmux.proc_read(1, "task/1/children")
            tmux.proc_read(1, "stat")
    assert sorted(reads) == ["comm", "stat", "stat", "stat", "task/1/children"]
    tmux.proc_read(1, "comm")  # outside a pass: read afresh
    assert reads.count("comm") == 2


def test_outside_a_pass_it_reads_proc():
    assert tmux.proc_read(os.getpid(), "comm").strip()
    assert tmux.proc_read(2**22 + 1, "comm") == ""  # no such process
