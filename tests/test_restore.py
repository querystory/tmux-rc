"""Reboot restore's recorder and offer (docs/design/reboot-restore.md, "The first PR").

Runs a REAL tmux on private sockets (TMUXRC_TMUX_SOCKET), never the developer's server.
Cleanup closes the exact panes each test made on its own socket; no kill-server."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

import pytest

import openbus.restore as R
import openbus.tmux as T
from openbus.history import History

pytestmark = pytest.mark.skipif(not shutil.which("tmux"), reason="tmux is not installed")


@pytest.fixture
def server(monkeypatch, tmp_path):
    made = []
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(R.agent_history, "live", lambda: {"sessions": {}, "unknown": []})
    monkeypatch.setattr(R.agent_history, "reconcile", lambda: None)

    def start():
        name = f"restore-test-{uuid.uuid4().hex[:8]}"
        made.append(name)
        monkeypatch.setenv("TMUXRC_TMUX_SOCKET", name)
        return name

    yield start
    for name in made:
        panes = subprocess.run(["tmux", "-L", name, "list-panes", "-a", "-F", "#{pane_id}"],
                               capture_output=True, text=True, check=False).stdout.split()
        for pane in panes:
            subprocess.run(["tmux", "-L", name, "kill-pane", "-t", pane], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def tmux(*args):
    return T._run(list(args)).strip()


def stop():
    """End the current test server the way a crash would leave it: gone, process and all
    (it stops answering a moment before it exits, and restore judges the process)."""
    server = R.identity()
    for pane in tmux("list-panes", "-a", "-F", "#{pane_id}").split():
        subprocess.run(["tmux", "-L", os.environ["TMUXRC_TMUX_SOCKET"], "kill-pane", "-t", pane],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 5
    while R.alive(server):
        assert time.time() < deadline, "the test's tmux server never exited, or nothing reaped it"
        time.sleep(0.05)


def rows(history):
    with history.connect() as db:
        return db.execute("SELECT server, last_seen, payload FROM layout_snapshots").fetchall()


def test_snapshot_reproduces_the_layout(server, tmp_path):
    server()
    tmux("new-session", "-d", "-s", "work", "-c", str(tmp_path), "-x", "120", "-y", "40")
    tmux("split-window", "-t", "work:0", "-c", "/")
    tmux("new-window", "-d", "-t", "work:4", "-c", str(tmp_path))
    tmux("rename-window", "-t", "work:4", "notes")
    tmux("resize-pane", "-Z", "-t", "work:0.1")
    recorder = R.Recorder(History(tmp_path / "h.db"))
    recorder.tick([{"pane_id": tmux("display-message", "-p", "-t", "work:4", "#{pane_id}"),
                    "tool": "claude", "agent_title": "Fix the flaky test", "cost": "$1.20"}])
    (server_id, _, payload), = rows(recorder.history)
    snap = json.loads(payload)
    assert server_id == R.identity()
    (session,) = snap["sessions"]
    assert session["name"] == "work" and session["path"] == str(tmp_path)
    assert [(w["index"], w["current"]) for w in session["windows"]] == [(0, True), (4, False)]
    first, notes = (snap["windows"][w["id"]] for w in session["windows"])
    assert [p["cwd"] for p in first["panes"]] == [str(tmp_path), "/"]
    assert first["zoomed"] and not first["manual"] and first["layout"].count(",") > 4
    assert notes["name"] == "notes" and notes["manual"]
    assert notes["panes"][0]["title"] == "Fix the flaky test"
    assert notes["panes"][0]["cost"] == "$1.20"


def test_unchanged_fleet_rewrites_only_the_stamp(server, tmp_path):
    server()
    tmux("new-session", "-d", "-s", "work", "-x", "120", "-y", "40")
    recorder = R.Recorder(History(tmp_path / "h.db"))
    recorder.tick([], now=1000)
    recorder.tick([], now=1030)  # inside the minute: nothing at all
    assert rows(recorder.history)[0][1] == 1000
    recorder.tick([], now=1060)
    (_, seen, before), = rows(recorder.history)
    assert seen == 1060
    tmux("split-window", "-t", "work:0")
    recorder.tick([], now=1120)
    assert rows(recorder.history)[0][2] != before


def test_a_server_replaced_mid_snapshot_writes_nothing(server, tmp_path, monkeypatch):
    server()
    tmux("new-session", "-d", "-s", "work")
    ids = iter(["boot:1:100", "boot:2:200"])  # the old server's, then its replacement's
    monkeypatch.setattr(R, "identity", lambda: next(ids))
    recorder = R.Recorder(History(tmp_path / "h.db"))
    recorder.tick([])
    assert rows(recorder.history) == []


def test_dead_server_is_offered_and_a_live_one_is_not(server, tmp_path, monkeypatch):
    history = History(tmp_path / "h.db")
    server()
    tmux("new-session", "-d", "-s", "old", "-c", str(tmp_path))
    R.Recorder(history).tick([], now=1000)
    assert R.candidate(history) is None  # still running: a daemon restart offers nothing
    stop()
    server()  # the replacement, which writes a newer row of its own
    tmux("new-session", "-d", "-s", "fresh")
    R.Recorder(history).tick([], now=2000)
    found = R.candidate(history)
    assert found["died_at"] == 1000 and found["sessions"][0]["name"] == "old"
    assert R.consume(history, found["server"], "dismissed")
    assert not R.consume(history, found["server"], "restored")  # one tap wins
    assert R.candidate(history) is None  # and an older loss never surfaces in its place


def test_grouped_and_linked_windows_are_recorded_once(server, tmp_path):
    server()
    tmux("new-session", "-d", "-s", "a")
    tmux("new-window", "-d", "-t", "a:3")
    tmux("new-session", "-d", "-s", "b", "-t", "a")  # grouped: shares a's windows
    tmux("new-session", "-d", "-s", "c")
    tmux("link-window", "-s", "a:3", "-t", "c:7")  # linked, no group
    recorder = R.Recorder(History(tmp_path / "h.db"))
    recorder.tick([])
    snap = json.loads(rows(recorder.history)[0][2])
    sessions = {s["name"]: s for s in snap["sessions"]}
    assert sessions["b"]["group"] == "a" and not sessions["c"]["group"]
    shared = sessions["a"]["windows"][1]["id"]
    assert shared in {w["id"] for w in sessions["c"]["windows"]}
    assert sum(len(w["panes"]) for w in snap["windows"].values()) == 3  # each pane once


def test_binding_follows_the_foreground_agent(server, tmp_path, monkeypatch):
    codex = tmp_path / "codex"
    codex.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex))
    server()
    tmux("new-session", "-d", "-s", "work")
    pane = tmux("display-message", "-p", "-t", "work:0", "#{pane_id}")
    # A stopped agent in the background, the foreground one in front of it.
    tmux("send-keys", "-t", pane, "sleep 301 & sleep 302", "Enter")
    deadline = time.time() + 5
    while "sleep 302" not in subprocess.run(["pgrep", "-af", "sleep 30"], capture_output=True,
                                            text=True, check=False).stdout:
        assert time.time() < deadline
        time.sleep(0.05)

    def pid(args):
        return int(subprocess.run(["pgrep", "-f", args], capture_output=True, text=True,
                                  check=False).stdout.split()[0])

    sessions = {"behind": {"pid": pid("sleep 301"), "harness": "claude"},
                "front": {"pid": pid("sleep 302"), "harness": "codex"}}
    live = {"sessions": sessions, "unknown": []}
    monkeypatch.setattr(R.agent_history, "live", lambda: live)
    recorder = R.Recorder(History(tmp_path / "h.db"))
    pids = {pane: tmux("display-message", "-p", "-t", pane, "#{pane_pid}")}
    front = {"harness": "codex", "session_id": "front", "account": str(codex)}
    assert recorder._bindings(pids, {}, {}) == {pane: front}
    # agent-history can't tell now: the same foreground keeps its binding.
    live = {"sessions": {}, "unknown": ["codex"]}
    assert recorder._bindings(pids, {}, {}) == {pane: front}
    # It was resumed with "front" and has run /new since: its status bar names the thread
    # it is on now, which wins over its command line, but only at session-id's place: a
    # UUID-shaped branch on a bar that doesn't show the id is no thread.
    shown = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    bar = {pane: [{"text": f"› \n  gpt-5.5 high · ~/src/example-org/api · {shown}\n",
                   "ts": time.time()}]}
    (codex / "config.toml").write_text('[tui]\nstatus_line = ["model", "current-dir", '
                                       '"git-branch"]\n')
    assert recorder._bindings(pids, bar, {}) == {pane: front}
    (codex / "config.toml").write_text('[tui]\nstatus_line = ["model", "current-dir", '
                                       '"session-id"]\n')
    # A capture from before this client started may be a previous client's footer.
    assert recorder._bindings(pids, {pane: [{**bar[pane][0], "ts": 0}]}, {}) == {pane: front}
    assert recorder._bindings(pids, bar, {}) == {pane: {**front, "session_id": shown}}
    # The daemon lets "front" go, so nothing lists this client any more; its bar still
    # says which thread it shows.
    live = {"sessions": {}, "unknown": []}
    assert recorder._bindings(pids, bar, {}) == {pane: {**front, "session_id": shown}}
    # A menu hides the footer for a tick: unbound then, bound again once it is back.
    assert recorder._bindings(pids, {}, {}) == {}
    assert recorder._bindings(pids, bar, {}) == {pane: {**front, "session_id": shown}}
    # Two sessions in the foreground: unbound, footer or not.
    live = {"sessions": {"front": sessions["front"], "other": sessions["front"]}, "unknown": []}
    assert recorder._bindings(pids, bar, {}) == {}
    # Another client by the same pid (another start time) inherits nothing cached.
    live = {"sessions": {"front": sessions["front"]}, "unknown": []}
    assert recorder._bindings(pids, bar, {}) == {pane: {**front, "session_id": shown}}
    recorder._bound[pane] = (sessions["front"]["pid"], ["1"]), recorder._bound[pane][1]
    live = {"sessions": {}, "unknown": []}
    assert recorder._bindings(pids, bar, {}) == {}
    tmux("send-keys", "-t", pane, "C-c", "")


def test_a_fresh_codex_is_bound_by_what_its_screen_names(server, tmp_path, monkeypatch):
    # A plain `codex` names no thread: agent-history lists the thread the shared daemon
    # holds with no pid, so only the pane's title or status bar can say which it shows.
    codex = tmp_path / "codex"
    (tmp_path / "bin").mkdir()
    codex.mkdir()
    # A script, not a copy of sleep: a multicall coreutils (uutils) dispatches on its name.
    (tmp_path / "bin" / "codex").write_text("#!/bin/sh\nsleep 300\n")  # comm "codex"
    (tmp_path / "bin" / "codex").chmod(0o755)
    monkeypatch.setenv("CODEX_HOME", str(codex))

    def clients(n):  # this test's own, not any Codex the machine runs
        deadline = time.time() + 5
        while len(subprocess.run(["pgrep", "-f", f"{tmp_path}/bin/codex"], capture_output=True,
                                 text=True, check=False).stdout.split()) != n:
            assert time.time() < deadline
            time.sleep(0.05)

    server()
    tmux("new-session", "-d", "-s", "work")
    tmux("new-window", "-d", "-t", "work:1")
    one, two = (tmux("display-message", "-p", "-t", f"work:{w}", "#{pane_id}") for w in (0, 1))
    for pane, secs in ((one, 303), (two, 304)):
        tmux("send-keys", "-t", pane, f"{tmp_path}/bin/codex {secs}", "Enter")
    clients(2)
    thread, closed = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "1b2c3d4e-5f6a-4b7c-8d9e-0f1a2b3c4d5e"
    (codex / "session_index.jsonl").write_text(
        json.dumps({"id": thread, "thread_name": "Fix the parser"}) + "\n"
        + json.dumps({"id": closed, "thread_name": "Old work"}) + "\n")
    # Its rollout, written since the clients started: on a first look at a pane, a title
    # proves only such a thread.
    (rollout := codex / "sessions" / "2026" / "01" / "02").mkdir(parents=True)
    rollout /= f"rollout-2026-01-02T03-04-05-{thread}.jsonl"
    rollout.touch()
    live = {"sessions": {thread: {"pid": 0, "harness": "codex"}}, "unknown": []}
    monkeypatch.setattr(R.agent_history, "live", lambda: live)
    recorder = R.Recorder(History(tmp_path / "h.db"))
    pids = {p: tmux("display-message", "-p", "-t", p, "#{pane_pid}") for p in (one, two)}
    bound = {"harness": "codex", "session_id": thread, "account": str(codex)}
    assert recorder._bindings(pids, {}, {one: "Fix the parser | api"}) == {one: bound}
    # A closed thread isn't bound, though its name is in the index.
    assert recorder._bindings(pids, {}, {one: "Old work | api"}) == {}
    # Two panes naming one thread: neither, nor, while liveness is unknown, a pane that
    # named it alone before. Unknown liveness binds no pane afresh, yet a second pane
    # naming the thread still unbinds the one bound.
    title = {one: "Fix the parser | api"}
    both = {**title, two: "Fix the parser | api"}
    unknown, known = {"sessions": {}, "unknown": ["codex"]}, {**live}
    for ticks in (((known, title, {one: bound}), (known, both, {}), (unknown, {}, {}),
                   (unknown, title, {})),
                  ((known, title, {one: bound}), (unknown, both, {})),
                  # Nor does it carry a pane's old thread past a switch to another.
                  ((known, title, {one: bound}), (unknown, {one: "Old work | api"}, {})),
                  # A thread seen closed is let go, and stays gone while liveness is unknown.
                  ((known, title, {one: bound}), ({"sessions": {}, "unknown": []}, title, {}),
                   (unknown, {}, {}))):
        for state, titles, bindings in ticks:
            live.update(state)
            assert recorder._bindings(pids, {}, titles) == bindings
    # A new client in the pane is no proof of the old one's thread, nor is the title it
    # inherits from it.
    live.update(known)
    assert recorder._bindings(pids, {}, title) == {one: bound}
    tmux("send-keys", "-t", one, "C-c", "")
    clients(1)
    tmux("send-keys", "-t", one, f"{tmp_path}/bin/codex", "Enter")
    clients(2)
    rollout.touch()  # another client, elsewhere, writing the thread proves nothing here
    for state in (unknown, known):
        live.update(state)
        assert recorder._bindings(pids, {}, title) == {}
    assert recorder._bindings(pids, {}, {one: "Fix the parser | web"}) == {one: bound}
    # A closed thread sharing the live one's name: the name says neither.
    index = (codex / "session_index.jsonl").read_text()
    (codex / "session_index.jsonl").write_text(index + json.dumps(
        {"id": closed, "thread_name": "Fix the parser"}) + "\n")
    assert recorder._bindings(pids, {}, {one: "Fix the parser | api"}) == {}
    (codex / "session_index.jsonl").write_text(index)
    # The status bar's id, where the account configures session-id; a capture from before
    # the client started doesn't count.
    (codex / "config.toml").write_text('[tui]\nstatus_line = ["model", "current-dir", '
                                       '"session-id"]\n')
    bar = [{"text": f"› \n  gpt-5.5 high · ~/src/example-org/api · {thread}\n", "ts": time.time()}]
    assert recorder._bindings(pids, {two: bar}, {}) == {two: bound}
    # Another pane showing the same id unbinds both, whatever was bound before.
    assert recorder._bindings(pids, {one: bar, two: bar}, {}) == {}
    assert recorder._bindings(pids, {two: bar}, {}) == {two: bound}
    # Liveness unknown for a tick: what the screen bound stands, footer shown or not.
    live.update(sessions={}, unknown=["codex"])
    assert recorder._bindings(pids, {two: bar}, {}) == {two: bound}
    assert recorder._bindings(pids, {}, {}) == {two: bound}
    live.update(sessions={thread: {"pid": 0, "harness": "codex"}}, unknown=[])
    assert recorder._bindings(pids, {two: [{**bar[0], "ts": 0}]}, {}) == {}
    # A shell showing the same title is no Codex client.
    tmux("send-keys", "-t", two, "C-c", "")
    clients(1)
    assert recorder._bindings(pids, {two: bar}, {two: "Fix the parser | api"}) == {}
    # Nor is Codex's sign-in or its app-server daemon, which show no thread.
    for sub in ("login", "app-server"):
        tmux("send-keys", "-t", two, f"{tmp_path}/bin/codex {sub}", "Enter")
        clients(2)
        assert recorder._bindings(pids, {}, {two: f"Fix the parser | {sub}"}) == {}
        tmux("send-keys", "-t", two, "C-c", "")
        clients(1)
    tmux("send-keys", "-t", one, "C-c", "")


def test_a_reused_pid_is_a_dead_server(server):
    server()
    tmux("new-session", "-d", "-s", "work")
    live = R.identity()
    assert R.alive(live)
    boot, pid, _start = live.rsplit(":", 2)
    assert not R.alive(f"{boot}:{pid}:1")  # same pid, another process's start time
    assert not R.alive(f"otherboot:{pid}:{_start}")


def test_defaults_follow_the_transcript_and_say_why_not(tmp_path, monkeypatch):
    died = 1_000_000.0
    entries = {"recent": {"last_active": "1970-01-12T13:40:00+00:00", "cwd": str(tmp_path)},
               "stale": {"last_active": "1970-01-01T00:00:00+00:00"},
               "live": {"running": {"pid": 1}}, "gone": {"source_missing": True}}

    def judge(**pane):
        return R._judge({"cwd": str(tmp_path), **pane}, died, entries)

    # The screen clock says stale; the transcript says recent, and wins.
    assert judge(binding={"session_id": "recent"}, last_activity=0) == (True, None)
    # The screen clock says recent; the transcript says four days idle, and wins.
    assert judge(binding={"session_id": "stale"}, last_activity=died) == (False, None)
    assert judge(binding={"session_id": "stale"}, activity="waiting") == (True, None)
    assert judge(binding={"session_id": "live"}) == (False, "it's already running")
    assert judge(binding={"session_id": "gone"}) == (False, "its conversation is gone")
    # Without agent-history nothing can be resumed, so a bound pane is blocked, not called gone.
    assert R._judge({"cwd": str(tmp_path), "binding": {"session_id": "gone"},
                     "last_activity": died}, died, None) == (
        False, "agent-history isn't answering; rebuild it with make install-units")
    assert judge(cwd="/no/such/dir") == (False, "its directory is gone")
    # The transcript's directory, where the harness will look, is the one that must exist.
    entries["moved"] = {"cwd": "/no/such/dir"}
    assert judge(binding={"session_id": "moved"}) == (False, "its directory is gone")
    assert judge(command="bash", last_activity=died) == (False, None)
    assert judge(command="vim", last_activity=died - 60) == (True, None)


def _shape(snapshot):
    """What a restore must reproduce, minus the ids a new server assigns afresh."""
    windows = snapshot["windows"]
    return sorted((s["name"], s["group"] == "", w["index"], w["current"], windows[w["id"]]["name"],
                   windows[w["id"]]["manual"], windows[w["id"]]["zoomed"],
                   windows[w["id"]]["layout"].split(",", 1)[1],
                   tuple(p["cwd"] for p in windows[w["id"]]["panes"]))
                  for s in snapshot["sessions"] for w in s["windows"])


def _until_exec():
    """Until it execs, a new pane's process is a copy of the tmux server: its name, its
    environment and its working directory. tmux names the window after it a moment later."""
    pids = tmux("list-panes", "-a", "-F", "#{pane_pid}").split()
    deadline = time.time() + 5
    while {"tmux", "tmux: server"} & set((
            tmux("list-windows", "-a", "-F", "#{window_name}") + "\n" + subprocess.run(
                ["ps", "-o", "comm=", "-p", ",".join(pids)],
                capture_output=True, text=True, check=True).stdout).splitlines()):
        assert time.time() < deadline
        time.sleep(0.05)


def test_build_reproduces_a_dead_servers_layout(server, tmp_path, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)  # no systemd scope in tests
    history = History(tmp_path / "h.db")
    server()
    tmux("new-session", "-d", "-s", "work", "-c", str(tmp_path), "-x", "160", "-y", "48")
    tmux("split-window", "-h", "-t", "work:0", "-c", "/")
    tmux("new-window", "-d", "-t", "work:3", "-c", "/tmp")
    tmux("rename-window", "-t", "work:3", "notes")
    tmux("split-window", "-t", "work:3", "-c", "/")
    tmux("resize-pane", "-Z", "-t", "work:3.1")
    tmux("new-session", "-d", "-s", "peer", "-t", "work")  # a grouped member
    _until_exec()
    R.Recorder(history).tick([], now=1000)
    before = json.loads(rows(history)[0][2])
    stop()
    server()  # no server at all now: build must start one
    found = R.candidate(history)
    chosen = {(wid, p["index"]) for wid, w in found["windows"].items() for p in w["panes"]}
    built = R.build(found, chosen)
    assert len(built) == 4
    _until_exec()
    R.Recorder(history).tick([], now=2000)
    after = json.loads(next(r[2] for r in rows(history) if r[1] == 2000))
    assert _shape(after) == _shape(before)


def test_build_never_merges_into_a_live_session_and_leaves_out_what_wasnt_chosen(
        server, tmp_path, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    history = History(tmp_path / "h.db")
    server()
    tmux("new-session", "-d", "-s", "work", "-c", str(tmp_path))
    tmux("new-window", "-d", "-t", "work:1", "-c", "/")
    # tmux 3.6 (Ubuntu 26.04) chdirs the pane only after its systemd scope setup (tmux
    # issue 4719, fixed in 3.7): recorded before that, the window's path is the server's.
    deadline = time.time() + 5
    while tmux("display-message", "-p", "-t", "work:1", "#{pane_current_path}") != "/":
        assert time.time() < deadline
        time.sleep(0.05)
    R.Recorder(history).tick([], now=1000)
    stop()
    server()
    tmux("new-session", "-d", "-s", "work")  # a login script's session, by the same name
    found = R.candidate(history)
    first = next(w for w in found["sessions"][0]["windows"] if w["index"] == 1)
    R.build(found, {(first["id"], 0)})
    names = set(tmux("list-sessions", "-F", "#{session_name}").split())
    assert names == {"work", "work-restored"}
    assert tmux("list-windows", "-t", "work-restored", "-F", "#{window_index}") == "1"
    assert tmux("display-message", "-p", "-t", "work-restored:1", "#{pane_start_path}") == "/"


def test_launch_types_each_resume_and_skips_one_running_meanwhile(server, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(R, "READY", 1)
    server()
    tmux("new-session", "-d", "-s", "work")
    a = tmux("display-message", "-p", "-t", "work:0", "#{pane_id}")
    b = tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", a)
    entries = {"one": {"resume_argv": ["codex", "resume", "one"]},
               "two": {"resume_argv": ["codex", "resume", "two"], "running": {"pid": 1}}}
    monkeypatch.setattr(R.agent_history, "get", entries.get)
    audits = []
    watcher = type("W", (), {"states": [], "request_reparse": lambda self, pane: None})()
    built = [(a, {"binding": {"session_id": "one"}}), (b, {"binding": {"session_id": "two"}})]
    asyncio.run(R.launch(built, watcher, lambda *a: audits.append(a)))
    assert ("restore_resume", a, "one", "ok") in audits
    assert audits.count(("restore_resume", b, "two",
                         "skipped: running, unknown or not resumable")) == 1
    deadline = time.time() + 5
    while "codex resume one" not in tmux("capture-pane", "-p", "-t", a):
        assert time.time() < deadline
        time.sleep(0.05)
    assert "codex resume two" not in tmux("capture-pane", "-p", "-t", b)


def _post(monkeypatch, tmp_path, build, pane=(), **sent):
    """The restore endpoint over a one-pane offer (`pane`: more of its fields), `build`
    standing in for the layout; `sent`: more of the request."""
    from fastapi.testclient import TestClient

    import openbus.server as S
    found = {"server": "dead", "windows": {"@1": {"panes": [{"index": 0, "blocked": None,
                                                             **dict(pane)}]}}}
    spent = []
    monkeypatch.setitem(S.app.state._state, "history", History(tmp_path / "h.db"))
    monkeypatch.setattr(R, "offer", lambda _h: found)
    monkeypatch.setattr(R, "consume", lambda _h, _s, how: spent.append(how) or True)
    monkeypatch.setattr(R, "build", build)
    reply = TestClient(S.app).post("/api/restore", json={"server": "dead",
                                                          "panes": [["@1", 0], ["@9", 3]], **sent})
    return reply, spent


def test_restore_offers_again_only_when_tmux_built_nothing(server, tmp_path, monkeypatch):
    server()
    monkeypatch.setenv("TMUXRC_TARGET", "%1")  # single-pane mode would show none of it
    reply, spent = _post(monkeypatch, tmp_path, None)
    assert (reply.status_code, spent) == (409, [])
    monkeypatch.delenv("TMUXRC_TARGET")

    def refuse(_found, chosen):
        assert chosen == {("@1", 0)}  # a pane the offer doesn't hold is never built
        raise subprocess.CalledProcessError(1, "tmux")
    reply, spent = _post(monkeypatch, tmp_path, refuse)
    assert reply.status_code == 500
    assert spent == ["restored", None]

    def half(_found, _chosen):
        tmux("new-session", "-d", "-s", "work")
        raise subprocess.CalledProcessError(1, "tmux")
    reply, spent = _post(monkeypatch, tmp_path, half)
    assert reply.status_code == 500
    assert "work" in reply.json()["detail"]
    assert spent == ["restored"]  # a retry would build "work" again, as work-restored

    import openbus.server as S
    asks = []  # the ask before the build answers; the one after times out

    def ask():
        asks.append(1)
        if len(asks) > 1:
            raise subprocess.CalledProcessError(1, "tmux")
        return set()
    monkeypatch.setattr(S, "_session_names", ask)
    reply, spent = _post(monkeypatch, tmp_path, refuse)
    assert reply.status_code == 500
    assert spent == ["restored"]  # what it built can't be told: kept spent, not built twice


def test_another_account_resumes_only_the_one_the_card_named(server, tmp_path, monkeypatch):
    """The card was drawn while the pane's own account still had its conversation; by the
    tap it had moved on, so the pick named no account: refused, the snapshot unspent."""
    server()
    elsewhere = {"resume_from": "/x/.claude"}
    reply, spent = _post(monkeypatch, tmp_path, None, elsewhere)
    assert (reply.status_code, spent) == (409, [])
    reply, spent = _post(monkeypatch, tmp_path, None, elsewhere,
                         resume_from=[["@1", 0, "/x/.claude-b"]])
    assert (reply.status_code, spent) == (409, [])
    import openbus.server as S
    monkeypatch.setitem(S.app.state._state, "watcher", None)  # nothing to resume
    # Picked for the other account, but its own has it again: refused too.
    reply, spent = _post(monkeypatch, tmp_path, None, resume_from=[["@1", 0, "/x/.claude"]])
    assert (reply.status_code, spent) == (409, [])
    reply, spent = _post(monkeypatch, tmp_path, lambda *_: [], elsewhere,
                         resume_from=[["@1", 0, "/x/.claude"]])
    assert (reply.status_code, spent) == (200, ["restored"])


def test_build_gives_each_session_its_recorded_size(server, tmp_path, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    history = History(tmp_path / "h.db")
    server()
    tmux("new-session", "-d", "-s", "work", "-x", "178", "-y", "41")
    tmux("split-window", "-t", "work:0")
    tmux("split-window", "-t", "work:0")
    tmux("new-window", "-d", "-t", "work:1")
    R.Recorder(history).tick([], now=1000)
    stop()
    server()
    found = R.candidate(history)
    first, second = found["sessions"][0]["windows"]
    # Two of three panes: the saved layout can't apply, so tiled runs at the window's size.
    R.build(found, {(first["id"], 0), (first["id"], 1), (second["id"], 0)})
    sizes = tmux("list-windows", "-t", "work", "-F", "#{window_width}x#{window_height}")
    assert sizes.split() == ["178x41", "178x41"]


def _transcript(config, sid):
    """A one-record Claude transcript for `sid` under account dir `config`."""
    log = config / "projects" / "-src-garden" / f"{sid}.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"type":"user"}\n')


def test_recorder_keeps_each_agents_account_and_each_sessions_default(server, tmp_path,
                                                                       monkeypatch):
    server()
    personal = tmp_path / ".claude-personal"
    tmux("new-session", "-d", "-s", "work")
    tmux("set-environment", "-t", "work", "CODEX_HOME", str(tmp_path / ".codex-side"))
    tmux("set-environment", "-t", "work", "-r", "CLAUDE_CONFIG_DIR")
    pane = tmux("display-message", "-p", "-t", "work:0", "#{pane_id}")
    # Relative, as typed in its directory: the agent's cwd resolves it, not the daemon's.
    tmux("send-keys", "-t", pane, f"cd {tmp_path} && env CLAUDE_CONFIG_DIR=.claude-personal/ "
         "API_TOKEN=hunter2 sleep 304", "Enter")
    agent = _until("^sleep 304")
    monkeypatch.setattr(R.agent_history, "live", lambda: {
        "sessions": {"s1": {"pid": agent, "harness": "claude"}}, "unknown": []})
    recorder = R.Recorder(History(tmp_path / "h.db"))
    recorder.tick([])
    (_, _, payload), = rows(recorder.history)
    snap = json.loads(payload)
    assert snap["sessions"][0]["accounts"] == {"claude": None,
                                               "codex": str(tmp_path / ".codex-side")}
    (window,) = snap["windows"].values()
    assert window["panes"][0]["binding"] == {"harness": "claude", "session_id": "s1",
                                             "account": str(personal)}
    assert "hunter2" not in payload and "API_TOKEN" not in payload  # just the account dir
    tmux("send-keys", "-t", pane, "C-c", "")


def test_resume_is_pinned_to_the_recorded_account():
    entry = {"resume_argv": ["claude", "--resume", "s1"],
             "source": f"{Path.home()}/.claude/projects/-src/s1.jsonl"}  # the older copy
    personal = f"{Path.home()}/.claude-personal"
    assert R.accounts.resume_command(entry, personal) == [
        "env", f"CLAUDE_CONFIG_DIR={personal}", "claude", "--resume", "s1"]
    assert R.accounts.resume_command(entry, f"{Path.home()}/.claude") == [
        "env", "-u", "CLAUDE_CONFIG_DIR", "claude", "--resume", "s1"]
    assert R.accounts.resume_command({"resume_argv": ["codex", "resume", "s2"]},
                                     "/x/.codex-b")[:2] == ["env", "CODEX_HOME=/x/.codex-b"]
    rollout = "/x/.codex-b/sessions/2026/01/02/rollout-s2.jsonl"  # no account given: its own
    assert R.accounts.resume_command({"resume_argv": ["codex", "resume", "s2"],
                                      "source": rollout}) == [
        "env", "CODEX_HOME=/x/.codex-b", "codex", "resume", "s2"]
    assert R.accounts.resume_command({"resume_argv": ["omp", "--resume", "s3"]}, "/x") == [
        "omp", "--resume", "s3"]
    rollout = f"{Path.home()}/.codex-b/sessions/2026/09/01/rollout-2026-09-01T10-00-00-s2.jsonl"
    assert R.accounts.resume_command({"resume_argv": ["codex", "resume", "s2"],
                                      "source": rollout})[:2] == [
        "env", f"CODEX_HOME={Path.home()}/.codex-b"]  # unasked: the account it is in


def test_a_conversation_gone_from_its_account_is_never_resumed_elsewhere_unasked(
        tmp_path, monkeypatch):
    personal, work, side = (tmp_path / d for d in (".claude-personal", ".claude", ".claude-b"))
    _transcript(work, "s1")
    listed = [{"dir": str(d), "provider": "claude", "name": n, "tilde": str(d)}
              for d, n in ((personal, "Personal"), (work, "Work"), (side, "Side"))]
    monkeypatch.setattr(R.accounts, "profiles", lambda: listed)
    entries = {"s1": {"last_active": "1970-01-12T13:40:00+00:00", "cwd": str(tmp_path)}}
    pane = {"cwd": str(tmp_path), "activity": "waiting",
            "binding": {"harness": "claude", "session_id": "s1", "account": str(personal)}}
    # Only the work account has it: offered, unticked, naming where it would resume.
    assert R._judge(pane, 1_000_000.0, entries) == (False, None)
    assert pane["resume_from"] == str(work)
    assert pane["note"].startswith(
        f"its account dir {R.accounts.tilde(str(personal))} no longer has this conversation")
    assert "resume from Work" in pane["note"]
    # Two others have it: no guess.
    _transcript(side, "s1")
    pane = {**pane, "binding": dict(pane["binding"])}
    pane.pop("resume_from"), pane.pop("note")
    assert R._judge(pane, 1_000_000.0, entries)[1].endswith("several other accounts do")
    # The index names a deleted copy, but the recorded account's is there: still offered.
    _transcript(personal, "s1")
    stale = {"s1": {**entries["s1"], "source_missing": True}}
    assert R._judge({**pane, "binding": dict(pane["binding"])}, 1_000_000.0, stale) == (True, None)
    (personal / "projects" / "-src-garden" / "s1.jsonl").unlink()
    assert not R.accounts._has_record(personal / "gone.jsonl")  # unreadable: no record, no raise
    # Its account couldn't be read when recorded: blocked, never guessed.
    unknown = {**pane, "binding": {**pane["binding"], "account": None}}
    assert R._judge(unknown, 1_000_000.0, entries) == (False, "can't tell which account it ran on")
    # Its own account still has it: resumed there, as recorded.
    (personal / "projects" / "-src-garden" / "s1.jsonl").write_text('{"type":"user"}\n')
    assert R._judge({**pane}, 1_000_000.0, entries) == (True, None)


def _until(pid_of: str):
    deadline = time.time() + 5
    while not (found := subprocess.run(["pgrep", "-f", pid_of], capture_output=True, text=True,
                                       check=False).stdout.split()):
        assert time.time() < deadline
        time.sleep(0.05)
    return int(found[0])


def test_e2e_restored_agent_starts_on_its_recorded_account(server, tmp_path, monkeypatch):
    """Record, lose the server, rebuild, resume: on a private socket, with a stub `claude`
    that prints the config dir it was started with. The id also sits in the default dir
    (an older copy, which agent-history names), as after a Move."""
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.setattr(R, "READY", 1)
    bin_dir, personal = tmp_path / "bin", tmp_path / ".claude-personal"
    bin_dir.mkdir()
    stub = bin_dir / "claude"
    stub.write_text('#!/bin/sh\n'
                    'echo "resumed $2 on CLAUDE_CONFIG_DIR=${CLAUDE_CONFIG_DIR-unset}"\n')
    stub.chmod(0o755)
    _transcript(personal, "s1")
    # argv, not a shell string: a shell's startup files could put the real claude first.
    shell = f"env PATH={bin_dir}:/usr/bin:/bin bash --norc --noprofile"
    history = History(tmp_path / "h.db")
    server()
    tmux("new-session", "-d", "-s", "work", *shell.split())
    tmux("set-environment", "-t", "work", "CLAUDE_CONFIG_DIR", str(personal))
    tmux("set-environment", "-t", "work", "-r", "CODEX_HOME")
    pane = tmux("display-message", "-p", "-t", "work:0", "#{pane_id}")
    tmux("send-keys", "-t", pane, f"env CLAUDE_CONFIG_DIR={personal} sleep 305", "Enter")
    agent = _until("^sleep 305")
    monkeypatch.setattr(R.agent_history, "live", lambda: {
        "sessions": {"s1": {"pid": agent, "harness": "claude"}}, "unknown": []})
    R.Recorder(history).tick([], now=1000)
    stop()
    server()
    tmux("new-session", "-d", "-s", "keep", *shell.split())  # holds default-command
    tmux("set-option", "-g", "default-command", shell)
    found = R.candidate(history)
    built = R.build(found, {(w, p["index"]) for w, win in found["windows"].items()
                            for p in win["panes"]})
    assert {f"CLAUDE_CONFIG_DIR={personal}", "-CODEX_HOME"} <= set(
        tmux("show-environment", "-t", "work").split())  # the session's default, re-applied
    shell = tmux("display-message", "-p", "-t", built[0][0], "#{pane_pid}")
    _until_exec()
    environ = Path(f"/proc/{shell}/environ").read_text().split("\0")
    assert f"CLAUDE_CONFIG_DIR={personal}" in environ  # the seed's shell too, started after it
    assert not any(v.startswith("CODEX_HOME=") for v in environ)
    monkeypatch.setattr(R.agent_history, "get", {"s1": {
        "resume_argv": ["claude", "--resume", "s1"],
        "source": str(Path.home() / ".claude/projects/-src/s1.jsonl")}}.get)
    watcher = type("W", (), {"states": [], "request_reparse": lambda self, pane: None})()
    audits = []
    asyncio.run(R.launch(built, watcher, lambda *a: audits.append(a)))
    ((restored, _),) = built
    assert audits == [("restore_resume", restored, "s1", "ok")]
    deadline = time.time() + 5
    while f"resumed s1 on CLAUDE_CONFIG_DIR={personal}\n" not in tmux(
            "capture-pane", "-pJ", "-t", restored) + "\n":
        assert time.time() < deadline, tmux("capture-pane", "-pJ", "-t", restored)
        time.sleep(0.05)
    print(tmux("capture-pane", "-pJ", "-t", restored))  # evidence with -s
    # The index names a deleted copy, so agent-history gives no argv: the recorded
    # account's copy still resumes, the harness's own way.
    monkeypatch.setattr(R.agent_history, "get", {"s1": {"source_missing": True}}.get)
    audits.clear()
    asyncio.run(R.launch(built, watcher, lambda *a: audits.append(a)))
    assert audits == [("restore_resume", restored, "s1", "ok")]
    deadline = time.time() + 5
    while tmux("capture-pane", "-pJ", "-t", restored).count(
            f"resumed s1 on CLAUDE_CONFIG_DIR={personal}\n") < 2:
        assert time.time() < deadline, tmux("capture-pane", "-pJ", "-t", restored)
        time.sleep(0.05)
    # Gone from that account since: skipped, never resumed on whatever holds the id.
    (personal / "projects" / "-src-garden" / "s1.jsonl").unlink()
    audits.clear()
    asyncio.run(R.launch(built, watcher, lambda *a: audits.append(a)))
    assert audits == [("restore_resume", restored, "s1", "skipped: its account dir lacks it")]


def test_ready_waits_out_an_external_wait_and_ends_when_the_agent_leaves(monkeypatch):
    # Waiting on something external is busy, not the prompt; an agent that has left ends the
    # wait at once.
    slept = []

    async def sleep(_s):
        slept.append(1)
        if len(slept) == 3:
            watcher.states[0].pop("waiting_on")
    monkeypatch.setattr(R.asyncio, "sleep", sleep)
    watcher = type("W", (), {})()
    watcher.states = [{"pane_id": "%5", "tool": "claude", "activity": "waiting",
                       "waiting_on": "external"}]
    asyncio.run(R.ready(watcher, "%5"))
    assert len(slept) == 3
    # An earlier occupant's snapshot, at its prompt, is not the agent launched since.
    watcher.states = [{"pane_id": "%5", "birth": "1", "tool": "claude", "activity": "idle"}]
    left = []
    asyncio.run(R.ready(watcher, "%5", "2", alive=lambda: left.append(1)))
    assert (len(slept), left) == (3, [1])


def test_ready_is_a_minute_on_the_clock_however_slowly_tmux_answers(monkeypatch):
    monkeypatch.setattr(R, "READY", 0.2)
    watcher = type("W", (), {"states": []})()
    release = threading.Event()

    async def timed():
        start = time.monotonic()
        await R.ready(watcher, "%5", alive=lambda: release.wait(5))
        took = time.monotonic() - start
        release.set()
        return took
    assert asyncio.run(timed()) < 2
