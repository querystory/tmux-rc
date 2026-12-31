"""agent_history.live() fails closed and says so. A binary built before the `live`
subcommand existed prints "unknown command" on stdout and exits 0; for weeks that made
every restore snapshot bind no agent to its conversation, with nothing in the log."""

import subprocess
from pathlib import Path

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


def test_an_inherited_codex_home_in_home_does_not_narrow_the_scan(monkeypatch):
    """The binary reads every ~/.codex* account unless CODEX_HOME names one: a daemon
    started from a shell on a second account would index and watch only that one."""
    seen = []
    monkeypatch.setattr(agent_history, "binary", lambda: "/bin/agent-history")
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: seen.append(k["env"]) or
                        subprocess.CompletedProcess([], 0, "", ""))
    # The last names no user: a "~" is the binary's to read, literally, never an error.
    for inherited in (f"{Path.home()}/.codex-two", "/elsewhere/codex", "~no-such-user/codex"):
        monkeypatch.setenv("CODEX_HOME", inherited)
        agent_history.reconcile()
    assert "CODEX_HOME" not in seen[0]
    assert seen[1]["CODEX_HOME"] == "/elsewhere/codex"  # no scan sees it but its own
    assert seen[2]["CODEX_HOME"] == "~no-such-user/codex"
    # Nor a lookup: a thread live on another account must come back `running`, or a
    # resume starts a second process on it.
    monkeypatch.setenv("CODEX_HOME", f"{Path.home()}/.codex-two")
    del seen[:]
    agent_history.get("t1"), agent_history.get_many(["t1"]), agent_history.resolve("x")
    assert len(seen) == 3 and not any("CODEX_HOME" in env for env in seen)


def test_a_claude_session_outside_the_default_folders_is_asked_after_in_its_own(monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    for home, own in (("/work/rye", True), (f"{Path.home()}/.claude-rye", False),
                      (f"{Path.home()}/.claude", False)):
        entry = {"session_id": "s-1", "harness": "claude", "source": f"{home}/projects/p/s-1.jsonl"}
        monkeypatch.setattr(agent_history, "_run", lambda *_, env=None, e=entry: {
            **e, **({"running": env["CLAUDE_CONFIG_DIR"]} if env else {})})
        assert agent_history.get("s-1").get("running") == (home if own else None)
    # The last is in a default folder: what counts is the copy in the account it resumes on,
    # also where the first look covered that one, as it can't say which copy is open.
    for account in ("/work/rye", f"{Path.home()}/.claude-rye"):
        assert agent_history.get("s-1", account)["running"] == account
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/work/one")  # the daemon's own: all it looks in
    assert agent_history.get("s-1")["running"] == f"{Path.home()}/.claude"
    # Its own account answering clears a scan of the daemon's that could not tell.
    entry = {"session_id": "s-1", "harness": "claude", "source": "/work/rye/projects/p/s-1.jsonl"}
    monkeypatch.setattr(agent_history, "_run", lambda *_, env=None: entry if env else {
        **entry, "running_unknown": True})
    assert agent_history.get("s-1") == entry


def test_a_codex_session_its_own_account_cannot_answer_for_is_unknown(monkeypatch):
    """Another CODEX_HOME's threads never show as open, so "not running" there is no answer."""
    entry = {"session_id": "s-1", "harness": "codex",
             "source": "/work/codex/sessions/2026/01/02/rollout.jsonl"}
    monkeypatch.setattr(agent_history, "_run", lambda *_, env=None: None if env else entry)
    assert agent_history.get("s-1") == {**entry, "running_unknown": True}
    monkeypatch.setattr(agent_history, "_run", lambda *_, env=None: entry)
    assert agent_history.get("s-1") == entry
    # Seen open on another account (a moved copy): the index's own account must not undo it.
    # So must one the all-account scan could not check.
    for live in ({**entry, "running": {"tmux_pane": "%1"}}, {**entry, "running_unknown": True}):
        for own in (None, entry):
            monkeypatch.setattr(agent_history, "_run",
                                lambda *_, env=None, o=own, f=live: o if env else f)
            assert agent_history.get("s-1") == (
                {**entry, "running": {"harness": "codex"}} if "running" in live else live)
    assert agent_history.get("s-1", "/work/codex") == entry  # that copy is the one meant
    # Open in both: the indexed copy, the one a resume would open.
    mine, live = ({**entry, "running": {"tmux_pane": p}} for p in ("%2", "%1"))
    monkeypatch.setattr(agent_history, "_run", lambda *_, env=None: mine if env else live)
    assert agent_history.get("s-1") == mine
