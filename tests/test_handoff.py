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
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from openbus import accounts, expunge, handoff, llm, llm_compatible, server, tmux

SID = "11111111-2222-4333-8444-555555555555"
LIVE_OMP = handoff.LiveAgent(tool="omp", pid=4243, start="90001")


def _pane(pid: str = "4242", cwd: str = "/srv/greenhouse",
          title: str = "Fix drip valve", cmd: str = "claude") -> tmux.Pane:
    return tmux.Pane(
        id="%9", session="work", window_index="1", window_name=cmd,
        pane_index="0", current_command=cmd, cwd=cwd, title=title, pid=pid,
    )


def test_extractors_real_shapes_and_streaming_bounds(tmp_path, monkeypatch):
    # Claude JSONL (including oversized >4 MiB line skipped before json.loads)
    claude_log = tmp_path / "claude.jsonl"
    oversized = '{"type":"user","blob":"' + ("x" * (handoff.MAX_JSONL_LINE + 16)) + '"}\n'
    claude_log.write_text(
        oversized + "\n".join(json.dumps(r) for r in [
            {"type": "user", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "Check pump pressure"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Reading valve config."},
                {"type": "tool_use", "name": "Read",
                 "input": {"file_path": "/srv/greenhouse/pump.py"}},
            ]}},
            {"type": "user", "message": {"role": "user", "content": [
                {"type": "tool_result", "content": "valve_psi = 12", "is_error": False},
            ]}},
            {"type": "user", "isSidechain": True, "origin": {"kind": "human"},
             "message": {"role": "user", "content": "ignored sidechain"}},
        ]) + "\n",
    )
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

    # Freehand folder: real {"items": [...]} shape + malformed JSON fallback to messages.json
    fh = tmp_path / "fh"
    fh.mkdir()
    (fh / "messages.json").write_text(json.dumps([{"text": "Prune roses"}]))
    (fh / "transcript.json").write_text('"corrupted-string"')
    fh_turns, fh_paths = handoff._freehand_turns(fh, root=tmp_path)
    assert fh_turns == [("user", "Prune roses")]
    assert (fh / "messages.json") in fh_paths

    (fh / "transcript.json").write_text(json.dumps({
        "items": [
            {"role": "user", "content": "Prune roses"},
            {"role": "assistant", "content": [{"type": "text", "text": "Pruned bed two."}]},
        ],
    }))
    fh_turns, _ = handoff._freehand_turns(fh, root=tmp_path)
    assert fh_turns == [("user", "Prune roses"), ("assistant", "Pruned bed two.")]

    # Gemini CLI JSON
    gem = tmp_path / "session-1.json"
    gem.write_text(json.dumps({"messages": [
        {"type": "user", "content": "Check compost temp"},
        {"type": "gemini", "content": [{"type": "text", "text": "58C and rising."}]},
    ]}))
    assert handoff._gemini_turns(gem) == [
        ("user", "Check compost temp"), ("assistant", "58C and rising."),
    ]

    # Antigravity JSONL: real USER_INPUT / PLANNER_RESPONSE record shape
    agy = tmp_path / "transcript.jsonl"
    agy.write_text("\n".join(json.dumps(r) for r in [
        {"type": "USER_INPUT", "content": "Check frost alert"},
        {"type": "PLANNER_RESPONSE", "content": "No frost tonight.",
         "tool_calls": [{"name": "read_sensor"}]},
    ]) + "\n")
    assert handoff._agy_turns(agy) == [
        ("user", "Check frost alert"), ("assistant", "No frost tonight.\n> read_sensor"),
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


def test_confinement_symlinks_and_gemini_live_home(tmp_path, monkeypatch):
    # Symlink escaping Claude account root is rejected
    acct = tmp_path / "claude-acct"
    acct.mkdir()
    outside = tmp_path / "secret.jsonl"
    outside.write_text(json.dumps({"type": "user", "origin": {"kind": "human"},
                                   "message": {"role": "user", "content": "private"}}) + "\n")
    link = acct / "escape.jsonl"
    link.symlink_to(outside)
    sess = expunge.Session("claude", SID, acct, acct / "index", 4242, "100")
    monkeypatch.setattr(accounts, "files", lambda _s, _r: [link])
    with pytest.raises(ValueError, match=r"outside|symlink"):
        handoff.extract_source(_pane(cwd=str(tmp_path)), "claude", session=sess)

    # Symlink escaping Freehand session dir is refused (falls back to screen, never reads outside)
    fh_home = tmp_path / "fh-home"
    sess_dir = fh_home / "sessions" / "sess-1"
    sess_dir.mkdir(parents=True)
    (sess_dir / "transcript.json").symlink_to(outside)
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))
    monkeypatch.setattr(tmux, "capture_pane", lambda _id, lines=2000: "screen fallback")
    src = handoff.extract_source(_pane(cwd=str(tmp_path)), "freehand", session_id="sess-1")
    assert src.turns == () and src.transcript_paths == ()
    assert src.evidence_kind == "screen"

    # Gemini resolves GEMINI_CLI_HOME from the live pane and reads <home>/.gemini/tmp
    gem_home = tmp_path / "custom-gem"
    gem_file = gem_home / ".gemini" / "tmp" / "proj" / "chats" / "session-a.json"
    gem_file.parent.mkdir(parents=True)
    gem_file.write_text(json.dumps({"messages": [
        {"type": "user", "content": "Inspect mist nozzles"},
        {"type": "gemini", "content": "All four nozzles clear."},
    ]}))
    seen_roots: list[Path] = []
    monkeypatch.setattr(
        handoff, "_proc_env", lambda _pid, _keys: {"GEMINI_CLI_HOME": str(gem_home)},
    )

    def fake_fd(_pid, root, suffix):
        seen_roots.append(root)
        return gem_file if root == gem_home / ".gemini/tmp" and suffix == ".json" else None

    monkeypatch.setattr(handoff, "_open_fd_match", fake_fd)
    gsrc = handoff.extract_source(
        _pane(cwd=str(tmp_path), cmd="gemini"), "gemini",
        agent=handoff.LiveAgent("gemini", 5001, "10"),
    )
    assert seen_roots == [gem_home / ".gemini/tmp"]
    assert gsrc.evidence_kind == "transcript"
    assert ("user", "Inspect mist nozzles") in gsrc.turns


