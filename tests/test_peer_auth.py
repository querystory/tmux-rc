"""Reaching a peer behind an identity-aware proxy as the user (openbus/peer_auth.py and its
use in openbus/peers.py). Every token endpoint and proxy here is an httpx.MockTransport."""

import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openbus import peer_auth, peers

STATE = {"version": 1, "panes": []}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def signed_in(tmp_path, monkeypatch):
    """A configured desktop client and a saved login, and a token endpoint that counts."""
    client = tmp_path / "client.json"
    client.write_text(json.dumps({"installed": {"client_id": "hub-client",
                                                "client_secret": "not-secret"}}))
    monkeypatch.setenv(peer_auth.CLIENT_VAR, str(client))
    saved = tmp_path / "peer-iap.json"
    saved.write_text(json.dumps({"client_id": "hub-client", "refresh_token": "refresh-1"}))
    mints = []

    def token(request):
        form = dict(x.split("=") for x in request.content.decode().split("&"))
        mints.append(form)
        return httpx.Response(200, json={"id_token": f"id-{len(mints)}", "expires_in": 3600})
    clock = Clock()
    signer = peer_auth.Signer(saved, clock, httpx.MockTransport(token))
    monkeypatch.setattr(peer_auth, "SIGNER", signer)
    return signer, clock, mints


def iap_fleet(handler):
    fleet = peers.Fleet(peers.parse("lab=iap+https://lab.example.com"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return fleet


def test_parse_iap_scheme():
    lab, plain = peers.parse("lab=iap+https://lab.example.com/ gpu=https://gpu.example.com")
    assert (lab.url, lab.iap, plain.iap) == ("https://lab.example.com", True, False)
    with pytest.raises(ValueError, match="TMUXRC_PEERS"):
        peers.parse("lab=iap+ftp://x")


def test_token_is_cached_until_near_expiry(signed_in):
    signer, clock, mints = signed_in

    async def go():
        a = await signer.headers()
        clock.now += 3600 - peer_auth.MARGIN - 1  # still inside the margin
        b = await signer.headers()
        clock.now += 2  # now within five minutes of expiry
        c = await signer.headers()
        return a, b, c
    a, b, c = asyncio.run(go())
    assert a == b == {"Authorization": "Bearer id-1"}
    assert c == {"Authorization": "Bearer id-2"}
    assert [m["grant_type"] for m in mints] == ["refresh_token"] * 2
    assert mints[0]["refresh_token"] == "refresh-1"


def test_concurrent_peers_share_one_mint(signed_in):
    signer, _, mints = signed_in

    async def go():
        return await asyncio.gather(*(signer.headers() for _ in range(5)))
    assert len({h["Authorization"] for h in asyncio.run(go())}) == 1
    assert len(mints) == 1


def test_a_new_login_drops_the_cached_token(signed_in):
    signer, _, mints = signed_in

    async def go():
        a = await signer.headers()
        peer_auth._write_private(signer.token_path,  # what `make peer-login` does, elsewhere
                                 {"client_id": "hub-client", "refresh_token": "refresh-2"})
        return a, await signer.headers()
    a, b = asyncio.run(go())
    assert (a, b) == ({"Authorization": "Bearer id-1"}, {"Authorization": "Bearer id-2"})
    assert mints[-1]["refresh_token"] == "refresh-2"
    assert signer.token_path.stat().st_mode & 0o777 == 0o600


def test_no_login_or_revoked_grant_is_login_needed(signed_in, tmp_path):
    signer, _, _ = signed_in
    signer.token_path = tmp_path / "missing.json"
    with pytest.raises(peer_auth.AuthError, match="make peer-login"):
        asyncio.run(signer.headers())
    revoked = peer_auth.Signer(tmp_path / "peer-iap.json", Clock(), httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": "invalid_grant"})))
    with pytest.raises(peer_auth.AuthError, match="make peer-login"):
        asyncio.run(revoked.headers())


def test_state_poll_and_forward_carry_the_token(signed_in, monkeypatch):
    monkeypatch.setattr(peers, "RETRY", 0.01)
    seen, polls = [], [httpx.Response(200, json=STATE)]

    def proxy(request):
        seen.append(request)
        if request.url.path != "/api/state":
            return httpx.Response(200, json={})
        if polls:
            return polls.pop()
        raise httpx.ConnectError("held")  # a mock answers at once: stand in for the hold
    fleet = iap_fleet(proxy)

    async def poll():
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fleet.peers["lab"].state:
                break
        task.cancel()
    asyncio.run(poll())
    app = FastAPI()
    app.state.fleet = fleet
    app.add_middleware(peers.PeerProxy)
    TestClient(app).post("/api/panes/lab%3A%253/send", json={"text": "hi"},
                         headers={"authorization": "Bearer the-phones-own"})
    assert {r.headers["authorization"] for r in seen} == {"Bearer id-1"}
    assert seen[-1].url.raw_path == b"/api/panes/%253/send"


def test_plain_peer_gets_no_token_and_no_forwarded_credential(signed_in):
    _, _, mints = signed_in
    seen = []
    fleet = peers.Fleet(peers.parse("lab=http://lab.test:18030"))
    fleet.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: seen.append(r) or httpx.Response(200, json={})))
    app = FastAPI()
    app.state.fleet = fleet
    app.add_middleware(peers.PeerProxy)
    TestClient(app).get("/api/panes/lab%3A%253/live", headers={"authorization": "Bearer x"})
    assert "authorization" not in seen[0].headers
    assert mints == []


@pytest.mark.parametrize(("answer", "error"), [
    (httpx.Response(302, headers={"location": "https://accounts.google.com/o/oauth2/v2/auth"}),
     peer_auth.LOGIN),
    (httpx.Response(401), peer_auth.LOGIN),
    (httpx.Response(403), peer_auth.REFUSED),
])
def test_proxy_answers_become_peer_errors(signed_in, monkeypatch, answer, error):
    monkeypatch.setattr(peers, "RETRY", 0.01)
    fleet = iap_fleet(lambda r: answer)

    async def go():
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fleet.peers["lab"].error:
                break
        task.cancel()
    asyncio.run(go())
    assert fleet.machines("hub")[1] == {"name": "lab", "online": False, "error": error}
    app = FastAPI()
    app.state.fleet = fleet
    app.add_middleware(peers.PeerProxy)
    r = TestClient(app).get("/api/panes/lab%3A%253/live")
    assert (r.status_code, r.text) == (502, f"Machine lab: {error}")


def test_a_401_drops_the_cached_token(signed_in):
    signer, _, mints = signed_in
    fleet = iap_fleet(lambda r: httpx.Response(401))

    async def go():
        await signer.headers()
        await peers.probe(fleet.peers["lab"], fleet.client)
        await signer.headers()
    asyncio.run(go())
    assert len(mints) == 2  # the probe used the cached token; the 401 made the next one fresh
    assert mints[-1]["refresh_token"] == "refresh-1"


def test_probe_verdicts(signed_in):
    lab = peers.parse("lab=iap+https://lab.example.com")[0]

    async def verdict(handler):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await peers.probe(lab, c)

    def down(request):
        raise httpx.ConnectError("no route to host")
    assert asyncio.run(verdict(lambda r: httpx.Response(200, json=STATE))) == "reachable"
    assert asyncio.run(verdict(lambda r: httpx.Response(403))) == peer_auth.REFUSED
    assert asyncio.run(verdict(down)) == "no route: no route to host"
