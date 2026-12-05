"""Sign the hub's requests to a peer behind an identity-aware proxy, as the user
(docs/design/peer-reachability.md).

A program cannot present the browser cookie a proxy such as Google IAP admits the phone
with. It can present an OIDC ID token. This one is minted for the user, not a service
account, so the proxy and any owner-only gate behind it admit the hub exactly as they
admit the user's phone, and the peer's audit log names the user.

The user signs in once (`make peer-login`) through Google's installed-app loopback flow
with a desktop OAuth client the deployment brings (TMUXRC_PEER_OAUTH_CLIENT names its
JSON file; the client is configuration, never code). Only the refresh token is kept, 0600
in ~/.config/tmux-rc, outside every checkout. ID tokens are minted from it, cached until
five minutes before they expire, and never logged.

Plain stdlib and httpx, no OAuth library: the flow is one redirect and two token
requests, and google-auth's refresh is synchronous, which would need a thread here.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
from dotenv import load_dotenv

from .config import dotenv_path

if TYPE_CHECKING:
    from collections.abc import Callable

CLIENT_VAR = "TMUXRC_PEER_OAUTH_CLIENT"  # path to the desktop OAuth client's JSON download
TOKEN_PATH = Path.home() / ".config/tmux-rc/peer-iap.json"
SCOPE = "openid email"  # an identity, not a cloud credential
MARGIN = 300.0  # mint a fresh ID token this long before the cached one expires
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
LOGIN = "login needed: run make peer-login"
REFUSED = "the proxy refused this account"


def say(text: str) -> None:
    """A CLI's output (login, doctor): the terminal, not the daemon's log."""
    sys.stdout.write(text + "\n")


class AuthError(Exception):
    """Why the hub cannot sign a request (or the proxy would not take it): a peer's error."""


def load_client() -> dict:
    path = os.environ.get(CLIENT_VAR, "").strip()
    if not path:
        raise AuthError(f"{CLIENT_VAR} is not set: point it at a desktop OAuth client's JSON")
    try:
        doc = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise AuthError(f"{CLIENT_VAR}: cannot read {path}: {type(e).__name__}") from e
    client = doc.get("installed", doc)  # Google's download nests it under "installed"
    if not client.get("client_id"):
        raise AuthError(f"{CLIENT_VAR}: {path} has no client_id")
    return {"auth_uri": AUTH_URI, "token_uri": TOKEN_URI, "client_secret": "", **client}


class Signer:
    """One cached ID token for the hub, shared by every peer behind the proxy: the login
    is the user's, not a peer's. The lock makes concurrent peers wait for one mint."""

    def __init__(self, token_path: Path = TOKEN_PATH, clock: Callable[[], float] = time.time,
                 transport: httpx.AsyncBaseTransport | None = None):
        self.token_path, self.clock, self.transport = token_path, clock, transport
        self._token: str | None = None
        self._expires = 0.0
        self._login: int | None = None  # the saved login's mtime the cached token came from
        self._lock: asyncio.Lock | None = None

    async def headers(self) -> dict:
        self._lock = self._lock or asyncio.Lock()
        async with self._lock:
            try:  # `make peer-login` runs in another process: a new login drops the cache
                login = self.token_path.stat().st_mtime_ns
            except OSError:
                login = None
            if (self._token is None or login != self._login
                    or self.clock() >= self._expires - MARGIN):
                self._token, self._expires = await self._mint()
                self._login = login
            return {"Authorization": f"Bearer {self._token}"}

    def forget(self) -> None:
        """The proxy turned the cached token away: the next request mints a new one."""
        self._token = None

    async def _mint(self) -> tuple[str, float]:
        client = load_client()
        try:
            saved = json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise AuthError(LOGIN) from None
        if not saved.get("refresh_token") or saved.get("client_id") != client["client_id"]:
            raise AuthError(LOGIN)  # never signed in, or signed in with another client
        now = self.clock()
        async with httpx.AsyncClient(transport=self.transport, timeout=10.0) as http:
            r = await http.post(client["token_uri"], data={
                "grant_type": "refresh_token", "refresh_token": saved["refresh_token"],
                "client_id": client["client_id"], "client_secret": client["client_secret"]})
        if r.status_code in (400, 401):  # invalid_grant: revoked, expired or reauth needed
            raise AuthError(LOGIN)
        r.raise_for_status()
        doc = r.json()
        if not doc.get("id_token"):
            raise AuthError(LOGIN)  # the grant lost its openid scope
        return doc["id_token"], now + float(doc.get("expires_in", 3600))


