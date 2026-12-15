"""Pinned sessions (openbus/session_pins.py): a pin belongs to the agent session, or to the
pane where there is none, and no other pane ever gets it.

The last tests run a REAL tmux on a private socket (TMUXRC_TMUX_SOCKET), never the developer's
server, and clean up by closing its panes."""

import json
import shutil
import subprocess
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import openbus.server as S
from openbus import agent_history, session_pins, tmux
from openbus.history import History, pane_key
from openbus.session_pins import SessionPins
from openbus.watcher import Watcher

BOOT = "boot:1"
NEVER = 1e12  # a sample later than any pin


def pane(pane_id, pid, server=BOOT, tool="claude"):
    return SimpleNamespace(id=pane_id, pid=pid, tool=tool, uid=pane_key(server, pane_id, pid),
                           card={"pane_id": pane_id, "birth": pid, "tool": tool})


def shown(pins, panes, sessions=None, server=BOOT, sampled=NEVER):
    pins.resolve(server, panes, sessions or {}, sampled)
    return sorted((p.id for p in panes if pins.at(p.card)), key=lambda i: next(
        pins.at(p.card) for p in panes if p.id == i))


A, B, C = pane("%1", "10"), pane("%2", "20"), pane("%3", "30")
IN_A = {("%1", "10"): "s-a"}


@pytest.fixture
def pins():
    """Session s-a pinned in pane A."""
    pins = SessionPins()
    pins.pin(A.uid, A.card, "s-a")
    assert shown(pins, [A, B], IN_A) == ["%1"]
    return pins


def test_pins_keep_the_order_pinned_and_unpin():
    pins = SessionPins()
    for p in (C, A, B, C):  # a second Pin of one changes nothing
        pins.pin(p.uid, p.card, None)
    assert shown(pins, [A, B, C]) == ["%3", "%1", "%2"]
    pins.unpin(A.uid, A.card, pins.at(A.card))
    assert pins.at(A.card) is None
    assert shown(pins, [A, B, C]) == ["%3", "%2"]


def test_a_daemon_restart_keeps_the_pin_before_any_session_is_sampled(pins):
    assert shown(SessionPins(), [A, B], sampled=0) == ["%1"]


def test_a_closed_session_leaves_and_returns_in_another_pane(pins):
    assert shown(pins, [B]) == []
    assert shown(pins, [B, C], {("%3", "30"): "s-a"}) == ["%3"]
    assert shown(pins, [B, C]) == ["%3"]  # agent-history went quiet: it stays there


def test_a_restored_server_never_gives_the_pin_to_a_reused_id(pins):
    reused, resumed = pane("%1", "10", "boot:2"), pane("%2", "99", "boot:2")
    assert shown(pins, [reused, resumed], server="boot:2") == []
    assert shown(pins, [reused, resumed], {("%2", "99"): "s-a"}, "boot:2") == ["%2"]
    assert shown(SessionPins(), [pane("%1", "11")]) == []  # same server, id reused


def test_another_session_in_the_pane_is_not_pinned_nor_is_the_shell_after_it(pins):
    assert shown(pins, [A, B], {("%1", "10"): "s-new"}) == []  # /clear
    assert shown(pins, [A, B]) == []
    assert shown(pins, [A, B], {("%2", "20"): "s-a"}) == ["%2"]


def test_an_agent_that_exits_keeps_the_pin_until_its_session_moves(pins):
    assert shown(pins, [A, B]) == ["%1"]
    assert shown(pins, [A, B], {("%2", "20"): "s-a"}) == ["%2"]


def test_a_sample_from_before_the_pin_does_not_move_it():
    pins = SessionPins()
    pins.pin(A.uid, A.card, "s-a")  # just after a /clear: the sample still has the last one
    assert shown(pins, [A, B], {("%1", "10"): "s-old", ("%2", "20"): "s-a"}, sampled=1) == ["%1"]
    assert shown(pins, [A], IN_A) == ["%1"]


def test_an_agent_with_no_conversation_yet_waits_for_its_first():
    pins = SessionPins()
    pins.pin(A.uid, A.card, None)
    assert shown(pins, [A]) == shown(pins, [A], IN_A) == ["%1"]
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]


@pytest.mark.parametrize("tool", ["shell", "opencode", "unknown"])
def test_a_pin_with_no_session_to_tell_stays_the_panes(tool):
    plain, pins = pane("%1", "10", tool=tool), SessionPins()
    pins.pin(plain.uid, plain.card, None)
    for session in ("s-1", "s-2"):
        assert shown(pins, [plain, B], {("%1", "10"): session}) == ["%1"]
    assert shown(pins, [B], {("%2", "20"): "s-2"}) == []


def test_unpin_from_the_card_of_a_pane_its_session_has_left(pins):
    at = pins.at(A.card)
    assert shown(pins, [A, B], {("%2", "20"): "s-a"}) == ["%2"]
    pins.pin(A.uid, A.card, "s-new")  # what the pane holds since is pinned in its own right
    pins.unpin(A.uid, A.card, at)
    assert pins.at(B.card) is None
    assert shown(pins, [A, B], {("%1", "10"): "s-new", ("%2", "20"): "s-a"}) == ["%1"]


def test_pinning_a_shell_never_takes_the_agent_suspended_behind_it():
    shell, pins = pane("%1", "10", tool="shell"), SessionPins()
    pins.pin(shell.uid, shell.card, "s-suspended")
    assert shown(pins, [shell, B], {("%2", "20"): "s-suspended"}) == ["%1"]


