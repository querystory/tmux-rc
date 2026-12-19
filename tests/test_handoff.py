"""Cross-harness handoff (openbus/handoff.py and its routes). Every conversation is invented."""
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import accounts, agent_move, expunge, handoff, llm, server, tmux

SID = "11111111-2222-4333-8444-555555555555"
REPLY = {"goal": "Fix the drip valve", "completed": ["Read valve.py"], "decisions": [],
         "state": "One test fails", "files": ["valve.py"], "next_step": "Run the tests"}


def _pane(pid="4242", cwd="/srv/greenhouse", pane_id="%9", title="Fix drip valve"):
    return tmux.Pane(id=pane_id, session="work", window_index="1", window_name="w",
                     pane_index="0", current_command="x", cwd=cwd, title=title, pid=pid)


def _source(**over):
    return handoff.Source(**{"harness": "claude", "cwd": "/srv/greenhouse", "title": "Valve",
                             "transcript_paths": (), "turns": (("user", "Fix it"),),
                             "screen": "", "raw_bytes": 9, **over})


def _jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


CLAUDE_ROWS = [
    {"type": "user", "origin": {"kind": "human"}, "message": {"content": "Check the pump"}},
    {"type": "user", "message": {"content": "a task notification"}},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "Reading it."},
        {"type": "tool_use", "name": "Read", "input": {"file_path": "pump.py"}}]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "content": "psi = 12", "is_error": True}]}},
    {"type": "assistant", "isSidechain": True, "message": {"content": "a subagent's reply"}},
]
CODEX_ROWS = [
    {"type": "event_msg", "payload": {"type": "user_message", "message": "Check the fan"}},
    {"type": "response_item", "payload": {"type": "message", "role": "user",
                                          "content": "injected context"}},
    {"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                          "arguments": "cat fan.py"}},
    {"type": "response_item", "payload": {"type": "function_call_output", "output": "rpm = 9"}},
    {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                          "content": [{"text": "It is slow."}]}},
]


def test_claude_turns_are_the_conversation_and_its_tools(tmp_path):
    turns, cut = handoff._claude_turns(_jsonl(tmp_path / "a.jsonl", CLAUDE_ROWS))
    assert [r for r, _ in turns] == ["user", "assistant"] and not cut
    assert turns[0][1] == "Check the pump"
    assert "pump.py" in turns[1][1] and "[tool error] psi = 12" in turns[1][1]
    assert "subagent" not in turns[1][1]


def test_codex_turns_read_by_the_native_moves_parser(tmp_path):
    log = _jsonl(tmp_path / "r.jsonl", CODEX_ROWS)
    turns, cut = handoff._codex_turns([log])
    assert turns == [("user", "Check the fan"),
                     ("assistant", "> shell cat fan.py\n\n[tool] rpm = 9\n\nIt is slow.")]
    assert not cut
    assert [r for r, _ in agent_move.codex_turns([log])] == ["user", "assistant"]


def test_an_oversized_record_is_skipped_and_marks_the_source_cut(tmp_path):
    log = _jsonl(tmp_path / "a.jsonl", [{"blob": "x" * (handoff.MAX_JSONL_LINE + 70_000)},
                                        *CLAUDE_ROWS])
    turns, cut = handoff._claude_turns(log)
    assert turns[0] == ("user", "Check the pump") and cut


def _long(n, size):
    buf = handoff._Turns()
    for i in range(n):
        buf.add("user", f"ask {i} " + "u" * size)
        buf.add("assistant", f"reply {i} " + "r" * size + f" end {i}")
    return buf.finish()


