"""Tests for cross-harness session handoff (openbus/handoff.py and server endpoints).

Every conversation and fixture is invented from scratch.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from openbus import (
    accounts,
    agent_move,
    classify,
    expunge,
    handoff,
    llm,
    llm_compatible,
    server,
    stale,
    tmux,
)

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

    # Human steering budget charges retained shortened text (4k), not raw 12k turns:
    # three 12k prompts + a 4th 5k correction pushed outside RECENT_TURNS must ALL survive.
    steer_log = tmp_path / "steer.jsonl"
    steer_rows = [
        {"type": "user", "origin": {"kind": "human"},
         "message": {"role": "user", "content": "ROOT GOAL"}},
        {"type": "assistant", "message": {"role": "assistant", "content": "Ack 0"}},
    ]
    for i in range(3):
        steer_rows.append({"type": "user", "origin": {"kind": "human"},
                           "message": {"role": "user", "content": f"LONG-{i} " + ("a" * 12_000)}})
        steer_rows.append({"type": "assistant",
                           "message": {"role": "assistant", "content": f"Reply {i}"}})
    steer_rows.append({"type": "user", "origin": {"kind": "human"},
                       "message": {"role": "user",
                                   "content": "FOURTH-CORRECTION " + ("b" * 5_000)}})
    for i in range(15):
        steer_rows.append({"type": "assistant",
                           "message": {"role": "assistant", "content": f"Tail step {i}"}})
        steer_rows.append({"type": "user",
                           "message": {"role": "user", "content": [{"type": "tool_result",
                                                                    "content": f"ok {i}"}]}})
    steer_log.write_text("\n".join(json.dumps(r) for r in steer_rows) + "\n")
    s_turns, s_trunc = handoff._claude_turns(steer_log)
    assert s_trunc is True
    joined = "\n".join(t for _, t in s_turns)
    assert "ROOT GOAL" in joined and "FOURTH-CORRECTION" in joined
    ev_steer, _ = handoff.select_evidence(
        handoff.Source("claude", SID, str(tmp_path), "Steer", (), tuple(s_turns), "", 50_000),
    )
    assert "FOURTH-CORRECTION" in ev_steer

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


def test_opencode_env_isolation_default_storage_and_nonstreaming_doc_caps(tmp_path, monkeypatch):
    # OpenCode export respects both custom pane XDG_DATA_HOME and unset pane XDG_DATA_HOME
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
    monkeypatch.setattr(tmux, "proc_read", lambda *_a: "")

    # Case 1: Pane has its own XDG_DATA_HOME
    monkeypatch.setattr(handoff, "_proc_env", lambda _pid, _keys: {
        "XDG_DATA_HOME": str(pane_xdg), "PATH": str(pane_bin),
    })
    oc_turns, oc_bytes, oc_trunc = handoff._opencode_turns(
        "sess_abc", agent=handoff.LiveAgent("opencode", 8888, "12"),
    )
    assert oc_turns == [("user", "Water ferns"), ("assistant", "Watered.")]
    assert oc_bytes > 0 and not oc_trunc
    seen_oc = json.loads(oc_dump.read_text())
    assert seen_oc["xdg"] == str(pane_xdg)
    assert Path(seen_oc["argv"][0]).resolve() == fake_oc.resolve()

    # Case 2: Pane uses default storage (XDG_DATA_HOME unset) even when daemon sets XDG_DATA_HOME
    monkeypatch.setattr(handoff, "_proc_env", lambda _pid, _keys: {
        "HOME": str(tmp_path / "pane-home"), "PATH": str(pane_bin),
    })
    handoff._opencode_turns("sess_abc", agent=handoff.LiveAgent("opencode", 8889, "13"))
    assert json.loads(oc_dump.read_text())["xdg"] is None

    # Nonstreaming formats enforce MAX_JSON_DOC before decoding (never OOM; flag truncated=True)
    monkeypatch.setattr(handoff, "MAX_JSON_DOC", 256)
    big_gem = tmp_path / "big-gem.json"
    big_gem.write_text(json.dumps({"messages": [{"type": "user", "content": "x" * 1000}]}))
    assert handoff._gemini_turns(big_gem) == ([], True)

    big_fh = tmp_path / "big-fh"
    big_fh.mkdir()
    (big_fh / "transcript.json").write_text(json.dumps({"items": [{"role": "user",
                                                                   "content": "y" * 1000}]}))
    assert handoff._freehand_turns(big_fh, root=tmp_path) == ([], [], True)

    big_oc = pane_bin / "opencode"
    big_oc.write_text(f"#!{sys.executable}\nprint('z' * 2000)\n")
    big_oc.chmod(0o755)
    assert handoff._opencode_turns(
        "sess_big", agent=handoff.LiveAgent("opencode", 8889, "13"),
    ) == ([], 0, True)


def test_foreground_only_fd_lookup_ambiguity_and_opencode_picker_safety(tmp_path, monkeypatch):
    # Suspended older omp under the same pane shell must NEVER be read by foreground omp
    omp_root = tmp_path / "omp" / "sessions"
    omp_root.mkdir(parents=True)
    old_file = omp_root / "2026_old.jsonl"
    old_file.write_text(json.dumps({
        "type": "message", "message": {"role": "user", "content": "SUSPENDED OLD SECRET"},
    }) + "\n")
    fg_file_a = omp_root / "2026_a.jsonl"
    fg_file_b = omp_root / "2026_b.jsonl"
    fg_file_a.write_text("{}\n")
    fg_file_b.write_text("{}\n")

    # Simulate /proc tree: pane shell 4242 -> suspended omp 4300 (holds old_file) + fg omp 4301
    # plus a child omp 4305 under 4301 on another PTY holding child_file open.
    fg_omp = handoff.LiveAgent("omp", 4301, "901")
    child_file = omp_root / "2026_child.jsonl"
    child_file.write_text(json.dumps({
        "type": "message", "message": {"role": "user", "content": "CHILD PTY SECRET"},
    }) + "\n")
    listed_fds: list[str] = []

    def fake_listdir(p):
        listed_fds.append(str(p))
        if str(p) == "/proc/4300/fd":
            return ["3"]
        if str(p) == "/proc/4305/fd":
            return ["3"]
        if str(p) == "/proc/4302/fd":
            return ["3", "4"]
        return []

    monkeypatch.setattr(tmux, "processes", lambda pid: (
        ["4301", "4305"] if int(pid) == 4301 else [str(pid)]
    ))
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", *["0"] * 18, "901", "0"] if int(p) == 4301
        else ["S", *["0"] * 18, "902", "0"]
    ))
    monkeypatch.setattr(os, "listdir", fake_listdir)
    monkeypatch.setattr(os, "readlink", lambda p: (
        str(old_file) if str(p) == "/proc/4300/fd/3"
        else str(child_file) if str(p) == "/proc/4305/fd/3"
        else str(fg_file_a) if str(p) == "/proc/4302/fd/3"
        else str(fg_file_b) if str(p) == "/proc/4302/fd/4" else ""
    ))
    assert handoff._open_fd_match(fg_omp, omp_root, ".jsonl") is None
    assert listed_fds == ["/proc/4301/fd"]  # strictly verified agent only, never child 4305 or 4300

    # Ambiguous match (foreground agent holding two distinct transcripts open) returns None
    ambig_omp = handoff.LiveAgent("omp", 4302, "902")
    assert handoff._open_fd_match(ambig_omp, omp_root, ".jsonl") is None

    # OpenCode launched with --session old-a falls back to screen (cannot verify picker switches)
    oc_agent = handoff.LiveAgent("opencode", 4400, "910")
    monkeypatch.setattr(tmux, "proc_read", lambda _p, what: (
        "opencode\0--session\0old-a\0" if what == "cmdline" else ""
    ))
    monkeypatch.setattr(handoff, "_capture_screen", lambda _id: ("Active B screen", False))
    oc_src = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="opencode"), "opencode",
                                    agent=oc_agent)
    assert oc_src.session_id == "" and oc_src.evidence_kind == "screen"
    assert "Active B screen" in oc_src.screen_tail

    # Suspended omp under an active bash shell with a REAL matching omp title -> live_agent is None
    stale_omp_title = "π ! greenhouse"
    assert classify.OMP_TITLE_RE.match(stale_omp_title)
    bash_pane = _pane(pid="5000", cwd=str(tmp_path), title=stale_omp_title, cmd="bash")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5000", "5001"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5000", "5000", "0", "5000", *["0"] * 16] if str(p) == "5000"
        else ["T", "5000", "5001", "5000", "0", "5000", *["0"] * 16]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "bash" if (str(p) == "5000" and what == "comm")
        else "omp" if (str(p) == "5001" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: "bash" if str(p) == "5000" else "omp")
    assert handoff.live_agent(bash_pane) is None

    # Unrelated foreground `node server.js` under a REAL matching omp title -> live_agent is None
    node_pane = _pane(pid="5100", cwd=str(tmp_path), title=stale_omp_title, cmd="node")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5100", "5101"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5100", "5100", "0", "5101", *["0"] * 16] if str(p) == "5100"
        else ["S", "5100", "5101", "5100", "0", "5101", *["0"] * 16]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "node" if (str(p) == "5101" and what == "comm")
        else "node\0server.js\0" if (str(p) == "5101" and what == "cmdline") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: "server.js" if str(p) == "5101" else "bash")
    assert handoff.live_agent(node_pane) is None

    # Two-process npm Codex layout (node wrapper + native codex child) even under a stale omp title
    # MUST select the native Codex child pid and override the stale title.
    npm_pane = _pane(pid="5200", cwd=str(tmp_path), title=stale_omp_title, cmd="node")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5200", "5201", "5202"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5200", "5200", "0", "5201", *["0"] * 16] if str(p) == "5200"
        else ["S", "5200", "5201", "5200", "0", "5201", *["0"] * 13, "701", "0", "0"]
        if str(p) == "5201"
        else ["S", "5201", "5201", "5200", "0", "5201", *["0"] * 13, "702", "0", "0"]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "node" if (str(p) == "5201" and what == "comm")
        else "codex" if (str(p) == "5202" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: (
        "codex" if str(p) in ("5201", "5202") else "bash"
    ))
    picked = handoff.live_agent(npm_pane)
    assert picked == handoff.LiveAgent("codex", 5202, "702")

    # Child agent running inside a child PTY (different tty_nr and pgrp) must be ignored in favor
    # of the agent on the pane's own controlling terminal (e.g. omp spawning a claude subagent).
    pty_pane = _pane(pid="5300", cwd=str(tmp_path), title="π ! greenhouse", cmd="bun")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5300", "5301", "5302"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5300", "5300", "34816", "5301", *["0"] * 16] if str(p) == "5300"
        else ["S", "5300", "5301", "5300", "34816", "5301", *["0"] * 13, "811", "0", "0"]
        if str(p) == "5301"
        else ["S", "5301", "5302", "5302", "34817", "5302", *["0"] * 13, "812", "0", "0"]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "bun" if (str(p) == "5301" and what == "comm")
        else "claude" if (str(p) == "5302" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: (
        "omp" if str(p) == "5301" else "claude" if str(p) == "5302" else "bash"
    ))
    assert handoff.live_agent(pty_pane) == handoff.LiveAgent("omp", 5301, "811")

    # Helper subagent of ANOTHER harness inheriting the parent's same terminal & foreground group
    # (e.g. node-hosted omp spawning a native claude helper) MUST keep outermost omp selected.
    same_tty_pane = _pane(pid="5350", cwd=str(tmp_path), title="π ! greenhouse", cmd="node")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5350", "5351", "5352"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5350", "5350", "34816", "5351", *["0"] * 16] if str(p) == "5350"
        else ["S", "5350", "5351", "5350", "34816", "5351", *["0"] * 13, "815", "0", "0"]
        if str(p) == "5351"
        else ["S", "5351", "5351", "5350", "34816", "5351", *["0"] * 13, "816", "0", "0"]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "node" if (str(p) == "5351" and what == "comm")
        else "claude" if (str(p) == "5352" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: (
        "omp" if str(p) == "5351" else "claude" if str(p) == "5352" else "bash"
    ))
    assert handoff.live_agent(same_tty_pane) == handoff.LiveAgent("omp", 5351, "815")

    # Intervening helper between interpreter launcher and native grandchild of the same harness
    # (node codex -> claude helper -> native codex) MUST NOT promote the innermost codex.
    inter_pane = _pane(pid="5360", cwd=str(tmp_path), title="codex", cmd="node")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5360", "5361", "5362", "5363"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5360", "5360", "34816", "5361", *["0"] * 16] if str(p) == "5360"
        else ["S", "5360", "5361", "5360", "34816", "5361", *["0"] * 13, "821", "0", "0"]
        if str(p) == "5361"
        else ["S", "5361", "5361", "5360", "34816", "5361", *["0"] * 13, "822", "0", "0"]
        if str(p) == "5362"
        else ["S", "5362", "5361", "5360", "34816", "5361", *["0"] * 13, "823", "0", "0"]
        if str(p) == "5363" else []
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "node" if (str(p) == "5361" and what == "comm")
        else "claude" if (str(p) == "5362" and what == "comm")
        else "codex" if (str(p) == "5363" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: (
        "codex" if str(p) in ("5361", "5363")
        else "claude" if str(p) == "5362" else "bash"
    ))
    assert handoff.live_agent(inter_pane) == handoff.LiveAgent("codex", 5361, "821")

    # Two independent agents sharing the pane's foreground process group -> refuse to guess (None)
    ambig_pane = _pane(pid="5500", cwd=str(tmp_path), title="work", cmd="bash")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5500", "5501", "5502"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5500", "5500", "34816", "5500", *["0"] * 16] if str(p) == "5500"
        else ["S", "5500", "5500", "5500", "34816", "5500", *["0"] * 13, "831", "0", "0"]
        if str(p) == "5501"
        else ["S", "5500", "5500", "5500", "34816", "5500", *["0"] * 13, "832", "0", "0"]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "claude" if (str(p) == "5501" and what == "comm")
        else "codex" if (str(p) == "5502" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: (
        "claude" if str(p) == "5501" else "codex" if str(p) == "5502" else "bash"
    ))
    assert handoff.live_agent(ambig_pane) is None

    # Terminal foreground job changes between pane stat read and candidate stat read:
    # candidate's own stat[2] != stat[5] MUST reject it even if pane stat had stale tpgid=5401.
    race_pane = _pane(pid="5400", cwd=str(tmp_path), title="claude", cmd="claude")
    monkeypatch.setattr(tmux, "processes", lambda _p: ["5400", "5401"])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", "1", "5400", "5400", "34816", "5401", *["0"] * 16] if str(p) == "5400"
        else ["S", "5400", "5401", "5400", "34816", "5499", *["0"] * 13, "820", "0", "0"]
    ))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        "claude" if (str(p) == "5401" and what == "comm") else ""
    ))
    monkeypatch.setattr(tmux, "program", lambda p: "claude" if str(p) == "5401" else "bash")
    assert handoff.live_agent(race_pane) is None

    # Atomic _capture_screen queries #{history_size} and capture-pane in ONE tmux command queue,
    # materializes OSC 8 links, trims trailing tmux newline before the 32k cap, and flags cuts.
    monkeypatch.undo()
    tmux_calls: list[list[str]] = []

    def fake_tmux_run(argv):
        tmux_calls.append(list(argv))
        return (
            f"{handoff.SCREEN_LINES + 50}\n"
            "\x1b]8;;https://example.invalid/pr/42\x1b\\PR #42\x1b]8;;\x1b\\\n"
        )

    monkeypatch.setattr(tmux, "_run", fake_tmux_run)
    hist_src = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="opencode"), "opencode",
                                      agent=oc_agent)
    assert len(tmux_calls) == 1
    assert "#{history_size}" in tmux_calls[0] and "-e" in tmux_calls[0]
    assert "https://example.invalid/pr/42" in hist_src.screen_tail
    assert hist_src.truncated is True and handoff.select_evidence(hist_src)[1] is True

    # Exact SCREEN_CHARS visible characters + trailing tmux newline is NOT cut or marked trimmed
    exact = "a" * handoff.SCREEN_CHARS
    monkeypatch.setattr(tmux, "_run", lambda _argv: f"0\n{exact}\n")
    exact_src = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="opencode"), "opencode",
                                       agent=oc_agent)
    assert exact_src.truncated is False and exact_src.screen_tail == exact

    monkeypatch.setattr(tmux, "_run", lambda _argv: "0\n" + ("s" * (handoff.SCREEN_CHARS + 500)))
    cut_src = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="opencode"), "opencode",
                                     agent=oc_agent)
    assert cut_src.truncated is True and len(cut_src.screen_tail) == handoff.SCREEN_CHARS
    assert handoff.select_evidence(cut_src)[1] is True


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

    # Freehand never trusts startup --resume argv (stale after /resume); when a live open fd in
    # the session folder proves the conversation, BOTH escaping symlinks (rejected by
    # _resolve_freehand_dir's accounts.confined) AND in-root symlinks to another session's
    # transcript (rejected by _freehand_turns' _confine_files) MUST be refused.
    fh_home = tmp_path / "fh-home"
    sess_dir = fh_home / "sessions" / "sess-1"
    sess_dir.mkdir(parents=True)
    (sess_dir / "session.json").write_text("{}")
    (sess_dir / "transcript.json").symlink_to(outside)
    monkeypatch.setattr(handoff, "_capture_screen", lambda _id: ("screen fallback", False))
    live_fh = handoff.LiveAgent("freehand", 5002, "11")
    fh_pane = _pane(cwd=str(tmp_path), cmd="freehand")
    monkeypatch.setattr(handoff, "_proc_env", lambda _pid, _keys: {"FREEHAND_HOME": str(fh_home)})
    monkeypatch.setattr(tmux, "proc_read", lambda _p, what: (
        "freehand\0--resume\0sess-1\0" if what == "cmdline" else ""
    ))
    assert handoff._resolve_freehand_dir(live_fh) == ("", None, None)
    with monkeypatch.context() as mp_sym:
        mp_sym.setattr(handoff, "_open_fd_match", lambda _a, root, _s: (
            sess_dir / "session.json" if root == fh_home / "sessions" else None
        ))
        # (1) Escaping symlink refused by accounts.confined inside _resolve_freehand_dir
        assert handoff._resolve_freehand_dir(live_fh) == ("", None, None)
        # (2) In-root symlink to another session's transcript passes _resolve_freehand_dir,
        #     then MUST be refused by _freehand_turns / _confine_files!
        other_sess = fh_home / "sessions" / "other-sess"
        other_sess.mkdir()
        (other_sess / "transcript.json").write_text(json.dumps({
            "items": [{"role": "user", "content": "OTHER SESSION PRIVATE"}],
        }))
        (sess_dir / "transcript.json").unlink()
        (sess_dir / "transcript.json").symlink_to(other_sess / "transcript.json")
        assert handoff._resolve_freehand_dir(live_fh)[0] == "sess-1"
        src = handoff.extract_source(fh_pane, "freehand", agent=live_fh)
    assert src.turns == () and src.transcript_paths == ()
    assert src.evidence_kind == "screen" and "OTHER SESSION PRIVATE" not in src.screen_tail

    # Antigravity never trusts stale --conversation argv after switching conversations: with a
    # valid saved A transcript, unchanged --conversation A argv, and no open transcript fd,
    # handoff MUST fall back to screen and never include A's saved text.
    agy_home = tmp_path / "agy-home"
    agy_t = (agy_home / ".gemini" / "antigravity-cli" / "brain" / "agy-conv-a"
             / ".system_generated" / "logs" / "transcript.jsonl")
    agy_t.parent.mkdir(parents=True)
    agy_t.write_text(json.dumps({"type": "USER_INPUT", "content": "AGY A SECRET"}) + "\n")
    live_agy = handoff.LiveAgent("antigravity", 5003, "12")
    agy_pane = _pane(cwd=str(tmp_path), cmd="antigravity")
    with monkeypatch.context() as mp_agy:
        mp_agy.setattr(handoff, "_proc_env", lambda _pid, _keys: {"HOME": str(agy_home)})
        mp_agy.setattr(tmux, "proc_read", lambda _p, what: (
            "antigravity\0--conversation\0agy-conv-a\0" if what == "cmdline" else ""
        ))
        mp_agy.setattr(handoff, "_open_fd_match", lambda *_a: None)
        assert handoff._resolve_agy_transcript(live_agy) == ("", None)
        agy_src = handoff.extract_source(agy_pane, "antigravity", agent=live_agy)
    assert agy_src.session_id == "" and agy_src.evidence_kind == "screen"
    assert agy_src.turns == () and "AGY A SECRET" not in str(agy_src.turns)

    # Freehand pane with FREEHAND_HOME unset ignores daemon's FREEHAND_HOME even if same ID exists
    daemon_fh = tmp_path / "daemon-fh"
    (daemon_fh / "sessions" / "shared-id").mkdir(parents=True)
    (daemon_fh / "sessions" / "shared-id" / "transcript.json").write_text(json.dumps({
        "items": [{"role": "user", "content": "DAEMON ACCOUNT SECRET"}],
    }))
    pane_home = tmp_path / "pane-user"
    pane_fh_t = pane_home / ".freehand" / "sessions" / "shared-id" / "transcript.json"
    pane_fh_t.parent.mkdir(parents=True)
    pane_fh_t.write_text(json.dumps({
        "items": [{"role": "user", "content": "PANE ACCOUNT PROMPT"}],
    }))
    monkeypatch.setenv("FREEHAND_HOME", str(daemon_fh))
    monkeypatch.setattr(handoff, "_proc_env", lambda _pid, _keys: {"HOME": str(pane_home)})
    with monkeypatch.context() as mp_fh1:
        mp_fh1.setattr(handoff, "_open_fd_match", lambda _a, root, _s: (
            pane_fh_t if root == pane_home / ".freehand" / "sessions" else None
        ))
        pane_fh_src = handoff.extract_source(fh_pane, "freehand", agent=live_fh)
    assert pane_fh_src.turns == (("user", "PANE ACCOUNT PROMPT"),)
    assert "DAEMON ACCOUNT SECRET" not in str(pane_fh_src.turns)

    # Relative FREEHAND_HOME resolves against /proc/<pid>/cwd (never daemon cwd), and falls back
    # to screen capture when /proc/<pid>/cwd cannot be read.
    pane_repo = tmp_path / "pane-repo"
    rel_fh_t = pane_repo / ".freehand-work" / "sessions" / "rel-1" / "transcript.json"
    rel_fh_t.parent.mkdir(parents=True)
    rel_fh_t.write_text(
        json.dumps({"items": [{"role": "user", "content": "RELATIVE PANE PROMPT"}]}),
    )
    monkeypatch.setattr(handoff, "_proc_env", lambda _pid, _keys: {
        "FREEHAND_HOME": ".freehand-work",
    })
    real_readlink = os.readlink
    monkeypatch.setattr(os, "readlink", lambda p: (
        str(pane_repo) if str(p) == f"/proc/{live_fh.pid}/cwd" else real_readlink(p)
    ))
    with monkeypatch.context() as mp_fh2:
        mp_fh2.setattr(handoff, "_open_fd_match", lambda _a, root, _s: (
            rel_fh_t if root == pane_repo / ".freehand-work" / "sessions" else None
        ))
        rel_src = handoff.extract_source(fh_pane, "freehand", agent=live_fh)
    assert rel_src.turns == (("user", "RELATIVE PANE PROMPT"),)

    def unreadable_cwd(p):
        if str(p) == f"/proc/{live_fh.pid}/cwd":
            raise OSError("gone")
        return real_readlink(p)

    monkeypatch.setattr(os, "readlink", unreadable_cwd)
    fallback_src = handoff.extract_source(fh_pane, "freehand", agent=live_fh)
    assert fallback_src.turns == () and fallback_src.evidence_kind == "screen"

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

    def fake_fd(_agent, root, suffix):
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
    fh_home = tmp_path / "fh-shared"
    other = fh_home / "sessions" / "other-private-sess"
    other.mkdir(parents=True)
    (other / "session.json").write_text(json.dumps({"cwd": str(tmp_path)}))
    (other / "transcript.json").write_text(json.dumps({
        "items": [{"role": "user", "content": "OTHER PANE SECRET"}],
    }))
    monkeypatch.setenv("FREEHAND_HOME", str(fh_home))
    monkeypatch.setattr(handoff, "_capture_screen", lambda _id: ("fresh pane screen", False))
    monkeypatch.setattr(tmux, "proc_read", lambda *_a: "")
    monkeypatch.setattr(handoff, "_open_fd_match", lambda *_a: None)

    fresh_fh = handoff.LiveAgent("freehand", 7001, "500")
    src_fh = handoff.extract_source(_pane(cwd=str(tmp_path), cmd="freehand"), "freehand",
                                    agent=fresh_fh)
    assert src_fh.session_id == "" and src_fh.evidence_kind == "screen"
    assert "OTHER PANE SECRET" not in str(src_fh.turns)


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

    short = handoff.Source("claude", SID, "/srv/greenhouse", "Short", (), (
        ("user", "Start"), ("user", "z" * 5_000),
    ), "", 5_100)
    ev2, trunc2 = handoff.select_evidence(short)
    assert trunc2 is True and "[...cut...]" in ev2

    # Long assistant tool sequence (> TURN_READ_CAP) MUST retain its latest tool output/failure
    # through both _TurnBuffer and select_evidence().
    buf = handoff._TurnBuffer()
    buf.add("user", "Fix failing build")
    buf.add("assistant", "OPENING_ANALYSIS: inspecting valve")
    for k in range(25):
        buf.add("assistant", f"[tool] step {k}: " + ("x" * 700))
    buf.add("assistant", "[tool error] FINAL_FAILURE_MARKER: exit 1")
    buf_turns, buf_trunc = buf.finish()
    assert buf_trunc is True
    assert "OPENING_ANALYSIS" in buf_turns[1][1]
    assert "FINAL_FAILURE_MARKER" in buf_turns[1][1]
    ev_tail, ev_trunc = handoff.select_evidence(
        handoff.Source("claude", SID, "/srv/greenhouse", "Build", (), tuple(buf_turns), "", 20_000,
                       truncated=buf_trunc),
    )
    assert ev_trunc is True and "FINAL_FAILURE_MARKER" in ev_tail

    # Even when a 4,000-char assistant reply ages out of RECENT_TURNS into the middle sample,
    # _TurnBuffer._flush() MUST retain its final failure marker via head+tail clipping.
    buf2 = handoff._TurnBuffer()
    buf2.add("user", "Initial ask")
    buf2.add("assistant", "OLDER_OPENING: " + ("a" * 3_800) + "\nOLD_FINAL_FAILURE_MARKER")
    for k in range(handoff.RECENT_TURNS + 2):
        buf2.add("user", f"follow-up {k}")
        buf2.add("assistant", f"short reply {k}")
    aged_turns, aged_trunc = buf2.finish()
    assert aged_trunc is True
    assert any("OLD_FINAL_FAILURE_MARKER" in text for _, text in aged_turns)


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
    # Repository-configured clean filter MUST NOT execute when git_context runs status/diff.
    marker = tmp_path / "filter-ran"
    (repo / ".gitattributes").write_text("*.py filter=evil\n")
    subprocess.run(
        ["git", "config", "--local", "filter.evil.clean", f"sh -c 'touch {marker}; cat'"],
        cwd=repo, check=True, env=git_env,
    )
    ctx = handoff.git_context(str(repo))
    assert ctx["branch"] == "vent-fix" and ctx["status_ok"] is True
    assert ctx["filters_disabled"] is True
    assert not marker.exists()

    # Global Git config filter (under a temp HOME inherited by tmux.safe_env, even on clean CI
    # runners with no system/global Git LFS) MUST stay disabled and mark worktree results
    # incomplete rather than authoritative when Git rechecks an attributed file.
    global_marker = tmp_path / "global-filter-ran"
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    (fake_home / ".gitconfig").write_text(
        f"[filter \"globevil\"]\n\tclean = sh -c 'touch {global_marker}; cat'\n",
    )
    repo_glob = tmp_path / "repo-glob"
    repo_glob.mkdir()
    glob_env = {**git_env, "HOME": str(fake_home), "XDG_CONFIG_HOME": str(fake_home / ".config")}
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_glob, check=True, env=glob_env)
    (repo_glob / "blob.dat").write_text("pointer-v1\n")
    (repo_glob / ".gitattributes").write_text("*.dat filter=globevil\n")
    subprocess.run(
        ["git", "-c", "filter.globevil.clean=", "add", "blob.dat", ".gitattributes"],
        cwd=repo_glob, check=True, env=glob_env,
    )
    subprocess.run(["git", "commit", "-m", "add blob"], cwd=repo_glob, check=True, env=glob_env)
    # Touch mtime/content so git MUST recheck blob.dat against the index
    (repo_glob / "blob.dat").write_text("hydrated-v1\n")
    seen_glob_envs: list[dict[str, str]] = []
    real_run = subprocess.run

    def capture_glob_env(cmd, *a, **kw):
        if "status" in cmd:
            seen_glob_envs.append(dict(kw.get("env") or {}))
        return real_run(cmd, *a, **kw)

    with monkeypatch.context() as mp_glob:
        mp_glob.setenv("HOME", str(fake_home))
        mp_glob.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
        mp_glob.delenv("GIT_CONFIG_GLOBAL", raising=False)
        mp_glob.setattr(subprocess, "run", capture_glob_env)
        ctx_glob = handoff.git_context(str(repo_glob))
    assert ctx_glob["branch"] == "main" and ctx_glob["filters_disabled"] is True
    assert any("filter.globevil.clean" in e.values() for e in seen_glob_envs)
    assert not global_marker.exists()
    rendered_glob = handoff.render_brief(
        handoff.Source("claude", SID, str(repo_glob), "Blob", (), (("user", "check"),), "", 20),
        ctx_glob, {"goal": "Check blob", "next_step": "Run git status"},
    )
    assert "incomplete: git filters disabled" in rendered_glob

    # Slow/timed-out git config filter inventory stays within GIT_TIMEOUT_S and skips status/diff
    real_run = subprocess.run
    config_timeouts: list[float] = []

    def slow_config(cmd, *a, **kw):
        if "config" in cmd:
            config_timeouts.append(kw["timeout"])
            assert 0 < kw["timeout"] <= handoff.GIT_TIMEOUT_S
            raise subprocess.TimeoutExpired(cmd, 1.0)
        assert "status" not in cmd and "diff" not in cmd
        return real_run(cmd, *a, **kw)

    with monkeypatch.context() as mp_cfg:
        mp_cfg.setattr(subprocess, "run", slow_config)
        ctx_cfg = handoff.git_context(str(repo))
    assert len(config_timeouts) == 1
    assert ctx_cfg["branch"] == "vent-fix" and ctx_cfg["status_ok"] is False

    # Verify log uses --no-show-signature, status/diff pass --ignore-submodules=dirty, and
    # render_brief discloses that submodule working trees were not inspected.
    seen_cmds: list[list[str]] = []

    def spy_run(cmd, *a, **kw):
        seen_cmds.append(list(cmd))
        return real_run(cmd, *a, **kw)

    with monkeypatch.context() as mp_sub:
        mp_sub.setattr(subprocess, "run", spy_run)
        ctx_sub = handoff.git_context(str(repo))
    assert any("log" in c and "--no-show-signature" in c for c in seen_cmds)
    assert any("status" in c and "--ignore-submodules=dirty" in c for c in seen_cmds)
    assert any("diff" in c and "--ignore-submodules=dirty" in c for c in seen_cmds)
    rendered_sub = handoff.render_brief(
        handoff.Source("claude", SID, str(repo), "Valve", (), (("user", "check"),), "", 20),
        ctx_sub, {"goal": "Check valve", "next_step": "Run pytest"},
    )
    assert "submodule working trees not inspected" in rendered_sub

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

    noisy_git = {
        "branch": "vent-fix", "head": "abc1234 initial valve", "status_ok": True,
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
    assert "KEEP-FOCUS" in brief and "KEEP-GOAL" in brief and "KEEP-NEXT-STEP" in brief
    assert "Before editing files, verify `git status`" in brief


def test_compactor_isolation_vendor_label_and_llm_telemetry_redaction(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_API_KEY", "secret-must-not-leak")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-must-not-leak")

    assert handoff.HARNESSES["gemini"].target_compact is None
    assert handoff.HARNESSES["antigravity"].target_compact is None

    ep = llm_compatible.ClassifierEndpoint(
        api="openai", base_url=urlsplit("https://api.example.invalid/v1"),
        model="fast-1", key="k",
    )
    monkeypatch.setattr(llm_compatible, "classifier_endpoint", lambda: ep)
    assert handoff.daemon_vendor() == "api.example.invalid (fast-1)"
    monkeypatch.setattr(llm_compatible, "classifier_endpoint", lambda: None)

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

    huge = handoff.render_brief(src, {}, {"state": "é" * 20_000}, limit=1200)
    assert len(huge.encode("utf-8")) <= 1200


def test_save_prune_pre_session_purge_and_strict_launch_argv(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _hid, path = handoff.save_brief("Handoff from Claude Code:\nDo X", {"from_session": SID})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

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

    # Pre-conversation screen brief (empty from_session) is purged by Expunge, while an earlier
    # saved conversation A from the SAME process token MUST survive when expunging B (SID).
    pre_id, pre_path = handoff.save_brief(
        "Handoff from Claude Code:\nEarly screen",
        {"from_session": "", "from_agent": "claude:4243:100"},
    )
    conv_a_id, conv_a_path = handoff.save_brief(
        "Handoff from Claude Code:\nConversation A",
        {"from_session": "conv-A", "from_agent": "claude:4243:100"},
    )
    handoff.record_lineage({
        "id": pre_id, "at": int(time.time()), "from_session": "", "from_agent": "claude:4243:100",
    })
    handoff.record_lineage({
        "id": conv_a_id, "at": int(time.time()),
        "from_session": "conv-A", "from_agent": "claude:4243:100",
    })
    # Account symlink alias is canonicalized at save time: repointing the alias later must NOT
    # reassign ownership (expunging B deletes only B; expunging A still deletes A's alias brief).
    acct_a = tmp_path / "acct-a"
    acct_a.mkdir()
    acct_b = tmp_path / "acct-b"
    acct_b.mkdir()
    alias_acct = tmp_path / "acct-alias"
    alias_acct.symlink_to(acct_a)
    alias_id, alias_path = handoff.save_brief(
        "Handoff from Claude Code:\nSaved via symlink alias to A",
        {"from_harness": "claude", "from_session": SID,
         "from_account": str(alias_acct), "from_agent": "claude:4243:100"},
    )
    handoff.record_lineage({
        "id": alias_id, "at": int(time.time()), "from_harness": "claude",
        "from_session": SID, "from_account": str(alias_acct),
    })
    copy_id, copy_path = handoff.save_brief(
        "Handoff from Claude Code:\nAccount B copy",
        {"from_harness": "claude", "from_session": SID,
         "from_account": str(acct_b), "from_agent": "claude:9999:200"},
    )
    handoff.record_lineage({
        "id": copy_id, "at": int(time.time()), "from_harness": "claude",
        "from_session": SID, "from_account": str(acct_b),
    })
    # Repoint alias from A -> B, then expunge B via the repointed alias: A's brief MUST survive.
    alias_acct.unlink()
    alias_acct.symlink_to(acct_b)
    assert handoff.purge_session(
        SID, "claude:9999:200", harness="claude", account=str(alias_acct),
    ) == 2  # legacy accountless `path` + account B's `copy_path`
    assert not copy_path.exists() and alias_path.exists() and pre_path.exists()
    assert any(r["id"] == alias_id for r in handoff.lineage())
    assert all(r["id"] != copy_id for r in handoff.lineage())
    # Now expunge A: A's brief (originally saved through alias -> A) and pre-session brief go,
    # while conversation A's brief survives.
    assert handoff.purge_session(
        SID, "claude:4243:100", harness="claude", account=str(acct_a),
    ) == 2
    assert not pre_path.exists() and not alias_path.exists() and conv_a_path.exists()
    assert all(r["id"] not in (pre_id, alias_id) for r in handoff.lineage())
    assert any(r["id"] == conv_a_id for r in handoff.lineage())

    # Unindexed brief whose account path contains ` -->` must still parse via _brief_meta and purge
    weird_acct = tmp_path / "work --> test"
    weird_acct.mkdir()
    _, weird_path = handoff.save_brief(
        "Handoff from Claude Code:\nUnusual path",
        {"from_harness": "claude", "from_session": SID, "from_account": str(weird_acct)},
    )
    assert handoff.purge_session(SID, harness="claude", account=str(weird_acct)) == 1
    assert not weird_path.exists()

    # Shortened Claude and Codex tool results (> TOOL_RESULT_CHARS) MUST set truncated=True
    claude_tool = tmp_path / "claude-tool.jsonl"
    claude_tool.write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "message": {"role": "user", "content": "Run check"}},
        {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "x" * (handoff.TOOL_RESULT_CHARS + 50) + "FAILED"},
        ]}},
    ]) + "\n")
    _, c_trunc = handoff._claude_turns(claude_tool)
    assert c_trunc is True
    codex_tool = tmp_path / "codex-tool.jsonl"
    codex_tool.write_text("\n".join(json.dumps(x) for x in [
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Run check"}},
        {"type": "response_item", "payload": {
            "type": "function_call_output",
            "output": "y" * (handoff.TOOL_RESULT_CHARS + 50) + "FAILED",
        }},
    ]) + "\n")
    _, x_trunc = handoff._codex_turns([codex_tool])
    assert x_trunc is True
    # Long Claude Bash tool_use command (> 120 chars cut by transcript._tool_line) sets truncated
    claude_cmd = tmp_path / "claude-cmd.jsonl"
    claude_cmd.write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "origin": {"kind": "human"},
         "message": {"role": "user", "content": "Run test"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "pytest " + "a" * 150 + " --strict-markers"}},
        ]}},
    ]) + "\n")
    _, cmd_trunc = handoff._claude_turns(claude_cmd)
    assert cmd_trunc is True
    # Unicode line separator (\u2028) split by transcript._tool_line() also sets truncated
    claude_uni = tmp_path / "claude-uni.jsonl"
    claude_uni.write_text("\n".join(json.dumps(x) for x in [
        {"type": "user", "origin": {"kind": "human"},
         "message": {"role": "user", "content": "Write note"}},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "tool_use", "name": "Write",
             "input": {"content": "first\u2028second"}},
        ]}},
    ]) + "\n")
    _, uni_trunc = handoff._claude_turns(claude_uni)
    assert uni_trunc is True
    # Antigravity PLANNER_RESPONSE with > 6 tool calls MUST set truncated=True
    agy_log = tmp_path / "agy-many-tools.jsonl"
    agy_log.write_text("\n".join(json.dumps(x) for x in [
        {"type": "USER_INPUT", "content": "Audit pipes"},
        {"type": "PLANNER_RESPONSE", "content": "Running tools",
         "tool_calls": [{"name": f"tool_{i}"} for i in range(8)]},
    ]) + "\n")
    _, agy_trunc = handoff._agy_turns(agy_log)
    assert agy_trunc is True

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

    argv, cleaned = handoff.launch_argv("opencode", "- bullet brief", model="sonnet-4")
    assert argv[:4] == ["opencode", "--model", "sonnet-4", "--prompt"]
    assert not cleaned.startswith("-") and argv[4] == cleaned
    with pytest.raises(ValueError, match="launch limit"):
        handoff.launch_argv("codex", "a" * (handoff.BRIEF_BYTES + 1), strict=True)
    with pytest.raises(ValueError, match="invalid model"):
        handoff.launch_argv("codex", "brief", model="--dangerously-bypass")
    with pytest.raises(ValueError, match="empty"):
        handoff.launch_argv("codex", "   ")


def test_handoff_started_requires_full_settle_of_same_token(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(server, "MOVE_START_S", 1.0)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda dt: now.__setitem__(0, now[0] + dt))
    monkeypatch.setattr(tmux, "find_pane", lambda _id: _pane(pid="9999", cmd="codex"))
    monkeypatch.setattr(tmux, "pane_dead", lambda _id: False)

    # 1. Late single observation at t=0.8s (cannot finish 0.5s settle before t=1.0s) -> pending
    now[0] = 0.0
    monkeypatch.setattr(handoff, "live_agent", lambda _p: (
        handoff.LiveAgent("codex", 9999, "1") if now[0] >= 0.8 else None
    ))
    assert server._handoff_started("%44", "codex") == "pending"

    # 2. Target appears, then changes PID at t=0.4s -> resets settle timer -> pending
    now[0] = 0.0
    monkeypatch.setattr(handoff, "live_agent", lambda _p: (
        handoff.LiveAgent("codex", 9999, "1") if now[0] < 0.4
        else handoff.LiveAgent("codex", 9998, "2") if now[0] >= 0.7 else None
    ))
    assert server._handoff_started("%44", "codex") == "pending"

    # 3. Same token stays alive for full 0.5s -> started
    now[0] = 0.0
    monkeypatch.setattr(handoff, "live_agent", lambda _p: handoff.LiveAgent("codex", 9999, "1"))
    assert server._handoff_started("%44", "codex") == "started"

    # 4. Pane dies -> exited
    now[0] = 0.0
    monkeypatch.setattr(tmux, "pane_dead", lambda _id: True)
    assert server._handoff_started("%44", "codex") == "exited"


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
    monkeypatch.setattr(tmux, "capture_pane", lambda _id, **_kw: "Working on drip sensor")
    monkeypatch.setattr(handoff, "_capture_screen", lambda _id: ("Working on drip sensor", False))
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
        history=object(),
        checkpoint_key=lambda pid, birth: f"{pid}:{birth}",
        forget_checkpoint=lambda _uid: True,
    ), raising=False)
    return codex_dir


def test_server_handoff_lifecycle_guards_and_pending_lineage(tmp_path, monkeypatch):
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

    monkeypatch.setattr(server, "_EXPUNGED_SOURCES", set())
    client = TestClient(server.app)

    # 1. Misconfigured daemon endpoint degrades cleanly
    def bad_vendor():
        raise ValueError("bad url")

    with monkeypatch.context() as mp:
        mp.setattr(handoff, "daemon_vendor", bad_vendor)
        r = client.get("/api/panes/%259/handoff/options?birth=4242")
        assert r.status_code == 200 and r.json()["daemon_vendor"] is None

    # 2. Extracted conversation mismatch refuses preview before calling compactor
    with monkeypatch.context() as mp:
        mp.setattr(handoff, "extract_source", lambda *_a, **_kw: handoff.Source(
            "omp", "other-sid", str(tmp_path), "", (), (("user", "other"),), "", 10,
        ))
        before_calls = classify_calls
        r = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "expected_evidence": "transcript",
        })
        assert r.status_code == 409 and classify_calls == before_calls

    # 3. Foreground swap during capture refuses preview before calling compactor
    with monkeypatch.context() as mp:
        swapped = {"yes": False}

        def swap_during_capture(_id):
            swapped["yes"] = True
            return "replacement output", False

        mp.setattr(handoff, "_capture_screen", swap_during_capture)
        mp.setattr(handoff, "live_agent", lambda p: (
            None if (p.id == "%9" and swapped["yes"]) else LIVE_OMP
        ))
        before_calls = classify_calls
        r = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "expected_evidence": "screen",
        })
        assert r.status_code == 409 and classify_calls == before_calls

    # 4. Explicitly cleared brief returns 400 and never triggers compaction
    before_calls = classify_calls
    for blank in ("", "   \n"):
        assert client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": blank,
        }).status_code == 400
    assert classify_calls == before_calls

    # 5. Preview -> edited move archives exact brief and records lineage
    prev = client.post("/api/panes/%259/handoff/preview", json={
        "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "expected_evidence": "screen",
    }).json()
    r = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "agent_token": LIVE_OMP.token, "brief": prev["brief"] + "\nExtra note.", "model": "gpt-5.4",
    })
    assert r.status_code == 200 and r.json()["started"] is True
    saved_md = (handoff.handoffs_dir() / f"{r.json()['handoff_id']}.md").read_text()
    assert opened["cmd"][-1] in saved_md

    # 6. Pending slow launch keeps brief AND writes its lineage entry independently of warning
    with monkeypatch.context() as mp:
        mp.setattr(server, "_handoff_started", lambda _pid, _to: "pending")
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r.status_code == 200
        pend = r.json()
        assert pend["pane_id"] == "%44" and pend["started"] is False
        assert "still starting" in pend["warning"]
        assert (handoff.handoffs_dir() / f"{pend['handoff_id']}.md").exists()
        assert any(row["id"] == pend["handoff_id"] for row in handoff.lineage())

    # 7. Archive / lineage OSError still returns 200 with working pane_id + warning
    with monkeypatch.context() as mp:
        def disk_full(*_a, **_kw):
            raise OSError("full")

        mp.setattr(handoff, "record_lineage", disk_full)
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r.status_code == 200 and r.json()["pane_id"] == "%44" and "warning" in r.json()

        mp.setattr(handoff, "save_brief", disk_full)
        r2 = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r2.status_code == 200 and r2.json()["pane_id"] == "%44" and "warning" in r2.json()

        # Combined archive error + pending slow start keeps BOTH warnings visible
        mp.setattr(server, "_handoff_started", lambda _pid, _to: "pending")
        r3 = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r3.status_code == 200 and r3.json()["started"] is False
        assert "archived" in r3.json()["warning"] and "still starting" in r3.json()["warning"]

    # 8. Observed immediate exit returns 500 and rolls back saved brief
    with monkeypatch.context() as mp:
        mp.setattr(server, "_handoff_started", lambda _pid, _to: "exited")
        before_files = set(handoff.handoffs_dir().glob("*.md"))
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "agent_token": LIVE_OMP.token, "brief": prev["brief"],
        })
        assert r.status_code == 500
        assert set(handoff.handoffs_dir().glob("*.md")) == before_files

    # 9. Repointing the source account symlink:
    #    (a) during compaction refuses direct handoff (409),
    #    (b) between preview and edited-brief launch refuses 409 via bound source_account,
    #    (c) between snapshot and agent_move.move() still reads AND records acct_a,
    #    (d) before expunge.expunge() still deletes AND purges acct_a while leaving acct_b intact.
    acct_a = tmp_path / "live-acct-a"
    acct_b = tmp_path / "live-acct-b"
    acct_a.mkdir()
    acct_b.mkdir()
    alias = tmp_path / "live-acct-alias"
    alias.symlink_to(acct_a)
    live_c = handoff.LiveAgent("claude", 6400, "800")
    alias_sess = expunge.Session("claude", SID, alias, alias / "idx", 6400, "800")
    with monkeypatch.context() as mp:
        mp.setattr(handoff, "live_agent", lambda p: (
            live_c if p.id == "%9" else handoff.LiveAgent("codex", 9999, "99001")
        ))
        mp.setattr(expunge, "identify", lambda *_a, **_kw: alias_sess)
        mp.setattr(accounts, "files", lambda _s, _r: [])
        before_files = set(handoff.handoffs_dir().glob("*.md"))

        # (b) Preview binds source_account=acct_a; repointing alias -> acct_b BEFORE preview,
        # BEFORE tapping Start, or BEFORE confirming native move MUST refuse 409 without calling
        # the compactor or importer.
        r_prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": SID, "agent_token": live_c.token,
        })
        assert r_prev.status_code == 200
        acct_a_real = os.path.realpath(acct_a)
        assert r_prev.json()["source_account"] == acct_a_real
        alias.unlink()
        alias.symlink_to(acct_b)

        before_calls = classify_calls
        r_prev_stale = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": SID, "agent_token": live_c.token,
            "source_account": acct_a_real,
        })
        assert r_prev_stale.status_code == 409 and classify_calls == before_calls

        r_edited_repoint = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": SID, "agent_token": live_c.token,
            "source_account": acct_a_real,
            "brief": r_prev.json()["brief"],
        })
        assert r_edited_repoint.status_code == 409
        assert set(handoff.handoffs_dir().glob("*.md")) == before_files

        # (a) Direct handoff: repointing alias -> acct_b during compaction refuses 409.
        alias.unlink()
        alias.symlink_to(acct_a)

        def repoint_during_compaction(*_a, **_kw):
            alias.unlink()
            alias.symlink_to(acct_b)
            return {
                "goal": "Check drip sensor", "completed": [], "decisions": [],
                "state": "Mid-check", "files": [], "next_step": "Verify",
            }

        mp.setattr(llm, "classify_text", repoint_during_compaction)
        r_repoint = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": SID, "agent_token": live_c.token,
        })
        assert r_repoint.status_code == 409
        assert set(handoff.handoffs_dir().glob("*.md")) == before_files

        # (c) Full transcript: first verify stale source_account (alias already moved to acct_b)
        # refuses 409 without calling agent_move.move(); then repoint alias -> acct_b during PATH
        # lookup (AFTER snapshot, BEFORE agent_move.move): importer MUST read pinned acct_a AND
        # lineage MUST record acct_a.
        native_alias_sid = "55555555-6666-4777-8888-999999999999"
        nat_sess = expunge.Session("claude", native_alias_sid, alias, alias / "idx", 6400, "800")
        real_readlink = os.readlink
        mp.setattr(os, "readlink", lambda p: (
            str(tmp_path) if "/cwd" in str(p) else real_readlink(p)
        ))
        seen_move_roots: list[Path] = []

        def record_move_root(s, *_a, **_kw):
            seen_move_roots.append(s.root)
            return "codex-imported-alias"

        mp.setattr(agent_move, "move", record_move_root)
        mp.setattr(server, "_pane_session", lambda *_a: (_pane(cwd=str(tmp_path)), nat_sess, {}))
        mp.setattr(server, "_started", lambda *_a, **_kw: True)
        # Alias currently points to acct_b while request claims acct_a -> 409, importer NOT called
        r_nat_stale = client.post("/api/panes/%259/move", json={
            "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": native_alias_sid, "agent_token": live_c.token,
            "source_account": acct_a_real,
        })
        assert r_nat_stale.status_code == 409 and seen_move_roots == []

        alias.unlink()
        alias.symlink_to(acct_a)
        orig_show_env = tmux.show_env

        def repoint_during_path_check(sess_name=None):
            if alias.is_symlink() and os.path.realpath(alias) == acct_a_real:
                alias.unlink()
                alias.symlink_to(acct_b)
            return orig_show_env(sess_name)

        mp.setattr(tmux, "show_env", repoint_during_path_check)
        r_nat_alias = client.post("/api/panes/%259/move", json={
            "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": native_alias_sid, "agent_token": live_c.token,
            "source_account": acct_a_real,
        })
        assert r_nat_alias.status_code == 200
        assert seen_move_roots == [Path(acct_a_real)]
        rows = handoff.lineage(native_alias_sid)
        assert len(rows) == 1 and rows[0]["from_account"] == acct_a_real

        # (d) Expunge: pin BOTH root and index before targets()/expunge(); repointing alias -> B
        # while waiting for exit MUST delete A's transcript, A's history index, and A's brief,
        # while leaving B's transcript, B's history index, and B's brief intact.
        alias.unlink()
        alias.symlink_to(acct_a)
        exp_sid = "66666666-7777-4888-8999-aaaaaaaaaaaa"
        for acct in (acct_a, acct_b):
            (acct / "projects" / "p").mkdir(parents=True)
            (acct / "projects" / "p" / f"{exp_sid}.jsonl").write_text("{}\n")
            (acct / "idx").mkdir(parents=True)
            (acct / "idx" / f"{exp_sid}.md").write_text(f"# {acct.name}\n")
        exp_sess = expunge.Session("claude", exp_sid, alias, alias / "idx", 6400, "800")
        _, brief_a = handoff.save_brief("Handoff from Claude Code:\nAccount A", {
            "from_harness": "claude", "from_session": exp_sid, "from_account": str(acct_a),
        })
        _, brief_b = handoff.save_brief("Handoff from Claude Code:\nAccount B", {
            "from_harness": "claude", "from_session": exp_sid, "from_account": str(acct_b),
        })

        def repoint_before_expunge(_s):
            alias.unlink()
            alias.symlink_to(acct_b)
            return True

        killed_windows: list[str] = []
        mp.undo()  # clear stubbed _pane_session/show_env/readlink above and use REAL _pane_session
        mp.setattr(handoff, "live_agent", lambda p: (
            live_c if p.id == "%9" else handoff.LiveAgent("codex", 9999, "99001")
        ))
        mp.setattr(expunge, "identify", lambda *_a, **_kw: exp_sess)
        mp.setattr(expunge, "alive", lambda _s: True)
        mp.setattr(server, "_kill_window", lambda _req, pid, *_a: killed_windows.append(pid) or 1)
        mp.setattr(expunge, "wait_gone", repoint_before_expunge)
        mp.setattr(server, "clear_trace", lambda: True)
        mp.setattr(stale, "expunged", lambda _sid: None)

        # Stable symlink traversal (e.g. /work/current/../.claude where `current` points into
        # another tree) must resolve `..` AFTER symlink resolution without raising 409.
        tree_target = tmp_path / "other-tree"
        (tree_target / "sub").mkdir(parents=True)
        (tree_target / ".claude").mkdir()
        (tree_target / "idx").mkdir()
        work_dir = tmp_path / "work"
        work_dir.mkdir()
        (work_dir / "current").symlink_to(tree_target / "sub")
        trav_sess = expunge.Session(
            "claude", exp_sid,
            work_dir / "current" / ".." / ".claude",
            work_dir / "current" / ".." / "idx",
            6400, "800",
        )
        pinned_trav, pinned_acct = server._pin_session(trav_sess)
        assert pinned_trav is not None
        assert pinned_acct == os.path.realpath(tree_target / ".claude")
        assert pinned_trav.root == Path(os.path.realpath(tree_target / ".claude"))
        assert pinned_trav.index == Path(os.path.realpath(tree_target / "idx"))

        # Indirect alias (`history-active -> active/idx`) + repeated A->B->A flipping of `active`
        # during _pin_session() must NEVER yield a mixed (acct_a, acct_b/idx) snapshot because
        # symlink resolutions are cached across both path walks.
        real_readlink = os.readlink
        hist_alias = tmp_path / "history-active"
        hist_alias.symlink_to(Path(alias.name) / "idx")
        indirect_sess = expunge.Session("claude", exp_sid, alias, hist_alias, 6400, "800")
        alias.unlink()
        alias.symlink_to(acct_a)
        toggle_calls = [0]

        def flip_aba_readlink(path):
            out = real_readlink(path)
            if os.path.normpath(str(path)) == str(alias):
                toggle_calls[0] += 1
                alias.unlink()
                alias.symlink_to(acct_b if toggle_calls[0] == 1 else acct_a)
            return out

        with monkeypatch.context() as mp_aba:
            mp_aba.setattr(os, "readlink", flip_aba_readlink)
            # First readlink sees acct_a and flips alias -> acct_b; second walk reuses cached
            # acct_a for `alias`; post-check sees acct_b != acct_a -> refuses 409!
            with pytest.raises(server.HTTPException) as exc:
                server._pin_session(indirect_sess)
            assert exc.value.status_code == 409

        # Now flip A -> B after first readlink of `alias`, then flip BACK B -> A right before
        # post-check: BOTH pinned root and pinned index MUST agree on acct_a (never mixed!).
        alias.unlink()
        alias.symlink_to(acct_a)
        step = [0]

        def flip_aba_bounce(path):
            out = real_readlink(path)
            step[0] += 1
            if step[0] == 1:  # right after reading `alias -> acct_a`
                alias.unlink()
                alias.symlink_to(acct_b)
            elif step[0] == 2:  # right after reading `history-active -> alias/idx`, bounce back
                alias.unlink()
                alias.symlink_to(acct_a)
            return out

        with monkeypatch.context() as mp_bounce:
            mp_bounce.setattr(os, "readlink", flip_aba_bounce)
            pinned_aba, acct_aba = server._pin_session(indirect_sess)
        assert pinned_aba is not None
        assert acct_aba == os.path.realpath(acct_a)
        assert pinned_aba.root == Path(os.path.realpath(acct_a))
        assert pinned_aba.index == Path(os.path.realpath(acct_a / "idx"))

        # (1) Persistent missing dir before `..` (`active/../unintended-history`) must refuse 409
        # BEFORE closing the pane so Expunge cannot walk back into an unrelated history dir.
        unintended_hist = tmp_path / "unintended-history"
        unintended_hist.mkdir()
        (unintended_hist / f"{exp_sid}.md").write_text("# other history\n")
        alias.unlink()
        missing_parent_sess = expunge.Session(
            "claude", exp_sid, acct_a, alias / ".." / "unintended-history", 6400, "800",
        )
        with monkeypatch.context() as mp_miss:
            mp_miss.setattr(expunge, "identify", lambda *_a, **_kw: missing_parent_sess)
            r_miss = client.post("/api/panes/%259/expunge", json={
                "birth": "4242", "session_id": exp_sid,
            })
        assert r_miss.status_code == 409 and killed_windows == []
        assert (unintended_hist / f"{exp_sid}.md").exists()

        # (2) Unlink-and-recreate gap: `active` is missing during walk 1 and recreated pointing
        # to acct_b before walk 2 (`history-active -> active/idx`): MUST refuse 409.
        gap_sess = expunge.Session("claude", exp_sid, alias, hist_alias, 6400, "800")
        recreated = {"done": False}
        real_lstat = os.lstat

        def recreate_during_walk(path):
            if not recreated["done"] and os.path.normpath(str(path)) == str(alias):
                try:
                    return real_lstat(path)
                except OSError:
                    recreated["done"] = True
                    alias.symlink_to(acct_b)
                    raise
            return real_lstat(path)

        with monkeypatch.context() as mp_gap:
            mp_gap.setattr(os, "lstat", recreate_during_walk)
            with pytest.raises(server.HTTPException) as exc_gap:
                server._pin_session(gap_sess)
            assert exc_gap.value.status_code == 409

        # Switching the shared alias MID-PINNING must refuse 409 before closing the pane or
        # touching either account's transcript, history index, or brief.
        alias.unlink()
        alias.symlink_to(acct_a)
        flipped = {"done": False}

        def flip_mid_pin(path):
            out = real_readlink(path)
            if not flipped["done"] and os.path.normpath(str(path)) == str(alias):
                flipped["done"] = True
                alias.unlink()
                alias.symlink_to(acct_b)
            return out

        with monkeypatch.context() as mp_pin:
            mp_pin.setattr(os, "readlink", flip_mid_pin)
            r_mid = client.post("/api/panes/%259/expunge", json={
                "birth": "4242", "session_id": exp_sid,
            })
        assert r_mid.status_code == 409 and killed_windows == []
        for acct in (acct_a, acct_b):
            assert (acct / "projects" / "p" / f"{exp_sid}.jsonl").exists()
            assert (acct / "idx" / f"{exp_sid}.md").exists()
        assert brief_a.exists() and brief_b.exists()

        # Steady during pinning, then switched during exit wait -> ONLY acct_a is deleted.
        alias.unlink()
        alias.symlink_to(acct_a)
        r_exp = client.post("/api/panes/%259/expunge", json={
            "birth": "4242", "session_id": exp_sid,
        })
        assert r_exp.status_code == 200 and killed_windows == ["%9"]
        assert not (acct_a / "projects" / "p" / f"{exp_sid}.jsonl").exists()
        assert not (acct_a / "idx" / f"{exp_sid}.md").exists()
        assert not brief_a.exists()
        assert (acct_b / "projects" / "p" / f"{exp_sid}.jsonl").exists()
        assert (acct_b / "idx" / f"{exp_sid}.md").exists()
        assert brief_b.exists()


def test_expunge_and_handoff_move_race_serialized_on_lock(tmp_path, monkeypatch):
    """Pause handoff AFTER final source revalidation (inside _EXPUNGE_HANDOFF / save_brief),
    start Expunge so it blocks on _EXPUNGE_HANDOFF, then release handoff: Expunge MUST wait
    for save_brief + new_window, purge the newly written archive, and handoff MUST NOT write a
    stale lineage entry afterward. Without _EXPUNGE_HANDOFF, Expunge runs first and misses it."""
    live_claude = handoff.LiveAgent("claude", 6100, "700")
    codex_dir = _setup_server_env(tmp_path, monkeypatch, live=live_claude)
    claude_root = tmp_path / ".claude-src"
    claude_root.mkdir()
    sess = expunge.Session("claude", SID, claude_root, claude_root / "idx", 6100, "700")

    pane_alive = {"yes": True}
    orig_find = tmux.find_pane
    monkeypatch.setattr(tmux, "find_pane", lambda pid: (
        orig_find(pid) if (pid != "%9" or pane_alive["yes"]) else None
    ))

    def kill_pane(*_a, **_kw):
        pane_alive["yes"] = False
        return 1

    monkeypatch.setattr(expunge, "identify", lambda *_a, **_kw: sess)
    monkeypatch.setattr(expunge, "alive", lambda _s: True)
    monkeypatch.setattr(expunge, "wait_gone", lambda _s: True)
    monkeypatch.setattr(accounts, "files", lambda _s, _r: [])
    monkeypatch.setattr(server, "_kill_window", kill_pane)
    monkeypatch.setattr(server, "clear_trace", lambda: True)
    monkeypatch.setattr(stale, "expunged", lambda _sid: None)

    in_save_after_reverify = threading.Event()
    expunge_killed_and_waiting = threading.Event()
    expunge_entered_critical = threading.Event()
    expunge_done = threading.Event()

    real_save = handoff.save_brief

    def paused_save(brief, meta):
        in_save_after_reverify.set()
        assert expunge_killed_and_waiting.wait(timeout=5.0)
        # If _EXPUNGE_HANDOFF did not serialize us, expunge would enter its critical section now.
        assert not expunge_entered_critical.wait(timeout=0.1)
        return real_save(brief, meta)

    def gated_wait_gone(_s):
        expunge_killed_and_waiting.set()
        return True

    def tracked_expunge(_s):
        expunge_entered_critical.set()
        return {"deleted": 1}

    def wait_for_expunge_during_start(_pid, _to):
        assert expunge_done.wait(timeout=5.0)
        return "started"

    monkeypatch.setattr(handoff, "save_brief", paused_save)
    monkeypatch.setattr(expunge, "wait_gone", gated_wait_gone)
    monkeypatch.setattr(expunge, "expunge", tracked_expunge)
    monkeypatch.setattr(tmux, "new_window", lambda *_a, **_kw: "%88")
    monkeypatch.setattr(tmux, "pane_pid", lambda _id: "9999")
    monkeypatch.setattr(server, "_handoff_started", wait_for_expunge_during_start)

    monkeypatch.setattr(server, "_EXPUNGED_SOURCES", set())
    client = TestClient(server.app)
    results: dict[str, int] = {}

    def run_move():
        r = client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": SID, "agent_token": live_claude.token,
            "brief": "Handoff from Claude Code:\nIn-flight brief",
        })
        results["move"] = r.status_code

    def run_expunge():
        assert in_save_after_reverify.wait(timeout=5.0)
        r = client.post("/api/panes/%259/expunge", json={"birth": "4242", "session_id": SID})
        results["expunge"] = r.status_code
        expunge_done.set()

    t_move = threading.Thread(target=run_move)
    t_exp = threading.Thread(target=run_expunge)
    t_move.start()
    t_exp.start()
    t_move.join(timeout=5.0)
    t_exp.join(timeout=5.0)

    assert results["expunge"] == 200
    assert results["move"] == 200
    assert list(handoff.handoffs_dir().glob("*.md")) == []
    assert handoff.lineage(SID) == []

    # A surviving account copy with the SAME SID running in a DIFFERENT process MUST still
    # record lineage after the original process was expunged.
    surviving = handoff.LiveAgent("claude", 7777, "999")
    surviving_sess = expunge.Session("claude", SID, claude_root, claude_root / "idx", 7777, "999")
    pane_alive["yes"] = True
    monkeypatch.setattr(handoff, "live_agent", lambda p: (
        surviving if p.id == "%9" else handoff.LiveAgent("codex", 9999, "99001")
    ))
    monkeypatch.setattr(expunge, "identify", lambda *_a, **_kw: surviving_sess)
    monkeypatch.setattr(handoff, "save_brief", real_save)
    monkeypatch.setattr(server, "_handoff_started", lambda _pid, _to: "started")
    r_copy = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "session_id": SID, "agent_token": surviving.token,
        "brief": "Handoff from Claude Code:\nSurviving copy",
    })
    assert r_copy.status_code == 200
    assert any(row["from_session"] == SID and row["from_agent"] == surviving.token
               for row in handoff.lineage(SID))

    # Native (Full transcript) route: exercise REAL POST /expunge racing with native _started():
    # (1) wrong agent_token refuses 409, (2) late native move finishing after real Expunge writes
    # NO lineage, (3) moving a surviving account copy with the same SID in another process DOES
    # write lineage, and (4) expunging B via real Expunge preserves lineage for A in same process.
    native_sid = "22222222-3333-4444-8555-666666666666"
    orig_native = expunge.Session("claude", native_sid, claude_root, claude_root / "idx", 6300, "1")
    copy_native = expunge.Session("claude", native_sid, claude_root, claude_root / "idx", 6301, "2")
    monkeypatch.setattr(server, "_EXPUNGED_SOURCES", set())
    monkeypatch.setattr(os, "readlink", lambda p: str(tmp_path) if "/cwd" in str(p) else "")
    monkeypatch.setattr(agent_move, "move", lambda *_a, **_kw: "codex-imported-1")
    monkeypatch.setattr(server, "_pane_session", lambda *_a: (_pane(cwd=str(tmp_path)),
                                                              orig_native, {}))

    # Mismatched agent_token OR suspended foreground source on Full transcript move refuses 409
    monkeypatch.setattr(handoff, "live_agent", lambda _p: handoff.LiveAgent("claude", 6300, "1"))
    assert client.post("/api/panes/%259/move", json={
        "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "session_id": native_sid, "agent_token": "claude:9999:99",
    }).status_code == 409
    with monkeypatch.context() as mp_susp:
        mp_susp.setattr(handoff, "live_agent", lambda _p: None)
        assert client.post("/api/panes/%259/move", json={
            "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": native_sid, "agent_token": "claude:6300:1",
        }).status_code == 409

    # Real POST /expunge runs while native move is paused in _started() -> zero lineage written
    monkeypatch.setattr(expunge, "wait_gone", lambda _s: True)
    monkeypatch.setattr(expunge, "expunge", lambda _s: {"deleted": 1})

    def real_expunge_during_native_start(*_a, **_kw):
        r_e = client.post("/api/panes/%259/expunge", json={
            "birth": "4242", "session_id": native_sid,
        })
        assert r_e.status_code == 200
        return True

    monkeypatch.setattr(server, "_started", real_expunge_during_native_start)
    r_nat_exp = client.post("/api/panes/%259/move", json={
        "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "session_id": native_sid, "agent_token": "claude:6300:1",
    })
    assert r_nat_exp.status_code == 200
    assert handoff.lineage(native_sid) == []

    # Surviving account copy (different process token, same native_sid) -> lineage IS recorded
    monkeypatch.setattr(handoff, "live_agent", lambda _p: handoff.LiveAgent("claude", 6301, "2"))
    monkeypatch.setattr(server, "_pane_session", lambda *_a: (_pane(cwd=str(tmp_path)),
                                                              copy_native, {}))
    monkeypatch.setattr(server, "_started", lambda *_a, **_kw: True)
    r_nat_copy = client.post("/api/panes/%259/move", json={
        "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "session_id": native_sid, "agent_token": "claude:6301:2",
    })
    assert r_nat_copy.status_code == 200
    assert any(row["mode"] == "native" and row["from_session"] == native_sid
               for row in handoff.lineage(native_sid))

    # Real POST /expunge of conv-B in same process MUST still record BOTH Full transcript and
    # AI Handoff moves of conv-A in that same process.
    conv_a = "33333333-4444-4555-8666-777777777777"
    conv_b = "44444444-5555-4666-8777-888888888888"
    sess_a = expunge.Session("claude", conv_a, claude_root, claude_root / "idx", 7777, "999")
    sess_b = expunge.Session("claude", conv_b, claude_root, claude_root / "idx", 7777, "999")
    pane_alive["yes"] = True
    monkeypatch.setattr(handoff, "live_agent", lambda _p: surviving)
    monkeypatch.setattr(expunge, "identify", lambda *_a, **_kw: sess_a)

    # First: Full transcript (mode='native') move of conv-A while conv-B is expunged
    monkeypatch.setattr(server, "_pane_session", lambda _pid, _b, sid: (
        _pane(cwd=str(tmp_path)), sess_b if sid == conv_b else sess_a, {},
    ))

    def expunge_b_during_native_a(*_a, **_kw):
        r_eb = client.post("/api/panes/%259/expunge", json={"birth": "4242", "session_id": conv_b})
        assert r_eb.status_code == 200
        return True

    monkeypatch.setattr(server, "_started", expunge_b_during_native_a)
    r_nat_a = client.post("/api/panes/%259/move", json={
        "mode": "native", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "session_id": conv_a, "agent_token": surviving.token,
    })
    assert r_nat_a.status_code == 200
    assert any(row["mode"] == "native" and row["from_session"] == conv_a
               for row in handoff.lineage(conv_a))

    # Second: AI Handoff move of conv-A in the same process also records lineage
    pane_alive["yes"] = True
    monkeypatch.setattr(server, "_handoff_started", lambda _pid, _to: "started")
    r_conv_a = client.post("/api/panes/%259/move", json={
        "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
        "session_id": conv_a, "agent_token": surviving.token,
        "brief": "Handoff from Claude Code:\nConversation A survives B expunge",
    })
    assert r_conv_a.status_code == 200
    assert any(row["mode"] == "handoff" and row["from_session"] == conv_a
               and row["from_agent"] == surviving.token
               for row in handoff.lineage(conv_a))


def test_options_to_preview_and_session_verification_for_codex_and_freehand(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_EXPUNGED_SOURCES", set())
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
        mp.setattr(accounts, "files", lambda _s, _r: [r2, r1])

        opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert opts["evidence_kind"] == "transcript" and opts["session_id"] == SID
        prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "claude", "dir": str(claude_dir),
            "session_id": SID, "agent_token": live_codex.token, "expected_evidence": "transcript",
        })
        assert prev.status_code == 200 and prev.json()["used_screen"] is False
        ev = captured_payloads[-1]
        assert ev.index("FIRST CODEX ASK") < ev.index("LATEST CODEX TURN")

    # B) Freehand pane: resolves live open fd (never stale --resume argv), rejects switched ID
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
        mp.setattr(handoff, "_proc_env", lambda _pid, _keys: {"FREEHAND_HOME": str(fh_home)})
        # Startup cmdline stays `--resume fh-42` the ENTIRE time (simulating `/resume` picker)
        mp.setattr(tmux, "proc_read", lambda pid, what: (
            "freehand\0--resume\0fh-42\0" if (str(pid) == "6002" and what == "cmdline") else ""
        ))
        open_fd: dict[str, Path | None] = {
            "path": fh_home / "sessions" / "fh-42" / "transcript.json",
        }
        mp.setattr(handoff, "_open_fd_match", lambda _a, root, _s: (
            open_fd["path"]
            if (open_fd["path"] is not None
                and str(open_fd["path"].resolve()).startswith(str(root.resolve()) + os.sep))
            else None
        ))
        fh_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert fh_opts["session_id"] == "fh-42" and fh_opts["evidence_kind"] == "transcript"
        assert fh_opts["source_account"] == os.path.realpath(fh_home / "sessions")

        bad = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-other", "agent_token": live_fh.token,
            "source_account": fh_opts["source_account"],
            "expected_evidence": "transcript",
        })
        assert bad.status_code == 409
        assert all("OTHER SECRET" not in p for p in captured_payloads)

        # Repointing Freehand's `sessions` subdirectory symlink (even while FREEHAND_HOME itself
        # stays unchanged) to another account with the same session ID MUST refuse preview (409).
        fh_split = tmp_path / "freehand-split-home"
        fh_split.mkdir()
        sess_a = tmp_path / "freehand-sessions-a"
        (sess_a / "fh-42").mkdir(parents=True)
        (sess_a / "fh-42" / "transcript.json").write_text(json.dumps({
            "items": [{"role": "user", "content": "SESSIONS A ASK"}],
        }))
        sess_b = tmp_path / "freehand-sessions-b"
        (sess_b / "fh-42").mkdir(parents=True)
        (sess_b / "fh-42" / "transcript.json").write_text(json.dumps({
            "items": [{"role": "user", "content": "ACCOUNT B FREEHAND SECRET"}],
        }))
        (fh_split / "sessions").symlink_to(sess_a)
        open_fd["path"] = sess_a / "fh-42" / "transcript.json"
        mp.setattr(handoff, "_proc_env", lambda _pid, _keys: {"FREEHAND_HOME": str(fh_split)})
        fh_alias_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert fh_alias_opts["source_account"] == os.path.realpath(sess_a)
        (fh_split / "sessions").unlink()
        (fh_split / "sessions").symlink_to(sess_b)
        open_fd["path"] = sess_b / "fh-42" / "transcript.json"
        r_fh_swap = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-42", "agent_token": live_fh.token,
            "source_account": fh_alias_opts["source_account"],
            "expected_evidence": "transcript",
        })
        assert r_fh_swap.status_code == 409
        assert all("ACCOUNT B FREEHAND SECRET" not in p for p in captured_payloads)

        # Mid-extraction bounce: switch `sessions` A -> B right AFTER the account check passes
        # (inside _pane_prs, right before extract_source runs), then restore A right BEFORE
        # _reverify_source: pinned source_root MUST ensure compactor gets A, NEVER B.
        (fh_split / "sessions").unlink()
        (fh_split / "sessions").symlink_to(sess_a)
        open_fd["path"] = sess_a / "fh-42" / "transcript.json"
        orig_prs = server._pane_prs
        orig_reverify = server._reverify_source

        def flip_before_extract(pid, sess):
            (fh_split / "sessions").unlink()
            (fh_split / "sessions").symlink_to(sess_b)
            return orig_prs(pid, sess)

        def restore_before_reverify(*a, **kw):
            (fh_split / "sessions").unlink()
            (fh_split / "sessions").symlink_to(sess_a)
            return orig_reverify(*a, **kw)

        with monkeypatch.context() as mp_bounce_fh:
            mp_bounce_fh.setattr(server, "_pane_prs", flip_before_extract)
            mp_bounce_fh.setattr(server, "_reverify_source", restore_before_reverify)
            r_fh_bounce = client.post("/api/panes/%259/handoff/preview", json={
                "birth": "4242", "agent": "codex", "dir": str(codex_dir),
                "session_id": "fh-42", "agent_token": live_fh.token,
                "source_account": fh_alias_opts["source_account"],
                "expected_evidence": "transcript",
            })
        assert r_fh_bounce.status_code == 200
        assert "SESSIONS A ASK" in captured_payloads[-1]
        assert "ACCOUNT B FREEHAND SECRET" not in captured_payloads[-1]

        mp.setattr(handoff, "_proc_env", lambda _pid, _keys: {"FREEHAND_HOME": str(fh_home)})
        open_fd["path"] = fh_home / "sessions" / "fh-42" / "transcript.json"

        fh_prev = client.post("/api/panes/%259/handoff/preview", json={
            "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-42", "agent_token": live_fh.token,
            "source_account": fh_opts["source_account"],
            "expected_evidence": "transcript",
        })
        assert fh_prev.status_code == 200 and fh_prev.json()["used_screen"] is False
        assert fh_prev.json()["source_account"] == os.path.realpath(fh_home / "sessions")
        assert "FREEHAND ORIGINAL ASK" in captured_payloads[-1]

        # User switches to B via `/resume` while startup `--resume fh-42` cmdline stays unchanged:
        # (1) with no open JSON fd, options falls back to screen (NEVER reads stale fh-42)
        open_fd["path"] = None
        fh_switched_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert fh_switched_opts["session_id"] == ""
        assert fh_switched_opts["evidence_kind"] == "screen"
        # (2) with fh-other open, move for fh-42 refuses 409 even though argv still says fh-42
        open_fd["path"] = fh_home / "sessions" / "fh-other" / "transcript.json"
        assert client.post("/api/panes/%259/move", json={
            "mode": "handoff", "birth": "4242", "agent": "codex", "dir": str(codex_dir),
            "session_id": "fh-42", "agent_token": live_fh.token,
            "brief": fh_prev.json()["brief"],
        }).status_code == 409

    # C) Suspended older Claude session under same pane shell is ignored by foreground Claude
    with monkeypatch.context() as mp:
        fg_claude = handoff.LiveAgent("claude", 6200, "900")
        _setup_server_env(tmp_path, mp, live=fg_claude)
        old_root = tmp_path / ".claude-old"
        old_root.mkdir()
        suspended = expunge.Session("claude", SID, old_root, old_root / "idx", 6100, "100")
        mp.setattr(expunge, "identify", lambda *_a, **_kw: suspended)
        opts_fg = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert opts_fg["session_id"] == ""
        assert opts_fg["evidence_kind"] == "screen"
        assert opts_fg["native_targets"] == []

    # D) Real live_agent() (NOT mocked) with npm Codex wrapper + native child keeps Full transcript
    with monkeypatch.context() as mp:
        codex_root = tmp_path / ".codex-npm"
        codex_root.mkdir()
        roll = codex_root / "rollout-2026-01-01-npm.jsonl"
        roll.write_text(json.dumps({
            "type": "event_msg", "payload": {"type": "user_message", "message": "NPM CODEX ASK"},
        }) + "\n")
        mp.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
        pane = _pane(pid="4242", cwd=str(tmp_path), title="codex", cmd="codex")
        mp.setattr(tmux, "find_pane", lambda _id: pane)
        mp.setattr(tmux, "show_env", lambda _s=None: {})
        mp.setattr(tmux, "capture_pane", lambda _id, lines=2000: "")
        mp.setattr(tmux, "processes", lambda _p: ["4242", "4243", "4244"])
        mp.setattr(tmux, "proc_stat", lambda p: (
            ["S", "1", "4242", "4242", "0", "4243", *["0"] * 16] if str(p) == "4242"
            else ["S", "4242", "4243", "4242", "0", "4243", *["0"] * 13, "801", "0", "0"]
            if str(p) == "4243"
            else ["S", "4243", "4243", "4242", "0", "4243", *["0"] * 13, "802", "0", "0"]
        ))
        mp.setattr(tmux, "proc_read", lambda p, what: (
            "node" if (str(p) == "4243" and what == "comm")
            else "codex" if (str(p) == "4244" and what == "comm") else ""
        ))
        mp.setattr(tmux, "program", lambda p: "codex" if str(p) in ("4243", "4244") else "bash")
        npm_sess = expunge.Session("codex", SID, codex_root, codex_root / "idx", 4244, "802")
        mp.setattr(expunge, "identify", lambda *_a, **_kw: npm_sess)
        mp.setattr(accounts, "files", lambda _s, _r: [roll])
        mp.setattr(server.app.state, "watcher", SimpleNamespace(
            states=[{"pane_id": "%9", "tool": "codex", "title": "NPM Codex"}],
            session_prs=lambda *_a: [],
        ), raising=False)
        npm_opts = client.get("/api/panes/%259/handoff/options?birth=4242").json()
        assert npm_opts["source_harness"] == "codex"
        assert npm_opts["agent_token"] == "codex:4244:802"
        assert npm_opts["native_targets"] == ["claude"]
        assert npm_opts["evidence_kind"] == "transcript"
