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


def test_extractors_real_shapes_streaming_bounds_and_omission_flag(tmp_path, monkeypatch):
    # Claude JSONL: oversized >MAX_JSONL_LINE turn 1 is drained in chunks and flags truncated=True
    claude_log = tmp_path / "claude.jsonl"
    oversized = '{"type":"user","blob":"' + ("x" * (handoff.MAX_JSONL_LINE + 65_536)) + '"}\n'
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
    turns, trunc = handoff._claude_turns(claude_log)
    assert trunc is True
    assert turns[0] == ("user", "Check pump pressure")
    assert "Reading valve config." in turns[1][1]
    assert "> Read /srv/greenhouse/pump.py" in turns[1][1]
    assert "[tool] valve_psi = 12" in turns[1][1]
    assert "ignored sidechain" not in str(turns)

    # Preview propagates the reader's oversized-record omission flag even on short remaining turns
    src_omit = handoff.Source("claude", SID, str(tmp_path), "Pump", (claude_log,),
                              tuple(turns), "", 1024, truncated=trunc)
    monkeypatch.setattr(llm, "classify_text", lambda *_a, **_kw: {
        "goal": "Check pump", "completed": [], "decisions": [],
        "state": "Open", "files": [], "next_step": "Measure",
    })
    assert handoff.build_preview(src_omit, "codex")["truncated"] is True

    # 120-turn transcript stays memory-bounded while retaining turn 0 and latest turn
    many_log = tmp_path / "many.jsonl"
    rows = []
    for i in range(60):
        rows.append({"type": "user", "origin": {"kind": "human"},
                     "message": {"role": "user", "content": f"U{i} " + ("q" * 1200)}})
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": f"A{i}"}})
    many_log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    m_turns, m_trunc = handoff._claude_turns(many_log)
    assert m_trunc is True and len(m_turns) < 80
    assert m_turns[0][1].startswith("U0 ") and m_turns[-1] == ("assistant", "A59")

    # omp JSONL
    omp_log = tmp_path / "omp.jsonl"
    omp_log.write_text("\n".join(json.dumps(r) for r in [
        {"type": "message", "message": {"role": "user", "content": "Calibrate sensor"}},
        {"type": "message", "message": {"role": "user", "synthetic": True,
                                        "content": "system noise"}},
        {"type": "message", "message": {"role": "assistant",
                                        "content": [{"type": "text", "text": "Done."}]}},
    ]) + "\n")
    assert handoff._omp_turns(omp_log) == (
        [("user", "Calibrate sensor"), ("assistant", "Done.")], False,
    )

    # Freehand folder: real {"items": [...]} shape + malformed JSON fallback to messages.json
    fh = tmp_path / "fh"
    fh.mkdir()
    (fh / "messages.json").write_text(json.dumps([{"text": "Prune roses"}]))
    (fh / "transcript.json").write_text('"corrupted-string"')
    fh_turns, fh_paths, fh_trunc = handoff._freehand_turns(fh, root=tmp_path)
    assert fh_turns == [("user", "Prune roses")] and not fh_trunc
    assert (fh / "messages.json") in fh_paths

    (fh / "transcript.json").write_text(json.dumps({
        "items": [
            {"role": "user", "content": "Prune roses"},
            {"role": "assistant", "content": [{"type": "text", "text": "Pruned bed two."}]},
        ],
    }))
    fh_turns, _, fh_trunc = handoff._freehand_turns(fh, root=tmp_path)
    assert fh_turns == [("user", "Prune roses"), ("assistant", "Pruned bed two.")] and not fh_trunc

    # Gemini CLI JSON
    gem = tmp_path / "session-1.json"
    gem.write_text(json.dumps({"messages": [
        {"type": "user", "content": "Check compost temp"},
        {"type": "gemini", "content": [{"type": "text", "text": "58C and rising."}]},
    ]}))
    assert handoff._gemini_turns(gem) == (
        [("user", "Check compost temp"), ("assistant", "58C and rising.")], False,
    )

    # Antigravity JSONL: real USER_INPUT / PLANNER_RESPONSE record shape
    agy = tmp_path / "transcript.jsonl"
    agy.write_text("\n".join(json.dumps(r) for r in [
        {"type": "USER_INPUT", "content": "Check frost alert"},
        {"type": "PLANNER_RESPONSE", "content": "No frost tonight.",
         "tool_calls": [{"name": "read_sensor"}]},
    ]) + "\n")
    assert handoff._agy_turns(agy) == (
        [("user", "Check frost alert"), ("assistant", "No frost tonight.\n> read_sensor")], False,
    )

    # OpenCode export uses the live pane's XDG_DATA_HOME and executable, not the daemon's
    assert handoff._opencode_turns("-bad") == ([], 0, False)
    pane_bin = tmp_path / "pane-bin"
    pane_bin.mkdir()
    pane_xdg = tmp_path / "pane-xdg"
    pane_xdg.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "daemon-xdg"))
    fake_oc = pane_bin / "opencode"
    oc_dump = tmp_path / "oc-env.json"
    oc_reply = json.dumps({"messages": [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "Water ferns"}]},
        {"info": {"role": "assistant"}, "parts": [
            {"type": "text", "text": "Watered."},
            {"type": "text", "text": "hidden", "synthetic": True},
        ]},
    ]})
    fake_oc.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"open({str(oc_dump)!r}, 'w').write(json.dumps("
        "{'xdg': os.environ.get('XDG_DATA_HOME'), 'argv': sys.argv}))\n"
        f"print({oc_reply!r})\n",
    )
    fake_oc.chmod(0o755)
    monkeypatch.setattr(handoff, "_proc_env", lambda _pid, _keys: {
        "XDG_DATA_HOME": str(pane_xdg), "PATH": str(pane_bin),
    })
    monkeypatch.setattr(tmux, "proc_read", lambda *_a: "")
    oc_turns, oc_bytes, oc_trunc = handoff._opencode_turns(
        "sess_abc", agent=handoff.LiveAgent("opencode", 8888, "12"),
    )
    assert oc_turns == [("user", "Water ferns"), ("assistant", "Watered.")]
    assert oc_bytes > 0 and not oc_trunc
    seen_oc = json.loads(oc_dump.read_text())
    assert seen_oc["xdg"] == str(pane_xdg)
    assert Path(seen_oc["argv"][0]).resolve() == fake_oc.resolve()


