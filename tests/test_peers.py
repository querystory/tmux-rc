"""The hub's view of other machines (openbus/peers.py): ids, routing, and following state."""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from openbus import peers

TREE = {"key": "/src/app/.git", "path": "/src/app"}
STATE = {"version": 7, "prefix": "C-a",
         "panes": [{"pane_id": "%3", "session": "main", "tool": "claude", "worktree": TREE}]}


def fleet_with(handler):
    fleet = peers.Fleet(peers.parse("lab=http://lab.test:18030"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return fleet


def hub(fleet):
    app = FastAPI()
    app.state.fleet = fleet
    app.add_middleware(peers.PeerProxy)

    @app.post("/api/windows")
    async def local(request: Request):
        return {"local": await request.json()}

    @app.get("/api/launchers")
    def launchers():
        return {"local": True}
    return TestClient(app)


def test_parse():
    assert [(p.name, p.url) for p in peers.parse("a=http://x:1/, b-2=https://y")] == [
        ("a", "http://x:1"), ("b-2", "https://y")]
    for bad in ("a:b=http://x", "a=ftp://x", "a=http://x a=http://y"):
        with pytest.raises(ValueError, match="TMUXRC_PEERS"):
            peers.parse(bad)


def test_peer_panes_are_prefixed():
    fleet = fleet_with(lambda r: httpx.Response(500))
    fleet.peers["lab"].state = STATE
    # Its own prefix for the key row; its checkout keyed apart from a same-path one here.
    assert fleet.panes() == [{"pane_id": "lab:%3", "session": "lab:main", "tool": "claude",
                              "machine": "lab", "prefix": "C-a",
                              "worktree": {**TREE, "key": "lab:/src/app/.git"}}]
    assert fleet.route("lab:%3")[1] == "%3"
    assert fleet.route("%3") is None
    assert fleet.route("other:%3") is None


def test_pane_path_goes_to_its_machine():
    seen = []

    def peer(request):
        seen.append(request)
        return httpx.Response(200, json={"pane_id": "%3", "ok": True})
    client = hub(fleet_with(peer))
    r = client.post("/api/panes/lab%3A%253/send?x=1", json={"text": "hi"},
                    headers={"origin": "http://localhost:18030"})
    assert r.json() == {"pane_id": "lab:%3", "ok": True}  # the reply names it as the phone does
    assert seen[0].url == "http://lab.test:18030/api/panes/%253/send?x=1"
    assert "origin" not in seen[0].headers
    assert json.loads(seen[0].content) == {"text": "hi"}


def test_push_subscriptions_and_answers_stay_on_the_hub():
    """The phone subscribes at the hub alone, so a peer has no device to push to and never
    doubles a push the hub raises for its pane; a notification's answer is the hub's to
    route (push.PushManager.reply)."""
    seen = []
    client = hub(fleet_with(lambda r: seen.append(r) or httpx.Response(200)))
    for path, body in (("/api/push/subscribe", {"endpoint": "https://x", "keys": {}}),
                       ("/api/push/answer", {"nonce": "n" * 16, "option_index": 0})):
        assert client.post(path, json=body).status_code == 404  # this hub app has no route
    assert seen == []


def test_machine_query_and_body_addresses():
    seen = []

    def peer(request):
        seen.append(request)
        return httpx.Response(200, json={"pane_id": "%9"})
    client = hub(fleet_with(peer))
    assert client.get("/api/launchers?machine=lab").json() == {"pane_id": "lab:%9"}
    assert str(seen[-1].url) == "http://lab.test:18030/api/launchers"
    client.post("/api/windows", json={"session": "lab:main", "launcher": "Claude"})
    assert json.loads(seen[-1].content) == {"session": "main", "launcher": "Claude"}
    # The hub's own: no prefix, and the body it read to look still reaches the route.
    assert client.post("/api/windows", json={"session": "main"}).json() == {
        "local": {"session": "main"}}
    assert client.get("/api/launchers").json() == {"local": True}
    assert len(seen) == 2


def test_ids_in_bodies_and_killed_replies():
    seen = []

    def peer(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "killed": [["%3", "41"]]})
    fleet = fleet_with(peer)
    fleet.peers["other"] = peers.Peer("other", "http://other.test")
    client = hub(fleet)
    # A rename names the pane in its path and the sessions in its body: both lose the prefix.
    r = client.post("/api/panes/lab%3A%253/rename", json={"was": "lab:main", "session": "lab:work"})
    assert json.loads(seen[-1].content) == {"was": "main", "session": "work"}
    assert r.json()["killed"] == [["lab:%3", "41"]]  # endPane finds the peer's pane by it
    assert client.post("/api/panes/lab%3A%253/rename", json={"was": "main"}).status_code == 200
    # Two machines in one request: refused, not sent to either.
    for url, body in (("/api/panes/%253/rename", {"was": "lab:main"}),
                      ("/api/windows?machine=lab", {"session": "other:main"})):
        assert client.post(url, json=body).status_code == 400
    assert len(seen) == 2


def test_unreachable_machine_is_a_502():
    def down(request):
        raise httpx.ConnectError("refused")
    r = hub(fleet_with(down)).get("/api/panes/lab%3A%253/live")
    assert r.status_code == 502


def follow_until_down(answers):
    def peer(request):
        if answers:
            return answers.pop(0)
        raise httpx.ConnectError("refused")

    async def go():
        fleet = fleet_with(peer)
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fleet.peers["lab"].error:
                break
        task.cancel()
        return fleet
    return asyncio.run(go())


def test_a_blip_shorter_than_the_grace_keeps_the_peers_panes(monkeypatch):
    # A relay reconnecting drops the peer for seconds: its panes stay, and it reads as online.
    monkeypatch.setattr(peers, "RETRY", 0.01)
    fleet = follow_until_down([httpx.Response(200, json=STATE)])
    lab = fleet.peers["lab"]
    assert lab.error and lab.state == STATE
    assert fleet.machines("hub")[1]["online"] is True
    assert [p["pane_id"] for p in fleet.panes()] == ["lab:%3"]


def test_follow_tracks_a_peer_coming_and_going(monkeypatch):
    monkeypatch.setattr(peers, "RETRY", 0.01)
    monkeypatch.setattr(peers, "GRACE", 0)
    answers = [httpx.Response(200, json=STATE), httpx.Response(200, json=STATE)]

    def peer(request):
        if answers:
            return answers.pop(0)
        raise httpx.ConnectError("refused")

    async def go():
        fleet = fleet_with(peer)
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fleet.peers["lab"].error:
                break
        task.cancel()
        return fleet
    fleet = asyncio.run(go())
    lab = fleet.peers["lab"]
    assert lab.state is None and lab.error
    assert fleet.seq == 2  # it arrived once (the unchanged second answer is not news), then left
    assert fleet.machines("hub")[1] == {"name": "lab", "online": False, "error": lab.error}


def test_follow_takes_a_same_version_answer_that_went_stale(monkeypatch):
    monkeypatch.setattr(peers, "RETRY", 0.01)
    answers = [httpx.Response(200, json=STATE), httpx.Response(200, json={**STATE, "stale": True})]
    states = []

    def peer(request):
        states.append(fleet.peers["lab"].state)
        if answers:
            return answers.pop(0)
        raise httpx.ConnectError("refused")

    async def go():
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fleet.peers["lab"].error:
                break
        task.cancel()
    fleet = fleet_with(peer)
    asyncio.run(go())
    assert states[2]["stale"]  # what the follower held when it polled after the stale answer
    assert fleet.seq == 3  # arrived, went stale (same version, still news), then left


def test_unchanged_version_still_refreshes_state():
    fresh = {**STATE, "panes": []}  # its worktrees refresh apart from its version
    answers = [httpx.Response(200, json=STATE), httpx.Response(200, json=fresh)]

    async def peer(request):
        if answers:
            return answers.pop(0)
        await asyncio.sleep(10)

    async def go():
        fleet = fleet_with(peer)
        task = asyncio.create_task(fleet.run())
        await asyncio.sleep(0.1)  # both answers, then a held poll
        task.cancel()
        return fleet
    fleet = asyncio.run(go())
    assert fleet.peers["lab"].state == fresh
    assert fleet.seq == 1
