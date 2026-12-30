"""A hub's scratch beside its peers' (openbus/peers.py, docs/scratch.md): each peer's pages
listed from its own GET /api/scratch and named `lab:<folder>`, served through the hub under
the hub's sandbox, mapped to the peer's panes, and announced when they land. No network: the
peer is an httpx.MockTransport."""

import asyncio
import json
import os
import subprocess
import sys

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openbus import peers

CARD = {"name": "wip", "title": "A chart", "description": "", "pane": "%9", "href": "wip/",
        "created": 1000.0, "updated": 2000.0, "updating": "", "pending": True,
        "state": "working", "thumb": False, "shot": None, "who": "claude",
        "where": "main:charts", "tool": "claude", "account": None, "color": None, "icon": None}
LINK = {"title": "A chart", "href": "wip/", "at": 2000.0, "pending": True, "updating": ""}
NEWS = {"title": "Ready: A chart", "body": "b", "tag": "scratch:wip", "actions": [],
        "url": "/m#view=scratch&open=%2Fscratch%2Fwip%2F", "at": 5}


# Pane %9, not %22: Starlette's TestClient decodes a path twice (uvicorn once), and %22 is a quote.
def peer(request: httpx.Request) -> httpx.Response:
    """lab's daemon, as far as these tests ask it."""
    path = request.url.path
    if path == "/api/panes/%9/scratch":
        return httpx.Response(200, json=[{**LINK, "thumb": None}])
    if path == "/api/scratch/recent":  # as the peer dates them: changed, or opened on the hub
        at = {n: float(t) for t, n in (v.split(":", 1)
                                       for v in request.url.params.get_list("visit"))}
        return httpx.Response(200, json={"pages": [{**LINK, "at": at.get("wip", LINK["at"])}]})
    if path == "/api/scratch" and request.method == "GET":
        pages = request.url.params.get("pages") != "0"
        return httpx.Response(200, json={"tag": "t1", **({"pages": [CARD, {"name": "../x"}]}
                                                          if pages else {})})
    if path == "/api/scratch" and request.method == "POST":
        names = json.loads(request.content)["names"]
        return httpx.Response(500) if "boom" in names else httpx.Response(200, json={"done": names})
    if path == "/scratch/wip":
        return httpx.Response(307, headers={"location": "/scratch/wip/"})
    if path == "/scratch/wip/":
        return httpx.Response(202, html="<p>in progress</p>", headers={
            "content-security-policy": "frame-ancestors *", "cache-control": "max-age=99",
            "etag": '"1"'})
    if path == "/api/scratch/wip/pane":
        return httpx.Response(200, json={"pane": "%9", "birth": "9", "about": "Re scratch wip: "})
    return httpx.Response(404, text=f"peer: no {path}")