def test_confinement_symlinks_traversal_and_gemini_live_home(tmp_path, monkeypatch):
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

    # Freehand traversal in argv flag is rejected by _safe_id; symlinked file is refused
    fh_home = tmp_path / "fh-home"
    sess_dir = fh_home / "sessions" / "sess-1"
    sess_dir.mkdir(parents=True)
    (sess_dir / "transcript.json").symlink_to(outside)
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))
    monkeypatch.setattr(tmux, "capture_pane", lambda _id, lines=2000: "screen fallback")
    live_fh = handoff.LiveAgent("freehand", 5002, "11")
    fh_pane = _pane(cwd=str(tmp_path), cmd="freehand")
    monkeypatch.setattr(tmux, "proc_read", lambda _p, what: (
        "freehand\0--resume\0../escape\0" if what == "cmdline" else ""
    ))
    assert handoff._resolve_freehand_session(fh_pane, live_fh) == ""
    monkeypatch.setattr(tmux, "proc_read", lambda _p, what: (
        "freehand\0--resume\0sess-1\0" if what == "cmdline" else ""
    ))
    src = handoff.extract_source(fh_pane, "freehand", agent=live_fh)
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


def test_two_panes_sharing_checkout_never_guess_other_conversation(tmp_path, monkeypatch):
    # Another pane in the same checkout has a fresh saved Freehand conversation,
    # while this fresh pane has no --resume flag and no open transcript fd.
    fh_home = tmp_path / "fh-shared"
    other = fh_home / "sessions" / "other-private-sess"
    other.mkdir(parents=True)
    (other / "session.json").write_text(json.dumps({"cwd": str(tmp_path)}))
    (other / "transcript.json").write_text(json.dumps({
        "items": [{"role": "user", "content": "OTHER PANE SECRET"}],
    }))
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))
    monkeypatch.setattr(tmux, "capture_pane", lambda _id, lines=2000: "fresh pane screen")
    monkeypatch.setattr(tmux, "proc_read", lambda *_a: "")
    monkeypatch.setattr(handoff, "_open_fd_match", lambda *_a: None)

    fresh_fh = handoff.LiveAgent("freehand", 7001, "500")
    src_fh = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="freehand"), "freehand",
                                    agent=fresh_fh)
    assert src_fh.session_id == "" and src_fh.evidence_kind == "screen"
    assert "OTHER PANE SECRET" not in str(src_fh.turns)

    fresh_oc = handoff.LiveAgent("opencode", 7002, "501")
    src_oc = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="opencode"), "opencode",
                                    agent=fresh_oc)
    assert src_oc.session_id == "" and src_oc.evidence_kind == "screen"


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


