"""Live Mode's session-history tools: find_sessions and resume_session.

What must hold: the model only ever names a session id, and everything that reaches
tmux (argv, directory) comes from the agent-history index; a session that is already
running is never started twice; and without agent-history the tools don't exist."""

import asyncio
import json
import logging
import os
import shutil
import stat
import subprocess
import time
from types import SimpleNamespace

import pytest

import openbus.live as L
from openbus import agent_history, tmux
from openbus.tmux import Pane
from tests.test_live_mode import _FC, _METER, _WS, _run, _Session, _Watcher
from tests.test_new_session import sock  # noqa: F401  (a fixture: a private tmux socket)

_REAL_ANCESTORS = tmux.ancestors  # before the autouse stub replaces it

LIVE = {
    "harness": "claude", "session_id": "live-1", "title": "tmuxrc live mode", "cwd": "/repo",
    "last_active": "2026-09-05T15:29:22Z", "resume_argv": ["claude", "--resume", "live-1"],
}


@pytest.fixture(autouse=True)
def _fresh_resumes(monkeypatch):
    monkeypatch.setattr(L, "_resumed", {})
    monkeypatch.setattr(L, "starting", {})
    monkeypatch.setattr(L, "_resume_lock", asyncio.Lock())  # each test runs its own loop
    # Every registered process runs under the stubbed pane pid (conftest's 1234).
    monkeypatch.setattr(tmux, "ancestors", lambda pid: [pid, 1234])
    # The tools are offered (and callable) only with a binary; tests stub its calls.
    monkeypatch.setenv("TMUXRC_AGENT_HISTORY", shutil.which("true"))
    monkeypatch.delenv("TMUXRC_TARGET", raising=False)


@pytest.fixture
def history(monkeypatch, tmp_path):
    """agent-history stubbed at its Python boundary; returns a dict of sessions to serve
    and the list of windows opened."""
    sessions, opened = {}, []
    monkeypatch.setattr(agent_history, "get", lambda sid, _on=None: sessions.get(sid))
    monkeypatch.setattr(L.os.path, "isdir", lambda p: p == "/repo")
    monkeypatch.setattr(L.telemetry, "emit_action", lambda **k: None)
    monkeypatch.setattr(tmux, "list_panes", lambda: [
        Pane("other", "1", "w", "0", "%9", "zsh", "", cwd="/elsewhere",
             window_active="1", pane_active="1"),
        Pane("work", "2", "w", "0", "%3", "zsh", "", cwd="/repo/sub"),
    ])
    monkeypatch.setattr(tmux, "server_running", lambda: True)
    monkeypatch.setattr(tmux, "new_window",
                        lambda *a: opened.append(a) or "%40")
    return sessions, opened


def _call(name, args, watcher=None):
    ws, session = _WS(), _Session()
    _run(L._handle_tool_call(ws, session, _FC(name=name, args=args), watcher or _Watcher(),
                             _METER))
    return ws, session.responses[0][1]


@pytest.mark.parametrize("argv", [["claude", "--resume", "live-1"], ["codex", "resume", "live-1"],
                                  ["omp", "--resume", "live-1"]])
def test_resume_opens_the_indexed_command_in_its_directory(history, argv):
    sessions, opened = history
    sessions["live-1"] = {**LIVE, "resume_argv": argv}
    ws, r = _call("resume_session", {"session_id": "live-1"})
    assert r == {"status": "opened", "pane_id": "%40", "window": "tmuxrc live mode"}
    # argv and cwd are the index's, in the tmux session already working in that repo.
    assert opened == [("work", "tmuxrc live mode", argv, "/repo")]
    assert any(m["type"] == "typed" and m["pane_id"] == "%40" for m in ws.sent)


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")
@pytest.mark.usefixtures("sock")
def test_resume_with_no_tmux_server_starts_one(monkeypatch, tmp_path):
    # After a reboot no server runs, and the resume must start one rather than fail.
    # A real tmux on a private socket, nobody else's server.
    monkeypatch.setattr(agent_history, "get", lambda sid, _on=None: {**LIVE, "cwd": str(tmp_path)})
    # A trailing ';' would end the tmux command unescaped: it must reach the program.
    monkeypatch.setattr(L.accounts, "resume_command", lambda *_: ["sh", "-c", "sleep 30", "a;"])
    monkeypatch.setattr(L.telemetry, "emit_action", lambda **k: None)
    r = _call("resume_session", {"session_id": "live-1"})[1]
    assert r["status"] == "opened"
    want = f'tmuxrc live mode|sh -c "sleep 30" "a;"|{tmp_path}'
    for _ in range(50):  # tmux 3.6 chdirs the pane late (see test_new_session)
        if (got := tmux.run("display-message", "-p", "-t", r["pane_id"],
                            "#{session_name}|#{pane_start_command}|#{pane_current_path}")) == want:
            break
        time.sleep(0.02)
    assert got == want