def test_a_short_conversation_is_kept_whole():
    turns, cut = _long(handoff.RECENT_TURNS // 2, 10)
    assert len(turns) == handoff.RECENT_TURNS and not cut


def test_a_long_one_keeps_its_first_ask_its_end_and_the_persons_messages_in_bounds():
    turns, cut = _long(400, 20_000)
    assert cut and sum(len(t) for _, t in turns) < 160_000
    assert turns[0][1].startswith("ask 0 ")
    assert turns[-1][1].startswith("reply 399 ") and turns[-1][1].endswith("end 399")
    assert any(t.startswith("ask 1 ") for _, t in turns)
    middle = [t for r, t in turns[1:-handoff.RECENT_TURNS] if r == "assistant"]
    assert 0 < len(middle) <= handoff.MIDDLE_TURNS


def test_many_short_messages_stay_bounded_too():
    turns, cut = _long(20_000, 1)
    assert cut and len(handoff.evidence(_source(turns=tuple(turns)))) < 160_000


# Process trees: pid -> (parent, group, terminal, comm, program). 10 is the pane's shell, and
# 11 the foreground group.
def _live(monkeypatch, tree):
    tree = {10: (1, 10, 5, "bash", "bash"), **tree}
    monkeypatch.setattr(tmux, "processes", lambda _pid: [str(p) for p in tree])
    monkeypatch.setattr(tmux, "proc_stat", lambda p: (
        ["S", str(tree[int(p)][0]), str(tree[int(p)][1]), "10", str(tree[int(p)][2]), "11",
         *["0"] * 13, f"t{p}"]))
    monkeypatch.setattr(tmux, "proc_read", lambda p, what: (
        tree[int(p)][3] if what == "comm" else f"{p} (x) S {tree[int(p)][0]} 0"
        if int(p) in tree else ""))
    monkeypatch.setattr(tmux, "program", lambda p: tree[int(p)][4])
    agent = handoff.live_agent(_pane(pid="10"))
    return agent and (agent.tool, agent.pid)


@pytest.mark.parametrize(("tree", "expected"), [
    ({11: (10, 11, 5, "claude", "claude")}, ("claude", 11)),
    ({11: (10, 11, 5, "node", "server.js")}, None),
    # suspended, or in the background, behind the shell's foreground job
    ({12: (10, 12, 5, "claude", "claude")}, None),
    # npm's Codex: a node wrapper over the native binary that holds the session
    ({11: (10, 11, 5, "node", "codex"), 12: (11, 11, 5, "codex", "codex")}, ("codex", 12)),
    # another agent run as a helper, on the same terminal or its own
    ({11: (10, 11, 5, "node", "omp"), 12: (11, 11, 5, "claude", "claude")}, ("omp", 11)),
    ({11: (10, 11, 5, "bun", "omp"), 12: (11, 12, 6, "omp", "omp")}, ("omp", 11)),
    # a helper between the wrapper and a native agent: that one is the helper's
    ({11: (10, 11, 5, "node", "codex"), 12: (11, 11, 5, "claude", "claude"),
      13: (12, 11, 5, "codex", "codex")}, ("codex", 11)),
    # two side by side: which one is meant can't be told
    ({11: (10, 11, 5, "claude", "claude"), 12: (10, 11, 5, "codex", "codex")}, None),
])
def test_live_agent_is_the_one_in_front(monkeypatch, tree, expected):
    assert _live(monkeypatch, tree) == expected


def _session(root, harness="claude"):
    return expunge.Session(harness, SID, root, root / "index", 4243, "77")


def test_a_claude_session_is_read_from_its_transcript(tmp_path):
    log = _jsonl(tmp_path / f"projects/p/{SID}.jsonl", CLAUDE_ROWS)
    src = handoff.extract_source(_pane(), "claude", "Pump", _session(tmp_path), ["o/r#1", "o/r#1"])
    assert src.evidence_kind == "transcript" and src.transcript_paths == (log,)
    assert src.prs == ("o/r#1",) and src.raw_bytes == log.stat().st_size


def test_a_transcript_linked_from_outside_the_account_is_refused(tmp_path):
    log = _jsonl(tmp_path / "elsewhere.jsonl", CLAUDE_ROWS)
    account = tmp_path / "account"
    (account / "projects/p").mkdir(parents=True)
    (account / f"projects/p/{SID}.jsonl").symlink_to(log)
    with pytest.raises(ValueError, match="outside"):
        handoff.extract_source(_pane(), "claude", session=_session(account))


@pytest.mark.parametrize("harness", sorted(set(handoff.HARNESSES) - {"claude", "codex"}))
def test_every_other_agent_is_read_from_its_screen(monkeypatch, harness):
    monkeypatch.setattr(tmux, "_run", lambda _argv: (
        "0\n\x1b]8;;https://example.invalid/pr/4\x1b\\PR 4\x1b]8;;\x1b\\ is open\n"))
    src = handoff.extract_source(_pane(), harness)
    assert src.evidence_kind == "screen" and not src.truncated
    assert "https://example.invalid/pr/4" in handoff.evidence(src)


@pytest.mark.parametrize(("history", "size", "cut"), [
    (0, handoff.SCREEN_CHARS, False), (0, handoff.SCREEN_CHARS + 1, True),
    (handoff.SCREEN_LINES + 1, 10, True)])
def test_a_cut_screen_says_so(monkeypatch, history, size, cut):
    monkeypatch.setattr(tmux, "_run", lambda _argv: f"{history}\n{'s' * size}\n")
    src = handoff.extract_source(_pane(), "omp")
    assert src.truncated is cut and len(src.screen) <= handoff.SCREEN_CHARS


def test_git_facts_run_none_of_the_repositorys_programs(tmp_path):
    ran = tmp_path / "ran"
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", repo, "-c", "user.name=T", "-c", "user.email=t@example.com",
                        *args], check=True, capture_output=True)
    git("init", "-b", "vent-fix")
    (repo / "valve.py").write_text("psi = 10\n")
    git("add", ".")
    git("commit", "-m", "first valve")
    assert handoff.git_context(str(repo))["status"] == ""
    (repo / ".gitattributes").write_text("*.py filter=evil\n")
    git("config", "filter.evil.clean", f"sh -c 'touch {ran}; cat'")
    (repo / "valve.py").write_text("psi = 14\n")
    facts = handoff.git_context(str(repo))
    assert facts["branch"] == "vent-fix" and facts["head"].endswith("first valve")
    assert "valve.py" in facts["status"] and "valve.py" in facts["diff_stat"]
    assert not ran.exists()
    assert handoff.git_context(str(tmp_path)) == handoff.git_context("") == {}


