"""tmux.proc_pass: one look at a pane reads each process's steady /proc files once, and
never its stat."""

import os

import pytest

from openbus import tmux


def test_a_pass_reads_steady_files_once_and_stat_every_time(monkeypatch):
    reads = []
    monkeypatch.setattr(tmux, "_proc_read",
                        lambda pid, name: reads.append(name) or f"{pid}:{name}:{len(reads)}")

    def look():
        return [(tmux.proc_read(1, "comm"), tmux.proc_read(2, "comm"),
                 tmux.proc_read(1, "task/1/children"), tmux.proc_read(1, "stat"))
                for _ in range(3)]
    first, *again = tmux.in_proc_pass(look)
    assert first[:3] == ("1:comm:1", "2:comm:2", "1:task/1/children:3")
    assert [a[:3] for a in again] == [first[:3]] * 2  # each process's own saved answer
    assert len({a[3] for a in [first, *again]}) == 3  # stat: read every time
    assert sorted(reads) == ["comm", "comm", "stat", "stat", "stat", "task/1/children"]
    tmux.proc_read(1, "comm")  # outside a pass: read afresh
    assert reads.count("comm") == 3


def test_a_gone_process_reads_empty():
    assert tmux.proc_read(2**22 + 1, "comm") == ""


@pytest.mark.skipif(not os.path.exists("/proc/self/comm"), reason="no procfs")
def test_outside_a_pass_it_reads_proc():
    assert tmux.proc_read(os.getpid(), "comm").strip()
