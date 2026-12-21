# Reaching a peer: Tailscale first, an identity-aware proxy too

**Status:** Draft, implemented (`openbus/peer_auth.py`, `iap+https://` in `TMUXRC_PEERS`,
`make peer-login`, the peer lines of `make doctor`)
**Builds on:** [Several machines, one fleet](multi-machine.md)

## Motivation

The hub (multi-machine.md) shows every machine's panes in one list, but it only knows how
to reach a peer over a plain HTTP address: an `ssh -L` forward or a private-network bind.
A second machine that sits on another network, accepts no inbound ssh, and is already
reachable only through its own tunnel behind an identity-aware proxy cannot be a peer.
The hub's request gets a 302 to a sign-in page.

**Summary.** Make Tailscale the supported default: the peer publishes its loopback daemon
with `tailscale serve`, a tailnet ACL decides who may reach it, and the hub lists it by
its `ts.net` name. That needs no daemon code beyond docs and a doctor check. For a peer
published through an identity-aware proxy such as Google IAP (for example a reverse tunnel
with an owner-only gate), the hub signs its requests **as the user**, with an OIDC ID
token from a one-time browser login. The proxy and its gate then admit the hub exactly as
they admit the user's phone. No service account is needed, and the proxy does not change.

## Context

### The daemon has no authentication; the network path is the whole boundary

A daemon that answers a request will type into any pane it serves. Its Host and Origin
checks (`host_security.py`, `browser_security.py`) stop DNS rebinding and cross-site
writes from a browser. They are not a login. Whatever can open a connection to a peer can
drive that peer's shells, so *how the hub reaches a peer* decides who else can.

### How the hub reaches a peer (`openbus/peers.py`)

- `TMUXRC_PEERS=name=url,...`, read at startup.
- One shared `httpx.AsyncClient`, which before this design sent no credential at all.
- A long-poll on the peer's `/api/state` (the peer holds it ~25s), and forwarding of every
  call that names a peer's pane, session or machine (read timeout 300s for live frames
  and compose).
- Identity headers pass through, so the peer's audit log can say who acted.

### How an identity-aware proxy admits a request

```mermaid
flowchart LR
  caller["caller<br/>(browser or program)"] --> iap{"identity-aware proxy<br/>allowed users"}
  iap -- "verified user email" --> gate{"owner-only gate<br/>email == owner"}
  gate --> tun["reverse tunnel"]
  tun --> d["peer daemon<br/>127.0.0.1:18030"]
```

A common shape puts two checks between the internet and a peer's shells:

1. **The proxy** admits the users it was told to. A browser passes with its session
   cookie. A program passes only with a Bearer **OIDC ID token** whose audience the proxy
   accepts. Google IAP accepts ID tokens minted for OAuth clients on its
   programmatic-access allowlist.
2. **An owner-only gate** behind it forwards only when the proxy-verified email is the
   owner of that machine, so other users of the same proxy cannot reach your shells.

## Recommendation

**Do both, Tailscale first.**

1. **Tailscale (default, documented, no daemon code).** First give the tailnet an ACL
   that lets only the user's own devices (`autogroup:self`) reach the peer, so the port
   is never open to the rest of the tailnet. Then on the peer,
   `tailscale serve --bg 18030` publishes `https://<peer>.<tailnet>.ts.net` to the tailnet
   while the daemon stays bound to loopback. Add that name to the peer's
   `TMUXRC_ALLOWED_HOSTS`. On the hub:
   `TMUXRC_PEERS=lab=https://lab.<tailnet>.ts.net`.
2. **Identity-aware proxy (small code change, no proxy change).** A peer entry may say it
   sits behind the proxy: `lab=iap+https://lab.example.com`. The hub then attaches an OIDC
   ID token minted **for the user** from a refresh token it got once through a browser
   login (`make peer-login`). The proxy sees the user, the owner gate sees the owner, and
   the peer's audit log names the user. The one change outside tmux-rc is adding the
   deployment's desktop OAuth client to the proxy's programmatic-access allowlist.

### Why not a service account

A headless program cannot use a browser cookie, so it needs a token the proxy accepts.
There are two ways to get one:

| | Service account key | User refresh token (recommended) |
|---|---|---|
| Who the proxy sees | `sa@…iam.gserviceaccount.com` | the user |
| Passes an owner-only gate | **No**: a service account is never the owner. It needs the gate opened to everyone the proxy admits, or a gate change that lists extra callers. | **Yes**, unchanged |
| Peer audit log | names the service account | names the user |
| Setup | create an account per user, grant it proxy access, store a key, change the gate | one browser login on the hub, one allowlist entry on the proxy |
| Expiry | never (the key refreshes itself) | until revoked. Reauth policies that end `gcloud` user sessions daily are expected not to apply to a token with only `openid email` (Open question 2). |

The tempting shortcut, a shared or service identity that several people's machines already
hold, is the worst option: if the gate admitted it, anyone holding it could drive your
shells. A shared identity either fails an owner-only gate or forces opening access to a
whole group.

## Goals

- A peer on any network is reachable from the hub with no inbound port and no LAN.
- Over Tailscale: zero daemon code, the peer stays loopback-bound, and only the user's own
  devices can reach it.
- Behind an identity-aware proxy: the hub passes the proxy and its owner gate as the user.
  The proxy is unchanged and no peer is opened to a group.
- The peer's audit log names the human who acted, on both paths.
- `make doctor` on the hub says which peers are unreachable and why: no route, login
  needed (401 or a redirect to sign-in), or refused (403).

## Non-Goals

- Push notifications from peers, cross-machine accounts, and merged scratch and history.
  These remain the "Not yet" items of multi-machine.md.
- Sharing a peer with another person. Both paths are deliberately owner-only.
- Daemon-level authentication. The network path stays the boundary; this design only
  chooses safer paths.
- Anything inside the proxy or tunnel itself.

## Design

### Peer entry

`TMUXRC_PEERS` keeps its `name=url` form. The URL picks the transport:

```text
TMUXRC_PEERS=lab=http://localhost:18031                # ssh -L
TMUXRC_PEERS=lab=https://lab.example-tailnet.ts.net    # Tailscale serve
TMUXRC_PEERS=lab=iap+https://lab.example.com           # identity-aware proxy: sign as the user
```

The `iap+` prefix is the only new syntax. It tells `peers.py` to attach a token and to
read a redirect to Google sign-in, or a 401, as "login needed" rather than as a peer error.

### Path 1: Tailscale

```mermaid
flowchart LR
  phone["phone"] -->|"the hub's own tunnel (unchanged)"| hub["hub daemon<br/>+ PeerProxy"]
  hub -->|"https://lab.TAILNET.ts.net<br/>WireGuard, ACL: autogroup:self"| ts["tailscale serve<br/>on lab"]
  ts -->|"http://127.0.0.1:18030<br/>Host: lab.TAILNET.ts.net"| peer["lab daemon<br/>(loopback only)"]
```

- **Why `tailscale serve` and not binding the daemon to its `100.x` address:** the daemon
  stays on loopback, so a tailnet ACL mistake can't expose it without also exposing the
  serve listener, and the tailnet name gets a real TLS certificate.
- **Peer config:** `TMUXRC_ALLOWED_HOSTS=lab.<tailnet>.ts.net` (`host_security.py`). The
  Origin check needs nothing: the hub drops browser Origin headers before forwarding.
- **ACL:** only the user's devices may reach the peer's serve port. Both the hub and the
  peer must be logged in as the user, not tagged devices, for `autogroup:self` to match:

  ```json
  {"grants": [{"src": ["autogroup:member"], "dst": ["autogroup:self"], "ip": ["*"]}]}
  ```

- **Identity:** `tailscale serve` adds `Tailscale-User-Login` for requests from
  user-owned devices. The peer can record it as the machine-level actor later. The hub's
  forwarded user header stays a recorded *claim*, the way `telemetry.actor` already treats
  an unverified identity header.
- **Never `tailscale funnel`.** It publishes to the open internet with no login
  (deploy/other-tunnels.md).

### Path 2: an identity-aware proxy, signed as the user