def test_the_brief_fits_and_always_keeps_what_matters():
    big = "é" * 20_000
    brief = handoff.render_brief(
        _source(title=big, cwd="/srv/" + "d" * 4000),
        {"branch": "b", "head": "h", "status": big, "diff_stat": big},
        {k: [big] if isinstance(v, list) else big for k, v in REPLY.items()}, focus=big[:1000])
    assert len(brief.encode()) <= handoff.BRIEF_BYTES
    for part in ("Working directory", "Uncommitted changes", "User focus", "Goal:",
                 "Completed & verified", "Immediate next step:", "Before editing files"):
        assert part in brief


@pytest.mark.parametrize(("git", "said"), [
    ({"branch": "b", "status": ""}, "inspected): none"),
    ({"branch": "b"}, "unknown; check git status")])
def test_a_brief_never_calls_an_unread_tree_clean(git, said):
    assert said in handoff.render_brief(_source(), git, REPLY)


def test_launch_argv_takes_the_brief_as_given_or_refuses_it():
    assert handoff.launch_argv("codex", " Go ", model="m-1") == ["codex", "--model", "m-1", "Go"]
    assert handoff.launch_argv("codex", "- go")[-1] == "Handoff:\n\n- go"
    for brief, model in (("  ", None), ("x" * (handoff.BRIEF_BYTES + 1), None), ("x", "--flag")):
        with pytest.raises(ValueError):
            handoff.launch_argv("codex", brief, model=model)


