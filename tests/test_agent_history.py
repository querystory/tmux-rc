"""agent_history.live() fails closed and says so. A binary built before the `live`
subcommand existed prints "unknown command" on stdout and exits 0; for weeks that made
every restore snapshot bind no agent to its conversation, with nothing in the log."""

import subprocess

from openbus import agent_history


def test_live_failure_is_none_and_warns_once(monkeypatch, caplog):
    stale = subprocess.CompletedProcess([], 0, "unknown command: live\n", "")
    monkeypatch.setattr(agent_history, "binary", lambda: "/stale/agent-history")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: stale)
    agent_history._warn_unavailable.cache_clear()
    with caplog.at_level("WARNING", logger="openbus.agent_history"):
        assert agent_history.live() is None
        assert agent_history.live() is None  # the next minute's snapshot
    hits = [r.getMessage() for r in caplog.records if "/stale/agent-history" in r.getMessage()]
    assert len(hits) == 1, hits
    assert "rebuild it from agent-history/" in hits[0]


def test_live_in_a_custom_config_dir_scans_that_dir(monkeypatch):
    seen = []
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/inherited/.claude-one")  # the daemon's own
    monkeypatch.setattr(agent_history, "binary", lambda: "/bin/agent-history")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append(k["env"]) or
                        subprocess.CompletedProcess([], 0, '{"sessions": {}}', ""))
    agent_history.live("/work/claude-config")
    agent_history.live()
    assert seen[0]["CLAUDE_CONFIG_DIR"] == "/work/claude-config"
    assert "CLAUDE_CONFIG_DIR" not in seen[1]  # every account, not the inherited one


def test_reconcile_indexes_every_codex_account_in_home(monkeypatch, tmp_path):
    """The binary reads one Codex dir; a thread on another account must be indexed too, or
    the scratch gallery never finds who made its pages."""
    for name in (".codex", ".codex-two", ".claude"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(agent_history, "binary", lambda: "/bin/agent-history")
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **k: seen.append(
        (argv[1:], (k["env"] or {}).get("CODEX_HOME"))))
    agent_history.reconcile()
    assert seen == [(["reconcile"], None), (["reconcile", "codex"], str(tmp_path / ".codex-two"))]