def test_screen_fallback_and_freehand_traversal_guard(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    monkeypatch.setattr(tmux, "capture_pane",
                        lambda _id, lines=2000: "Working on tomato trellis\nFAIL test_tie")
    src = handoff.extract_source(_pane(cwd=str(tmp_path)), "freehand", session_id="../escape")
    assert src.turns == ()
    assert "FAIL test_tie" in src.screen_tail
    ev, truncated = handoff.select_evidence(src)
    assert ev.startswith("<screen>") and "FAIL test_tie" in ev and not truncated


def test_three_zone_selection_and_per_turn_truncation_flag():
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

    # Per-turn cut on a short conversation must still flag truncated=True
    short = handoff.Source("claude", SID, "/srv/greenhouse", "Short", (), (
        ("user", "Start"), ("user", "z" * 5_000),
    ), "", 5_100)
    ev2, trunc2 = handoff.select_evidence(short)
    assert trunc2 is True
    assert "[...cut...]" in ev2


def test_git_context_status_unknown_and_brief_reserves_next_step(tmp_path, monkeypatch):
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
    assert ctx["branch"] == "vent-fix" and ctx["status_ok"] is True
    assert "initial valve" in str(ctx["head"])
    assert "valve.py" in str(ctx["status"]) and "notes.txt" in str(ctx["status"])
    assert "valve.py" in str(ctx["diff_stat"])

    # Status timeout/failure must NOT report "clean"
    real_run = subprocess.run

    def fail_status(cmd, *a, **kw):
        if "status" in cmd:
            raise subprocess.TimeoutExpired(cmd, 1.0)
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", fail_status)
    timed_out = handoff.git_context(str(repo))
    assert timed_out["branch"] == "vent-fix" and timed_out["status_ok"] is False
    src = handoff.Source("claude", SID, str(repo), "Vent", (), (("user", "Fix"),), "", 100)
    brief_unknown = handoff.render_brief(src, timed_out, {"goal": "Fix", "next_step": "Test"})
    assert "unavailable; check git status" in brief_unknown
    assert "Uncommitted changes: clean" not in brief_unknown

    # 40 long status lines + 30 long diff lines must NEVER crowd out focus, goal, next_step, closing
    noisy_git = {
        "branch": "vent-fix",
        "head": "abc1234 initial valve",
        "status_ok": True,
        "status": "\n".join(f" M services/greenhouse/irrigation/zone_{i:02d}/" + ("x" * 100)
                            for i in range(40)),
        "diff_stat": "\n".join(f" services/greenhouse/irrigation/zone_{i:02d}/" + ("y" * 100)
                               for i in range(30)),
    }
    brief = handoff.render_brief(
        src, noisy_git,
        {"goal": "KEEP-GOAL", "state": "s" * 9_000, "next_step": "KEEP-NEXT-STEP"},
        focus="KEEP-FOCUS",
    )
    assert len(brief.encode("utf-8")) <= handoff.BRIEF_BYTES
    assert "KEEP-FOCUS" in brief
    assert "KEEP-GOAL" in brief
    assert "KEEP-NEXT-STEP" in brief
    assert "Before editing files, verify `git status`" in brief


def test_compactor_isolation_vendor_label_and_llm_telemetry_redaction(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_API_KEY", "secret-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-must-not-leak")

    # Only verified tool-free/read-only CLIs offer target-only compaction
    assert handoff.HARNESSES["gemini"].target_compact is None
    assert handoff.HARNESSES["antigravity"].target_compact is None
    assert "--tools" in (handoff.HARNESSES["claude"].target_compact or ())
    assert "--ephemeral" in (handoff.HARNESSES["codex"].target_compact or ())

    # Compatible daemon endpoint names actual host rather than protocol
    ep = llm_compatible.ClassifierEndpoint(
        api="openai", base_url=urlsplit("https://api.example.invalid/v1"),
        model="fast-1", key="k",
    )
    monkeypatch.setattr(llm_compatible, "classifier_endpoint", lambda: ep)
    assert handoff.daemon_vendor() == "api.example.invalid (fast-1)"
    monkeypatch.setattr(llm_compatible, "classifier_endpoint", lambda: None)

    # llm.classify_text(kind="handoff") must redact transcript/output from _emit and _trace
    emitted: list[tuple] = []
    traced: list[tuple] = []
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    monkeypatch.setattr(llm, "_admit", lambda: (0.0, time.time()))
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_kw: (
        '{"goal": "SECRET-OUTPUT"} trailing-secret', (10, 0, 5, 0.0),
    ))
    monkeypatch.setattr(llm, "_record", lambda *_a, **_kw: None)
    monkeypatch.setattr(llm, "_success", lambda *_a, **_kw: None)
    monkeypatch.setattr(llm, "_emit", lambda *a: emitted.append(a))
    monkeypatch.setattr(llm, "_trace", lambda *a: traced.append(a))
    res = llm.classify_text("sys", "SECRET-TRANSCRIPT-LINE", kind="handoff")
    assert res == {"goal": "SECRET-OUTPUT"}
    assert emitted and emitted[0][0] == "" and emitted[0][1] is None
    assert all("SECRET-TRANSCRIPT-LINE" not in str(t) and "SECRET-OUTPUT" not in str(t)
               and "trailing-secret" not in str(t) for t in traced)

    # Target-only compactor isolates daemon API keys
    src = handoff.Source(
        "claude", SID, str(tmp_path), "Fix drip valve", (tmp_path / "s.jsonl",),
        (("user", "Fix drip valve"), ("assistant", "Found leak in valve.py:42")), "", 4096,
        prs=("example-org/garden#12",),
    )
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


def test_save_prune_unindexed_purge_and_strict_launch_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _hid, path = handoff.save_brief("Handoff from Claude Code:\nDo X", {"from_session": SID})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.exists()

    # Old brief gets pruned
    old = path.parent / "0000000000000000.md"
    old.write_text("stale")
    old_ts = time.time() - (handoff.RETENTION_DAYS + 2) * 86400
    os.utime(old, (old_ts, old_ts))
    handoff.save_brief("Handoff from Codex:\nDo Y", {"from_session": "other"})
    assert not old.exists()

    # Purge removes brief even when NOT indexed in lineage.json (e.g. evicted at cap)
    assert handoff.lineage(SID) == []
    assert handoff.purge_session(SID) == 1
    assert not path.exists()

    # Purge propagates OSError instead of swallowing deletion failure
    _, path2 = handoff.save_brief("Handoff from Claude Code:\nDo Z", {"from_session": SID})
    real_unlink = Path.unlink

    def boom(self, *a, **kw):
        if self == path2:
            raise PermissionError("read-only")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", boom)
    with pytest.raises(PermissionError):
        handoff.purge_session(SID)

    # launch_argv: leading-dash guard, strict >10 kB rejection, model validation
    argv, cleaned = handoff.launch_argv("opencode", "- bullet brief", model="sonnet-4")
    assert argv[:4] == ["opencode", "--model", "sonnet-4", "--prompt"]
    assert not cleaned.startswith("-") and argv[4] == cleaned
    with pytest.raises(ValueError, match="launch limit"):
        handoff.launch_argv("codex", "a" * (handoff.BRIEF_BYTES + 1), strict=True)
    with pytest.raises(ValueError, match="invalid model"):
        handoff.launch_argv("codex", "brief", model="--dangerously-bypass")
    with pytest.raises(ValueError, match="empty"):
        handoff.launch_argv("codex", "   ")


def _setup_server_env(tmp_path, monkeypatch, *, live=LIVE_OMP):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool in ("claude", "codex", "omp", "freehand", "opencode"):
        p = bin_dir / tool
        p.write_text("#!/bin/sh\nexit 0\n")
        p.chmod(0o755)
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "auth.json").write_text("{}")

    pane = _pane(cwd=str(tmp_path), cmd=live.tool)
    monkeypatch.setattr(tmux, "find_pane", lambda pid: pane if pid == "%9" else _pane(
        pid="9999", cwd=str(tmp_path), cmd="codex",
    ))
    monkeypatch.setattr(tmux, "pane_dead", lambda _id: False)
    monkeypatch.setattr(tmux, "show_env", lambda _s=None: {"PATH": str(bin_dir)})
    monkeypatch.setattr(tmux, "capture_pane", lambda _id, lines=2000: "Working on drip sensor")
    monkeypatch.setattr(handoff, "live_agent", lambda p: (
        live if p.id == "%9" else handoff.LiveAgent("codex", 9999, "99001")
    ))
    monkeypatch.setattr(server, "_handoff_started", lambda _pid, _to: True)
    monkeypatch.setattr(accounts, "find", lambda d, p=None: (
        {"dir": str(codex_dir), "name": "Codex", "provider": "codex", "signed_in": True}
        if p == "codex" and d == str(codex_dir) else None
    ))
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        states=[{"pane_id": "%9", "tool": live.tool, "title": "Drip sensor"}],
        session_prs=lambda *_a: [],
        request_reparse=lambda _id: None,
        wake=lambda: None,
    ), raising=False)
    return codex_dir