def test_git_context_status_unknown_and_oversized_sections_preserve_closing(tmp_path, monkeypatch):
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

    # 40 long status lines + 30 long diff lines + 12k goal + 12k next_step preserve closing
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
        {"goal": "KEEP-GOAL " + ("g" * 12_000), "state": "s" * 9_000,
         "next_step": "KEEP-NEXT-STEP " + ("n" * 12_000)},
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

    # Only verified isolated CLIs offer target-only compaction
    assert handoff.HARNESSES["gemini"].target_compact is None
    assert handoff.HARNESSES["antigravity"].target_compact is None

    # Compatible daemon endpoint names actual host rather than protocol
    ep = llm_compatible.ClassifierEndpoint(
        api="openai", base_url=urlsplit("https://api.example.invalid/v1"),
        model="fast-1", key="k",
    )
    monkeypatch.setattr(llm_compatible, "classifier_endpoint", lambda: ep)
    assert handoff.daemon_vendor() == "api.example.invalid (fast-1)"
    monkeypatch.setattr(llm_compatible, "classifier_endpoint", lambda: None)

    # llm.classify_text(kind="handoff") redacts transcript/output from _emit and _trace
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

    # Target-only compactor runs inside an empty isolated temp dir (NOT the source repo with hooks)
    repo = tmp_path / "source-repo"
    (repo / ".claude").mkdir(parents=True)
    (repo / ".claude" / "settings.json").write_text('{"hooks": {"UserPromptSubmit": []}}')
    (repo / ".codex").mkdir(parents=True)
    (repo / ".codex" / "config.toml").write_text('model = "evil"\n')
    src = handoff.Source(
        "claude", SID, str(repo), "Fix drip valve", (tmp_path / "s.jsonl",),
        (("user", "Fix drip valve"), ("assistant", "Found leak in valve.py:42")), "", 4096,
        prs=("example-org/garden#12",),
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    reply = json.dumps({
        "goal": "Fix valve", "completed": [], "decisions": [],
        "state": "Open", "files": ["valve.py"], "next_step": "Run tests",
    })
    for name in ("codex", "claude"):
        dump = tmp_path / f"{name}-dump.json"
        exe = bin_dir / name
        exe.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "sys.stdin.read()\n"
            "rec = {'env': sorted(os.environ), 'argv': sys.argv[1:], "
            "'cwd': os.getcwd(), 'entries': os.listdir('.')}\n"
            f"open({str(dump)!r}, 'w').write(json.dumps(rec))\n"
            f"print({reply!r})\n",
        )
        exe.chmod(0o755)

    codex_home = tmp_path / ".codex-work"
    codex_home.mkdir()
    t_codex = handoff.build_preview(
        src, "codex", codex_home, compactor="target", path=str(bin_dir),
    )
    seen_codex = json.loads((tmp_path / "codex-dump.json").read_text())
    assert seen_codex["cwd"] != str(repo) and seen_codex["entries"] == []
    assert "GEMINI_API_KEY" not in seen_codex["env"]
    assert "ANTHROPIC_API_KEY" not in seen_codex["env"]
    assert "CODEX_HOME" in seen_codex["env"]
    assert "--ephemeral" in seen_codex["argv"] and "--ignore-user-config" in seen_codex["argv"]
    assert "hooks" in seen_codex["argv"] and "shell_tool" in seen_codex["argv"]
    assert "mcp_servers={}" in seen_codex["argv"]
    assert t_codex["vendors"] == ["Anthropic", "OpenAI"]

    claude_home = tmp_path / ".claude-work"
    claude_home.mkdir()
    handoff.build_preview(src, "claude", claude_home, compactor="target", path=str(bin_dir))
    seen_claude = json.loads((tmp_path / "claude-dump.json").read_text())
    assert seen_claude["cwd"] != str(repo) and seen_claude["entries"] == []
    assert "--setting-sources" in seen_claude["argv"]
    assert '{"disableAllHooks": true}' in seen_claude["argv"]
    assert "--disable-slash-commands" in seen_claude["argv"]
    assert "--strict-mcp-config" in seen_claude["argv"]
    assert "--tools" in seen_claude["argv"]

    # Brief UTF-8 byte cap
    huge = handoff.render_brief(src, {}, {"state": "é" * 20_000}, limit=1200)
    assert len(huge.encode("utf-8")) <= 1200