def test_a_claude_resume_runs_on_the_account_its_transcript_is_under(history, monkeypatch):
    # Whatever the tmux session's default: ~/.claude unsets the variable, a second dir sets it.
    sessions, opened = history
    monkeypatch.setenv("HOME", "/home/dev")
    personal = "/home/dev/.claude-personal"
    for config, pin in (("/home/dev/.claude", ["-u", "CLAUDE_CONFIG_DIR"]),
                        (personal, [f"CLAUDE_CONFIG_DIR={personal}"])):
        opened.clear()
        L._resumed.clear()
        sessions["live-1"] = {**LIVE, "source": f"{config}/projects/-repo/live-1.jsonl"}
        assert _call("resume_session", {"session_id": "live-1"})[1]["status"] == "opened"
        assert opened[0][2] == ["env", *pin, "claude", "--resume", "live-1"]


def test_a_resume_with_no_chat_opens_the_window_and_tells_nobody(history):
    # The scratch viewer's Resume: the same checks and launch, with no socket to show it on.
    sessions, opened = history
    sessions["live-1"] = LIVE
    assert _run(L.resume("live-1", _Watcher(), {}))["status"] == "opened"
    assert _run(L.resume("live-1", _Watcher(), {}))["status"] == "already_running"
    assert len(opened) == 1


def test_a_resumed_session_is_starting_until_its_agent_is_at_its_prompt(history, monkeypatch):
    # Whoever opened it: Scratch holds a page's messages back until then (GET .../pane). It is
    # marked before the window opens, and a window that never opened leaves no mark.
    sessions, opened = history
    sessions["live-1"] = LIVE
    marked, watcher = [], _Watcher()
    watcher.states = [{"pane_id": "%40", "birth": "9", "tool": "claude", "activity": "idle"}]

    def new_window(*a):
        marked.append("live-1" in L.starting)
        opened.append(a)
        return "%40"

    async def go():
        assert (await L.resume("live-1", watcher, {}))["status"] == "opened"
        up = L.starting["live-1"]
        await asyncio.sleep(0.1)
        assert not up.is_set()  # an earlier occupant of that id was at its prompt, not this one
        watcher.states[0]["birth"] = tmux.pane_pid("%40")
        await asyncio.wait_for(up.wait(), 5)
    monkeypatch.setattr(tmux, "new_window", new_window)
    monkeypatch.setattr(tmux, "pane_dead", lambda _pane: False)
    _run(go())
    assert marked == [True]
    assert L.starting == {}

    def fails(*_a):
        raise RuntimeError("no server")
    L._resumed.clear()
    monkeypatch.setattr(tmux, "new_window", fails)
    assert _run(L.resume("live-1", watcher, {}))["status"] == "error"
    assert L.starting == {}


@pytest.mark.parametrize("consent", ["approved", None])
def test_resume_jumps_to_the_window_only_when_the_user_tapped_send(history, monkeypatch, consent):
    # A tapped Send asked to go there: the client gets open_pane with auto, which also
    # leaves the button. Voice (no card) gets no jump.
    sessions, _ = history
    sessions["live-1"] = LIVE
    monkeypatch.setattr(tmux, "list_panes", lambda: [
        Pane("work", "7", "tmuxrc live mode", "0", "%40", "claude", "", cwd="/repo")])
    ws, rec = _WS(), {"consent": consent} if consent else {}
    r = _run(L._resume_session(ws, {"session_id": "live-1"}, _Watcher(), rec))
    assert r.get("shown", False) == bool(consent)  # steers the model off a second button
    opens = [m for m in ws.sent if m["type"] == "open_pane"]
    assert opens == ([{"type": "open_pane", "pane_id": "%40", "auto": True,
                       "label": "tmuxrc live mode · claude in work"}] if consent else [])


def test_resume_is_idempotent_until_the_session_registers(history):
    # Right after a launch the registry doesn't list it yet; a repeat must not relaunch.
    sessions, opened = history
    sessions["live-1"] = LIVE

    async def twice():
        return await asyncio.gather(*(
            L._handle_tool_call(_WS(), s, _FC(name="resume_session", args={"session_id": "live-1"}),
                                _Watcher(), _METER)
            for s in (a, b)))
    a, b = _Session(), _Session()
    _run(twice())
    statuses = sorted(x.responses[0][1]["status"] for x in (a, b))
    assert statuses == ["already_running", "opened"]
    assert len(opened) == 1


def test_reservation_ends_if_the_launched_pane_is_gone(history, monkeypatch):
    # tmux reuses pane ids: if the launch died before registering and %40 now belongs
    # to another process, a retry must launch again, not point at a stranger.
    sessions, opened = history
    sessions["live-1"] = LIVE
    assert _call("resume_session", {"session_id": "live-1"})[1]["status"] == "opened"
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "9999")
    assert _call("resume_session", {"session_id": "live-1"})[1]["status"] == "opened"
    assert len(opened) == 2


