"""Reaching a peer behind an identity-aware proxy as the user (openbus/peer_auth.py and its
use in openbus/peers.py). Every token endpoint and proxy here is an httpx.MockTransport."""

import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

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
    TestClient(app).get("/api/panes/lab%3A%253/live",
                        headers={"authorization": "Bearer x", "cookie": "hub-session=x",
                                 "x-tunnel-secret": "hub-only"})
    assert not {"authorization", "cookie", "x-tunnel-secret"} & set(seen[0].headers)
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
    assert fleet.machines("hub")[1] == {"name": "lab", "online": False, "error": error,
                                        "stale": False, "booted": False}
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
    for not_state in (httpx.Response(200, text="<html>sign in</html>"), httpx.Response(204)):
        assert asyncio.run(verdict(lambda r, a=not_state: a)) == (
            "answered, but not with tmux-rc's state")


def test_a_refused_login_drops_the_peers_panes_at_once(signed_in, monkeypatch):
    """The grace rides out a blip, not a refusal: the phone says so right away."""
    monkeypatch.setattr(peers, "RETRY", 0.01)
    answers = [httpx.Response(200, json=STATE)]
    fleet = iap_fleet(lambda r: answers.pop(0) if answers else httpx.Response(403))

    async def go():
        task = asyncio.create_task(fleet.run())
        for _ in range(100):
            await asyncio.sleep(0.01)
            if fleet.peers["lab"].error:
                break
        task.cancel()
    asyncio.run(go())
    lab = fleet.peers["lab"]
    assert (lab.state, lab.error) == (None, peer_auth.REFUSED)
    assert fleet.machines("hub")[1]["online"] is False


@pytest.mark.parametrize("answer", ["good", "wrong-state", "denied"])
def test_login_paste_flow(signed_in, tmp_path, monkeypatch, answer):
    """The pasted redirect must carry this login's state and a code before any token
    exchange; the exchange proves PKCE on the same redirect URI, and only then is the login
    replaced, privately."""
    saved = tmp_path / "peer-iap.json"
    before = saved.read_text()
    said, posts, sent = [], [], {}
    monkeypatch.setattr(peer_auth, "say", said.append)

    def paste(_prompt):
        url = next(w for line in said for w in line.split()
                   if urlsplit(w).hostname == "accounts.google.com")
        sent.update(q := {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()})
        reply = {"good": {"state": q["state"], "code": "c0de"},
                 "wrong-state": {"state": "forged", "code": "c0de"},
                 "denied": {"state": q["state"], "error": "access_denied"}}[answer]
        return q["redirect_uri"] + "?" + "&".join(f"{k}={v}" for k, v in reply.items())

    def token(url, data, timeout):
        posts.append(data)
        return httpx.Response(200, json={"refresh_token": "refresh-new",
                                         "id_token": "h." + base64.urlsafe_b64encode(
                                             b'{"email":"me@example.com"}').decode() + ".s"})
    monkeypatch.setattr("builtins.input", paste)
    monkeypatch.setattr(peer_auth.httpx, "post", token)
    rc = peer_auth.login(paste=True, token_path=saved)
    if answer != "good":
        assert (rc, posts, saved.read_text()) == (1, [], before)
        return
    assert rc == 0 and len(posts) == 1
    assert posts[0]["redirect_uri"] == sent["redirect_uri"]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(posts[0]["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert (sent["code_challenge"], sent["code_challenge_method"]) == (challenge, "S256")
    assert json.loads(saved.read_text()) == {"client_id": "hub-client",
                                             "refresh_token": "refresh-new"}
    assert saved.stat().st_mode & 0o777 == 0o600
