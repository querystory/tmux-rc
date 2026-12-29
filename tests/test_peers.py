"""The hub's view of other machines (openbus/peers.py): ids, routing, and following state."""

import asyncio
import json

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from openbus import peers
from openbus.dive import MARK, driving
from tests.helpers import fleet_with, follow, proxy_app

TREE = {"key": "/src/app/.git", "path": "/src/app"}
STATE = {"version": 7, "prefix": "C-a",
         "panes": [{"pane_id": "%3", "session": "main", "tool": "claude", "worktree": TREE}]}


def hub(fleet):
    app = proxy_app(fleet)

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


def test_a_dive_on_the_hub_is_no_viewer_on_the_peer():
    """Its mark goes along, and the machine that gets it counts no one as looking."""
    seen = []

    def peer(request):
        seen.append(request)
        return httpx.Response(200, json={})
    mark = {MARK.decode(): "1"}
    hub(fleet_with(peer)).get("/api/panes/lab%3A%253/live", headers=mark)
    assert seen[0].headers[MARK.decode()] == "1"
    app = proxy_app(None)
    app.get("/api/looking")(lambda: {"dive": driving.get()})
    assert TestClient(app).get("/api/looking", headers=mark).json() == {"dive": True}
    assert TestClient(app).get("/api/looking").json() == {"dive": False}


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
                      ("/api/panes/lab%3A0.0/rename", {"session": "lab:work"}),
                      ("/api/windows?machine=lab", {"session": "other:main"})):
        assert client.post(url, json=body).status_code == 400
    assert len(seen) == 2


class Dropped(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise httpx.ReadError("dropped")
        yield b""


def test_a_local_tmux_address_is_not_a_peer():
    client = hub(fleet_with(lambda r: httpx.Response(500)))
    r = client.post("/api/panes/lab%3A0.0/send", json={"text": "hi"})
    assert r.status_code == 404  # reached the hub's own routes (none here), not lab


def test_unreachable_machine_is_a_502():
    def down(request):
        raise httpx.ConnectError("refused")
    r = hub(fleet_with(down)).get("/api/panes/lab%3A%253/live")
    assert r.status_code == 502
    # ...as is one that drops after its headers.
    mid = hub(fleet_with(lambda r: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=Dropped())))
    assert mid.get("/api/panes/lab%3A%253/state").status_code == 502


def test_chunked_and_scratch_bodies_stay_local():
    client = hub(fleet_with(lambda r: httpx.Response(500)))
    chunks = iter([json.dumps({"session": "lab:main"}).encode()])
    r = client.post("/api/windows", content=chunks, headers={"content-type": "application/json"})
    assert r.json() == {"local": {"session": "lab:main"}}  # streamed to the hub, unread
    r = client.put("/api/scratch/page/pane", json={"pane_id": "lab:%3"})
    assert r.status_code == 400  # a hub page can't be bound to another machine's pane