def test_launch_without_a_pid_is_a_failed_launch(history, monkeypatch):
    # A pane with no pid has already closed; there is no identity to reserve, and the
    # user should hear that the resume didn't take.
    sessions, _ = history
    sessions["live-1"] = LIVE
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: None)
    monkeypatch.setattr(L, "_LAUNCH_PID_RETRY_S", 0)
    assert _call("resume_session", {"session_id": "live-1"})[1]["status"] == "error"
    assert L._resumed == {}


@pytest.mark.parametrize("broken", ["list_panes", "new_window"])
def test_tmux_failure_is_reported_not_raised(history, monkeypatch, broken):
    # An escaped exception would end the Live receiver, and with it the voice session.
    history[0]["live-1"] = LIVE

    def fail(*a):
        raise subprocess.CalledProcessError(1, "tmux")
    monkeypatch.setattr(tmux, broken, fail)
    assert _call("resume_session", {"session_id": "live-1"})[1]["status"] == "error"


def test_every_call_is_audited_in_the_journal_and_otel(history, monkeypatch, caplog):
    # One record per call, whatever the outcome: opened, failed, or refused unoffered.
    sessions, _ = history
    sessions["live-1"], sessions["live-2"] = LIVE, {**LIVE, "session_id": "live-2"}
    emitted = []
    monkeypatch.setattr(L.telemetry, "emit_action", lambda **k: emitted.append(k))
    monkeypatch.setattr(tmux, "server_uid", lambda: "u")
    caplog.set_level(logging.INFO, logger="openbus.server.audit")
    _call("resume_session", {"session_id": "live-1"})
    monkeypatch.setattr(tmux, "new_window", lambda *a: 1 / 0)
    _call("resume_session", {"session_id": "live-2"})
    # The window opened but the phone vanished before hearing so: still on the record.
    sessions["live-3"], gone = {**LIVE, "session_id": "live-3"}, _WS()
    monkeypatch.setattr(tmux, "new_window", lambda *a: "%41")

    async def drop(obj):
        raise ConnectionError
    gone.send_json = drop
    with pytest.raises(ConnectionError):
        _run(L._handle_tool_call(gone, _Session(), _FC(name="resume_session",
             args={"session_id": "live-3"}), _Watcher(), _METER))
    monkeypatch.setattr(agent_history, "binary", lambda: None)
    _call("resume_session", {"session_id": "live-1"})
    ok, err, aborted, refused = emitted
    assert aborted["outcome"] == "error: aborted" and aborted["pane_uid"] == "u:%41"
    assert ok.items() >= {
        "action": "live_resume_session", "pane_uid": "u:%40", "actor": "tester",
        "outcome": "ok", "session": "s1", "session_id": "live-1", "tool": "claude",
        "cwd": "/repo", "window": "tmuxrc live mode", "tmux_session": "work",
    }.items()
    assert isinstance(ok["latency_ms"], int) and ok["provider"] == _METER.model.backend
    assert err["outcome"] == "error: could not open a window" and "division" in err["detail"]
    assert refused["outcome"] == "rejected: session history not available"
    lines = [r.getMessage() for r in caplog.records if r.name == "openbus.server.audit"]
    assert lines[0].startswith("AUDIT live_resume_session pane=%40 by tester ")
    assert "session_id='live-1'" in lines[0] and "window='tmuxrc live mode'" in lines[0]
    assert lines[1].endswith("[error: could not open a window]")
    assert lines[3].endswith("[rejected: session history not available]")


@pytest.mark.parametrize(("qsdebug", "audit_keys"), [(False, True), (True, True), (True, False)])
def test_spoken_content_is_recorded_only_under_qsdebug(monkeypatch, caplog, qsdebug, audit_keys):
    # A search query is the user's speech: like a transcript, it reaches the journal and
    # OTel only under QSDEBUG, and TMUXRC_AUDIT_KEYS=0 still withholds it everywhere.
    monkeypatch.setattr(agent_history, "resolve", lambda q: [])
    monkeypatch.setattr(L.telemetry, "QSDEBUG", qsdebug)
    monkeypatch.setattr(L.telemetry, "AUDIT_KEYS", audit_keys)
    monkeypatch.setattr(tmux, "server_uid", lambda: "u")
    records = []
    monkeypatch.setattr(L.telemetry, "_emit_record", lambda body, attrs, *a: records.append(attrs))
    caplog.set_level(logging.INFO, logger="openbus.server.audit")
    _call("find_sessions", {"query": "my sudo password"})
    shown = qsdebug and audit_keys
    assert ("my sudo password" in caplog.text) is shown
    assert (records[0].get("keys") == "my sudo password") is shown
    assert records[0]["results"] == 0


