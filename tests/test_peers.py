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
                                        "stale": False, "booted": False}


# ── accounts and usage across machines ──────────────────────────────────────────

def profile(dir_, name, identity, color=0, panes=(), **more):
    return {"dir": dir_, "tilde": dir_.replace("/home/u", "~"), "provider": "claude", "name": name,
            "color": color, "panes": list(panes), "signed_in": True, "default": False,
            "identity": identity, "same_as": [], **more}


HUB = {"profiles": [profile("/home/u/.claude", "Work", "aaa", 0, ["%1"], default=True),
                    profile("/home/u/.claude-home", "Home", "bbb", 1, ["%2"])],
       "sessions": {}, "shared": {"claude": {}}}
LAB = {"profiles": [profile("/home/u/.claude-w", "Work", "aaa", 0, ["%3"]),  # the hub's login
                    profile("/home/u/.claude", "Lab only", "ccc", 0, ["%4"], default=True)],
       "sessions": {"": {"claude": "/home/u/.claude"}, "main": {"claude": "/home/u/.claude"},
                    "exp": {"claude": "/home/u/.claude-w"}}}


def test_same_login_on_two_machines_is_one_account():
    merged = peers.merge_accounts(HUB, {"lab": LAB})
    work, home, lab_only = merged["profiles"]
    # Matched by identity, whatever its dir on lab: one account, both machines' panes.
    assert (work["name"], work["panes"]) == ("Work", ["%1", "lab:%3"])
    assert work["on"] == {"": "/home/u/.claude", "lab": "/home/u/.claude-w"}
    assert work["also"] == ["lab:/home/u/.claude-w"]
    assert home["on"] == {"": "/home/u/.claude-home"} and home["panes"] == ["%2"]
    # A login only lab has is its own account, named and keyed for lab, in a free colour.
    assert lab_only["dir"] == "lab:/home/u/.claude" and lab_only["tilde"] == "lab:~/.claude"
    assert (lab_only["name"], lab_only["machine"]) == ("Lab only · lab", "lab")
    assert lab_only["panes"] == ["lab:%4"]
    assert lab_only["color"] == 2 and lab_only["default"] is False
    assert lab_only["on"] == {"lab": "/home/u/.claude"}
    # Each machine's standard dir, for a new window there that names no account.
    assert (work["default_on"], home["default_on"], lab_only["default_on"]) == ([""], [], ["lab"])
    # agy's credits setting is per dir: a pane reads its own machine's.
    lab_off = {"profiles": [{**LAB["profiles"][0], "credits_off": True}]}
    assert peers.merge_accounts(HUB, {"lab": lab_off})["profiles"][0]["credits_off_on"] == ["lab"]
    # Sessions: lab's defaults as lab resolves them, prefixed; its global one under "lab:".
    assert merged["sessions"] == {"lab:": {"claude": "lab:/home/u/.claude"},
                                  "lab:main": {"claude": "lab:/home/u/.claude"},
                                  "lab:exp": {"claude": "lab:/home/u/.claude-w"}}
    assert merged["shared"] == HUB["shared"]


def test_identity_not_name_or_dir_matches():
    other = {"profiles": [profile("/home/u/.claude", "Work", "zzz", 0, ["%9"]),  # same name and dir
                          profile("/home/u/.codex", "Codex", None, 0, ["%8"], provider="codex")]}
    merged = peers.merge_accounts(HUB, {"gpu": other})
    names = [p["name"] for p in merged["profiles"]]
    assert names == ["Work", "Home", "Work · gpu", "Codex · gpu"]  # no identity: never merged
    # A Codex login is matched like a Claude one: by its identity, on any machine.
    codex = profile("/home/u/.codex", "Codex", "ddd", 2, ["%6"], provider="codex")
    hub = {**HUB, "profiles": [*HUB["profiles"], codex]}
    gpu = {"profiles": [profile("/home/u/.codex-w", "Codex", "ddd", 0, ["%7"], provider="codex")]}
    merged = peers.merge_accounts(hub, {"gpu": gpu})
    assert [p["name"] for p in merged["profiles"]] == ["Work", "Home", "Codex"]
    assert merged["profiles"][2]["panes"] == ["%6", "gpu:%7"]
    # Two peers on one login that the hub lacks share one account too.
    merged = peers.merge_accounts(HUB, {"lab": LAB, "gpu": {"profiles": [
        profile("/home/u/.claude-x", "Lab only", "ccc", 0, ["%5"])]}})
    lab_only = merged["profiles"][2]
    assert lab_only["panes"] == ["lab:%4", "gpu:%5"]
    assert lab_only["also"] == ["gpu:/home/u/.claude-x"]
    assert len(merged["profiles"]) == 3


