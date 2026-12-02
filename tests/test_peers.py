"""The hub's view of other machines (openbus/peers.py): ids, routing, and following state."""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from openbus import peers

STATE = {"version": 7, "panes": [{"pane_id": "%3", "session": "main", "tool": "claude"}]}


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
    assert fleet.panes() == [{"pane_id": "lab:%3", "session": "lab:main", "tool": "claude",
                              "machine": "lab"}]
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
    # Sessions: lab's own defaults, prefixed; one equal to lab's global default says nothing.
    assert merged["sessions"] == {"lab:exp": {"claude": "lab:/home/u/.claude-w"}}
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
