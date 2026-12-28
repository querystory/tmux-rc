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
from urllib.parse import quote, urlsplit

import httpx
from dotenv import load_dotenv
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse

from . import peer_auth
from .accounts import COLORS
from .config import dotenv_path

if TYPE_CHECKING:
    from collections.abc import Awaitable

logger = logging.getLogger(__name__)

SEP = ":"
STATE_READ = 40.0  # a peer holds /api/state ~25s before answering unchanged
ANSWER_READ = 10.0  # a notification's answer: a stalled peer must not leave the tap with nothing
FORWARD_READ = 300.0  # a forwarded call may hold as long (live frames) or work longer (compose)
RETRY = 5.0  # after a failed poll: a peer that is down is retried, not hammered
# A peer's accounts or usage, asked on the phone's behalf, sign-in included: a slow one is
# left out, well inside the phone's own 8s (app.js REQUEST_TIMEOUT_MS), so the rest still land.
FETCH = 5.0
# A peer down no longer than this keeps its last panes: a tunnel relay that caps each
# connection (an hour, say) drops it for a few seconds as it reconnects, and a fleet whose
# panes vanish and return on every such blip tells the user a machine is gone when it is not.
GRACE = 30.0
BOOTING = 1.0  # a peer whose watcher has not ticked answers at once: asked again after this
# Fields, in a body or a reply, that name a peer's object (`was`: the session a rename showed).
ROUTED = ("pane_id", "pane", "session", "was")
BODY_MAX = 1 << 20  # a JSON body larger than this is an upload, not an address: never parsed
IAP = "iap+"  # a peer URL's prefix: the peer sits behind an identity-aware proxy
# Not forwarded: the hop's own framing, the browser's origin headers, which the hub has
# already checked and which name the hub, not the peer (browser_security.py), and whatever
# credential reached the hub, which is the hub's to see and never a peer's.
DROP = {"host", "origin", "referer", "content-length", "connection", "keep-alive",
        "transfer-encoding", "upgrade", "accept-encoding", "content-encoding",
        "authorization", "proxy-authorization", "cookie", "x-tunnel-secret"}


@dataclass
class Peer:
    name: str
    url: str
    state: dict | None = None  # its last /api/state; None until it answers, or once it stops
    error: str | None = None
    iap: bool = False  # sign every request as the user (peer_auth.py)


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


def _tag_reply(doc: dict, name: str) -> dict:
    fix = {k: tag(doc[k], name) for k in ROUTED if k in doc}
    if isinstance(doc.get("killed"), list):  # close and expunge: [[pane_id, birth], ...]
        fix["killed"] = [[tag(pane, name), *rest] for pane, *rest in doc["killed"]]
    return {**doc, **fix}


PROFILE = {"dir": str, "tilde": str, "name": str, "panes": list, "signed_in": bool,
           "default": bool}  # what merge_accounts reads of a peer's profile


def _strings(*lists) -> bool:
    return all(isinstance(xs, list) and all(isinstance(x, str) for x in xs) for xs in lists)


def _dicts(xs) -> bool:
    return isinstance(xs, list) and all(isinstance(x, dict) for x in xs)


def _well_formed(doc) -> bool:
    """A peer's reply the merges can read: its profiles with the fields they read, its usage
    rows with a provider and lists where lists go, its sessions each an object. Any other is
    left out, as a peer that is down is, so it cannot sink the hub's own answer."""
    if not isinstance(doc, dict):
        return False
    profiles, rows, sessions = (doc.get("profiles", []), doc.get("accounts", []),
                                doc.get("sessions", {}))
    return (isinstance(profiles, list) and isinstance(rows, list) and isinstance(sessions, dict)
            and all(isinstance(p, dict) and isinstance(p.get("identity"), str | None)
                    and all(isinstance(p.get(k), t) for k, t in PROFILE.items())
                    and _strings(p["panes"], p.get("same_as", [])) for p in profiles)
            and all(isinstance(r, dict) and isinstance(r.get("provider"), str)
                    and isinstance(r.get("family"), str | None)
                    and isinstance(r.get("name"), str | None)
                    and isinstance(r.get("windows"), list)
                    and all(isinstance(w, dict) and isinstance(w.get("samples", []), list)
                            and _dicts(w.get("past", []))
                            and all(isinstance(p.get("samples"), list) for p in w.get("past", []))
                            for w in r["windows"])
                    and _strings(r.get("dirs", []), r.get("panes", [])) for r in rows)
            and all(isinstance(v, dict) for v in sessions.values()))