def fleet_with(handler, *, online=True):
    fleet = peers.Fleet(peers.parse("lab=http://lab.test:18030"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    if online:
        fleet.peers["lab"].state = {"version": 1, "panes": [], "scratch": [NEWS]}
    return fleet


def test_a_peer_card_is_named_under_its_machine():
    c = peers.card(CARD, "lab")
    assert (c["name"], c["pane"], c["where"], c["href"], c["machine"]) == (
        "lab:wip", "lab:%9", "lab:main:charts", "lab%3Awip/", "lab")
    # Only a card: a folder that is a path, no times, or the wrong shape is left out.
    assert peers.card({**CARD, "name": "../x"}, "lab") is None
    assert peers.card({**CARD, "updated": "soon"}, "lab") is None
    assert peers.card(["wip"], "lab") is None
    # A state from another version reads as in progress, never a KeyError in the gallery.
    assert peers.card({**CARD, "state": "odd"}, "lab")["state"] == "working"


def test_a_peers_links_open_through_the_hub():
    fleet = fleet_with(peer)
    # A pane's Links show a done page's thumbnail through the hub too, versioned by its shot.
    done = {**LINK, "pending": False, "thumb": "wip/thumb.webp?v=1234"}
    odd = [{"href": 3, "at": 1}, {"href": "wip/"}, "wip"]
    assert fleet.links(fleet.peers["lab"], [done, *odd]) == [
        {**done, "href": "lab%3Awip/", "thumb": "lab%3Awip/thumb.webp?v=1234"}]
    assert fleet.links(fleet.peers["lab"], {"detail": "no"}) == []


def test_listing_merges_online_peers_and_skips_the_rest():
    tags, cards = asyncio.run(fleet_with(peer).scratch())
    assert tags == ["lab=t1"]
    assert [c["name"] for c in cards] == ["lab:wip"]  # the malformed one dropped
    asked = []

    def down(request):
        asked.append(request)
        raise httpx.ConnectError("refused")
    assert asyncio.run(fleet_with(down, online=False).scratch()) == ([], [])
    assert asked == []  # an offline peer is not even asked
    assert asyncio.run(fleet_with(down).scratch()) == ([], [])  # nor does a failing one break it
    assert asyncio.run(fleet_with(lambda r: httpx.Response(404)).scratch()) == ([], [])


def test_peer_news_opens_through_the_hub_and_is_pushed_once():
    fleet = fleet_with(peer)
    assert fleet.news() == [{**NEWS, "tag": "scratch:lab:wip", "machine": "lab",
                             "url": "/m#view=scratch&open=%2Fscratch%2Flab%253Awip%2F"}]
    pushed, full = [], False
    fleet.announce = lambda m: not full and not pushed.append(m)
    lab = fleet.peers["lab"]
    lab.news_at = None
    fleet._landed(lab, {"scratch": [NEWS]})  # coming online: old news
    assert pushed == []
    fleet._landed(lab, {"scratch": [NEWS, {**NEWS, "at": 6, "title": "Ready: B"}]})
    fleet._landed(lab, {"scratch": [NEWS, {**NEWS, "at": 6, "title": "Ready: B"}]})
    assert [m["title"] for m in pushed] == ["Ready: B"]
    assert not {"at", "machine"} & set(pushed[0]) and pushed[0]["tag"] == "scratch:lab:wip"
    # A full queue refuses one: it is not marked seen, so the next poll sends it.
    full, later = True, [NEWS, {**NEWS, "at": 7, "title": "Ready: C"}]
    fleet._landed(lab, {"scratch": later})
    full = False
    fleet._landed(lab, {"scratch": later})
    assert [m["title"] for m in pushed] == ["Ready: B", "Ready: C"]


def proxy(fleet):
    app = FastAPI()
    app.state.fleet = fleet
    app.add_middleware(peers.PeerProxy)

    @app.get("/scratch/{rest:path}")
    def local(rest: str):
        return {"local": rest}
    return TestClient(app, follow_redirects=False)


def test_recent_asks_with_the_newest_visits_that_fit_a_short_url(tmp_path):
    seen = []

    def lab(request):
        seen.append(request)
        return peer(request)
    visits = [(f"lab:{'界' * 20}{i}", float(50 - i)) for i in range(50)]  # newest first, as History
    fleet = fleet_with(lab)
    fleet.scratch_root = str(tmp_path)
    (tmp_path / "lab:wip").mkdir()  # the hub's own, which drops lab's wip: one more asked
    asyncio.run(fleet.recent(visits, 5))
    sent = seen[-1].url.params.get_list("visit")
    assert 0 < len(sent) < 50
    assert sent == [f"{50.0 - i}:{'界' * 20}{i}" for i in range(len(sent))]  # the newest kept
    assert len(str(seen[-1].url)) < peers.VISITS + 200
    assert seen[-1].url.params["n"] == "6"


def test_scratch_paths_go_to_their_machine():
    seen = []

    def lab(request):
        seen.append(request)
        return peer(request)
    client = proxy(fleet_with(lab))
    r = client.get("/scratch/lab%3Awip/")
    assert (r.status_code, r.text) == (202, "<p>in progress</p>")
    assert str(seen[-1].url) == "http://lab.test:18030/scratch/wip/"
    # The peer's redirect to its folder's slash lands on the hub's name for it.
    assert client.get("/scratch/lab:wip").headers["location"] == "/scratch/lab%3Awip/"
    # A file name with a space, sent on escaped again.
    client.get("/scratch/lab:wip/a%20b.png")
    assert seen[-1].url.raw_path == b"/scratch/wip/a%20b.png"
    # A page's own ?machine= is its author's, sent on, never read as a daemon's address.
    client.get("/scratch/lab:wip/?machine=lathe")
    assert seen[-1].url.params["machine"] == "lathe"
    # The hub's own pages, and a colon that names no machine, stay here.
    assert client.get("/scratch/wip/").json() == {"local": "wip/"}
    assert client.get("/scratch/x:wip/").json() == {"local": "x:wip/"}
    # The viewer's composer finds the peer's pane, named as the hub names it.
    # And the reply says whose page it is, which its name alone does not.
    assert client.get("/api/scratch/lab:wip/pane").json() == {
        "pane": "lab:%9", "birth": "9", "about": "Re scratch wip: ", "machine": "lab"}


def test_the_hubs_own_folder_named_like_a_peers_stays_the_hubs(tmp_path):
    seen = []
    fleet = fleet_with(lambda q: seen.append(q) or peer(q))
    fleet.scratch_root = str(tmp_path)
    (tmp_path / "lab:wip").mkdir()  # a colon is legal in a folder's name
    client = proxy(fleet)
    assert client.get("/scratch/lab:wip/").json() == {"local": "lab:wip/"}
    assert fleet.folder("lab:wip") is None
    assert asyncio.run(fleet.scratch())[1] == []  # lab's wip can't be told from it: left out
    assert [q.url.path for q in seen] == ["/api/scratch"]
    # Nor is lab's news of its wip told: its link would open the hub's page.
    pushed, lab = [], fleet.peers["lab"]
    fleet.announce = lambda m: not pushed.append(m)
    other = {**NEWS, "at": 7, "tag": "scratch:other", "title": "Ready: Other"}
    lab.state["scratch"] = later = [NEWS, {**NEWS, "at": 6}, other]
    lab.news_at = 5
    fleet._landed(lab, {"scratch": later})
    assert [m["tag"] for m in pushed] == ["scratch:lab:other"] and lab.news_at == 7
    assert [m["tag"] for m in fleet.news()] == ["scratch:lab:other"]
    # Archived, the name is still the hub's (its old link, Restore and Delete).
    (tmp_path / "lab:wip").rename(tmp_path / ".archive")
    (tmp_path / ".archive" / "lab:wip").mkdir()
    assert fleet.folder("lab:wip") is None
    assert fleet.folder("lab:other")[1] == "other"
    assert fleet.route("lab:wip")[1] == "wip"  # a pane or session id is never a folder


@pytest.mark.parametrize("path", [
    "/scratch/lab:wip/../../api/state", "/scratch/lab:..%2fapi/", "/scratch/lab:%2e%2e/x",
    "/scratch/lab:/", "/scratch/lab:.archive/x", "/scratch/lab:wip/%2e%2e/x",
    "/api/scratch/lab:../pane"])
def test_scratch_paths_never_climb(path):
    seen = []
    r = proxy(fleet_with(lambda q: seen.append(q) or peer(q))).get(path)
    assert r.status_code == 404
    assert seen == []


def test_a_move_names_one_machine():
    seen = []
    client = proxy(fleet_with(lambda q: seen.append(q) or peer(q)))
    client.put("/api/scratch/lab:wip/pane", json={"pane": "lab:%7", "birth": "3"})
    assert json.loads(seen[-1].content) == {"pane": "%7", "birth": "3"}
    peers_ = fleet_with(peer)
    peers_.peers["gpu"] = peers.Peer("gpu", "http://gpu.test")
    r = proxy(peers_).put("/api/scratch/lab:wip/pane", json={"pane": "gpu:%7", "birth": "3"})
    assert r.status_code == 400


PROBE = """
import json, sys
from types import SimpleNamespace
from fastapi.testclient import TestClient
sys.path.insert(0, sys.argv[2])
from test_peer_scratch import fleet_with, peer
from openbus import server
asked = []
def lab(request):
    asked.append(request.url.path)
    return peer(request)
server.app.state.watcher = SimpleNamespace(states=[], pane_birth=lambda _: None,
                                           state_version=lambda: 1, booted=lambda: True)
server.accounts.report = lambda *_: {"profiles": []}
server.scratch_sidecars.browser = lambda: None
server.agent_history.reconcile = lambda: None
server.app.state.history = server.History(server.Path(sys.argv[1]))
fleet = server.app.state.fleet = fleet_with(lab)
fleet.scratch_root = server.scratch.configured()
c = TestClient(server.app, follow_redirects=False)
out = {}
gallery = c.get("/scratch/").text
out["gallery"] = sorted(("mine", "lab:wip"), key=lambda n: gallery.find(f'data-name="{n}"'))
out["thumb_link"] = 'href="lab%3Awip/"' in gallery and 'data-pane="lab:%9"' in gallery
page = c.get("/scratch/lab:wip/")
out["page"] = [page.status_code, page.headers.get("content-security-policy"),
               page.headers.get("cache-control"), page.headers.get("etag")]
out["sandbox"] = server.scratch.SANDBOX
out["climb"] = c.get("/scratch/lab:wip/%2e%2e/%2e%2e/api/state").status_code
out["links"] = c.get("/api/panes/lab%3A%259/scratch").json()
server.app.state.watcher.booted = lambda: False  # the hub starting: lab answers for its own
out["links_starting"] = c.get("/api/panes/lab%3A%259/scratch").status_code
server.app.state.watcher.booted = lambda: True
out["mine"] = [p["title"] for p in c.get("/api/panes/%259/scratch").json()]
out["listing"] = [p["name"] for p in c.get("/api/scratch").json()["pages"]]
del asked[:]
out["unopened"] = [p["href"] for p in c.get("/api/recent").json()["scratch"]]
c.get("/scratch/lab:wip/", headers={"Sec-Fetch-Dest": "iframe"})
c.get("/scratch/mine/", headers={"Sec-Fetch-Dest": "iframe"})
out["recent"] = [p["href"] for p in c.get("/api/recent").json()["scratch"]]
out["recent_asks"] = sorted({p for p in asked if p.startswith("/api/")})
queued, queue = [], server.scratch_sidecars.queue
server.scratch_sidecars.queue = lambda *_a, **_k: queued.append(1)
mine = c.get("/api/scratch/recent", params={"visit": ["9e9:lab:own"], "n": 1}).json()["pages"]
out["for_a_hub"] = [[p["href"], p["at"]] for p in mine] + queued
server.scratch_sidecars.queue = queue
out["bad_visit"] = [c.get("/api/scratch/recent", params={"visit": v}).status_code
                    for v in ("wip", "nan:wip")]
out["act"] = c.post("/api/scratch", json={"action": "archive", "names": ["lab:wip"]}).json()
# A peer that fails leaves the hub's half done, and says so (the client still offers Undo).
mixed = c.post("/api/scratch", json={"action": "archive", "names": ["mine", "lab:boom"]}).json()
out["mixed"] = [mixed["done"], list(mixed["failed"])]
out["all_failed"] = c.post("/api/scratch",
                           json={"action": "archive", "names": ["lab:boom"]}).status_code
# The hub's own folder lab:own is archived here, never sent to lab as its "own".
out["own"] = c.post("/api/scratch", json={"action": "archive", "names": ["lab:own"]}).json()
# Whose a page was as it was picked holds, whatever folder has its name by now.
(server.Path(fleet.scratch_root) / "lab:wip").mkdir()
act = lambda name, machine, action="archive": c.post("/api/scratch", json={
    "action": action, "names": [name], "machines": {name: machine}})
out["picked_lab"] = act("lab:wip", "lab").json()
out["still_here"] = (server.Path(fleet.scratch_root) / "lab:wip").is_dir()
out["undo_lab"] = act("lab:wip", "lab", "unarchive").json()
out["picked_hub"] = act("lab:gone", "").json()  # the hub's, gone since: never lab's "gone"
out["stale"] = [act("lab:wip", "gpu").status_code, act("mine", "lab").status_code]
print(json.dumps(out))
"""


def test_the_hub_serves_its_peers_scratch(tmp_path):
    root = tmp_path / "scratch"
    (root / "mine").mkdir(parents=True)
    (root / "mine" / "index.html").write_text("<title>Mine</title>")
    (root / "mine" / "meta.json").write_text(json.dumps({"pane": "%9"}))
    (root / "lab:own").mkdir()
    (root / "lab:own" / "index.html").write_text("<title>Own</title>")
    env = {**os.environ, "AGENT_HISTORY_DIR": "/nonexistent", "TMUXRC_SCRATCH_DIR": str(root),
           "TMUXRC_PEERS": ""}
    out = json.loads(subprocess.run(
        [sys.executable, "-c", PROBE, str(tmp_path / "h.db"), os.path.dirname(__file__)],
        stdout=subprocess.PIPE, text=True, check=True, env=env, timeout=60).stdout)
    assert out["gallery"] == ["lab:wip", "mine"]  # in progress first, wherever it is
    assert out["thumb_link"]
    # The hub's sandbox and no-store, never the peer's policy, cache or validators.
    assert out["page"] == [202, out["sandbox"], "no-store, must-revalidate", None]
    assert out["climb"] == 404
    # lab's %9 is lab:%9 here, and the hub's own %9 never gets lab's page.
    assert out["links"] == [{"title": "A chart", "href": "lab%3Awip/", "at": 2000.0,
                             "pending": True, "updating": "", "thumb": None}]
    assert out["links_starting"] == 200
    assert "A chart" not in out["mine"]
    # what the hub lists for a hub: its own, never a peer's
    assert sorted(out["listing"]) == ["lab:own", "mine"]
    # A peer's changed page is Recent before it is opened here, then dated by the opening.
    assert "lab%3Awip/" in out["unopened"]
    assert out["recent"][:2] == ["mine/", "lab%3Awip/"]
    # Read from lab's own Recent: never its gallery, which would queue every preview there.
    assert out["recent_asks"] == ["/api/scratch/recent"]
    assert out["for_a_hub"] == [["lab%3Aown/", 9e9]]
    assert out["bad_visit"] == [422, 422]
    assert out["picked_lab"] == out["undo_lab"] == {"done": ["lab:wip"]}
    assert out["still_here"]
    assert out["picked_hub"] == {"done": []}
    assert out["stale"] == [400, 400]
    assert out["act"] == {"done": ["lab:wip"]}
    assert out["mixed"] == [["mine"], ["lab"]]
    assert out["all_failed"] == 502
    assert out["own"] == {"done": ["lab:own"]}
    assert (root / ".archive" / "lab:own" / "index.html").exists()


def test_a_scratch_move_names_one_machine():
    # A bare folder or pane is the hub's: one beside a peer's is refused, never forwarded.
    client = proxy(fleet_with(peer))
    for path, pane in [("/api/scratch/wip/pane", "lab:%9"), ("/api/scratch/lab:wip/pane", "%9")]:
        r = client.put(path, json={"pane": pane, "birth": "9"})
        assert (r.status_code, r.text) == (400, "One request, one machine")