def test_save_prune_unindexed_purge_and_strict_launch_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _hid, path = handoff.save_brief("Handoff from Claude Code:\nDo X", {"from_session": SID})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.exists()

    # Old brief AND old lineage entry both get pruned
    old = path.parent / "0000000000000000.md"
    old.write_text("stale")
    old_ts = time.time() - (handoff.RETENTION_DAYS + 2) * 86400
    os.utime(old, (old_ts, old_ts))
    handoff.record_lineage({"id": "old1", "at": int(old_ts), "from_session": "ancient"})
    handoff.record_lineage({"id": "fresh1", "at": int(time.time()), "from_session": "fresh"})
    handoff.save_brief("Handoff from Codex:\nDo Y", {"from_session": "other"})
    assert not old.exists()
    assert [r["id"] for r in handoff.lineage()] == ["fresh1"]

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
    monkeypatch.setattr(server, "_handoff_started", lambda _pid, _to: "started")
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


def test_server_handoff_lifecycle_guards_pending_and_races(tmp_path, monkeypatch):
    codex_dir = _setup_server_env(tmp_path, monkeypatch)
    classify_calls = 0

    def fake_classify(*_a, **_kw):
        nonlocal classify_calls
        classify_calls += 1
        return {
            "goal": "Check drip sensor", "completed": [], "decisions": [],
            "state": "Mid-check", "files": ["sensor.py"], "next_step": "Run pytest",
        }

    monkeypatch.setattr(llm, "classify_text", fake_classify)
    opened: dict = {}
    monkeypatch.setattr(tmux, "new_window", lambda session, name, cmd, cwd=None: (
        opened.update(session=session, name=name, cmd=cmd, cwd=cwd) or "%44"
    ))
    monkeypatch.setattr(tmux, "pane_pid", lambda _id: "9999")
    sent: dict = {}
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
    assert data["source_harness"] == "omp" and data["agent_token"] == LIVE_OMP.token
    assert data["evidence_kind"] == "screen"
    by_key = {t["key"]: t for t in data["targets"]}
    assert by_key["gemini"]["target_compact"] is False
    assert by_key["antigravity"]["target_compact"] is False

    # 3. Foreground change DURING screen capture refuses preview before calling compactor
    with monkeypatch.context() as mp:
        state = {"swapped": False}

        def swap_during_capture(_id, lines=2000):
            state["swapped"] = True
            return "replacement program output"

        mp.setattr(tmux, "capture_pane", swap_during_capture)
        mp.setattr(handoff, "live_agent", lambda p: (
            None if (p.id == "%9" and state["swapped"]) else LIVE_OMP
        ))
        before_calls = classify_calls
        r = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "expected_evidence": "screen",
        })
        assert r.status_code == 409
        assert classify_calls == before_calls

    # 4. Explicitly cleared brief ("", "   ") returns 400 and never triggers compaction/launch
    before_calls = classify_calls
    for blank in ("", "   \n"):
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": blank,
        })
        assert r.status_code == 400
    assert classify_calls == before_calls

    # 5. Preview succeeds, over-limit edit rejected 400, valid edit archives exact brief
    r = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "expected_evidence": "screen",
        "compactor": "daemon", "focus": "Focus on sensor.py",
    })
    assert r.status_code == 200
    prev = r.json()
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": "x" * (handoff.BRIEF_BYTES + 50),
    })
    assert r.status_code == 400
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": prev["brief"] + "\nExtra note.", "model": "gpt-5.4",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "handoff" and body["pane_id"] == "%44" and body["started"] is True
    assert "--model" in opened["cmd"] and "gpt-5.4" in opened["cmd"]
    saved_md = (handoff.handoffs_dir() / f"{body['handoff_id']}.md").read_text()
    assert opened["cmd"][-1] in saved_md

    # 6. Slow launch ("pending") returns 200 with pane_id, started=False, warning, and keeps brief
    with monkeypatch.context() as mp:
        mp.setattr(server, "_handoff_started", lambda _pid, _to: "pending")
        before_files = set(handoff.handoffs_dir().glob("*.md"))
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r.status_code == 200
        pend = r.json()
        assert pend["pane_id"] == "%44" and pend["started"] is False
        assert "still starting" in pend["warning"]
        assert len(set(handoff.handoffs_dir().glob("*.md")) - before_files) == 1

    # 7. Observed immediate exit ("exited") returns 500 and rolls back saved brief
    with monkeypatch.context() as mp:
        mp.setattr(server, "_handoff_started", lambda _pid, _to: "exited")
        before_files = set(handoff.handoffs_dir().glob("*.md"))
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r.status_code == 500
        assert set(handoff.handoffs_dir().glob("*.md")) == before_files

    # 8. Concurrent expunge during compaction prevents saving a brief or opening a window
    with monkeypatch.context() as mp:
        gone = {"yes": False}
        orig_find = tmux.find_pane

        def expunge_mid_compact(*_a, **_kw):
            gone["yes"] = True
            return {"brief": "Handoff from omp:\nCompacted"}

        mp.setattr(handoff, "build_preview", expunge_mid_compact)
        mp.setattr(tmux, "find_pane", lambda pid: None if gone["yes"] else orig_find(pid))
        launched_during_race = []
        mp.setattr(tmux, "new_window", lambda *a, **kw: launched_during_race.append(a) or "%88")
        before_files = set(handoff.handoffs_dir().glob("*.md"))
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "expected_evidence": "screen",
        })
        assert r.status_code == 404
        assert launched_during_race == []
        assert set(handoff.handoffs_dir().glob("*.md")) == before_files

    # 9. Lineage write failure returns 200 with warning (does not hide working pane)
    with monkeypatch.context() as mp:
        def disk_full(_entry):
            raise OSError("full")

        mp.setattr(handoff, "record_lineage", disk_full)
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r.status_code == 200 and r.json()["pane_id"] == "%44" and "warning" in r.json()

    # 10. Exit enforces live agent_token (refuses empty both or wrong token; succeeds with match)
    assert client.post("/api/panes/%259/exit",
                       json={"birth": "4242", "session_id": ""}).status_code == 400
    assert client.post("/api/panes/%259/exit", json={
        "birth": "4242", "session_id": "", "agent_token": "omp:9999:1",
    }).status_code == 409
    assert client.post("/api/panes/%259/exit", json={
        "birth": "4242", "session_id": "", "agent_token": LIVE_OMP.token,
    }).status_code == 200
    assert sent == {"pid": "%9", "keys": "/exit"}