def test_resume_never_starts_a_second_copy(history):
    sessions, opened = history
    sessions["live-1"] = {**LIVE, "running": {"pid": 5, "tmux_pane": "%1"}}
    _, r = _call("resume_session", {"session_id": "live-1"})
    assert r == {"status": "already_running", "pane_id": "%1", "pane": "work"}
    # A pane the watcher hasn't published yet is still the running one.
    sessions["live-1"] = {**LIVE, "running": {"pid": 5, "tmux_pane": "%77"}}
    w = _Watcher()
    _, r = _call("resume_session", {"session_id": "live-1"}, w)
    assert r == {"status": "already_running", "pane_id": "%77", "pane": "%77"}
    assert w.reparsed == ["%77"]  # woken so the follow-up type_in_pane finds it
    sessions["live-1"] = {**LIVE, "running": {"pid": 5}}  # an IDE or bare terminal
    _, r = _call("resume_session", {"session_id": "live-1"})
    assert r["status"] == "rejected"
    assert opened == []


def test_daemon_held_codex_thread_is_found_by_its_status_bar(history):
    # Codex's app-server daemon holds the rollout, so agent-history names no pane; a
    # status bar configured with session-id shows the thread id.
    sessions, opened = history
    sid = "0000aaaa-0000-7000-8000-000000000001"
    sessions[sid] = {**LIVE, "harness": "codex", "session_id": sid,
                     "resume_argv": ["codex", "resume", sid], "running": {"pid": 5}}
    w = _Watcher()
    w.digest = lambda: [{**d, "tool": "codex"} for d in _Watcher.digest(w)]

    def show(pane, head):
        w.snapshots[pane] = [{"id": "s", "ts": 1.0,
                              "text": f"output\n\n› \n\n  {head} · gpt-6 medium · /repo"}]

    def resume():
        return _call("resume_session", {"session_id": sid}, w)[1]
    for head in (sid, f"tmuxrc live mode · gpt-6 medium · {sid}"):  # before or after the model
        show("%1", head)
        assert resume() == {"status": "already_running", "pane_id": "%1", "pane": "work"}
    show("%1", "tmuxrc live mode")  # a name can belong to another live thread
    assert resume()["status"] == "rejected"
    show("%1", sid)
    w.digest = _Watcher().digest  # a claude pane printing a Codex footer isn't Codex
    assert resume()["status"] == "rejected"
    # The id in output, not the status bar, isn't evidence either.
    w.digest = lambda: [{**d, "tool": "codex"} for d in _Watcher.digest(w)]
    w.snapshots = {"%1": [{"id": "s", "ts": 1.0, "text": f"{sid} · resumed ok"}]}
    assert resume()["status"] == "rejected"  # running out of reach: never a second copy
    assert opened == []


def test_registry_pane_counts_only_if_its_process_runs_there(history, monkeypatch):
    # The registry's %N may belong to another tmux server; here it's an unrelated pane.
    sessions, opened = history
    sessions["live-1"] = {**LIVE, "running": {"pid": 5, "tmux_pane": "%1"}}
    monkeypatch.setattr(tmux, "ancestors", lambda pid: [pid])
    assert _call("resume_session", {"session_id": "live-1"})[1]["status"] == "rejected"
    assert opened == []
    monkeypatch.setattr(tmux, "ancestors", _REAL_ANCESTORS)
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: str(os.getppid()))
    assert tmux.running_pane({"pid": os.getpid(), "tmux_pane": "%1"}) == "%1"  # real /proc walk
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: "999999999")
    assert tmux.running_pane({"pid": os.getpid(), "tmux_pane": "%1"}) is None
    monkeypatch.setattr(tmux, "pane_pid", lambda pane_id: pytest.fail("the watcher knew"))
    assert tmux.running_pane({"pid": os.getpid(), "tmux_pane": "%1"}, str(os.getppid())) == "%1"


@pytest.mark.parametrize(("entry", "args"), [
    (None, {"session_id": "nope"}),  # unknown to the index
    ({**LIVE, "resume_argv": ["sh", "-c", "rm -rf ~"]}, {"session_id": "live-1"}),
    ({**LIVE, "resume_argv": []}, {"session_id": "live-1"}),  # a subagent
    ({**LIVE, "cwd": "/gone"}, {"session_id": "live-1"}),
    ({**LIVE, "running_unknown": True}, {"session_id": "live-1"}),  # registry unreadable
    (LIVE, {"session_id": "live-1", "command": "claude"}),  # extra args
    (LIVE, {"session_id": 7}),
])
def test_resume_rejects(history, entry, args):
    sessions, opened = history
    if entry:
        sessions["live-1"] = entry
    _, r = _call("resume_session", args)
    assert r["status"] in {"rejected", "error"}
    assert opened == []