```mermaid
sequenceDiagram
  autonumber
  participant U as User (browser, once)
  participant H as Hub daemon
  participant G as Google OAuth
  participant I as Identity-aware proxy
  participant R as Owner-only gate
  participant P as Peer daemon
  U->>H: make peer-login
  H->>G: loopback OAuth flow, desktop client, scope openid email
  G-->>H: refresh token, stored 0600 on the hub
  loop every forwarded call and state long-poll
    H->>G: refresh to ID token (aud = desktop client), cached until near expiry
    H->>I: GET https://lab.example.com/api/state, Authorization: Bearer ID token
    I->>R: verified email = the user
    R->>P: owner matches
    P-->>H: state
  end
```

- **Client config.** `TMUXRC_PEER_OAUTH_CLIENT` names the JSON file of a *desktop* OAuth
  client the deployment creates (e.g. `~/.config/tmux-rc/peer-oauth-client.json`). It is
  configuration, never code: this repository is public and ships no client.
- **Token source.** `openbus/peer_auth.py` reads the refresh token from
  `~/.config/tmux-rc/peer-iap.json` (0600, outside every checkout, like the provider
  keys). It mints an ID token whose audience is the desktop client, caches it until five
  minutes before expiry behind one lock, so concurrent peers wait for a single mint, and
  hands `peers.py` a header. That is the whole interface: `headers_for(peer) -> dict`.
  No OAuth library: the flow is one redirect and two token requests, done with httpx.
- **Login.** `make peer-login` runs Google's installed-app loopback flow with PKCE. Over
  ssh (`SSH_CONNECTION` set, or `NO_BROWSER=1`) it prints the URL; the browser elsewhere
  then fails to load the `127.0.0.1` redirect, and that address, pasted back, carries the
  code. The login is per hub, not per peer: one token reaches every peer the user owns.
  The daemon reads the file on its next mint, so no restart is needed.
- **Which header.** `Authorization: Bearer`. The daemon never reads `Authorization`, so the
  proxy consuming it costs nothing. The hub drops any `Authorization` the phone's request
  carried: that credential is the hub's to see, never a peer's.
- **Every hop carries it.** The state long-poll and every forwarded request, streamed or
  not, go through the same helper.
- **Failure is legible.** A 302 to Google sign-in or a 401 marks the peer
  `online: false, error: "login needed: run make peer-login"`, and drops the cached token
  so the next attempt mints a fresh one. A 403 means the proxy or its gate refused this
  user (the wrong account is signed in): "the proxy refused this account". A forwarded
  call gets the same message as a 502.

### What changes where

| Component | Change |
|---|---|
| `openbus/peers.py` | parse `iap+https://`, ask `peer_auth` for headers, map 302/401/403 to clear peer errors, drop the incoming `Authorization` |
| `openbus/peer_auth.py` (new) | client config, refresh-token storage, ID-token mint and cache, the login flow |
| `Makefile` | `peer-login`, and `peer-doctor` as part of `doctor` |
| docs | this page, the Tailscale-serve recipe as the default in multi-machine.md and Deploying |
| the proxy | one programmatic-access allowlist entry for the desktop client, outside this repo |

## Long-term Vision

Every machine runs the same daemon and the user adds machines from the phone: a New
machine sheet shows a `tailscale serve` one-liner or the proxy setup, and the hub finds the
peer. The hub could become optional: a tunnel service that verifies each tunnel's owner
could route between two tunnels with the same verified owner over the connections they
already hold. Then no machine needs a token and none needs to be the hub, and pushes,
scratch and history can fan in the same way. This design doesn't block that: `peer_auth`
is a header provider, and another transport would be one more URL scheme.

## MVP Scope

1. **Docs and doctor:** the Tailscale-serve recipe with an ACL example, and `make doctor`
   probing each peer. This unblocks anyone with Tailscale today.
2. **Proxy signing:** `iap+https://` peers, `peer_auth.py`, `make peer-login`, and the
   allowlist entry on the proxy. To verify end to end: hub to peer through the real proxy,
   including the live-frame stream and a token refresh mid-poll.

Deferred: a UI for login status (the per-machine error covers it), a
`Tailscale-User-Login`-based actor on the peer (a claim is enough to start), and anything
proxy-side.

## Alternatives Considered

### A dedicated service account per user, plus a gate allow-list

**Description:** create a service account per user with proxy access, key it on the hub,
and teach the owner gate to admit extra callers a peer names.