def test_two_dirs_on_one_login_on_a_peer_stay_two_choices():
    lab = {"profiles": [profile("/home/u/.claude", "Work", "aaa", 0, ["%3"]),
                        profile("/home/u/.claude-work", "Work", "aaa", 0, ["%4"])]}
    work, _, second = peers.merge_accounts(HUB, {"lab": lab})["profiles"]
    assert work["on"] == {"": "/home/u/.claude", "lab": "/home/u/.claude"}
    assert second["on"] == {"lab": "/home/u/.claude-work"} and second["panes"] == ["lab:%4"]
    # Each still knows the other is the same login: Move between them says it keeps the limits.
    lab["profiles"][0]["same_as"] = ["/home/u/.claude-work"]
    lab["profiles"][1]["same_as"] = ["/home/u/.claude"]
    work, _, second = peers.merge_accounts(HUB, {"lab": lab})["profiles"]
    assert work["same_as"] == ["lab:/home/u/.claude-work"]
    assert second["same_as"] == ["/home/u/.claude"]  # lab's first dir is the hub's account now


def test_an_offline_peer_leaves_the_hubs_accounts_as_they_are():
    merged = peers.merge_accounts(HUB, {})
    assert [p["panes"] for p in merged["profiles"]] == [["%1"], ["%2"]]
    fleet = fleet_with(lambda r: pytest.fail("an offline peer is not asked"))
    assert asyncio.run(fleet.fetch("/api/accounts")) == {}  # never answered: state is None