def test_find_sessions_returns_routing_hints_only(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    monkeypatch.setattr(agent_history, "resolve", lambda q: [{
        "repo": "/home/u/src/tmux-rc", "score": 9,
        "sessions": [
            {**LIVE, "running": {"pid": 5, "tmux_pane": "%1"}, "prs": ["x"], "source": "/s",
             "matched": ["live", "mode"]},
            {**LIVE, "session_id": "old", "title": "", "running_unknown": True},
            {**LIVE, "session_id": "new", "running": {"pid": 6, "tmux_pane": "%77"}},
            {**LIVE, "session_id": "ide", "running": {"pid": 7}},
            {**LIVE, "session_id": "cx", "harness": "codex"},
        ],
    }])
    w = _Watcher()
    _, r = _call("find_sessions", {"query": "live mode"}, w)
    assert w.reparsed == ["%77"]  # the unpublished running pane is woken
    assert r == {"status": "ok", "results": [{"repo": "~/src/tmux-rc", "sessions": [
        {"session_id": "live-1", "tool": "claude", "title": "tmuxrc live mode",
         "last_active": "2026-09-05", "matched": ["live", "mode"], "running_in": "work",
         "pane_id": "%1"},
        {"session_id": "old", "tool": "claude", "title": "(untitled)",
         "last_active": "2026-09-05", "matched": [], "running_unknown": True},
        {"session_id": "new", "tool": "claude", "title": "tmuxrc live mode",
         "last_active": "2026-09-05", "matched": [], "running_in": "%77", "pane_id": "%77"},
        {"session_id": "ide", "tool": "claude", "title": "tmuxrc live mode",
         "last_active": "2026-09-05", "matched": [], "running_elsewhere": True},
        {"session_id": "cx", "tool": "codex", "title": "tmuxrc live mode",
         "last_active": "2026-09-05", "matched": []},
    ]}]}
    monkeypatch.setattr(agent_history, "resolve", lambda q: None)
    assert _call("find_sessions", {"query": "x"})[1]["status"] == "error"
    assert _call("find_sessions", {"query": " "})[1]["status"] == "rejected"


def test_tools_offered_only_with_agent_history(monkeypatch):
    def offered():
        names = {t["name"] for t in L.live_providers.tools()}
        # A call to a tool that wasn't offered is refused, not run.
        refused = _call("find_sessions", {"query": "x"})[1]["status"] == "rejected"
        assert refused == ("find_sessions" not in names)
        return names
    monkeypatch.setattr(agent_history, "resolve", lambda q: [])
    assert {"find_sessions", "resume_session"} <= offered()
    monkeypatch.setenv("TMUXRC_TARGET", "%3")  # single-pane mode can't address new windows
    assert offered() == {"type_in_pane", "press_key", "send_image_to_pane", "open_pane",
                         "snooze_pane", "read_pane"}
    monkeypatch.delenv("TMUXRC_TARGET")
    monkeypatch.setattr(agent_history, "binary", lambda: None)
    assert offered() == {"type_in_pane", "press_key", "send_image_to_pane", "open_pane",
                         "snooze_pane", "read_pane"}


def test_client_runs_the_binary_with_a_literal_query(monkeypatch, tmp_path):
    # A stand-in agent-history that echoes its argv, to pin what the daemon passes.
    fake = tmp_path / "agent-history"
    fake.write_text('#!/bin/sh\nprintf \'{"projects":[{"argv":"%s"}]}\' "$*"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("TMUXRC_AGENT_HISTORY", str(fake))
    [p] = agent_history.resolve("-all live mode")
    assert p["argv"].endswith("-- -all live mode")  # never read as a flag
    assert "-harness" not in p["argv"]  # every harness Live can resume is searched
    assert {"codex", "agy"} <= agent_history.RESUMABLE

    fake.write_text("#!/bin/sh\nexit 1\n")
    assert agent_history.get("x") is None
    assert agent_history.get_many(["x"]) == {}  # 1: only an unknown id
    fake.write_text("#!/bin/sh\necho usage >&2\nexit 2\n")
    assert agent_history.get_many(["x", "y"]) is None  # an outdated binary's usage error
    # An inherited account override must not narrow the liveness scan to one account.
    fake.write_text('#!/bin/sh\nprintf \'{"session_id":"x","cfg":"%s"}\\n\' '
                    '"${CLAUDE_CONFIG_DIR-unset}"\n')
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/home/dev/.claude-work")
    assert agent_history.get_many(["x"]) == {"x": {"session_id": "x", "cfg": "unset"}}
    # ...but one outside the default scan (~/.claude, ~/.claude-*) is scanned too, and a
    # writer running there is running.
    fake.write_text('#!/bin/sh\n'
                    'if [ -n "$CLAUDE_CONFIG_DIR" ]; then r=\',"running":{"pid":7}\'; fi\n'
                    'printf \'{"session_id":"x"%s}\\n\' "$r"\n')
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "work"))
    assert agent_history.get_many(["x"]) == {"x": {"session_id": "x", "running": {"pid": 7}}}
    # A writer the extra scan could not check, or failed on, is not a confirmed exit.
    quiet = {"session_id": "x", "running_unknown": True}
    fake.write_text('#!/bin/sh\n'
                    'if [ -n "$CLAUDE_CONFIG_DIR" ]; then r=\',"running_unknown":true\'; fi\n'
                    'printf \'{"session_id":"x"%s}\\n\' "$r"\n')
    assert agent_history.get_many(["x"]) == {"x": quiet}
    fake.write_text('#!/bin/sh\n[ -n "$CLAUDE_CONFIG_DIR" ] && exit 2\n'
                    'printf \'{"session_id":"x"}\\n\'\n')
    assert agent_history.get_many(["x"]) == {"x": quiet}
    # An account only the writer's pane chose, the daemon having none, is scanned too.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    src = tmp_path / "solo" / "projects" / "p" / "x.jsonl"
    fake.write_text('#!/bin/sh\n'
                    f'[ "$CLAUDE_CONFIG_DIR" = "{tmp_path / "solo"}" ] && r=\',"running":1\'\n'
                    'printf \'{"session_id":"x","harness":"claude","source":"%s"%s}\\n\' '
                    f'"{src}" "$r"\n')
    assert agent_history.get_many(["x"])["x"]["running"] == 1
    monkeypatch.setenv("TMUXRC_AGENT_HISTORY", str(tmp_path / "missing"))
    assert agent_history.binary() is None and agent_history.resolve("q") is None