def test_server_handoff_lifecycle_guards_and_warnings(tmp_path, monkeypatch):
    codex_dir = _setup_server_env(tmp_path, monkeypatch)
    monkeypatch.setattr(llm, "classify_text", lambda *_a, **_kw: {
        "goal": "Check drip sensor", "completed": [], "decisions": [],
        "state": "Mid-check", "files": ["sensor.py"], "next_step": "Run pytest",
    })
    opened = {}
    monkeypatch.setattr(tmux, "new_window", lambda session, name, cmd, cwd=None: (
        opened.update(session=session, name=name, cmd=cmd, cwd=cwd) or "%44"
    ))
    monkeypatch.setattr(tmux, "pane_pid", lambda _id: "9999")
    sent = {}
    monkeypatch.setattr(tmux, "send_keys", lambda pid, keys, **_kw: sent.update(pid=pid, keys=keys))

    client = TestClient(server.app)

    # 1. Misconfigured daemon endpoint degrades cleanly (no 500; target-only still listed)
    def bad_vendor():
        raise ValueError("bad url")

    with monkeypatch.context() as mp:
        mp.setattr(handoff, "daemon_vendor", bad_vendor)
        r = client.get("/api/panes/%259/handoff/options?birth=4242")
        assert r.status_code == 200
        assert r.json()["daemon_vendor"] is None
        assert any(t["key"] == "codex" and t["target_compact"] for t in r.json()["targets"])

    # 2. Options returns agent_token & evidence_kind
    r = client.get("/api/panes/%259/handoff/options?birth=4242")
    assert r.status_code == 200
    data = r.json()
    assert data["source_harness"] == "omp"
    assert data["agent_token"] == LIVE_OMP.token
    assert data["evidence_kind"] == "screen"
    by_key = {t["key"]: t for t in data["targets"]}
    assert by_key["gemini"]["target_compact"] is False
    assert by_key["antigravity"]["target_compact"] is False

    # 3. Stale agent_token or changed evidence_kind refuses preview with 409
    r = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": "omp:9999:1", "expected_evidence": "screen",
    })
    assert r.status_code == 409
    r = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "expected_evidence": "transcript",
    })
    assert r.status_code == 409

    # 4. Preview succeeds with matching agent_token & expected_evidence
    r = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "expected_evidence": "screen",
        "compactor": "daemon", "focus": "Focus on sensor.py",
    })
    assert r.status_code == 200
    prev = r.json()
    assert prev["used_screen"] is True and "Check drip sensor" in prev["brief"]

    # 5. Over-limit edited brief is rejected with 400 (never silently truncated)
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": "x" * (handoff.BRIEF_BYTES + 50),
    })
    assert r.status_code == 400

    # 6. Move with edited brief + model succeeds and archives the exact launched brief
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": prev["brief"] + "\nExtra note.", "model": "gpt-5.4",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "handoff" and body["pane_id"] == "%44"
    assert "--model" in opened["cmd"] and "gpt-5.4" in opened["cmd"]
    assert "Extra note." in opened["cmd"][-1]
    assert opened["name"] == "Drip sensor (Codex)"
    saved_md = (handoff.handoffs_dir() / f"{body['handoff_id']}.md").read_text()
    assert opened["cmd"][-1] in saved_md

    # 7. Lineage write failure returns 200 with warning (does not hide working pane)
    def disk_full(_entry):
        raise OSError("full")

    monkeypatch.setattr(handoff, "record_lineage", disk_full)
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": prev["brief"],
    })
    assert r.status_code == 200
    assert r.json()["pane_id"] == "%44"
    assert "warning" in r.json()

    # 8. Target CLI dying immediately after new_window fails 500 & rolls back saved brief
    monkeypatch.setattr(server, "_handoff_started", lambda _pid, _to: False)
    before_files = set(handoff.handoffs_dir().glob("*.md"))
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": prev["brief"],
    })
    assert r.status_code == 500
    assert set(handoff.handoffs_dir().glob("*.md")) == before_files

    # 9. Exit enforces live agent_token (refuses empty both or wrong token; succeeds with match)
    r = client.post("/api/panes/%259/exit", json={"birth": "4242", "session_id": ""})
    assert r.status_code == 400
    r = client.post("/api/panes/%259/exit", json={
        "birth": "4242", "session_id": "", "agent_token": "omp:9999:1",
    })
    assert r.status_code == 409
    r = client.post("/api/panes/%259/exit", json={
        "birth": "4242", "session_id": "", "agent_token": LIVE_OMP.token,
    })
    assert r.status_code == 200
    assert sent == {"pid": "%9", "keys": "/exit"}


