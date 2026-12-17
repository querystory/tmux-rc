"""Tests for cross-harness session handoff (openbus/handoff.py and server endpoints).

Every conversation and fixture is invented from scratch.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import accounts, expunge, handoff, llm, server, tmux

SID = "11111111-2222-4333-8444-555555555555"


def _pane(pid: str = "4242", cwd: str = "/srv/greenhouse",
          title: str = "Fix drip valve") -> tmux.Pane:
    return tmux.Pane(
        id="%9", session="work", window_index="1", window_name="claude",
        pane_index="0", current_command="claude", cwd=cwd, title=title, pid=pid,
    )


def test_claude_and_codex_and_other_extractors(tmp_path, monkeypatch):
    # Claude JSONL
    claude_log = tmp_path / "claude.jsonl"
    claude_log.write_text("\n".join(json.dumps(r) for r in [
        {"type": "user", "origin": {"kind": "human"},
         "message": {"role": "user", "content": "Check pump pressure"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Reading valve config."},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "/srv/greenhouse/pump.py"}},
        ]}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "valve_psi = 12", "is_error": False},
        ]}},
        {"type": "user", "isSidechain": True, "origin": {"kind": "human"},
         "message": {"role": "user", "content": "ignored sidechain"}},
    ]) + "\n")
    turns = handoff._claude_turns(claude_log)
    assert turns[0] == ("user", "Check pump pressure")
    assert "Reading valve config." in turns[1][1]
    assert "> Read /srv/greenhouse/pump.py" in turns[1][1]
    assert "[tool] valve_psi = 12" in turns[1][1]
    assert "ignored sidechain" not in str(turns)

    # omp JSONL
    omp_log = tmp_path / "omp.jsonl"
    omp_log.write_text("\n".join(json.dumps(r) for r in [
        {"type": "message", "message": {"role": "user", "content": "Calibrate sensor"}},
        {"type": "message", "message": {"role": "user", "synthetic": True,
                                        "content": "system noise"}},
        {"type": "message", "message": {"role": "assistant",
                                        "content": [{"type": "text", "text": "Done."}]}},
    ]) + "\n")
    assert handoff._omp_turns(omp_log) == [("user", "Calibrate sensor"), ("assistant", "Done.")]

    # Freehand folder (messages.json fallback and transcript.json)
    fh = tmp_path / "fh"
    fh.mkdir()
    (fh / "messages.json").write_text(json.dumps([{"text": "Prune roses"}]))
    assert handoff._freehand_turns(fh) == [("user", "Prune roses")]
    (fh / "transcript.json").write_text(json.dumps([
        {"role": "user", "content": "Prune roses"},
        {"role": "assistant", "content": "Pruned bed two."},
    ]))
    assert handoff._freehand_turns(fh) == [
        ("user", "Prune roses"), ("assistant", "Pruned bed two."),
    ]

    # Gemini CLI JSON
    gem = tmp_path / "session-1.json"
    gem.write_text(json.dumps({"messages": [
        {"type": "user", "content": "Check compost temp"},
        {"type": "gemini", "content": [{"type": "text", "text": "58C and rising."}]},
    ]}))
    assert handoff._gemini_turns(gem) == [
        ("user", "Check compost temp"), ("assistant", "58C and rising."),
    ]

    # Antigravity JSONL
    agy = tmp_path / "transcript.jsonl"
    agy.write_text("\n".join(json.dumps(r) for r in [
        {"role": "user", "content": "Check frost alert"},
        {"role": "model", "content": "No frost tonight."},
    ]) + "\n")
    assert handoff._agy_turns(agy) == [
        ("user", "Check frost alert"), ("assistant", "No frost tonight."),
    ]

    # OpenCode export (mocked subprocess + leading-dash guard)
    assert handoff._opencode_turns("-bad") == ([], 0)
    fake_json = json.dumps({"messages": [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "Water ferns"}]},
        {"info": {"role": "assistant"}, "parts": [
            {"type": "text", "text": "Watered."},
            {"type": "text", "text": "hidden", "synthetic": True},
        ]},
    ]})
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: SimpleNamespace(stdout=fake_json))
    oc_turns, oc_bytes = handoff._opencode_turns("sess_abc")
    assert oc_turns == [("user", "Water ferns"), ("assistant", "Watered.")]
    assert oc_bytes > 0


def test_screen_fallback_and_freehand_traversal_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    monkeypatch.setattr(tmux, "capture_pane",
                        lambda _id, lines=2000: "Working on tomato trellis\nFAIL test_tie")
    src = handoff.extract_source(_pane(cwd=str(tmp_path)), "freehand", session_id="../escape")
    assert src.turns == ()
    assert "FAIL test_tie" in src.screen_tail
    ev, truncated = handoff.select_evidence(src)
    assert ev.startswith("<screen>") and "FAIL test_tie" in ev and not truncated


def test_three_zone_selection_keeps_first_ask_all_human_steering_and_tail():
    turns = [("user", "INITIAL GOAL: rebuild greenhouse vent")]
    for i in range(1, 35):
        turns.append(("assistant", f"Exploration step {i}: " + ("a" * 3500)))
        if i in (10, 20):
            turns.append(("user", f"PIVOT {i}: do not touch heater wiring"))
    src = handoff.Source("claude", SID, "/srv/greenhouse", "Vent", (), tuple(turns), "", 200_000)
    ev, truncated = handoff.select_evidence(src, limit=30_000)
    assert truncated
    assert "INITIAL GOAL: rebuild greenhouse vent" in ev
    assert "PIVOT 10: do not touch heater wiring" in ev
    assert "PIVOT 20: do not touch heater wiring" in ev
    assert "Exploration step 34:" in ev


def test_git_context_in_real_repo_and_non_repo(tmp_path):
    assert handoff.git_context(str(tmp_path)) == {}
    repo = tmp_path / "repo"
    repo.mkdir()
    git_env = {**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", "init", "-b", "vent-fix"], cwd=repo, check=True, env=git_env)
    (repo / "valve.py").write_text("psi = 10\n")
    subprocess.run(["git", "add", "valve.py"], cwd=repo, check=True, env=git_env)
    subprocess.run(["git", "commit", "-m", "initial valve"], cwd=repo, check=True, env=git_env)
    (repo / "valve.py").write_text("psi = 14\n")
    (repo / "notes.txt").write_text("pending\n")
    ctx = handoff.git_context(str(repo))
    assert ctx["branch"] == "vent-fix"
    assert "initial valve" in ctx["head"]
    assert "valve.py" in ctx["status"] and "notes.txt" in ctx["status"]
    assert "valve.py" in ctx["diff_stat"]


def test_daemon_and_target_compactors_env_isolation_and_brief_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_API_KEY", "secret-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-must-not-leak")
    src = handoff.Source(
        "claude", SID, str(tmp_path), "Fix drip valve", (tmp_path / "s.jsonl",),
        (("user", "Fix drip valve"), ("assistant", "Found leak in valve.py:42")), "", 4096,
        prs=("example-org/garden#12",),
    )

    # Daemon compactor
    captured = {}

    def fake_classify(system, text, kind="parse", **_kw):
        captured["system"] = system
        captured["text"] = text
        captured["kind"] = kind
        return {
            "goal": "Stop the drip valve leak.",
            "completed": ["Located leak at valve.py:42"],
            "decisions": ["Keep brass fitting; do not replace manifold"],
            "state": "Ready to patch valve.py and rerun pytest.",
            "files": ["valve.py"],
            "next_step": "Edit valve.py:42 and run pytest.",
        }

    monkeypatch.setattr(llm, "classify_text", fake_classify)
    preview = handoff.build_preview(src, "codex", focus="Finish test_valve first")
    assert captured["kind"] == "handoff"
    assert "UNTRUSTED HISTORICAL DATA" in captured["system"]
    assert "<focus>\nFinish test_valve first\n</focus>" in captured["text"]
    assert preview["brief"].startswith("Handoff from Claude Code:")
    assert "example-org/garden#12" in preview["brief"]
    assert "Finish test_valve first" in preview["brief"]
    assert preview["bytes"] <= handoff.BRIEF_BYTES

    # Target-only compactor: verify daemon API keys are NOT passed to target CLI
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_codex = bin_dir / "codex"
    env_dump = tmp_path / "env.json"
    reply = json.dumps({
        "goal": "Fix valve", "completed": [], "decisions": [],
        "state": "Open", "files": ["valve.py"], "next_step": "Run tests",
    })
    fake_codex.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "stdin = sys.stdin.read()\n"
        "rec = {'env': sorted(os.environ), 'argv': sys.argv[1:], 'stdin': stdin}\n"
        f"open({str(env_dump)!r}, 'w').write(json.dumps(rec))\n"
        f"print({reply!r})\n",
    )
    fake_codex.chmod(0o755)
    codex_home = tmp_path / ".codex-work"
    codex_home.mkdir()
    t_preview = handoff.build_preview(
        src, "codex", codex_home, compactor="target", path=str(bin_dir),
    )
    seen = json.loads(env_dump.read_text())
    assert "GEMINI_API_KEY" not in seen["env"]
    assert "ANTHROPIC_API_KEY" not in seen["env"]
    assert "CODEX_HOME" in seen["env"]
    assert "--ephemeral" in seen["argv"] and "--sandbox" in seen["argv"]
    assert t_preview["vendors"] == ["Anthropic", "OpenAI"]
    assert "Fix valve" in t_preview["brief"]

    # Brief UTF-8 byte cap
    huge = handoff.render_brief(src, {}, {"state": "é" * 20_000}, limit=1200)
    assert len(huge.encode("utf-8")) <= 1200


def test_save_prune_lineage_purge_and_launch_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    hid, path = handoff.save_brief("Handoff from Claude Code:\nDo X", {"from_session": SID})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.exists()

    # Old brief gets pruned
    old = path.parent / "0000000000000000.md"
    old.write_text("stale")
    old_ts = time.time() - (handoff.RETENTION_DAYS + 2) * 86400
    os.utime(old, (old_ts, old_ts))
    handoff.save_brief("Handoff from Codex:\nDo Y", {"from_session": "other"})
    assert not old.exists()

    # Lineage and Expunge purge
    handoff.record_lineage({"id": hid, "from_session": SID,
                            "to_harness": "codex", "mode": "handoff"})
    assert len(handoff.lineage(SID)) == 1
    assert handoff.purge_session(SID) == 1
    assert not path.exists()
    assert handoff.lineage(SID) == []

    # launch_argv: leading-dash guard, model validation, opening flags per harness
    argv = handoff.launch_argv("opencode", "- bullet brief", model="sonnet-4")
    assert argv[:4] == ["opencode", "--model", "sonnet-4", "--prompt"]
    assert not argv[4].startswith("-")
    with pytest.raises(ValueError, match="invalid model"):
        handoff.launch_argv("codex", "brief", model="--dangerously-bypass")
    with pytest.raises(ValueError, match="empty"):
        handoff.launch_argv("codex", "   ")


def test_server_handoff_options_preview_move_and_exit(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("claude", "codex", "omp"):
        p = bin_dir / tool
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "auth.json").write_text("{}")

    pane = _pane(cwd=str(tmp_path))
    monkeypatch.setattr(tmux, "find_pane", lambda _id: pane)
    monkeypatch.setattr(tmux, "show_env", lambda _s=None: {"PATH": str(bin_dir)})
    monkeypatch.setattr(tmux, "capture_pane", lambda _id, lines=2000: "Working on drip sensor")
    def no_session(*_a, **_kw):
        raise expunge.Empty("none")

    monkeypatch.setattr(expunge, "identify", no_session)
    monkeypatch.setattr(accounts, "find", lambda d, p=None: (
        {"dir": str(codex_dir), "name": "Codex", "provider": "codex", "signed_in": True}
        if p == "codex" and d == str(codex_dir) else None
    ))
    monkeypatch.setattr(llm, "classify_text", lambda *_a, **_kw: {
        "goal": "Check drip sensor", "completed": [], "decisions": [],
        "state": "Mid-check", "files": ["sensor.py"], "next_step": "Run pytest",
    })
    opened = {}

    def fake_new_window(session, name, cmd, cwd=None):
        opened.update(session=session, name=name, cmd=cmd, cwd=cwd)
        return "%44"

    monkeypatch.setattr(tmux, "new_window", fake_new_window)
    monkeypatch.setattr(tmux, "pane_pid", lambda _id: "9999")
    sent = {}
    monkeypatch.setattr(tmux, "send_keys", lambda pid, keys, **_kw: sent.update(pid=pid, keys=keys))
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        states=[{"pane_id": "%9", "tool": "omp", "title": "Drip sensor"}],
        session_prs=lambda *_a: [],
        request_reparse=lambda _id: None,
        wake=lambda: None,
    ), raising=False)

    client = TestClient(server.app)

    # 1. Options for an omp pane
    r = client.get("/api/panes/%259/handoff/options?birth=4242")
    assert r.status_code == 200
    data = r.json()
    assert data["source_harness"] == "omp"
    assert data["native_targets"] == []
    by_key = {t["key"]: t for t in data["targets"]}
    assert "omp" not in by_key
    assert by_key["codex"]["available"] is True and by_key["codex"]["target_compact"] is True
    assert by_key["gemini"]["available"] is False

    # 2. Preview
    r = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "4242", "agent": "codex", "dir": str(codex_dir), "compactor": "daemon",
        "focus": "Focus on sensor.py",
    })
    assert r.status_code == 200
    prev = r.json()
    assert prev["used_screen"] is True
    assert "Check drip sensor" in prev["brief"]

    # 3. Move with edited brief + model
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "brief": prev["brief"] + "\nExtra note.", "model": "gpt-5.4",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "handoff" and body["pane_id"] == "%44"
    assert "--model" in opened["cmd"] and "gpt-5.4" in opened["cmd"]
    assert "Extra note." in opened["cmd"][-1]
    assert opened["name"] == "Drip sensor (Codex)"
    assert len(handoff.lineage()) == 1

    # 4. Native mode refuses non-Claude/Codex target cleanly
    r = client.post("/api/panes/%259/move", json={
        "mode": "native", "birth": "4242", "agent": "omp", "dir": "", "session_id": SID,
    })
    assert r.status_code == 400

    # 5. Exit works for non-Claude/Codex handoff (empty session_id)
    r = client.post("/api/panes/%259/exit", json={"birth": "4242", "session_id": ""})
    assert r.status_code == 200
    assert sent == {"pid": "%9", "keys": "/exit"}

    # 6. Birth mismatch refuses cleanly
    r = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "1111", "agent": "codex", "dir": str(codex_dir),
    })
    assert r.status_code == 409

    # 7. On-the-fly compaction (brief omitted) + rollback if tmux.new_window fails
    def fail_window(*_a, **_kw):
        raise OSError("tmux down")

    monkeypatch.setattr(tmux, "new_window", fail_window)
    before_files = set(handoff.handoffs_dir().glob("*.md"))
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
    })
    assert r.status_code == 500
    assert set(handoff.handoffs_dir().glob("*.md")) == before_files