def test_new_window_passes_argv_without_a_shell(monkeypatch):
    calls = []
    monkeypatch.setattr(tmux, "_run", lambda args: calls.append(args) or "%7\n")
    assert tmux.new_window("work", "n", ["claude", "--resume", "a b;c"], "/repo") == "%7"
    assert calls[-1][-6:] == ["-n", "n", "--", "claude", "--resume", "a b;c"]
    assert calls[-1][calls[-1].index("-c") + 1] == "/repo"
    tmux.new_window("work", "n", "codex --yolo")  # a configured launcher: shell string
    assert calls[-1][-2:] == ["--", "codex --yolo"]
    assert calls[-1][calls[-1].index("-c") + 1] == "#{session_path}"



@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_new_window_argv_reaches_the_program_unparsed(tmp_path, monkeypatch):
    # tmux execs a multi-argument command directly (no shell), which is what makes the
    # argv form safe for index data. Pinned against a real, private tmux server.
    socket = str(tmp_path / "tmux.sock")
    real = subprocess.run

    def private(argv, *a, **k):
        if argv and os.path.basename(argv[0]) == "tmux":
            argv = [argv[0], "-S", socket, *argv[1:]]
        return real(argv, *a, **k)
    monkeypatch.setattr(tmux.subprocess, "run", private)
    out, marker = tmp_path / "argv", tmp_path / "PWNED"
    real(["tmux", "-S", socket, "new-session", "-d", "-s", "t"], check=True)
    try:
        tmux.new_window("t", "n", ["sh", "-c", 'printf "%s|" "$@" > "$0"', str(out),
                                   f"a b;touch {marker}", "$(x)"], str(tmp_path))
        for _ in range(50):
            if out.exists() and out.read_text():
                break
            subprocess.run(["sleep", "0.05"], check=True)
        assert out.read_text() == f"a b;touch {marker}|$(x)|"
        assert not marker.exists()
    finally:
        real(["tmux", "-S", socket, "kill-server"], check=False)


def test_resume_card_says_which_session_past_its_title(history, monkeypatch):
    """Titles repeat across sessions, so the consent card also carries the tool, the
    directory under ~, the full last-active stamp and a short id."""
    sessions, _ = history
    sessions["live-1"] = {**LIVE, "cwd": os.path.expanduser("~/src/repo")}
    meter = L._Meter("s1", "tester", L.live_providers._DEFAULT[0], text=True)

    class Cancel(_WS):
        async def send_json(self, obj):
            await super().send_json(obj)
            if obj["type"] == "propose":
                meter.approvals[obj["id"]].set_result(False)

    monkeypatch.setattr(L.telemetry, "audit", lambda *a, **k: None)
    ws = Cancel()
    _run(L._handle_tool_call(ws, _Session(), _FC(name="resume_session",
                                                 args={"session_id": "live-1"}), _Watcher(), meter))
    assert ws.sent[0]["text"] == "Resume tmuxrc live mode"
    assert ws.sent[0]["session"] == {"tool": "claude", "cwd": "~/src/repo",
                                     "last_active": "2026-09-05T15:29:22Z", "id": "live-1"}


