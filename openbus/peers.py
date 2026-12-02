"""Several machines in one fleet (docs/design/multi-machine.md).

Every machine runs its own daemon, unchanged: its own watcher, parser, accounts and
scratch, because all of those read local state (processes, transcripts, files). One of
them, the hub, lists the others in TMUXRC_PEERS and shows their panes beside its own. It
holds a long-poll on each peer's /api/state, and forwards every request that names a
peer's pane, session or machine to that peer.

A peer's ids reach the phone prefixed with the peer's name and a colon: pane "lab:%3" in
session "lab:main". tmux allows a colon in neither, so a prefixed id never collides with
a local one, and every surface that groups or labels by session shows the machine
without knowing machines exist.

How the hub reaches a peer is docs/design/peer-reachability.md: a URL written
`iap+https://host` sits behind an identity-aware proxy, and every request to it carries
the user's ID token (peer_auth.py).

Scratch stays on the machine that made it. The hub lists each peer's pages beside its own,
named `lab:<folder>` as panes are, from the peer's GET /api/scratch, and forwards
/scratch/lab:<folder>/... to that peer's /scratch/<folder>/... (docs/scratch.md).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import httpx
from dotenv import load_dotenv
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from . import peer_auth, scratch
from .accounts import COLORS
from .config import dotenv_path

if TYPE_CHECKING:
    from collections.abc import Awaitable

logger = logging.getLogger(__name__)

SEP = ":"
STATE_READ = 40.0  # a peer holds /api/state ~25s before answering unchanged
FORWARD_READ = 300.0  # a forwarded call may hold as long (live frames) or work longer (compose)
RETRY = 5.0  # after a failed poll: a peer that is down is retried, not hammered
# A peer down no longer than this keeps its last panes: a tunnel relay that caps each
# connection (an hour, say) drops it for a few seconds as it reconnects, and a fleet whose
# panes vanish and return on every such blip tells the user a machine is gone when it is not.
GRACE = 30.0
MACHINE_COLORS = 6  # style.css's --mach-0 .. --mach-5, as machines.js counts them
FETCH = 8.0  # a peer's accounts or usage, asked on the phone's behalf: a slow one is left out
ROUTED = ("pane_id", "pane", "session")  # fields, in a body or a reply, that name a peer's object
BODY_MAX = 1 << 20  # a JSON body larger than this is an upload, not an address: never parsed
LISTING_READ = 5.0  # a peer's scratch listing: a gallery waits on it, so a slow peer is left out
# Paths whose next segment names a peer's object: a pane, or a folder of its scratch.
PATHS = ("/api/panes/", "/api/scratch/", "/scratch/")
HUB_ANSWERS = {("/api/panes/", "scratch")}  # a peer pane's Links: from the listing (server.py)
IAP = "iap+"  # a peer URL's prefix: the peer sits behind an identity-aware proxy
# Not forwarded: the hop's own framing, the browser's origin headers, which the hub has
# already checked and which name the hub, not the peer (browser_security.py), and whatever
# credential reached the hub, which is the hub's to see and never a peer's.
DROP = {"host", "origin", "referer", "content-length", "connection", "keep-alive",
        "transfer-encoding", "upgrade", "accept-encoding", "content-encoding",
        "authorization", "proxy-authorization"}


@dataclass
class Peer:
    name: str
    url: str
    state: dict | None = None  # its last /api/state; None until it answers, or once it stops
    error: str | None = None
    iap: bool = False  # sign every request as the user (peer_auth.py)
    news_at: int | None = None  # the newest scratch news (push.py) already seen; None till online


def parse(spec: str) -> list[Peer]:
    """TMUXRC_PEERS: `name=url` pairs, comma- or space-separated. `iap+https://` marks a
    peer behind an identity-aware proxy."""
    peers = []
    for item in spec.replace(",", " ").split():
        name, _, url = item.partition("=")
        iap = url.startswith(IAP + "https://")
        url = url.removeprefix(IAP) if iap else url
        if not name.replace("-", "").replace("_", "").isalnum() or not url.startswith(
                ("http://", "https://")):
            raise ValueError(f"TMUXRC_PEERS entry {item!r}: expected name=http://host:port")
        peers.append(Peer(name, url.rstrip("/"), iap=iap))
    if len({p.name for p in peers}) < len(peers):
        raise ValueError("TMUXRC_PEERS names a machine twice")
    return peers


def refusal(peer: Peer, r: httpx.Response) -> str | None:
    """The proxy's answer instead of the peer's: a sign-in page or 401 means the hub's
    login is missing or stale, a 403 that the proxy (or its owner gate) refused the user."""
    if not peer.iap:
        return None
    if r.status_code == 401 or (r.is_redirect and urlsplit(
            r.headers.get("location", "")).hostname == "accounts.google.com"):
        peer_auth.SIGNER.forget()
        return peer_auth.LOGIN
    return peer_auth.REFUSED if r.status_code == 403 else None


def passed(headers) -> list[tuple[str, str]]:
    """The request headers a call forwarded to a peer keeps: its identity headers among
    them, so the peer's audit log still says who acted."""
    return [(k, v) for k, v in headers.items() if k not in DROP and not k.startswith("sec-fetch-")]


