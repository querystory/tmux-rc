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
    # A quota restart names its pane inside `replace`.
    client.post("/api/windows", json={"session": "lab:main", "launcher": "Agy",
                                      "replace": ["lab:%3", "41"]})
    assert json.loads(seen.pop().content) == {"session": "main", "launcher": "Agy",
                                              "replace": ["%3", "41"]}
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
                      ("/api/windows?machine=lab", {"session": "other:main"}),
                      ("/api/windows", {"session": "other:main", "replace": ["lab:%3", "41"]})):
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
    assert fleet.machines("hub")[1] == {"name": "lab", "online": False, "error": lab.error,
                                        "stale": False, "booted": False}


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
    # Sessions: lab's own defaults, prefixed; its global one (a new session there) as "lab:".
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
    # Two peers on one login that the hub lacks share one account too.
    merged = peers.merge_accounts(HUB, {"lab": LAB, "gpu": {"profiles": [
        profile("/home/u/.claude-x", "Lab only", "ccc", 0, ["%5"])]}})
    lab_only = merged["profiles"][2]
    assert lab_only["panes"] == ["lab:%4", "gpu:%5"]
    assert lab_only["also"] == ["gpu:/home/u/.claude-x"]
    assert len(merged["profiles"]) == 3


def test_two_dirs_on_one_login_on_a_peer_stay_apart():
    # As the hub keeps its own two apart (accounts.same_as): each dir is named as it is.
    lab = {"profiles": [profile("/home/u/.claude", "Work", "aaa", 0, ["%3"]),
                        profile("/home/u/.claude-demo", "Demo", "aaa", 0, ["%4"])]}
    work, _, demo = peers.merge_accounts(HUB, {"lab": lab})["profiles"]
    assert work["on"] == {"": "/home/u/.claude", "lab": "/home/u/.claude"}
    assert demo["dir"] == "lab:/home/u/.claude-demo"
    assert demo["on"] == {"lab": "/home/u/.claude-demo"}
    # A third machine on that login still joins the hub's account.
    gpu = {"profiles": [profile("/home/u/.claude", "Work", "aaa", 0, ["%5"])]}
    work = peers.merge_accounts(HUB, {"lab": lab, "gpu": gpu})["profiles"][0]
    assert work["on"]["gpu"] == "/home/u/.claude"


def test_an_offline_peer_leaves_the_hubs_accounts_as_they_are():
    merged = peers.merge_accounts(HUB, {})
    assert [p["panes"] for p in merged["profiles"]] == [["%1"], ["%2"]]
    fleet = fleet_with(lambda r: pytest.fail("an offline peer is not asked"))
    assert asyncio.run(fleet.fetch("/api/accounts")) == {}  # never answered: state is None


def test_fetch_asks_each_online_peer_and_drops_a_failure():
    def peer(request):
        if request.url.host == "gpu.test":
            return httpx.Response(500)
        return httpx.Response(200, json={"profiles": [], "asked": request.url.path,
                                         "past": request.url.params.get("past")})
    fleet = peers.Fleet(peers.parse("lab=http://lab.test:1 gpu=http://gpu.test:1"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(peer))
    for p in fleet.peers.values():
        p.state = STATE
    assert asyncio.run(fleet.fetch("/api/usage", past=3)) == {
        "lab": {"profiles": [], "asked": "/api/usage", "past": "3"}}


def test_agys_launcher_and_credits_are_each_machines_own():
    def agy(**kw):
        return profile("/home/u/.gemini", "u@example.com", "ggg", 0, ["%7"],
                       provider="antigravity") | kw
    row = {"provider": "antigravity", "family": "Gemini", "dirs": ["/home/u/.gemini"],
           "panes": ["%7"], "windows": [{"pct": 100}]}
    merged = peers.merge_accounts({"profiles": [agy()]}, {"lab": {"profiles": [
        agy(credits_off=True)]}})
    assert merged["profiles"][0]["credits_off_on"] == ["lab"]
    out, = peers.merge_usage(merged, [row], {"lab": [{**row, "adc": "Agy (gcloud)"}]})
    assert (out["adc_on"], "adc" in out) == ({"lab": "Agy (gcloud)"}, False)
    # The hub's launcher stays the hub's, and lab's reading in for the hub's keeps both.
    out, = peers.merge_usage(merged, [{**row, "adc": "Mine", "windows": []}],
                             {"lab": [{**row, "adc": "Theirs"}]})
    assert out["adc_on"] == {"": "Mine", "lab": "Theirs"}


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
    # One Google login meters each model family apart: both rows stay, offline peers or not.
    google = [{"provider": "antigravity", "family": f, "dirs": ["/home/u/.gemini"], "panes": []}
              for f in ("claude", "gemini")]
    assert peers.merge_usage(merged, google, {}) == google
    # No profile owns a Google dir: the same login on lab is the hub's meter, by its email.
    mail = [{**g, "name": "u@example.com"} for g in google]
    there = [{**g, "panes": ["%5"]} for g in mail]
    assert [(r["dirs"], r["panes"]) for r in peers.merge_usage(merged, mail, {"lab": there})] \
        == [(["/home/u/.gemini", "lab:/home/u/.gemini"], ["lab:%5"])] * 2
    # The hub could not read the plan, lab could: lab's reading fills the hub's meter.
    blind = [{**local[0], "windows": [], "error": "unavailable"}]
    out = peers.merge_usage(merged, blind, {"lab": lab[:1]})
    assert out == [{**lab[0], "dirs": ["/home/u/.claude"], "panes": ["%1", "lab:%3"]}]
    # Two dirs on the hub's login there: one meter, the second its own account on the hub.
    lab2 = {"profiles": [profile("/home/u/.claude-w", "Work", "aaa", 0, ["%3"]),
                         profile("/home/u/.claude-x", "Work 2", "aaa", 1, ["%4"])]}
    merged = peers.merge_accounts(HUB, {"lab": lab2})
    both = [{**row("/home/u/.claude-w", ["%3"]), "dirs": ["/home/u/.claude-w",
                                                           "/home/u/.claude-x"]}]
    out = peers.merge_usage(merged, local[:1], {"lab": both})
    assert [(r["dirs"], r["panes"]) for r in out] == [
        (["/home/u/.claude", "lab:/home/u/.claude-x"], ["%1", "lab:%3"])]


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
