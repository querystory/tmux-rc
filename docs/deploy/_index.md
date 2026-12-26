---
title: "Deploying"
---

# Reaching the daemon from outside localhost

The tmux-rc daemon **has no authentication** — no login, no API key, no token. `POST
/api/panes/{id}/send` types into a real terminal on your machine, so anyone who can reach
its port can control your terminal. It binds `127.0.0.1:18030` to keep that "anyone" down
to your own machine — which is why tmux-rc is for **single-user machines only**: loopback
is not a permission check, and on a shared host every other account can reach that port.
The moment you put it on a network, whatever you place in front of it *is* the entire
access-control system.

These pages cover the ways to do that safely.

## Tell the daemon its public name

The daemon answers only requests whose `Host` it knows: `localhost`, `127.0.0.1`, `[::1]`
and a specific `TMUXRC_HOST` bind. Tunnels and reverse proxies forward the name the phone
typed, so until that name is in `TMUXRC_ALLOWED_HOSTS=tmux.example.com` (comma-separated,
no scheme) every request gets `400 Host is not allowed` and WebSockets close with code
1008. Browser writes also need the public origin in
`TMUXRC_ALLOWED_ORIGINS=https://tmux.example.com`. Put both in `.env` and restart the
daemon. They are DNS-rebinding and cross-site defences, not a login; see
[SECURITY.md](https://github.com/querystory/tmux-rc/blob/main/SECURITY.md). Let the proxy
pass the daemon's `Cache-Control` headers through untouched: everything is `no-store`
except the immutable assets under `/v/<version>/` and scratch thumbnails asked for by
their version (those `private`, for the browser alone), so a proxy with caching rules of its own
serves stale JS after an upgrade.

## More than one machine

Run the daemon on every machine, then list the others in one machine's `.env` and
point the phone at that one, the hub. The recommended way to reach a peer is a tailnet
ACL of `autogroup:self`, set first, then `tailscale serve --bg 18030` on the peer, which
keeps its daemon on loopback, and the peer's `ts.net` name in its
`TMUXRC_ALLOWED_HOSTS`. Then on the hub:
`TMUXRC_PEERS=lab=https://lab.<tailnet>.ts.net`. Their panes join the hub's list as
`lab:main`, and everything you do to one goes to its machine. On one LAN an ssh forward
works too (`ssh -N -L 18031:localhost:18030 lab`, then `lab=http://localhost:18031`),
and a peer behind an identity-aware proxy is written `lab=iap+https://…` and reached as
you after `make peer-login`. See [Several machines, one fleet](../design/multi-machine.md)
and [Reaching a peer](../design/peer-reachability.md).

{{< cards >}}
  {{< card link="other-tunnels/" title="Other tunnels" subtitle="Tailscale (prefer this) and ngrok — what to know before you pick one." >}}
  {{< card link="cloudflare-tunnel/" title="Cloudflare Tunnel + Access" subtitle="A public hostname with a real login in front of it. Step order is the security control." >}}
  {{< card link="previews/" title="Previewing work" subtitle="Mocks and throwaway previews through the daemon, without a second tunnel." >}}
{{< /cards >}}