class Fleet:
    def __init__(self, peers: list[Peer]):
        self.peers = {p.name: p for p in peers}
        self.seq = 0  # bumps on every change to any peer's state; part of the hub's version
        self._changed = asyncio.Event()
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(10.0, read=FORWARD_READ))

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
            # auth: the hub's login or account was refused. Not a blip: no grace for it.
            why = auth = None
            try:
                r = await self.client.get(f"{peer.url}/api/state",
                                          params={} if version is None else {"v": version},
                                          headers=await peer_auth.headers_for(peer),
                                          timeout=httpx.Timeout(10.0, read=STATE_READ))
                why = auth = refusal(peer, r)
                if not why:
                    r.raise_for_status()
                    state = r.json()
            except peer_auth.AuthError as e:
                why = auth = str(e)
            except (httpx.HTTPError, ValueError) as e:
                why = str(e) or type(e).__name__
            if why:
                if peer.error is None:
                    logger.warning("Machine %s unreachable at %s: %s", peer.name, peer.url, why)
                    down = time.monotonic()
                was = peer.state, peer.error
                peer.error, version = why, None
                if peer.state is not None and (auth or time.monotonic() - down >= GRACE):
                    logger.warning("Machine %s: panes dropped (%s)", peer.name, why)
                    peer.state = None
                if was != (peer.state, peer.error):
                    self._bump()
                await asyncio.sleep(RETRY)
                continue
            if peer.error:
                logger.info("Machine %s is back", peer.name)
            # Kept even when unchanged: its worktrees refresh apart from its version, and its
            # watcher can go stale, or finish booting, without one (push.py judges from that).
            changed = peer.state is None or state.get("version") != version or any(
                peer.state.get(k) != state.get(k) for k in ("stale", "booted"))
            peer.state, peer.error, version = state, None, state.get("version")
            if changed:
                self._bump()
            if not version:  # its watcher hasn't ticked, so it doesn't hold the poll
                await asyncio.sleep(BOOTING)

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

    def current(self) -> tuple[list[dict], set[str]]:
        """For push.py: the panes of the peers in sight, and the names of those out of sight
        (failing to answer, its panes kept through the grace or not, or a state their own
        watcher says is stale or not yet booted). One read of every peer, since push.py runs
        in a thread while the loop replaces them."""
        seen = {p.name: (p.state, p.error) for p in self.peers.values()}
        states = {name: st for name, (st, _) in seen.items()}
        unseen = {name for name, (st, error) in seen.items()
                  if error or st is None or st.get("stale") or not st.get("booted", True)}
        return self.panes({n: st for n, st in states.items() if n not in unseen}), unseen

    def panes(self, states: dict | None = None) -> list[dict]:
        """Every peer's panes (or those of `states`, by peer name), prefixed."""
        if states is None:
            states = {p.name: p.state for p in self.peers.values()}
        out = []
        for name, state in states.items():
            for pane in (state or {}).get("panes", []):
                # Its own tmux prefix for the key row; its worktrees keyed apart from a
                # same-path clone here, the path itself left as shown.
                tree = pane.get("worktree")
                out.append({**pane, "machine": name,
                            "prefix": (state or {}).get("prefix"),
                            **{k: tag(pane.get(k), name) for k in ("pane_id", "session")},
                            "worktree": tree and {**tree, "key": tag(tree.get("key"), name)}})
        return out

    async def fetch(self, path: str, **params) -> dict[str, dict]:
        """Each answering peer's JSON at `path`, by name. One that is down, slow or refuses
        is left out, as its panes are: the hub answers with what it has."""
        async def one(peer: Peer):
            try:
                async with asyncio.timeout(FETCH):  # end to end: httpx's is per phase
                    r = await self.client.get(f"{peer.url}{path}", params=params,
                                              headers=await peer_auth.headers_for(peer))
                if refusal(peer, r):
                    return None
                r.raise_for_status()
                return r.json()
            except (TimeoutError, httpx.HTTPError, ValueError, peer_auth.AuthError) as e:
                logger.info("Machine %s: %s failed: %s", peer.name, path, e or type(e).__name__)
                return None
        online = [p for p in self.peers.values() if p.state is not None]
        docs = await asyncio.gather(*(one(p) for p in online))
        return {p.name: d for p, d in zip(online, docs, strict=True) if _well_formed(d)}

    def machines(self, host: str) -> list[dict]:
        # `booted`: its inventory is known, so a pane missing from it is gone, not pending.
        return [{"name": host, "online": True}] + [
            {"name": p.name, "online": p.state is not None, "error": p.error,
             "stale": bool(p.state and p.state.get("stale")),
             "booted": bool(p.state) and p.state.get("booted") is not False}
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
            async with asyncio.timeout(ANSWER_READ):  # sign-in and the whole call, not per phase
                r = await self.client.post(
                    f"{peer.url}/api/panes/{quote(pane, safe='')}/send", json=body,
                    headers=[*headers, *(await peer_auth.headers_for(peer)).items()])
        except (httpx.HTTPError, peer_auth.AuthError, TimeoutError) as e:
            raise ValueError(f"Machine {peer.name} is unreachable: {e}") from e
        if why := refusal(peer, r):
            raise ValueError(f"Machine {peer.name}: {why}")
        if not r.is_success:
            try:
                why = r.json().get("detail")
            except (ValueError, AttributeError):
                why = None
            raise ValueError(why or f"Machine {peer.name}: HTTP {r.status_code}")
        try:
            doc = r.json()
        except ValueError:
            doc = None
        if not isinstance(doc, dict) or doc.get("ok") is not True:  # a proxy's page, say
            raise ValueError(f"Machine {peer.name}: no acknowledgement of that answer")
        if doc.get("took") is False:  # typed, and its screen did not move: the tap opens the pane
            raise ValueError(f"Machine {peer.name}: the pane did not take that answer")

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
            return _unreachable(peer, e)
        except peer_auth.AuthError as e:
            return PlainTextResponse(f"Machine {peer.name}: {e}", status_code=502)
        if why := refusal(peer, r):
            await r.aclose()
            return PlainTextResponse(f"Machine {peer.name}: {why}", status_code=502)
        keep = {k: v for k, v in r.headers.items() if k not in DROP}
        if not r.headers.get("content-type", "").startswith("application/json"):
            return StreamingResponse(r.aiter_bytes(), r.status_code, headers=keep,
                                     background=BackgroundTask(r.aclose))
        try:
            data = await r.aread()  # a peer can drop mid-body too
        except httpx.HTTPError as e:
            return _unreachable(peer, e)
        finally:
            await r.aclose()
        # A reply naming a pane or session names it as the phone does.
        with suppress(ValueError, TypeError):
            doc = json.loads(data)
            if isinstance(doc, dict) and (tagged := _tag_reply(doc, peer.name)) != doc:
                data = json.dumps(tagged).encode()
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
    # `default_on` and `credits_off_on`: the machines where it is the default, and where
    # agy's credits are off (a per-dir setting), so each pane reads its own machine's.
    out = [{**p, "on": {"": p["dir"]}, "also": [], "default_on": [""] if p["default"] else [],
            "credits_off_on": [""] if p.get("credits_off") else []}
           for p in local.get("profiles", [])]
    by_identity = {p["identity"]: p for p in out if p.get("identity") and p["signed_in"]}
    sessions = dict(local.get("sessions", {}))
    for name, doc in remote.items():
        for p in doc.get("profiles", []):
            dir_ = tag(p["dir"], name)
            # One dir per machine: a second dir on the same login there (~/.claude and
            # ~/.claude-work, say) stays its own account, so picking it launches on it.
            if ((same := by_identity.get(p.get("identity"))) and p["signed_in"]
                    and name not in same["on"]):
                same["panes"] = same["panes"] + [tag(x, name) for x in p["panes"]]
                same["on"] = {**same["on"], name: p["dir"]}
                same["also"] = [*same["also"], dir_]
                same["default_on"] = same["default_on"] + [name] * bool(p["default"])
                same["credits_off_on"] += [name] * bool(p.get("credits_off"))
                same["same_as"] = [*same.get("same_as", []),
                                   *(tag(d, name) for d in p.get("same_as", []))]
                continue
            # The login is this machine's alone: its own account, named for the machine,
            # in the first colour no account before it has.
            used = {q["color"] for q in out}
            free = sorted(set(range(COLORS)) - used) or [len(out) % COLORS]
            mine = {**p, "dir": dir_, "tilde": tag(p["tilde"], name), "machine": name,
                    "name": f"{p['name']} · {name}", "color": free[0], "default": False,
                    "panes": [tag(x, name) for x in p["panes"]], "on": {name: p["dir"]},
                    "also": [], "default_on": [name] * bool(p["default"]),
                    "credits_off_on": [name] * bool(p.get("credits_off")),
                    "same_as": [tag(d, name) for d in p.get("same_as", [])]}
            out.append(mine)
            if mine.get("identity") and mine["signed_in"]:
                by_identity.setdefault(mine["identity"], mine)
        # Every session's default, as that machine resolves it (its global environment
        # included); its global one, for a new session there, under "<machine>:".
        for session, dirs in doc.get("sessions", {}).items():
            key = tag(session, name) or f"{name}{SEP}"
            sessions[key] = {t: tag(d, name) for t, d in dirs.items()}
    # A peer's `same_as` names its dirs there: each as the account it now belongs to.
    owner = {d: p["dir"] for p in out for d in p["also"]}
    for p in out:
        p["same_as"] = list(dict.fromkeys(owner.get(d, d) for d in p.get("same_as", [])
                                          if owner.get(d, d) != p["dir"]))
    return {**local, "profiles": out, "sessions": sessions}


REMOTE_DROP = {"adc", "chip", "label"}  # what a peer's usage row never brings


def merge_usage(accounts: dict, local: list[dict], remote: dict[str, list[dict]]) -> list[dict]:
    """GET /api/usage across the fleet: one row per account. A peer's row for a login
    already metered (the hub's, or an earlier peer's) is the same plan, so it is dropped
    rather than counted twice; one on a login of its own comes in, its ids prefixed.
    A Google login (named by its email, no profile) is one row per model pool (`family`),
    each a meter of its own, and the same email on two machines is one login."""
    owner = {}
    for p in accounts.get("profiles", []):
        for d in [p["dir"], *p.get("also", [])]:
            owner[d] = p["dir"]
    out, metered = [], {}  # each meter's row, by its account (dir or email) and pool

    def keys(row, dirs):
        if row.get("name"):
            return [(row["provider"], row["name"], row.get("family"))]
        return [(owner.get(d, d), row.get("family")) for d in dirs]
    for name, rows in [("", local), *remote.items()]:
        for row in rows:
            if name:  # data only: an agy launcher is its machine's own, and markup is the hub's
                row = {k: v for k, v in row.items() if k not in REMOTE_DROP}  # noqa: PLW2901
            dirs = [tag(d, name) if name else d for d in row.get("dirs", [])]
            panes = [tag(x, name) if name else x for x in row.get("panes", [])]
            if kept := next((metered[k] for k in keys(row, dirs) if k in metered), None):
                both = kept["panes"] + panes  # its panes on this machine, on one meter
                # Every account it stands for (a second dir on that login there is its own),
                # so picking any of them finds this meter.
                have = {owner.get(d, d) for d in kept["dirs"]}
                every = kept["dirs"] + [d for d in dirs if owner.get(d, d) not in have]
                # A reading beats none, and a fresh one a cached one (as_of: the read failed).
                if row.get("windows") and (not kept.get("windows")
                                           or (kept.get("as_of") and not row.get("as_of"))):
                    launcher = {k: kept[k] for k in ("adc",) if k in kept}  # the hub's stays
                    kept.clear()
                    kept.update(row, **launcher)
                kept["panes"], kept["dirs"] = both, every
                for k in keys(row, dirs):
                    metered.setdefault(k, kept)
                continue
            out.append(kept := {**row, "dirs": dirs, "panes": panes})
            metered.update(dict.fromkeys(keys(row, dirs), kept))
    return out


def _unreachable(peer: Peer, e: Exception) -> Response:
    logger.warning("Forward to %s failed: %s", peer.name, e)
    return PlainTextResponse(f"Machine {peer.name} is unreachable", status_code=502)


class PeerProxy:
    """Send a request to the peer it names: by a pane id in its path, `?machine=<peer>`, or
    a prefixed pane or session in its JSON body, whose ids are unprefixed whichever named
    it. Anything else is the hub's own. Two machines named in one request are refused."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        fleet = scope["type"] == "http" and getattr(scope["app"].state, "fleet", None)
        if not fleet or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        query = [(k, v) for k, v in request.query_params.multi_items() if k != "machine"]
        path, body, named = scope["path"], None, {}  # machine name -> its Peer; "" the hub
        pane, slash, rest = path.removeprefix("/api/panes/").partition("/")
        # Only a pane id: "lab:0.0" is still the hub's own session lab, window 0, pane 0.
        if path.startswith("/api/panes/") and (hit := fleet.route(pane)) and hit[1].startswith("%"):
            path = f"/api/panes/{quote(hit[1], safe='')}{slash}{rest}"
            named[hit[0].name] = hit[0]
        # Any other pane path is a local tmux address (%id or session:window.pane, as
        # tmux.find_pane takes); Scratch is per machine too.
        elif path.startswith("/api/scratch/") or (pane and path.startswith("/api/panes/")):
            named[""] = None
        if machine := request.query_params.get("machine"):  # "" or none: the hub
            if machine not in fleet.peers:
                return await PlainTextResponse(f"No machine {machine}",
                                               status_code=404)(scope, receive, send)
            named[machine] = fleet.peers[machine]
        # Only a body of a stated, small size is read to look: a chunked one (no length) or a
        # large one streams on untouched, under the route's own limits.
        if request.method in ("POST", "PUT") and request.headers.get(
                "content-type", "").startswith("application/json") and 0 < int(
                request.headers.get("content-length") or 0) <= BODY_MAX:
            body = await request.body()
            with suppress(ValueError):
                doc = json.loads(body)
                routes = {k: r for k in ROUTED
                          if isinstance(doc, dict) and (r := fleet.route(doc.get(k)))}
                named |= {r[0].name: r[0] for r in routes.values()}
                if routes:
                    body = json.dumps({**doc, **{k: r[1] for k, r in routes.items()}}).encode()
        if len(named) > 1:
            return await PlainTextResponse("One request, one machine",
                                           status_code=400)(scope, receive, send)
        if peer := next(iter(named.values()), None):
            resp = await fleet.forward(request, peer, path, query, body)
            return await resp(scope, receive, send)
        if body is not None:  # read to look for an address: the hub's own route reads it again
            receive = _replay(body, receive)
        return await self.app(scope, receive, send)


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
    if why := refusal(peer, r):
        return why
    if not r.is_success:
        return f"HTTP {r.status_code}"
    try:  # as _follow reads it: a 200 sign-in page or an empty answer supplies no panes
        r.json()["panes"]
    except (ValueError, KeyError, TypeError):
        return "answered, but not with tmux-rc's state"
    return "reachable"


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
