"""Pinned sessions (openbus/session_pins.py): a pin stays on its pane while that is open, then
waits for the latest session there, and no other pane ever gets it.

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
from openbus import agent_history, restore, session_pins, tmux, watcher
from openbus.history import History, pane_key
from openbus.session_pins import SessionPins
from openbus.watcher import Watcher

BOOT = "boot:1"
NEVER = 1e12  # a sample later than any pin


def pane(pane_id, pid, server=BOOT, tool="claude"):
    return SimpleNamespace(id=pane_id, pid=pid, tool=tool, uid=pane_key(server, pane_id, pid),
                           card={"pane_id": pane_id, "birth": pid, "tool": tool})


def shown(pins, panes, sessions=None, server=BOOT, sampled=NEVER):
    sessions = {pane_key(server, *k): v for k, v in (sessions or {}).items()}
    pins.resolve(server, panes, sessions, sampled)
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
    pins.unpin(pins.at(A.card))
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


@pytest.mark.parametrize("tool", ["claude", "shell"])  # a shell's, for the agent started in it
def test_the_pin_stays_on_its_open_pane_and_takes_its_latest_session(tool):
    home, pins = pane("%1", "10", tool=tool), SessionPins()
    pins.pin(home.uid, home.card, None)
    for session in ("s-a", "s-cleared"):
        assert shown(pins, [home, B], {("%1", "10"): session}) == ["%1"]
    assert shown(pins, [home, B]) == ["%1"]  # the agent exits
    assert shown(pins, [home, B], {("%2", "20"): "s-cleared"}) == ["%1"]  # resumed elsewhere
    assert shown(pins, [B, C], {("%2", "20"): "s-a"}) == []  # closed: an old one is not its own
    assert shown(pins, [B, C], {("%3", "30"): "s-cleared"}) == ["%3"]


def test_a_pin_returning_to_a_pinned_pane_becomes_one_with_it(pins):
    pins.pin(B.uid, B.card, "s-b")
    at = pins.at(B.card)
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]  # s-a resumed inside B
    assert pins.at(B.card) == at  # B keeps its place
    pins.unpin(at)
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == []


def test_two_pins_waiting_for_one_session_return_as_one(pins):
    pins.pin(B.uid, B.card, "s-a")
    assert shown(pins, [C]) == []
    assert shown(pins, [C], {("%3", "30"): "s-a"}) == ["%3"]
    pins.unpin(pins.at(C.card))
    assert shown(pins, [C], {("%3", "30"): "s-a"}) == []


def test_a_sample_from_before_the_pin_is_not_its_session():
    pins = SessionPins()
    pins.pin(A.uid, A.card, "s-a")  # just after a /clear: the sample still has the last one
    assert shown(pins, [A], {("%1", "10"): "s-old"}, sampled=1) == ["%1"]
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]


def test_a_session_sampled_just_before_its_pane_closed_is_the_one_waited_for(pins):
    cleared = {("%1", "10"): "s-cleared"}
    assert shown(pins, [B], cleared) == []
    assert shown(pins, [B, C], {("%2", "20"): "s-a", ("%3", "30"): "s-cleared"}) == ["%3"]


def test_a_merge_that_cannot_be_saved_changes_nothing(pins, monkeypatch):
    pins.pin(B.uid, B.card, "s-b")

    def full(*_a):
        raise OSError("disk full")
    with monkeypatch.context() as m:  # never undo(): it would drop conftest's own store
        m.setattr(session_pins.scratch, "save", full)
        assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]  # A's pin would join B's
    pins.unpin(pins.at(B.card))
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]  # A's pin, the file still has it


def test_a_restart_with_an_unwritable_file_still_shows_its_pins(pins, monkeypatch):
    pins.pin(B.uid, B.card, "s-b")
    monkeypatch.setattr(session_pins.scratch, "save", lambda *_a: (_ for _ in ()).throw(OSError()))
    fresh = SessionPins()  # A's pin would join B's, which the file cannot take
    assert shown(fresh, [B], {("%2", "20"): "s-a"}) == ["%2"]


def test_pin_of_a_saved_pane_before_the_list_shows_it_changes_nothing(pins):
    saved = session_pins.store().read_text()
    SessionPins().pin(A.uid, A.card, "s-a")
    assert session_pins.store().read_text() == saved


def test_a_sample_from_before_the_pane_closed_moves_the_pin_nowhere(pins):
    taken = pins.at(A.card)  # while A was open: B may have moved on from s-a since
    assert shown(pins, [B], {("%2", "20"): "s-a"}, sampled=taken) == []
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]  # one since A closed


def test_a_sample_from_before_the_pin_moves_it_nowhere():
    pins = SessionPins()
    pins.pin(A.uid, A.card, "s-a")  # resumed in A after B's last sample, which still has s-a
    assert shown(pins, [B], {("%2", "20"): "s-a"}, sampled=1) == []


def test_unpin_from_the_card_of_a_pane_the_pin_has_left(pins):
    at = pins.at(A.card)
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == ["%2"]
    pins.unpin(at)
    assert pins.at(B.card) is None
    assert shown(pins, [B], {("%2", "20"): "s-a"}) == []


@pytest.mark.parametrize("damage", [
    3, {"pane": "x"}, {"pane": [], "session": None, "at": 1.0},
    {"pane": "x", "session": {}, "at": 1.0},
    {"pane": "x", "session": None, "at": "now"},
    {"pane": "x", "session": None, "at": float("nan")}])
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
    # conftest stubs the recorder off the dev's server; this one is private
    monkeypatch.setattr(watcher, "Recorder", restore.Recorder)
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
    """A daemon started over the same state, as after a restart, its first ticks run."""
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
    w._tick()  # samples the session and puts it on the pin
    assert pinned(w) == pinned(daemon(tmp_path)) == [keep]
    agents.live["s-cleared"] = agents.live.pop("s-keep")  # /clear: the same process
    w._recorder.due()
    w._tick()  # samples s-cleared and puts it on the pin in the same tick
    assert pinned(w) == [keep]
    assert json.loads(session_pins.store().read_text())[0]["session"] == "s-cleared"

    for p in (keep, other):  # the tmux server ends with its last pane
        tmux._run(["kill-pane", "-t", p])
    agents.live.clear()
    agents.serve()  # and the new one hands the same ids to the sessions in another order
    assert [agents.open("s-other"), agents.open("s-cleared")] == [keep, other]
    w._tick()  # the same daemon: the pin's pane is gone, so it samples the new server at once
    assert pinned(w) == [other]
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


@pytest.mark.parametrize(("front", "bound"), [(True, "s"), (False, None)])
def test_the_tap_binds_the_session_in_front_with_no_history_database(
        agents, tmp_path, monkeypatch, front, bound):
    agents.serve()
    keep = agents.open("s-keep")
    w = daemon(tmp_path, history=False)
    birth = w.pane_birth(keep)
    found = SimpleNamespace(session_id="s", pid=int(birth) if front else 1)  # 1: suspended
    monkeypatch.setattr(S.expunge, "identify", lambda *_a: found)
    r = TestClient(S.app).post(f"/api/panes/{keep.replace('%', '%25')}/pin", json={"birth": birth})
    assert r.status_code == 200
    assert json.loads(session_pins.store().read_text())[0]["session"] == bound
    assert pinned(w) == pinned(daemon(tmp_path, history=False)) == [keep]


@pytest.mark.parametrize("last", [False, True])  # last: the tmux server ends with it
def test_a_pane_closed_since_the_last_tick_is_refused(agents, tmp_path, last):
    agents.serve()
    keep = agents.open("s-keep")
    if not last:
        agents.open("s-other")
    w = daemon(tmp_path)
    tmux._run(["kill-pane", "-t", keep])
    r = TestClient(S.app).post(f"/api/panes/{keep.replace('%', '%25')}/pin",
                               json={"birth": w.pane_birth(keep)})
    assert r.status_code == 404 and not session_pins.store().exists()


def test_a_pane_replaced_during_the_lookup_is_refused(agents, tmp_path, monkeypatch):
    agents.serve()
    keep = agents.open("s-keep")
    w = daemon(tmp_path)
    capture = tmux.capture_pane

    def replaced(*a, **k):  # tmux restarts under the read, handing the id to a new pane
        screen = capture(*a, **k)
        tmux._run(["kill-pane", "-t", keep])
        agents.serve()
        assert agents.open("s-new") == keep
        return screen
    monkeypatch.setattr(tmux, "capture_pane", replaced)
    r = TestClient(S.app).post(f"/api/panes/{keep.replace('%', '%25')}/pin",
                               json={"birth": w.pane_birth(keep)})
    assert r.status_code == 409 and not session_pins.store().exists()


def test_a_closed_pane_asks_for_one_early_sample(pins):
    assert pins.resolve(BOOT, [B], {}, 0)  # A just closed: the watcher samples at once
    assert not pins.resolve(BOOT, [B], {}, 0)  # still waiting: retried on the recorder's interval


def test_a_failed_early_sample_retries_on_the_recorders_interval(agents, tmp_path, monkeypatch):
    agents.serve()
    keep, _other = agents.open("s-keep"), agents.open("s-other")
    w = daemon(tmp_path)
    assert w.pin(keep, w.pane_birth(keep), "s-keep", None)
    w._tick()
    tries = []

    def times_out(*_a):
        tries.append(1)
        raise OSError("timed out")
    monkeypatch.setattr(w._recorder, "_snapshot", times_out)
    tmux._run(["kill-pane", "-t", keep])
    for _ in range(3):  # the close asks for one sample at once, which fails
        w._tick()
    assert len(tries) == 1
    w._recorder._at -= restore.EVERY  # a minute on
    w._tick()
    assert len(tries) == 2