SIGNER = Signer()


async def headers_for(peer) -> dict:
    """What to add to every request to `peer`: nothing unless it sits behind the proxy."""
    return await SIGNER.headers() if peer.iap else {}


# ── peer-login ──────────────────────────────────────────────────────────────────


class _Catch(BaseHTTPRequestHandler):
    timeout = 5.0  # per socket: an idle browser preconnect must not hold the one-thread server

    def do_GET(self):
        if "code=" in self.path or "error=" in self.path:
            self.server.answer = self.path
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"tmux-rc: signed in. You can close this tab.\n")

    def log_message(self, *_):  # the request line carries the authorization code
        pass


def _write_private(path: Path, doc: dict) -> None:
    """mkstemp makes the file 0600 before the token is in it, and the rename swaps it in
    whole: an older, wider file never holds the new token, and the daemon never reads half."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f)
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _email(id_token: str) -> str:
    """For the confirmation line only: the token came straight from Google over TLS."""
    payload = id_token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get(
        "email", "?")


def login(*, paste: bool = False, token_path: Path = TOKEN_PATH) -> int:
    """Google's installed-app loopback flow, once per hub. Without a browser on this machine
    (over ssh, or --no-browser) it prints the URL; the browser elsewhere then fails to load
    the 127.0.0.1 redirect, and its address, pasted back here, carries the code."""
    client = load_client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(16)
    server = HTTPServer(("127.0.0.1", 0), _Catch)
    server.answer = None
    server.timeout = 1.0
    redirect = f"http://127.0.0.1:{server.server_port}/"
    url = client["auth_uri"] + "?" + urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
        "code_challenge": challenge.rstrip(b"=").decode(), "code_challenge_method": "S256"})
    say(f"Sign in to let this hub reach your peers as you:\n\n  {url}\n")
    paste = paste or bool(os.environ.get("SSH_CONNECTION")) or not webbrowser.open(url)
    try:
        if paste:
            say("After approving, the browser shows a page at 127.0.0.1 that does not load."
                  "\nPaste that page's full address here:")
            answer = input("> ").strip()
        else:
            say("Waiting for the browser...")
            while server.answer is None:
                server.handle_request()
            answer = server.answer
    finally:
        server.server_close()
    got = {k: v[0] for k, v in parse_qs(urlsplit(answer).query).items()}
    if got.get("state") != state or not got.get("code"):
        say(f"Sign-in failed: {got.get('error') or 'that is not the redirect from this login'}")
        return 1
    r = httpx.post(client["token_uri"], timeout=10.0, data={
        "grant_type": "authorization_code", "code": got["code"], "redirect_uri": redirect,
        "client_id": client["client_id"], "client_secret": client["client_secret"],
        "code_verifier": verifier})
    doc = r.json() if r.is_success else {}
    if not doc.get("refresh_token") or not doc.get("id_token"):
        say(f"Sign-in failed: the token endpoint answered {r.status_code}")
        return 1
    _write_private(token_path, {"client_id": client["client_id"],
                                "refresh_token": doc["refresh_token"]})
    say(f"Signed in as {_email(doc['id_token'])}; saved to {token_path}.\n"
          "The daemon picks it up on its next request to a peer, no restart needed.")
    return 0


def main(argv: list[str]) -> int:
    load_dotenv(dotenv_path())  # TMUXRC_PEER_OAUTH_CLIENT, where the daemon reads it
    if not argv or argv[0] != "login":
        say("usage: python -m openbus.peer_auth login [--no-browser]")
        return 2
    try:
        return login(paste="--no-browser" in argv)
    except AuthError as e:
        say(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