def test_a_peers_scratch_is_served_from_it():
    seen = []

    def peer(request):
        seen.append(request.url.raw_path.decode())
        assert "cookie" not in request.headers  # its Set-Cookie below is kept by no one
        if request.method == "PUT":
            return httpx.Response(200, json=json.loads(request.content))
        if request.url.path == "/scratch/notes":  # a folder's slash, path-only as server.py has it
            return httpx.Response(307, headers={"location": "/scratch/notes/",
                                                "set-cookie": "s=peer", "clear-site-data": "*"})
        if request.url.path.startswith("/scratch/away"):  # anywhere else: never repeated
            return httpx.Response(307, headers={"location": request.url.params["to"]})
        return httpx.Response(200, json={"pane": "%3"})  # a file's bytes, never rewritten
    client = hub(fleet_with(peer))
    query = "?machine=x&bare&x=2"
    r = client.get(f"/scratch/.peer/lab/notes/a%20b.json{query}")
    assert (r.content, seen[-1]) == (b'{"pane":"%3"}', f"/scratch/notes/a%20b.json{query}")
    r = client.get("/scratch/.peer/lab/notes", follow_redirects=False)  # nor the hub's cookies
    assert (r.headers["location"], {"set-cookie", "clear-site-data"} & set(r.headers)) == (
        "/scratch/.peer/lab/notes/", set())
    assert client.get("/scratch/.peer/lab?archived", follow_redirects=False).headers[
        "location"] == "/scratch/.peer/lab/?archived"
    for to in ("https://elsewhere.example/", "/scratch/../api/x", "/m/", "/scratch/%2e%2e/api/x",
               "/scratch/..\\api/x", "/scratch/..#x"):
        r = client.get("/scratch/.peer/lab/away", params={"to": to}, follow_redirects=False)
        assert "location" not in r.headers, to
    # Its pages' calls name the machine; with a pane of that machine, the one machine still.
    r = client.put("/api/scratch/plan%20%231/pane?machine=lab", json={"pane": "lab:%3"})
    assert (r.json(), seen[-1]) == ({"pane": "lab:%3"}, "/api/scratch/plan%20%231/pane")
    assert client.get("/scratch/.peer/other/x/").status_code == 404
    assert client.get("/scratch/.peer/lab/.peer/far/x/").status_code == 404
    # A climb out of its Scratch, as a raw client sends it (a browser or httpx would resolve it).
    sent = []

    async def climb():
        async def send(message):
            sent.append(message)
        await client.app.middleware_stack(
            {"type": "http", "method": "GET", "path": "/scratch/.peer/lab/a/../../api/x",
             "raw_path": b"", "query_string": b"", "headers": [], "app": client.app},
            None, send)
    asyncio.run(climb())
    assert sent[0]["status"] == 404
    assert len(seen) == 9  # the redirect to the gallery's slash is the hub's own
    lab = fleet_with(peer).peers["lab"]
    lab.state = {**STATE, "scratch_url": "https://lab.example/scratch"}
    assert peers.Fleet([lab]).machines("hub")[1]["scratch"] == "https://lab.example/scratch/"
    # Its own URL when it names none or one that does not parse, never the credentials in it.
    for bad in ("https://lab.example:port/scratch", "lab.example/scratch", "https://lab.example/s?",
                {"url": "https://lab.example/scratch"}, "https://lab.example/\ud800",
                "https://xn--zz/scratch",  # a host that fails only when read
                "https://code.example/"):  # another site's address: never its links
        lab.state = {**STATE, "scratch_url": bad}
        assert peers.Fleet([lab]).machines("hub")[1]["scratch"] == "http://lab.test:18030/scratch/"
    assert peers.Fleet(peers.parse("lab=https://u:pw@lab.example")).machines("hub")[1][
        "scratch"] == "https://lab.example/scratch/"


def test_unknown_machine_is_refused_not_the_hubs():
    client = hub(fleet_with(lambda r: httpx.Response(500)))
    assert client.get("/api/launchers?machine=missing").status_code == 404
    assert client.get("/api/launchers?machine=").json() == {"local": True}


def follow_until_down(answers):
    def peer(request):
        if answers:
            return answers.pop(0)
        raise httpx.ConnectError("refused")

    fleet = fleet_with(peer)
    follow(fleet, lambda lab: lab.error)
    return fleet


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
    fleet = follow_until_down([httpx.Response(200, json=STATE), httpx.Response(200, json=STATE)])
    lab = fleet.peers["lab"]
    assert lab.state is None and lab.error
    assert fleet.seq == 2  # it arrived once (the unchanged second answer is not news), then left
    assert fleet.machines("hub")[1] == {"name": "lab", "online": False, "error": lab.error,
                                        "stale": False, "booted": False,
                                        "scratch": "http://lab.test:18030/scratch/"}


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


def test_booting_peer_is_not_hammered(monkeypatch):
    monkeypatch.setattr(peers, "BOOTING", 0.05)
    asked = []

    def peer(request):  # its watcher hasn't ticked: it answers at once, version 0
        asked.append(request)
        return httpx.Response(200, json={"version": 0, "panes": [], "stale": True, "booted": False})

    async def go():
        fleet = fleet_with(peer)
        task = asyncio.create_task(fleet.run())
        await asyncio.sleep(0.12)
        task.cancel()
        return fleet
    fleet = asyncio.run(go())
    assert len(asked) <= 4
    assert fleet.machines("hub")[1]["stale"] is True  # shown as stalled, not Live
    assert fleet.machines("hub")[1]["booted"] is False  # its missing panes are pending, not gone


def test_hold_wakes_on_either_machine_or_times_out():
    """The hub's long-poll: the local watcher's wait (which times out on its own) or a peer."""
    async def held(local, poke=None):
        fleet = fleet_with(lambda r: httpx.Response(500))
        loop = asyncio.get_running_loop()
        if poke:
            loop.call_later(0.02, poke, fleet)
        start = loop.time()
        await asyncio.wait_for(fleet.hold(local), 2)
        return loop.time() - start

    async def local_change():
        changed = asyncio.Event()
        asyncio.get_running_loop().call_later(0.02, changed.set)
        return await held(changed.wait())
    assert asyncio.run(local_change()) < 1  # a change here
    assert asyncio.run(held(asyncio.sleep(10), poke=peers.Fleet._bump)) < 1  # a peer's change
    assert 0.05 <= asyncio.run(held(asyncio.sleep(0.05))) < 1  # neither: the watcher's timeout