def tag(value, name: str):
    return f"{name}{SEP}{value}" if isinstance(value, str) and value else value


def under(name: str, href: str) -> str:
    """A link relative to /scratch/ on a peer, as the hub serves it. The colon is escaped,
    or `lab:wip/` would read as a URL of scheme `lab`."""
    return quote(name + SEP, safe="") + href


_TEXT = ("name", "title", "description", "pane", "href", "updating", "state", "shot", "who",
         "where", "tool", "account", "icon")


def card(c, name: str, slot: int = 0) -> dict | None:
    """A peer's scratch card (scratch.CARD) as the hub's gallery draws it: its folder, pane,
    place and link named under the machine. Only the fields a card has, of their types, so
    a peer on another version can't break the hub's gallery; None for one that is no card.
    `slot` is the machine's colour (machines.js: its place among the peers); `color`, the
    account's on the peer, until the hub names the account as it does (rename_accounts)."""
    if not isinstance(c, dict):
        return None
    out = {k: c[k] if isinstance(c.get(k), str) else None for k in _TEXT}
    try:
        out.update(created=float(c["created"]), updated=float(c["updated"]))
    except (KeyError, TypeError, ValueError):
        return None
    if not (scratch.folder_name(out["name"]) and out["href"]):
        return None
    pending = bool(c.get("pending"))
    color = c.get("color") if type(c.get("color")) is int else None
    return {**out, "pending": pending, "thumb": bool(c.get("thumb")), "machine": name,
            "machine_color": slot, "color": color,
            "state": out["state"] if out["state"] in scratch.STATES else "working",
            "title": out["title"] or out["name"], "description": out["description"] or "",
            "who": out["who"] or "unknown", "where": tag(out["where"], name) or "",
            "name": tag(out["name"], name), "pane": tag(out["pane"], name),
            "href": under(name, out["href"]), "updating": out["updating"] or ""}


def news(n, name: str) -> dict | None:
    """A peer's "Ready" or "Updated" (push.py's news) as the hub tells it: its link opens
    the page through the hub, and its tag is the page's on this machine."""
    if not (isinstance(n, dict) and isinstance(n.get("at"), int)):
        return None
    where = dict(parse_qsl(urlsplit(str(n.get("url", ""))).fragment))
    if (page := where.get("open", "")).startswith("/scratch/"):
        where["open"] = "/scratch/" + under(name, page.removeprefix("/scratch/"))
    return {**n, "tag": f"scratch:{tag(str(n.get('tag', '')).removeprefix('scratch:'), name)}",
            "url": "/m#" + urlencode(where)}