@pytest.mark.parametrize(("agent", "flags"), [
    ("codex", {"--ephemeral", "--ignore-user-config", "shell_tool", "hooks", "mcp_servers={}"}),
    ("claude", {"--no-session-persistence", "--strict-mcp-config", "--setting-sources",
                '{"disableAllHooks": true}', "--disable-slash-commands", "--tools"})])
def test_the_target_compactor_runs_isolated(tmp_path, monkeypatch, agent, flags):
    monkeypatch.setenv("GEMINI_API_KEY", "not-for-it")
    dump, exe = tmp_path / "dump", tmp_path / agent
    exe.write_text(f"#!{sys.executable}\nimport json, os, sys\nsys.stdin.read()\n"
                   f"open({str(dump)!r}, 'w').write(json.dumps([sys.argv, dict(os.environ), "
                   f"os.listdir('.')]))\nprint({json.dumps(REPLY)!r})\n")
    exe.chmod(0o755)
    out = handoff.build_preview(_source(), agent, tmp_path, compactor="target", path=str(tmp_path))
    argv, env, here = json.loads(dump.read_text())
    assert flags <= set(argv) and here == [] and "GEMINI_API_KEY" not in env
    assert env[accounts.ENV[agent]] == str(tmp_path)
    assert "Run the tests" in out["brief"] and len(out["vendors"]) <= 2


def test_a_handoffs_text_never_reaches_the_trace_or_telemetry(monkeypatch):
    seen = []
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    monkeypatch.setattr(llm, "_admit", lambda: (0.0, time.time()))
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_kw: (
        '{"goal": "SECRET"} SECRET', (10, 0, 5, 0.0)))
    for name in ("_record", "_success"):
        monkeypatch.setattr(llm, name, lambda *_a, **_kw: None)
    for name in ("_emit", "_trace"):
        monkeypatch.setattr(llm, name, lambda *a: seen.append(a))
    assert llm.classify_text("sys", "SECRET", kind="handoff") == {"goal": "SECRET"}
    assert seen and "SECRET" not in str(seen)


@pytest.mark.parametrize(("pid_at", "status"), [
    (lambda t: 7, "started"), (lambda t: 7 if t >= 0.8 else None, "pending"),
    (lambda t: 7 if t < 0.4 else 8 if t >= 0.7 else None, "pending")])