def test_codex_thread_is_found_by_its_name_in_the_pane_title(tmp_path, monkeypatch):
    # Without session-id on the status bar, Codex titles the pane "<thread name> | <project>":
    # the name counts while it is the only thread in Codex's index with it, in one pane on
    # that index's CODEX_HOME (another home's thread can have the name too).
    (tmp_path / "session_index.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
        {"id": "t1", "thread_name": "Draft the plan"},
        {"id": "t1", "thread_name": "Pick an export format"},  # renamed: the last line wins
        {"id": "t2", "thread_name": "Draft the plan"},
        {"id": "t3", "thread_name": "Fix the build"},
        {"id": "t4", "thread_name": "Fix the build"})))
    monkeypatch.setattr(L.plan_usage, "pane_env", lambda pid, _tool: {
        "CODEX_HOME": "/another/codex-home" if pid == "pid-9" else f"{tmp_path}/"})
    w = SimpleNamespace(snapshots={}, pane_birth=lambda p: f"pid-{p[1:]}", digest=lambda: [
        {"pane_id": "%9", "tool": "codex", "title": "Pick an export format | other"},
        {"pane_id": "%4", "tool": "codex",  # after Codex's state, while it needs you
         "title": "[ ! ] Action Required | Pick an export format | proj"},
        {"pane_id": "%5", "tool": "codex", "title": "Fix the build | proj"},
        {"pane_id": "%6", "tool": "codex", "title": "Draft the plan | proj"},
        {"pane_id": "%7", "tool": "claude", "title": "Draft the plan | proj"}])

    def pane(sid, source=f"{tmp_path}/sessions/2026/01/02/rollout-x.jsonl"):
        return L.running_pane({"session_id": sid, "harness": "codex", "source": source,
                               "running": {"harness": "codex"}}, w)
    assert pane("t1") == "%4"
    assert pane("t2") == "%6"  # its old name is t1's no more
    assert pane("t3") is None  # two threads share the name
    assert pane("t1", "/elsewhere/rollout-x.jsonl") is None  # no index found
    # A pane the user named shows the name on its status bar, at thread-title's place in
    # the configured order: never another segment (a branch can share it), and never on a
    # bar showing another thread's id.
    (tmp_path / "config.toml").write_text(
        '[tui]\nstatus_line = ["model-with-reasoning", "current-dir", "thread-title"]\n')
    w.digest = lambda: [{"pane_id": "%4", "tool": "codex", "title": "my pane"}]

    def bar(*segments):
        w.snapshots = {"%4": [{"id": "s", "ts": 1.0,
                               "text": "output\n\n› \n\n  " + " · ".join(segments)}]}
    bar("gpt-6 medium", "/repo", "Pick an export format")
    assert pane("t1") == "%4"
    bar("gpt-6 medium", "Pick an export format", "Something else")
    assert pane("t1") is None
    (tmp_path / "config.toml").write_text('[tui]\nstatus_line = ["model-with-reasoning", '
                                          '"session-id", "thread-title"]\n')
    bar("gpt-6 medium", "0000aaaa-0000-7000-8000-000000000009", "Pick an export format")
    assert pane("t1") is None


def test_a_codex_status_bar_counts_only_on_the_rollouts_account(monkeypatch):
    # Move leaves a copy of a thread, same id, in another CODEX_HOME: a pane showing that id
    # on the other account is the copy, not the entry's session.
    sid = "0000aaaa-0000-7000-8000-000000000001"
    monkeypatch.setattr(L.plan_usage, "pane_env", lambda pid, _tool: {
        "CODEX_HOME": "/x/.codex-b" if pid == "pid-2" else "/x/.codex-a"})
    w = SimpleNamespace(pane_birth=lambda p: f"pid-{p[1:]}", snapshots={
        p: [{"id": "s", "ts": 1.0, "text": f"output\n\n› \n\n  {sid} · gpt-6 medium · /repo"}]
        for p in ("%1", "%2")})
    w.digest = lambda: [{"pane_id": "%1", "tool": "codex"}]

    def pane(home, account=None, **running):
        return L.running_pane({"session_id": sid, "harness": "codex", **running,
                               "source": f"{home}/sessions/2026/01/02/rollout-x.jsonl"}, w, account)
    monkeypatch.setattr(L.accounts, "codex_homes", lambda: ["/x/.codex-a", "/x/.codex-b"])
    assert pane("/x/.codex-a") == "%1"
    assert pane("/x/.codex-b") is None  # only account a's pane shows it
    # Running, and no account asked for: the thread is meant, and that pane is where it is.
    assert pane("/x/.codex-b", running={"pid": 5}) == "%1"
    assert pane("/x/.codex-b", "/x/.codex-b", running={"pid": 5}) is None
    w.digest = lambda: [{"pane_id": p, "tool": "codex"} for p in ("%1", "%2")]
    assert pane("/x/.codex-b") == "%2"  # not ambiguous: %1 is account a's copy