class Fleet:
    def __init__(self, peers: list[Peer]):
        self.peers = {p.name: p for p in peers}
        self.seq = 0  # bumps on every change to any peer's state; part of the hub's version
        self._changed = asyncio.Event()
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=FORWARD_READ))
        self.announce = lambda _message: None  # a push to every device (server.py: PushSender)

    @classmethod
    def from_env(cls) -> Fleet | None:
        spec = os.environ.get("TMUXRC_PEERS", "").strip()
        return cls(parse(spec)) if spec else None

    async def run(self) -> None:
        await asyncio.gather(*(self._follow(p) for p in self.peers.values()))

    async def close(self) -> None:
        await self.client.aclose()

    def _bump(self) -> None:
        # A fresh Event per change: hold() captures the current one, so a change between its
        # caller's version check and its wait still wakes it.
        self.seq += 1
        self._changed.set()
        self._changed = asyncio.Event()

    async def _follow(self, peer: Peer) -> None:
        version = None
        while True:
            try:
                r = await self.client.get(f"{peer.url}/api/state",
                                          params={} if version is None else {"v": version},
                                          headers=await peer_auth.headers_for(peer),
                                          timeout=httpx.Timeout(10.0, read=STATE_READ))
                if not (why := refusal(peer, r)):
                    r.raise_for_status()
                    state = r.json()
            except (httpx.HTTPError, ValueError, peer_auth.AuthError) as e:
                why = str(e) or type(e).__name__
            if why:
                if peer.error is None:
                    logger.warning("Machine %s unreachable at %s: %s", peer.name, peer.url, why)
                    down = time.monotonic()
                was = peer.state, peer.error
                peer.error, version, peer.news_at = why, None, None
                if peer.state is not None and time.monotonic() - down >= GRACE:
                    logger.warning("Machine %s still unreachable after %.0fs: panes dropped",
                                   peer.name, GRACE)
                    peer.state = None
                if was != (peer.state, peer.error):
                    self._bump()
                await asyncio.sleep(RETRY)
                continue
            if peer.state is None or state.get("version") != version:
                if peer.error:
                    logger.info("Machine %s is back", peer.name)
                self._landed(peer, state)
                peer.state, peer.error = state, None
                self._bump()
            version = state.get("version")

    async def hold(self, local: Awaitable) -> None:
        """Wait for the local watcher's change (`local`) or any peer's, whichever is first."""
        tasks = [asyncio.ensure_future(local), asyncio.ensure_future(self._changed.wait())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
                with suppress(asyncio.CancelledError):
                    await t

    def _landed(self, peer: Peer, state: dict) -> None:
        """Push each page that landed on the peer since the hub last looked (its push.py
        news, newer than the newest seen): the phone subscribes only here. Whatever a peer
        lists as it comes online is old news, as push.py's own startup scan is."""
        fresh = [n for n in state.get("scratch") or []
                 if isinstance(n, dict) and isinstance(n.get("at"), int)]
        newest = max((n["at"] for n in fresh), default=peer.news_at or 0)
        for n in fresh if peer.news_at is not None else ():
            if n["at"] > peer.news_at and (message := news(n, peer.name)):
                self.announce({k: v for k, v in message.items() if k != "at"})
        peer.news_at = max(peer.news_at or 0, newest)

    def news(self) -> list[dict]:
        """Every peer's scratch news, as the hub tells it (news), for /api/state."""
        return [m for p in self.peers.values() for n in (p.state or {}).get("scratch") or []
                if (m := news(n, p.name))]

    async def scratch(self, *, pages: bool = True) -> tuple[list[str], list[dict]]:
        """Each online peer's scratch, from its own listing (GET /api/scratch): the tag its
        open gallery compares, and its cards named as the hub names them (card). A peer that
        is offline, slow or without scratch adds nothing."""
        online = [p for p in self.peers.values() if p.state is not None]
        docs = await asyncio.gather(*(self._listing(p, pages) for p in online))
        tags, cards = [], []
        slots = {name: i for i, name in enumerate(self.peers)}  # machines.js: TMUXRC_PEERS order
        for peer, doc in zip(online, docs, strict=True):
            if isinstance(doc, dict) and isinstance(doc.get("tag"), str):
                tags.append(f"{peer.name}={doc['tag']}")
                listed = doc.get("pages") if isinstance(doc.get("pages"), list) else []
                slot = slots[peer.name] % MACHINE_COLORS
                cards += [c for raw in listed if (c := card(raw, peer.name, slot))]
        return tags, cards

    async def _listing(self, peer: Peer, pages: bool):
        try:
            r = await self.client.get(f"{peer.url}/api/scratch",
                                      params={} if pages else {"pages": "0"},
                                      headers=await peer_auth.headers_for(peer),
                                      timeout=LISTING_READ)
            return None if refusal(peer, r) or not r.is_success else r.json()
        except (httpx.HTTPError, ValueError, peer_auth.AuthError) as e:
            logger.info("Scratch of %s not listed: %s", peer.name, e or type(e).__name__)
            return None

    async def scratch_act(self, peer: Peer, action: str, names: list[str]) -> list[str]:
        """Archive, restore or delete these folders of a peer's scratch (POST /api/scratch
        there); the folders done, named as the hub names them."""
        r = await self.client.post(f"{peer.url}/api/scratch",
                                   json={"action": action, "names": names},
                                   headers=await peer_auth.headers_for(peer))
        if why := refusal(peer, r):
            raise peer_auth.AuthError(why)
        r.raise_for_status()
        return [tag(n, peer.name) for n in r.json().get("done", [])]

    def unseen(self) -> set[str]:
        """The peers whose panes are out of sight: unreachable, or a state their own watcher
        says is stale or not yet booted. What a push may not judge from (push.py)."""
        return {p.name for p in self.peers.values() if p.state is None
                or p.state.get("stale") or not p.state.get("booted", True)}

    def panes(self, *, current: bool = False) -> list[dict]:
        """Every peer's panes, prefixed. `current`: only the peers not unseen()."""
        out = []
        skip = self.unseen() if current else set()
        for peer in self.peers.values():
            if peer.name in skip:
                continue
            for pane in (peer.state or {}).get("panes", []):
                out.append({**pane, "machine": peer.name,  # noqa: PERF401 (nested loop)
                            **{k: tag(pane.get(k), peer.name) for k in ("pane_id", "session")}})
        return out

    async def fetch(self, path: str, **params) -> dict[str, dict]:
        """Each answering peer's JSON at `path`, by name. One that is down, slow or refuses
        is left out, as its panes are: the hub answers with what it has."""
        async def one(peer: Peer):
            try:
                r = await self.client.get(f"{peer.url}{path}", params=params,
                                          headers=await peer_auth.headers_for(peer),
                                          timeout=httpx.Timeout(FETCH))
                if refusal(peer, r):
                    return None
                r.raise_for_status()
                return r.json()
            except (httpx.HTTPError, ValueError, peer_auth.AuthError) as e:
                logger.info("Machine %s: %s failed: %s", peer.name, path, e or type(e).__name__)
                return None
        online = [p for p in self.peers.values() if p.state is not None]
        docs = await asyncio.gather(*(one(p) for p in online))
        return {p.name: d for p, d in zip(online, docs, strict=True) if isinstance(d, dict)}

    def machines(self, host: str) -> list[dict]:
        return [{"name": host, "online": True}] + [
            {"name": p.name, "online": p.state is not None, "error": p.error}
            for p in self.peers.values()]

    def route(self, value) -> tuple[Peer, str] | None:
        """The peer a prefixed id names, and the id as that peer knows it."""
        if not isinstance(value, str):
            return None
        name, sep, rest = value.partition(SEP)
        return (self.peers[name], rest) if sep and name in self.peers else None

    async def send(self, pane_id: str, body: dict, headers: list) -> None:
        """POST `body` to /send on the peer pane `pane_id` names (a notification's answer,
        push.py). The peer guards it; its refusal comes back as a ValueError."""
        hit = self.route(pane_id)
        if hit is None:
            raise ValueError(f"no machine for {pane_id}")
        peer, pane = hit
        try:
            r = await self.client.post(
                f"{peer.url}/api/panes/{quote(pane, safe='')}/send", json=body,
                headers=[*headers, *(await peer_auth.headers_for(peer)).items()])
        except (httpx.HTTPError, peer_auth.AuthError) as e:
            raise ValueError(f"Machine {peer.name} is unreachable: {e}") from e
        if why := refusal(peer, r):
            raise ValueError(f"Machine {peer.name}: {why}")
        if not r.is_success:
            try:
                why = r.json().get("detail")
            except (ValueError, AttributeError):
                why = None
            raise ValueError(why or f"Machine {peer.name}: HTTP {r.status_code}")

    async def forward(self, request: Request, peer: Peer, path: str, query: list,
                      body: bytes | None) -> Response:
        headers = passed(request.headers)
        try:
            headers += (await peer_auth.headers_for(peer)).items()
            req = self.client.build_request(request.method, peer.url + path, params=query,
                                            headers=headers,
                                            content=request.stream() if body is None else body)
            r = await self.client.send(req, stream=True)
        except httpx.HTTPError as e:
            logger.warning("Forward to %s failed: %s", peer.name, e)
            return PlainTextResponse(f"Machine {peer.name} is unreachable", status_code=502)
        except peer_auth.AuthError as e:
            return PlainTextResponse(f"Machine {peer.name}: {e}", status_code=502)
        if why := refusal(peer, r):
            await r.aclose()
            return PlainTextResponse(f"Machine {peer.name}: {why}", status_code=502)
        keep = {k: v for k, v in r.headers.items() if k not in DROP}
        if (to := keep.get("location", "")).startswith("/scratch/"):  # its folder, as the hub's
            keep["location"] = "/scratch/" + under(peer.name, to.removeprefix("/scratch/"))
        if not r.headers.get("content-type", "").startswith("application/json"):
            return StreamingResponse(r.aiter_bytes(), r.status_code, headers=keep,
                                     background=BackgroundTask(r.aclose))
        data = await r.aread()
        await r.aclose()
        with suppress(ValueError):  # a reply naming a pane or session names it as the phone does
            doc = json.loads(data)
            if isinstance(doc, dict) and any(isinstance(doc.get(k), str) for k in ROUTED):
                data = json.dumps({**doc, **{k: tag(doc[k], peer.name)
                                             for k in ROUTED if k in doc}}).encode()
        return Response(data, r.status_code, headers=keep)


# ── accounts and usage across machines ───────────────────────────────────────────
# Each daemon lists its own accounts (accounts.py) and meters their plans (plan_usage.py).
# The hub merges its peers' into its own, so the same login on two machines is one account:
# one chip, one graph hub, one meter. A login is matched by `identity` (a digest of its
# account and organisation ids), never by dir or name, which are each machine's own. A
# profile carries `on`, its dir on each machine ("" is the hub), so a call that names an
# account to a machine names that machine's dir; `also`, its other machines' dirs as the
# phone knows them, so a usage row or session default naming one finds it.


def merge_accounts(local: dict, remote: dict[str, dict]) -> dict:
    """GET /api/accounts across the fleet: `local` is the hub's report, `remote` each
    answering peer's, by name. A peer's ids come back prefixed, as its panes do."""
    out = [{**p, "on": {"": p["dir"]}, "also": [], "default_on": [""] if p["default"] else []}
           for p in local.get("profiles", [])]
    by_identity = {p["identity"]: p for p in out if p.get("identity") and p["signed_in"]}
    sessions = dict(local.get("sessions", {}))
    for name, doc in remote.items():
        for p in doc.get("profiles", []):
            dir_ = tag(p["dir"], name)
            if (same := by_identity.get(p.get("identity"))) and p["signed_in"]:
                same["panes"] = same["panes"] + [tag(x, name) for x in p["panes"]]
                same["on"] = {**same["on"], name: p["dir"]}
                same["also"] = [*same["also"], dir_]
                same["default_on"] = same["default_on"] + [name] * bool(p["default"])
                continue
            # The login is this machine's alone: its own account, named for the machine,
            # in the first colour no account before it has.
            used = {q["color"] for q in out}
            free = sorted(set(range(COLORS)) - used) or [len(out) % COLORS]
            mine = {**p, "dir": dir_, "tilde": tag(p["tilde"], name), "machine": name,
                    "name": f"{p['name']} · {name}", "color": free[0], "default": False,
                    "panes": [tag(x, name) for x in p["panes"]], "on": {name: p["dir"]},
                    "also": [], "default_on": [name] * bool(p["default"]),
                    "same_as": [tag(d, name) for d in p.get("same_as", [])]}
            out.append(mine)
            if mine.get("identity") and mine["signed_in"]:
                by_identity[mine["identity"]] = mine
        # A session's default only where it differs from the machine's own (under ""),
        # which the hub's "" cannot speak for.
        base = doc.get("sessions", {}).get("", {})
        for session, dirs in doc.get("sessions", {}).items():
            if session and (own := {t: tag(d, name) for t, d in dirs.items() if d != base.get(t)}):
                sessions[tag(session, name)] = own
    return {**local, "profiles": out, "sessions": sessions}


def rename_accounts(cards: list[dict], merged: dict, remote: dict[str, dict]) -> list[dict]:
    """Peers' scratch cards named by the hub's accounts (merge_accounts): a card names its
    account as its machine does, and wears that machine's colour for it, so the same login
    would read differently on the hub's own cards. A card whose account the hub can't place
    keeps its name, uncoloured."""
    def hubs(card):
        mine = next((p for p in remote.get(card["machine"], {}).get("profiles", [])
                     if p.get("name") == card.get("account")), None)
        return mine and next((q for q in merged.get("profiles", [])
                              if q.get("on", {}).get(card["machine"]) == mine.get("dir")), None)
    return [{**c, "account": hub["name"], "color": hub["color"]} if (hub := hubs(c))
            else {**c, "color": None} for c in cards]


def merge_usage(accounts: dict, local: list[dict], remote: dict[str, list[dict]]) -> list[dict]:
    """GET /api/usage across the fleet: one row per account. A peer's row for a login
    already metered (the hub's, or an earlier peer's) is the same plan, so it is dropped
    rather than counted twice; one on a login of its own comes in, its ids prefixed."""
    owner = {}
    for p in accounts.get("profiles", []):
        for d in [p["dir"], *p.get("also", [])]:
            owner[d] = p["dir"]
    out, metered = [], {}  # each account's row, by the account's dir
    for name, rows in [("", local), *remote.items()]:
        for row in rows:
            dirs = [tag(d, name) if name else d for d in row.get("dirs", [])]
            panes = [tag(x, name) if name else x for x in row.get("panes", [])]
            if kept := next((metered[o] for d in dirs if (o := owner.get(d, d)) in metered), None):
                kept["panes"] = kept["panes"] + panes  # its panes on this machine, on one meter
                continue
            out.append(kept := {**row, "dirs": dirs, "panes": panes})
            metered.update({owner.get(d, d): kept for d in dirs})
    return out


class PeerProxy:
    """Send a request to the peer it names: by a pane id in its path, `?machine=<peer>`, or
    a prefixed pane or session in its JSON body. Anything else is the hub's own."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        fleet = scope["type"] == "http" and getattr(scope["app"].state, "fleet", None)
        if not fleet or not scope["path"].startswith(("/api/", "/scratch/")):
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        query = [(k, v) for k, v in request.query_params.multi_items() if k != "machine"]
        body, hit = None, None
        try:
            path, hit = _by_path(fleet, scope["path"])
        except ValueError as e:
            return await PlainTextResponse(str(e), status_code=404)(scope, receive, send)
        if not hit and (machine := request.query_params.get("machine")) in fleet.peers:
            hit = (fleet.peers[machine], "")
        if request.method in ("POST", "PUT") and request.headers.get(
                "content-type", "").startswith("application/json") and int(
                request.headers.get("content-length") or 0) <= BODY_MAX:
            body = await request.body()
            with suppress(ValueError):
                doc = json.loads(body)
                routes = {k: r for k in ROUTED
                          if isinstance(doc, dict) and (r := fleet.route(doc.get(k)))}
                if len({r[0].name for r in [*routes.values(), *([hit] if hit else [])]}) > 1:
                    return await PlainTextResponse("One request, one machine",
                                                   status_code=400)(scope, receive, send)
                if routes:
                    hit = hit or next(iter(routes.values()))
                    body = json.dumps({**doc, **{k: r[1] for k, r in routes.items()}}).encode()
        if hit:
            resp = await fleet.forward(request, hit[0], path, query, body)
            return await resp(scope, receive, send)
        if body is not None:  # read to look for an address: the hub's own route reads it again
            receive = _replay(body, receive)
        return await self.app(scope, receive, send)


def _by_path(fleet: Fleet, path: str) -> tuple[str, tuple[Peer, str] | None]:
    """The peer a path names in its next segment after one of PATHS, and the path as that
    peer serves it: /api/panes/lab:%3/live is lab's /api/panes/%3/live, and
    /scratch/lab:wip/a.png its /scratch/wip/a.png. A folder is one folder of scratch, and no
    segment climbs (ValueError): the peer serves what the hub asks, wherever it points."""
    for base in PATHS:
        first, slash, rest = path.removeprefix(base).partition("/")
        if not path.startswith(base) or not (hit := fleet.route(first)) or (
                (base, rest) in HUB_ANSWERS):
            continue
        if any(s in (".", "..") or "\\" in s or "\0" in s for s in rest.split("/")) or (
                base != "/api/panes/" and not scratch.folder_name(hit[1])):
            raise ValueError("No such page")
        return f"{base}{quote(hit[1], safe='')}{slash}{quote(rest)}", hit
    return path, None


def _replay(body: bytes, receive):
    sent = False

    async def again():
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}
    return again


# ── make doctor ─────────────────────────────────────────────────────────────────


async def probe(peer: Peer, client: httpx.AsyncClient) -> str:
    try:
        r = await client.get(f"{peer.url}/api/state", headers=await peer_auth.headers_for(peer))
    except peer_auth.AuthError as e:
        return str(e)
    except httpx.HTTPError as e:
        return f"no route: {e or type(e).__name__}"
    return refusal(peer, r) or ("reachable" if r.is_success else f"HTTP {r.status_code}")


async def _doctor(peers: list[Peer]) -> list[str]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        return await asyncio.gather(*(probe(p, client) for p in peers))


def doctor() -> int:
    """Each configured peer: reachable, login needed, refused, or no route."""
    load_dotenv(dotenv_path())
    spec = os.environ.get("TMUXRC_PEERS", "").strip()
    if not spec:
        peer_auth.say("ok: no peers configured (TMUXRC_PEERS)")
        return 0
    peers = parse(spec)
    verdicts = asyncio.run(_doctor(peers))
    for peer, verdict in zip(peers, verdicts, strict=True):
        peer_auth.say(f"{'ok' if verdict == 'reachable' else 'PEER'}  {peer.name} "
                      f"({IAP if peer.iap else ''}{peer.url}): {verdict}")
    if any(p.iap for p in peers):
        peer_auth.say("WARN  this hub signs in to its iap+ peers as you: anyone who reaches "
                      "the hub reaches them. Keep the hub owner-only (a tunnel only you pass, "
                      "a tailnet ACL of autogroup:self).")
    return 0 if all(v == "reachable" for v in verdicts) else 1


if __name__ == "__main__":
    sys.exit(doctor())