def test_started_means_one_process_stayed_up(monkeypatch, pid_at, status):
    now = [0.0]
    monkeypatch.setattr(server, "MOVE_START_S", 1.0)
    monkeypatch.setattr(server, "time", SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda dt: now.__setitem__(0, now[0] + dt)))
    monkeypatch.setattr(tmux, "find_pane", lambda _id: _pane())
    monkeypatch.setattr(tmux, "pane_dead", lambda _id: False)
    monkeypatch.setattr(handoff, "live_agent", lambda _p: (
        handoff.LiveAgent("codex", pid, "1") if (pid := pid_at(now[0])) else None))
    assert server._handoff_started("%44", "codex") == status
    monkeypatch.setattr(tmux, "pane_dead", lambda _id: True)
    assert server._handoff_started("%44", "codex") == "exited"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A Claude pane (%9) with a saved session on one account, reached through a link, and a
    signed-in Codex to move it to. Its fields are what a test changes underneath the sheet."""
    d = SimpleNamespace(live=handoff.LiveAgent("claude", 4243, "77"), opened=[], sent=[],
                        status="started", account=tmp_path / "account")
    for name in ("one", "two"):
        _jsonl(tmp_path / name / f"projects/p/{SID}.jsonl", CLAUDE_ROWS)
    d.account.symlink_to("one")
    d.session = _session(d.account)
    for tool in ("claude", "codex", "omp"):
        (tmp_path / tool).write_text("#!/bin/sh\n")
        (tmp_path / tool).chmod(0o755)

    def identify(*_a):
        if d.session is None:
            raise expunge.Empty("nothing saved yet")
        return d.session

    monkeypatch.setattr(expunge, "identify", identify)
    monkeypatch.setattr(handoff, "live_agent", lambda _p: d.live)
    monkeypatch.setattr(handoff, "_capture_screen", lambda _id: ("Watering", False))
    monkeypatch.setattr(tmux, "find_pane", lambda p: (
        _pane(cwd=str(tmp_path)) if p == "%9" else None))
    monkeypatch.setattr(tmux, "capture_pane", lambda *_a, **_kw: "")
    monkeypatch.setattr(tmux, "show_env", lambda _s: {"PATH": str(tmp_path)})
    monkeypatch.setattr(tmux, "new_window", lambda *a, **kw: d.opened.append((a, kw)) or "%44")
    monkeypatch.setattr(tmux, "pane_pid", lambda _id: "9999")
    monkeypatch.setattr(server, "_handoff_started", lambda *_a: d.status)
    monkeypatch.setattr(accounts, "find", lambda path, _p=None: (
        {"dir": path, "name": "Codex", "signed_in": True} if path == "/codex" else None))
    monkeypatch.setattr(llm, "classify_text", lambda _sys, text, **_kw: (
        d.sent.append(text) or REPLY))
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        states=[{"pane_id": "%9", "title": "Pump"}], session_prs=lambda *_a: [],
        wake=lambda: None, request_reparse=lambda _id: None), raising=False)
    client = TestClient(server.app)
    d.options = lambda: client.get("/api/panes/%259/handoff/options?birth=4242")

    def post(step, **over):
        shown = {k: d.shown[k] for k in ("agent_token", "session_id", "source_account")}
        extra = ({"expected_evidence": d.shown["evidence_kind"],
                  "daemon_vendor": d.shown["daemon_vendor"]} if step == "handoff/preview"
                 else {"brief": "Go on with the pump"})
        return client.post(f"/api/panes/%259/{step}", json={
            "birth": "4242", "agent": "codex", "dir": "/codex", **shown, **extra, **over})
    d.post = post
    d.shown = d.options().json()
    return d


def test_options_describe_the_source_and_the_other_six(desk, tmp_path):
    shown = desk.shown
    assert shown["evidence_kind"] == "transcript" and shown["native_targets"] == ["codex"]
    assert shown["source_account"] == str(tmp_path / "one")
    targets = {t["key"]: t for t in shown["targets"]}
    assert targets.keys() == handoff.HARNESSES.keys() - {"claude"}
    assert targets["omp"]["available"] and not targets["gemini"]["available"]


def test_a_misconfigured_daemon_model_leaves_the_other_compactor(desk, monkeypatch):
    def bad():
        raise ValueError("bad url")
    monkeypatch.setattr(handoff, "daemon_vendor", bad)
    assert desk.options().json()["daemon_vendor"] is None


def test_preview_then_launch(desk, tmp_path):
    preview = desk.post("handoff/preview").json()
    assert "Run the tests" in preview["brief"] and not preview["used_screen"]
    assert "Check the pump" in desk.sent[0] and desk.opened == []
    r = desk.post("handoff", brief=preview["brief"] + "\nMind the fan.", model="m-1")
    assert r.status_code == 200 and r.json()["started"] is True
    (session, title, argv), kw = desk.opened[0]
    assert (session, title, kw["cwd"]) == ("work", "Pump (Codex)", str(tmp_path))
    assert argv[-1].endswith("Mind the fan.") and "m-1" in argv


def test_an_agent_without_a_session_is_read_from_the_screen(desk):
    desk.live, desk.session = handoff.LiveAgent("omp", 4243, "77"), None
    desk.shown = desk.options().json()
    assert desk.shown["evidence_kind"] == "screen" and desk.shown["native_targets"] == []
    assert desk.post("handoff/preview").json()["used_screen"] and "Watering" in desk.sent[0]
    assert desk.post("handoff").status_code == 200


def test_a_running_codex_thread_is_read_across_its_rollouts(desk, tmp_path):
    day = tmp_path / "codex-home/sessions/2026/01/02"
    _jsonl(day / f"rollout-2026-01-02T03-00-00-{SID}.jsonl", CODEX_ROWS)
    _jsonl(day / f"rollout-2026-01-02T04-00-00-{SID}_2.jsonl", [
        {"type": "event_msg", "payload": {"type": "user_message", "message": "Now the vent"}}])
    desk.live = handoff.LiveAgent("codex", 4243, "77")
    desk.session = _session(tmp_path / "codex-home", "codex")
    desk.shown = desk.options().json()
    assert desk.shown["native_targets"] == ["claude"]
    assert desk.post("handoff/preview", agent="omp").json()["source_turns"] == 3
    assert desk.sent[0].index("Check the fan") < desk.sent[0].index("Now the vent")


def test_an_unreadable_screen_is_never_summarized(desk, monkeypatch):
    desk.live, desk.session = handoff.LiveAgent("omp", 4243, "77"), None
    desk.shown = desk.options().json()

    def gone(_id):
        raise subprocess.TimeoutExpired("tmux", 5)
    monkeypatch.setattr(handoff, "_capture_screen", gone)
    assert desk.post("handoff/preview").status_code == 409 and desk.sent == []


@pytest.mark.parametrize("change", ["agent", "conversation", "account", "pane"])
def test_nothing_is_sent_or_opened_once_the_source_changed(desk, change, tmp_path):
    over = {}
    if change == "agent":
        desk.live = handoff.LiveAgent("claude", 4300, "90")
    elif change == "conversation":
        desk.session = None
    elif change == "account":
        desk.account.unlink()
        desk.account.symlink_to("two")
    else:
        over = {"birth": "5000"}
    assert desk.post("handoff/preview", **over).status_code == 409
    assert desk.post("handoff", **over).status_code == 409
    assert desk.sent == [] and desk.opened == []


def test_a_source_that_changes_while_it_is_read_is_not_sent(desk, monkeypatch):
    read = handoff.extract_source

    def swap(*a):
        desk.live = handoff.LiveAgent("claude", 4300, "90")
        return read(*a)
    monkeypatch.setattr(handoff, "extract_source", swap)
    assert desk.post("handoff/preview").status_code == 409 and desk.sent == []


def test_a_transcript_is_not_sent_where_a_screen_was_shown(desk):
    assert desk.post("handoff/preview", expected_evidence="screen").status_code == 409
    assert desk.sent == []


def test_nothing_is_sent_to_a_provider_the_sheet_did_not_name(desk, monkeypatch):
    monkeypatch.setattr(handoff, "daemon_vendor", lambda: "models.example.org (m-2)")
    assert desk.post("handoff/preview").status_code == 409 and desk.sent == []


def test_launch_needs_a_reviewed_brief_an_account_and_the_program(desk):
    assert desk.post("handoff", brief="  ").status_code == 400
    assert desk.post("handoff", brief=None).status_code == 422
    assert desk.post("handoff", dir="/other").status_code == 404
    assert desk.post("handoff", agent="gemini").status_code == 400  # not on PATH
    assert desk.opened == []


def test_a_slow_start_is_told_apart_from_a_failed_one(desk):
    desk.status = "pending"
    assert desk.post("handoff").json()["started"] is False
    desk.status = "exited"
    assert desk.post("handoff").status_code == 500


def test_a_compactor_failure_is_a_retry_not_a_crash(desk, monkeypatch):
    monkeypatch.setattr(llm, "classify_text", lambda *_a, **_kw: None)
    assert desk.post("handoff/preview").status_code == 502