def test_a_copied_codex_session_resumes_on_the_account_asked_for(history, monkeypatch):
    # After Move the index names one copy's rollout, here account b's, whichever is asked for:
    # going on with account a's must reach its own pane, never b's, which shows the same id.
    sessions, opened = history
    sid = "0000aaaa-0000-7000-8000-000000000001"
    sessions[sid] = {**LIVE, "harness": "codex", "session_id": sid, "running": {"pid": 5},
                     "resume_argv": ["codex", "resume", sid],
                     "source": "/x/.codex-b/sessions/2026/01/02/rollout-x.jsonl"}
    monkeypatch.setattr(L.plan_usage, "pane_env", lambda pid, _tool: {
        "CODEX_HOME": "/x/.codex-b" if pid in ("pid-2", "2") else "/x/.codex-a"})
    w = _Watcher()
    w.pane_birth = lambda p: f"pid-{p[1:]}"
    w.snapshots = {p: [{"id": "s", "ts": 1.0,
                        "text": f"output\n\n› \n\n  {sid} · gpt-6 medium · /repo"}]
                   for p in ("%1", "%2")}

    def resume(account, *shown):
        w.digest = lambda: [{"pane_id": p, "tool": "codex"} for p in shown]
        return _run(L.resume(sid, w, {}, account=account)).get("pane_id")
    assert resume("/x/.codex-a", "%1", "%2") == "%1"
    assert resume("/x/.codex-a", "%1") == "%1"  # only account a's is open
    assert resume("/x/.codex-a", "%2") is None  # only the copy is
    assert resume("/x/.codex-b", "%1", "%2") == "%2"
    assert resume(None, "%1", "%2") == "%2"  # none asked for: the indexed copy's
    monkeypatch.setattr(L.accounts, "codex_homes", lambda: ["/x/.codex-a", "/x/.codex-b"])
    assert resume(None, "%1") == "%1"  # open only in the other account: there, not twice
    # agent-history pairs the only client with the id to the held thread, b's here too.
    sessions[sid]["running"] = {"pid": 2, "tmux_pane": "%2"}
    monkeypatch.setattr(tmux, "running_pane", lambda running, _birth: running["tmux_pane"])
    assert resume("/x/.codex-a", "%2") is None
    assert resume("/x/.codex-a", "%1", "%2") == "%1"
    assert resume("/x/.codex-b", "%2") == "%2"
    # So one on another account than the indexed copy's counts only while it shows the thread:
    # its client may have gone on to another since.
    sessions[sid]["source"] = "/x/.codex-a/sessions/2026/01/02/rollout-x.jsonl"
    assert resume(None, "%2") == "%2"
    w.snapshots["%2"][0]["text"] = w.snapshots["%2"][0]["text"].replace(sid, sid[:-1] + "9")
    assert resume(None, "%2") is None
    assert opened == []


def test_a_codex_pane_counts_through_a_linked_account_folder(tmp_path, monkeypatch):
    sid = "0000aaaa-0000-7000-8000-000000000001"
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    monkeypatch.setattr(L.plan_usage, "pane_env", lambda *_: {"CODEX_HOME": f"{tmp_path}/real"})
    w = SimpleNamespace(
        pane_birth=lambda _: "1", digest=lambda: [{"pane_id": "%1", "tool": "codex"}],
        snapshots={"%1": [{"id": "s", "ts": 1.0,
                           "text": f"output\n\n› \n\n  {sid} · gpt-6 medium · /repo"}]})
    entry = {"session_id": sid, "harness": "codex", "running": {"pid": 5}}
    assert L.running_pane(entry, w, f"{tmp_path}/link") == "%1"
    assert L.running_pane(entry, w, f"{tmp_path}/other") is None


def test_one_look_reads_each_codex_panes_home_once(monkeypatch):
    # The gallery looks for every running Codex session's pane, each asking every Codex pane
    # its home: within one look (one `homes`) a pane's environment is read once, and the next
    # look reads it afresh, as a Codex started again there may be on another account.
    reads, env = [], {"pid-4": "/x/a", "pid-5": "/x/b"}
    monkeypatch.setattr(L.plan_usage, "pane_env",
                        lambda pid, _tool: reads.append(pid) or {"CODEX_HOME": env[pid]})
    w = SimpleNamespace(pane_birth=lambda p: f"pid-{p[1:]}", snapshots={
        p: [{"id": "s", "ts": 1.0, "text": f"output\n\n› \n\n  {sid} · gpt-6 medium · /repo"}]
        for p, sid in (("%4", "t1"), ("%5", "t2"))},
        digest=lambda: [{"pane_id": p, "tool": "codex"} for p in ("%4", "%5")])

    def look(**homes):
        return [L.running_pane({"session_id": sid, "harness": "codex", "running": {},
                                "source": "/x/a/sessions/2026/01/02/rollout-x.jsonl"}, w, **homes)
                for sid in ("t1", "t2")]
    assert look(homes={}) == ["%4", None]  # t2's pane is on another account
    assert sorted(reads) == ["pid-4", "pid-5"]
    env["pid-5"] = "/x/a"  # Codex started again in %5, on account a
    assert look(homes={}) == ["%4", "%5"]
    assert look() == ["%4", "%5"]  # no look shared: each session reads every pane
    assert len(reads) == 2 + 2 + 4


def test_a_codex_session_is_asked_after_in_the_account_it_is_in(monkeypatch):
    asked = []

    def run(*_args, env=None):
        asked.append((env or {}).get("CODEX_HOME"))
        return {"harness": "codex", "session_id": "t1", "running": bool(env),
                "source": "/x/.codex-b/sessions/2026/01/02/rollout-t1.jsonl"}
    monkeypatch.setattr(agent_history, "_run", run)
    assert agent_history.get("t1")["running"] is True
    assert asked == [None, "/x/.codex-b"]