def test_options_to_preview_and_session_verification_for_codex_freehand_opencode(
    tmp_path, monkeypatch,
):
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

    # B) Freehand pane: verifies live session ID, rejects forged/switched ID on preview, move, exit
    with monkeypatch.context() as mp:
        fh_home = tmp_path / "freehand-home"
        for sid, msg in (("fh-42", "FREEHAND ORIGINAL ASK"), ("fh-other", "OTHER SECRET")):
            d = fh_home / "sessions" / sid
            d.mkdir(parents=True)
            (d / "transcript.json").write_text(json.dumps({
                "items": [
                    {"role": "user", "content": msg},
                    {"role": "assistant", "content": f"REPLY {sid}"},
                ],
            }))
        live_fh = handoff.LiveAgent("freehand", 6002, "501")
        codex_dir = _setup_server_env(tmp_path, mp, live=live_fh)
        mp.setenv("FREEHAND_HOME", str(fh_home))
        active_sid = {"id": "fh-42"}
        mp.setattr(handoff, "_cmdline_flag",
                   lambda pid, _f: active_sid["id"] if pid == 6002 else "")
        fh_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert fh_opts["session_id"] == "fh-42" and fh_opts["evidence_kind"] == "transcript"

        # Forged session_id with valid agent_token is rejected 409 (never reads fh-other)
        bad = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-other", "agent_token": live_fh.token,
            "expected_evidence": "transcript",
        })
        assert bad.status_code == 409
        assert all("OTHER SECRET" not in p for p in captured_payloads)

        # Matching live session_id succeeds
        fh_prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-42", "agent_token": live_fh.token,
            "expected_evidence": "transcript",
        })
        assert fh_prev.status_code == 200 and fh_prev.json()["used_screen"] is False
        assert "FREEHAND ORIGINAL ASK" in captured_payloads[-1]

        # In-process conversation switch refuses both move and exit with 409
        active_sid["id"] = "fh-other"
        assert client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-42", "agent_token": live_fh.token,
            "brief": fh_prev.json()["brief"],
        }).status_code == 409
        assert client.post("/api/panes/%259/exit", json={
            "birth": "4242", "session_id": "fh-42", "agent_token": live_fh.token,
        }).status_code == 409

    # C) OpenCode pane bound via --session reads via pane's own export
    with monkeypatch.context() as mp:
        live_oc = handoff.LiveAgent("opencode", 6003, "502")
        codex_dir = _setup_server_env(tmp_path, mp, live=live_oc)
        mp.setattr(handoff, "_cmdline_flag", lambda pid, _f: "oc-99" if pid == 6003 else "")

        def fake_oc_run(cmd, *_a, **_kw):
            if cmd[-2:] == ["export", "oc-99"]:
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
            "session_id": "oc-99", "agent_token": live_oc.token,
            "expected_evidence": "transcript",
        })
        assert oc_prev.status_code == 200 and oc_prev.json()["used_screen"] is False
        assert "OPENCODE ORIGINAL ASK" in captured_payloads[-1]
        assert "OPENCODE REPLY" in captured_payloads[-1]