**Why rejected:** it needs an account per person, a long-lived key on disk, and a gate
change, and the peer's audit then names the account rather than the human. Its only
advantage is immunity to user-session policy. It stays the fallback if Open question 2
turns out badly.

---

### A shared service identity

**Description:** use an identity several machines already hold, and either open the peer
to everyone the proxy admits or exempt that identity from the owner gate.

**Why rejected:** everyone holding it could type into your panes. A shared identity fails
an owner-only gate by design, and working around that means opening access to a group.

---

### Tunnel-to-tunnel routing in the tunnel service

**Description:** the tunnel service forwards a request from one tunnel to another with the
same owner, over the connections they already hold. The hub needs no credentials.

**Why rejected for now:** it is only as safe as the service's check of who owns a tunnel,
and it is a change outside tmux-rc. See Long-term Vision.

---

### User credentials through gcloud / ADC

**Description:** `gcloud auth print-identity-token`, or application-default credentials.

**Why rejected:** user ADC dies daily under organization reauth policies (`invalid_rapt`),
and `--audiences` works only for service accounts. A headless hub cannot redo a reauth.

---

### ssh, either direction

**Description:** `ssh -L` from the hub, or `ssh -R` from the peer.

**Why rejected as the answer:** one side must accept inbound ssh, which a machine
elsewhere and behind NAT usually cannot. It stays documented for machines on one LAN.

---

### Bind the peer daemon to its Tailscale address (`TMUXRC_HOST=100.x`)

**Description:** what multi-machine.md suggested before this design.

**Why rejected as the default:** it works, but it moves the daemon off loopback. A
permissive tailnet ACL, which is Tailscale's default policy, then exposes every pane.
`tailscale serve` keeps the daemon on loopback, adds TLS, and adds a user identity header.

---

### Do nothing

**Description:** peers only over ssh or a private-network bind; anyone outside a LAN
installs Tailscale and binds to it.

**Why not:** Tailscale users are nearly covered by docs alone, which is why step 1 is
docs. But machines reachable only through a proxy-fronted tunnel would stay unreachable,
and the old private-network advice is the riskier bind.

## Security

- **The refresh token is the credential to guard.** With it, anyone can reach every peer
  the user owns. It lives 0600 outside every checkout, is never logged (nor is an ID
  token, nor the authorization code: the login's loopback handler logs nothing), and is
  revoked by removing the app's access in the Google account. Anyone who can already read
  the hub's files can drive the hub's own panes, so the token widens that reach to the
  user's other machines and nothing more.
- **The hub acts as the user on every peer.** Anyone who can use the hub reaches its peers
  as the user. That is safe only while the hub itself is owner-only: its own tunnel admits
  only the user, its tailnet ACL is `autogroup:self`. `make doctor` warns about this
  whenever an `iap+` peer is configured; it cannot see the hub's front door itself.
- **Scope:** the login asks only for `openid email`, so the token proves an identity and
  is not a Google Cloud credential. The allowlist entry should be limited to the peers'
  proxy backend.
- **Tailscale:** the ACL is the gate, so the recipe ships one. A peer published with
  `tailscale funnel` instead of `serve` would bypass everything.
- **Audit:** behind the proxy, the peer sees the user the proxy verified. Over Tailscale,
  `Tailscale-User-Login` is verified only as far as loopback goes.

## Open Questions

1. Does the proxy's programmatic-access allowlist work when the proxy uses a
   Google-managed OAuth client rather than a custom one? If it doesn't, the fallback is
   the per-user service account.
2. Does an organization's session-control (reauth) policy reach a refresh token issued to
   the deployment's own desktop client with only `openid email`? Policies are documented
   to cover Cloud Console, `gcloud` and cloud-platform scopes. Verify with a token kept
   for more than 24h before relying on it.
3. Does `tailscale serve` pass the original `Host` (the `ts.net` name), or rewrite it to
   `127.0.0.1`? That decides whether `TMUXRC_ALLOWED_HOSTS` is needed at all.
4. Should the login live in the daemon (a hub-page button that opens the consent screen
   on the phone) rather than a CLI? That is nicer for a hub reached only from the phone,
   but it puts an OAuth redirect handler in the daemon.
5. Who owns the desktop OAuth client: each deployment, or one the project publishes? This
   repository is public, so the client ID is configuration, never code.