def test_fetch_asks_each_online_peer_and_drops_a_failure():
    def peer(request):
        if request.url.host == "gpu.test":
            return httpx.Response(500)
        if request.url.host == "odd.test":  # answers, but nothing the merges can read
            return httpx.Response(200, json={"profiles": [profile("/x", "X", ["id"])]}
                                  if request.url.path == "/api/accounts"
                                  else {"accounts": [{"provider": "agy", "family": []}]})
        if request.url.host == "odder.test":  # a window whose history is not one
            return httpx.Response(200, json={"accounts": [{"provider": "claude",
                                                           "windows": [{"past": [None]}]}]})
        return httpx.Response(200, json={"profiles": [], "asked": request.url.path,
                                         "past": request.url.params.get("past")})
    fleet = peers.Fleet(peers.parse("lab=http://lab.test:1 gpu=http://gpu.test:1 "
                                    "odd=http://odd.test:1 odder=http://odder.test:1"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(peer))
    for p in fleet.peers.values():
        p.state = STATE
    assert asyncio.run(fleet.fetch("/api/usage", past=3)) == {
        "lab": {"profiles": [], "asked": "/api/usage", "past": "3"}}
    assert list(asyncio.run(fleet.fetch("/api/accounts"))) == ["lab"]


def test_usage_is_one_meter_per_login():
    merged = peers.merge_accounts(HUB, {"lab": LAB})
    def row(d, panes):
        return {"provider": "claude", "dirs": [d], "panes": panes, "windows": [{"pct": 10}]}
    local = [row("/home/u/.claude", ["%1"]), row("/home/u/.claude-home", ["%2"])]
    lab = [row("/home/u/.claude-w", ["%3"]), row("/home/u/.claude", ["%4"])]
    out = peers.merge_usage(merged, local, {"lab": lab})
    # lab's Work meter is the hub's (one plan): dropped, its pane joins the hub's row.
    assert [(r["dirs"], r["panes"]) for r in out] == [
        (["/home/u/.claude"], ["%1", "lab:%3"]), (["/home/u/.claude-home"], ["%2"]),
        (["lab:/home/u/.claude"], ["lab:%4"])]
    assert peers.merge_usage(merged, local, {}) == local
    # The hub's meter has no reading yet: lab's is used, still on one row with both panes.
    blank = [{"provider": "claude", "dirs": ["/home/u/.claude"], "panes": ["%1"], "windows": [],
              "error": "no data yet"}]
    (work,) = peers.merge_usage(merged, blank, {"lab": lab[:1]})
    assert (work["windows"], work["panes"]) == ([{"pct": 10}], ["%1", "lab:%3"])
    assert "error" not in work
    # The hub's read failed and it kept its last windows (as_of): lab's fresh reading wins.
    # The hub's agy launcher stays its own; a peer's never comes along.
    # Nor does its markup.
    cached = [{**blank[0], "windows": [{"pct": 5}], "as_of": 1, "adc": "hub-adc"}]
    (work,) = peers.merge_usage(merged, cached, {"lab": [{**lab[0], "adc": "lab-adc",
                                                          "chip": "<b>x</b>"}]})
    assert (work["windows"], work["adc"], "chip" in work) == ([{"pct": 10}], "hub-adc", False)


def test_a_shared_meter_keeps_a_peers_second_dir_on_that_login():
    lab = {"profiles": [profile("/home/u/.claude", "Work", "aaa", 1, ["%3"]),
                        profile("/home/u/.claude-work", "Work", "aaa", 0, ["%4"])]}
    merged = peers.merge_accounts(HUB, {"lab": lab})
    local = [{"provider": "claude", "dirs": ["/home/u/.claude"], "panes": ["%1"], "windows": []}]
    row = {"provider": "claude", "dirs": ["/home/u/.claude", "/home/u/.claude-work"],
           "panes": ["%3", "%4"], "windows": [{"pct": 10}]}
    (work, *_) = peers.merge_usage(merged, local, {"lab": [row]})
    assert work["dirs"] == ["/home/u/.claude", "lab:/home/u/.claude-work"]
    assert work["windows"] == [{"pct": 10}] and work["panes"] == ["%1", "lab:%3", "lab:%4"]


def test_a_peers_scratch_card_wears_the_hubs_account_and_its_machines_colour():
    raw = {"name": "wip", "title": "WIP", "href": "wip/", "created": 1.0, "updated": 2.0,
           "account": "Work", "color": 4, "tool": "claude"}
    c = peers.card(raw, "lab", 2)
    assert (c["machine"], c["machine_color"], c["color"]) == ("lab", 2, 4)
    remote = {"lab": {"profiles": [{"name": "Work", "dir": "/home/u/.claude"}]}}
    on = {"": "/x", "lab": "/home/u/.claude"}
    merged = {"profiles": [{"name": "Team", "color": 1, "on": on}]}
    assert {k: peers.rename_accounts([c], merged, remote)[0][k] for k in ("account", "color")} \
        == {"account": "Team", "color": 1}
    # An account the hub can't place keeps its name, and none of the peer's colour.
    assert peers.rename_accounts([c], {"profiles": []}, remote)[0]["color"] is None
    # Two of lab's logins named "Work": the card's pane says which, else it stays uncoloured.
    on2 = {"": "/y", "lab": "/home/u/.claude-2"}
    merged["profiles"].append({"name": "Other", "color": 3, "on": on2})
    remote["lab"]["profiles"] = [{"name": "Work", "dir": "/home/u/.claude", "panes": []},
                                 {"name": "Work", "dir": "/home/u/.claude-2", "panes": ["%9"]}]
    assert peers.rename_accounts([c], merged, remote)[0]["color"] is None
    assert peers.rename_accounts([{**c, "pane": "lab:%9"}], merged, remote)[0]["color"] == 3


def test_fetch_leaves_out_a_peer_slower_than_its_deadline(monkeypatch):
    async def peer(request):
        if request.url.host == "gpu.test":
            await asyncio.sleep(10)
        return httpx.Response(200, json={"profiles": []})
    monkeypatch.setattr(peers, "FETCH", 0.05)
    fleet = peers.Fleet(peers.parse("lab=http://lab.test:1 gpu=http://gpu.test:1"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(peer))
    for p in fleet.peers.values():
        p.state = STATE
    assert asyncio.run(fleet.fetch("/api/accounts")) == {"lab": {"profiles": []}}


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


def test_a_google_login_keeps_a_meter_per_pool_and_is_one_login_across_machines():
    def row(d, family, panes):
        return {"provider": "antigravity", "dirs": [d], "name": "someone@example.com",
                "family": family, "panes": panes, "windows": [{"pct": 10}]}
    agy = "/home/u/.gemini/antigravity-cli"
    lab = [row(agy, "Claude", ["%3"]), row(agy, "Gemini", ["%3"])]
    out = peers.merge_usage({"profiles": []}, [], {"lab": lab})
    assert [(r["family"], r["dirs"]) for r in out] == [
        ("Claude", [f"lab:{agy}"]), ("Gemini", [f"lab:{agy}"])]
    # Signed in on the hub too: the same plan, so lab's panes join the hub's meters.
    out = peers.merge_usage({"profiles": []}, [row(agy, "Gemini", ["%1"])], {"lab": lab})
    assert [(r["family"], r["panes"]) for r in out] == [
        ("Gemini", ["%1", "lab:%3"]), ("Claude", ["lab:%3"])]