def test_options_to_preview_for_codex_freehand_and_opencode(tmp_path, monkeypatch):
    client = TestClient(server.app)
    captured_payloads: list[str] = []

    def fake_classify(_sys, payload, **_kw):
        captured_payloads.append(payload)
        return {"goal": "Continue", "completed": [], "decisions": [],
                "state": "In flight", "files": [], "next_step": "Verify"}

    monkeypatch.setattr(llm, "classify_text", fake_classify)

    # A) Bound Codex pane with TWO rollout files: verifies original ask + latest turn in order
    with monkeypatch.context() as mp:
        codex_root = tmp_path / ".codex-src"
        codex_root.mkdir()
        r1 = codex_root / "rollout-2026-01-01-a.jsonl"
        r2 = codex_root / "rollout-2026-01-02-b.jsonl"
        r1.write_text("\n".join(json.dumps(x) for x in [
            {"type": "event_msg",
             "payload": {"type": "user_message", "message": "FIRST CODEX ASK"}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Part one."}],
            }},
        ]) + "\n")
        r2.write_text("\n".join(json.dumps(x) for x in [
            {"type": "event_msg",
             "payload": {"type": "user_message", "message": "LATEST CODEX TURN"}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Part two."}],
            }},
        ]) + "\n")
        live_codex = handoff.LiveAgent("codex", 6001, "500")
        _setup_server_env(tmp_path, mp, live=live_codex)
        claude_dir = tmp_path / ".claude"
        claude_dir.mkdir()
        (claude_dir / ".credentials.json").write_text("{}")
        mp.setattr(accounts, "find", lambda d, p=None: (
            {"dir": str(claude_dir), "name": "Claude", "provider": "claude", "signed_in": True}
            if p == "claude" and d == str(claude_dir) else None
        ))
        codex_sess = expunge.Session("codex", SID, codex_root, codex_root / "index", 6001, "500")
        mp.setattr(expunge, "identify", lambda *_a, **_kw: codex_sess)
        mp.setattr(accounts, "files", lambda _s, _r: [r2, r1])  # unsorted on purpose

        opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert opts["evidence_kind"] == "transcript" and opts["session_id"] == SID
        prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "claude", "dir": str(claude_dir),
            "session_id": SID, "agent_token": live_codex.token, "expected_evidence": "transcript",
        })
        assert prev.status_code == 200 and prev.json()["used_screen"] is False
        ev = captured_payloads[-1]
        assert ev.index("FIRST CODEX ASK") < ev.index("LATEST CODEX TURN")

    # B) Freehand pane resolved server-side (via --resume) with real {"items": [...]} fixture
    with monkeypatch.context() as mp:
        fh_home = tmp_path / "freehand-home"
        fh_sess = fh_home / "sessions" / "fh-42"
        fh_sess.mkdir(parents=True)
        (fh_sess / "transcript.json").write_text(json.dumps({
            "items": [
                {"role": "user", "content": "FREEHAND ORIGINAL ASK"},
                {"role": "assistant", "content": "FREEHAND ASSISTANT REPLY"},
            ],
        }))
        live_fh = handoff.LiveAgent("freehand", 6002, "501")
        codex_dir = _setup_server_env(tmp_path, mp, live=live_fh)
        mp.setenv("FREEHAND_HOME", str(fh_home))
        mp.setattr(handoff, "_cmdline_flag", lambda pid, _f: "fh-42" if pid == 6002 else "")
        fh_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert fh_opts["session_id"] == "fh-42" and fh_opts["evidence_kind"] == "transcript"
        fh_prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": fh_opts["session_id"], "agent_token": live_fh.token,
            "expected_evidence": "transcript",
        })
        assert fh_prev.status_code == 200 and fh_prev.json()["used_screen"] is False
        assert "FREEHAND ORIGINAL ASK" in captured_payloads[-1]
        assert "FREEHAND ASSISTANT REPLY" in captured_payloads[-1]

    # C) OpenCode pane resolved server-side via `opencode db` + `opencode export`
    with monkeypatch.context() as mp:
        live_oc = handoff.LiveAgent("opencode", 6003, "502")
        codex_dir = _setup_server_env(tmp_path, mp, live=live_oc)
        mp.setattr(handoff, "_cmdline_flag", lambda *_a: "")
        mp.setattr(tmux, "started_at", lambda _ticks: 1_700_000_000.0)

        def fake_oc_run(cmd, *_a, **_kw):
            if cmd[:2] == ["opencode", "db"]:
                return SimpleNamespace(stdout=json.dumps([
                    {"id": "oc-99", "directory": str(tmp_path), "time_updated": 1_700_000_005_000},
                ]))
            if cmd[:3] == ["opencode", "export", "oc-99"]:
                return SimpleNamespace(stdout=json.dumps({"messages": [
                    {"info": {"role": "user"},
                     "parts": [{"type": "text", "text": "OPENCODE ORIGINAL ASK"}]},
                    {"info": {"role": "assistant"},
                     "parts": [{"type": "text", "text": "OPENCODE REPLY"}]},
                ]}))
            return SimpleNamespace(returncode=1, stdout="")

        mp.setattr(subprocess, "run", fake_oc_run)
        oc_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert oc_opts["session_id"] == "oc-99" and oc_opts["evidence_kind"] == "transcript"
        oc_prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": oc_opts["session_id"], "agent_token": live_oc.token,
            "expected_evidence": "transcript",
        })
        assert oc_prev.status_code == 200 and oc_prev.json()["used_screen"] is False
        assert "OPENCODE ORIGINAL ASK" in captured_payloads[-1]
        assert "OPENCODE REPLY" in captured_payloads[-1]