def test_a_session_pinned_again_where_it_was_just_resumed_has_one_pin(pins):
    assert shown(pins, [B], sampled=1) == []  # resumed in B, not sampled there yet
    pins.pin(B.uid, B.card, "s-a")
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]
    pins.unpin(B.uid, B.card, pins.at(B.card))
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == []


def test_unpin_clears_a_shell_pinned_under_the_session_resumed_in_it(pins):
    pins.pin(B.uid, {**B.card, "tool": "shell"}, None)
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]
    pins.unpin(B.uid, B.card, pins.at(B.card))
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == []


@pytest.mark.parametrize("damage", [
    3, {"pane": "x"}, {"pane": [], "session": None, "agent": True, "at": 1.0},
    {"pane": "x", "session": {}, "agent": True, "at": 1.0},
    {"pane": "x", "session": None, "agent": True, "at": "now"},
    {"pane": "x", "session": None, "agent": True, "at": float("nan")}])
def test_a_damaged_record_pins_nothing_and_is_replaced(damage):
    session_pins.store().write_text(json.dumps([damage]))
    pins = SessionPins()
    assert shown(pins, [A]) == []
    pins.pin(A.uid, A.card, None)
    assert [p["pane"] for p in json.loads(session_pins.store().read_text())] == [A.uid]


@pytest.fixture
def agents(monkeypatch):
    """open(session) -> the pane of a new stand-in `claude` that agent-history lists as that
    session, on a private tmux server; live[session] is its process."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    sockets, live = [], {}
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setattr(S, "_audit", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_history, "live", lambda *_a: {"unknown": [], "sessions": {
        sid: {"pid": int(pid), "harness": "claude"} for sid, pid in live.items()}})

    def serve():
        sockets.append(f"pins-test-{uuid.uuid4().hex[:8]}")
        monkeypatch.setenv("TMUXRC_TMUX_SOCKET", sockets[-1])

    def start(session):
        pane_id, pid = tmux._run(["new-session", "-d", "-P", "-F", "#{pane_id} #{pane_pid}",
                                  "exec bash -c \"exec -a claude sh -c 'read _'\""]).split()
        live[session] = pid
        return pane_id

    yield SimpleNamespace(serve=serve, open=start, live=live)
    for name in sockets:
        listed = subprocess.run(["tmux", "-L", name, "list-panes", "-a", "-F", "#{pane_id}"],
                                capture_output=True, text=True, check=False).stdout.split()
        for p in listed:  # no kill-server
            subprocess.run(["tmux", "-L", name, "kill-pane", "-t", p], check=False)


def daemon(tmp_path, history=True):
    """A daemon started over the same state, as after a restart, its first two ticks run:
    the first samples the sessions, the next finds the pins by them."""
    w = Watcher(None, use_llm=False, history=History(tmp_path / "h.db") if history else None)
    S.app.state.watcher = w
    w._tick()
    w._tick()
    return w


def pinned(w):
    return [s["pane_id"] for s in sorted(w.states, key=lambda s: s["pinned"] or 0) if s["pinned"]]


def test_a_pin_outlives_the_daemon_and_the_tmux_server(agents, tmp_path, monkeypatch):
    monkeypatch.setattr(tmux, "prefix_key", lambda: "C-b")
    agents.serve()
    keep, other = agents.open("s-keep"), agents.open("s-other")
    w = daemon(tmp_path)
    client, birth = TestClient(S.app), w.pane_birth(keep)
    version = client.get("/api/state").json()["version"]
    url = f"/api/panes/{keep.replace('%', '%25')}/pin"
    assert client.post(url, json={"birth": "1"}).status_code == 409
    assert client.post(url, json={"birth": birth}).json() == {"ok": True}
    state = client.get(f"/api/state?v={version}").json()  # at once: the version moved
    assert [p["pane_id"] for p in state["panes"] if p["pinned"]] == [keep]
    w._tick()  # samples the session, which the next tick puts on the pin
    w._tick()
    assert pinned(w) == pinned(daemon(tmp_path)) == [keep]

    for p in (keep, other):  # the tmux server ends with its last pane
        tmux._run(["kill-pane", "-t", p])
    agents.live.clear()
    agents.serve()  # and the new one hands the same ids to the sessions in another order
    assert [agents.open("s-other"), agents.open("s-keep")] == [keep, other]
    w = daemon(tmp_path)
    assert pinned(w) == [other]
    client.post(f"/api/panes/{other.replace('%', '%25')}/pin",
                json={"birth": w.pane_birth(other), "unpin": w.states[1]["pinned"]})
    assert pinned(w) == pinned(daemon(tmp_path)) == []


def test_an_input_driven_read_keeps_the_pin(agents, tmp_path):
    agents.serve()
    keep = agents.open("s-keep")
    w = daemon(tmp_path)
    assert w.pin(keep, w.pane_birth(keep), None, None)
    w._queued[keep] = time.time()
    w._reparse_now(keep)
    assert pinned(w) == [keep]


def test_the_tap_binds_the_session_held_then_with_no_history_database(
        agents, tmp_path, monkeypatch):
    agents.serve()
    keep = agents.open("s-keep")
    w = daemon(tmp_path, history=False)
    monkeypatch.setattr(S, "_pane_session", lambda *_a: (None, SimpleNamespace(session_id="s"), ()))
    r = TestClient(S.app).post(f"/api/panes/{keep.replace('%', '%25')}/pin",
                               json={"birth": w.pane_birth(keep)})
    assert r.status_code == 200
    assert json.loads(session_pins.store().read_text())[0]["session"] == "s"
    assert pinned(w) == pinned(daemon(tmp_path, history=False)) == [keep]
