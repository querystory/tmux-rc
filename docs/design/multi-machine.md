# Several machines, one fleet

Status: implemented (`openbus/peers.py`, `TMUXRC_PEERS`, the New session sheet's Machine,
accounts merged across machines, the machine chip and filter).

## Why

One machine runs out before the agents do: every agent pane costs memory, so someone
who outgrows a box adds a second machine and runs a second tmux-rc on it. That gives them two phone apps, two lists, and two places to look
for what is waiting, which is the split tmux-rc exists to remove. They want one list.

## The shape: a hub and its peers

Every machine runs the daemon it already runs, unchanged. One of them, the **hub**, is
told about the others, its **peers**:

```sh
# the hub's .env
TMUXRC_PEERS=lab=http://localhost:18031,gpu=http://gpu.tailnet.example:18030
```

The hub shows its own panes and every peer's in one list, and forwards anything done to
a peer's pane to that peer. The phone talks only to the hub, at the address it already
uses, through whatever tunnel it already has.

```mermaid
flowchart LR
  phone["phone"] --> hub
  subgraph desk["desk (hub)"]
    hub["daemon + PeerProxy"] --> t1[("tmux")]
  end
  subgraph lab["lab (peer)"]
    p1["daemon"] --> t2[("tmux")]
  end
  hub -- "long-poll /api/state, forward /api/panes/lab:…" --> p1
```

### Why not one daemon driving remote tmux over ssh

It looks smaller, since a daemon only runs `tmux capture-pane` and `send-keys`, but most
of what makes a card useful reads the machine itself: the agent's process and its
children, its transcript on disk, its account directories, its worktrees, its scratch
pages. Over ssh each of those would need its own remote path. A peer daemon already
reads all of them locally, so the hub only has to ask it.

### Why not the relay

The relay could hold a tunnel per machine and let the app switch between them. That only
gives you switching, not a merged list, and it changes the relay and tunnel client, which
not every deployment runs. The hub needs only a network path to each peer.

## Naming: `machine:id`

A peer's pane `%3` reaches the phone as `lab:%3`, and its session `main` as `lab:main`.
tmux allows a colon in neither, so a prefixed name never collides with one of the hub's.
Every surface that groups or labels by session (the list, the sidebar, Atlas, the fleet
graph) shows the machine without knowing that machines exist. Each pane also carries a
`machine` field, and `/api/state` lists `machines` (the hub first, then each peer with
`online` and its last error).

## Routing (`PeerProxy`)

An ASGI middleware, innermost, so a forwarded request has already passed the hub's Host
and Origin checks. A request goes to a peer when it names one:

1. **In its path:** `/api/panes/lab:%3/live` goes to lab as `/api/panes/%3/live`. This
   covers live frames, history, send, compose, images and every other per-pane call.
   Only a pane id (`%N`) after the prefix counts: `lab:0.0` stays the hub's own tmux
   address for its session named lab.
2. **In `?machine=lab`:** calls that name no pane, like `/api/launchers` and
   `/api/sessions/dirs`, and `POST /api/sessions` for a new session there.
3. **In its JSON body:** a `pane_id`, `pane`, `session` or `was` with a peer's prefix,
   such as a new window in `lab:main`.

A body's prefixes are stripped whichever of the three chose the peer, so a rename sent to
`lab:%3` carries the session it showed as `main`, which is what lab compares it with. A
request that names two machines, in any mix of the three, is refused rather than guessed.

A JSON reply's top-level ids, and the panes in a close's `killed` list, come back
prefixed, so the window the hub just opened on lab is `lab:%9` to the phone. Each peer
pane also carries its machine's tmux prefix, for the key row's Prefix button, and its
worktree key is prefixed, so a clone at the same path on two machines is two checkouts. Origin, Referer and
`Sec-Fetch-*` are dropped, because the hub has already checked them and they name the
hub, not the peer. The identity headers pass through, so the peer's audit log still
says who acted.

## State: one version for all of them

The hub holds a long-poll on each peer's `/api/state`, exactly as a phone would, and
bumps `Fleet.seq` whenever a peer's state changes, it goes away, or it comes back. The
hub's `version` is its watcher's version plus `seq`. Both only grow, so the sum does
too, and the phone's long-poll ends on a change on any machine. Every answer replaces
the peer's state, even one at an unchanged version: its worktrees refresh on their own
clock, as the hub's own do, and show on the next state the phone asks for. A peer that stops
answering drops out of the list, the app says once that it can't be reached, and it is
polled again every 5s. One whose own watcher has stalled still answers, so its `stale`
rides in `machines` and the app's Live badge reads Stalled, naming it. One that has not
ticked yet answers at once rather than holding, so the hub waits a second before asking
again.

## Accounts: one login, one account

Each daemon lists its own accounts and meters their plans, since both read local files.
The hub asks each answering peer for its `/api/accounts` and `/api/usage` whenever the
phone asks it, and merges them (`peers.merge_accounts`, `peers.merge_usage`):

- A login is matched by `identity`, a digest that `accounts.py` reports for each
  signed-in profile: of its Claude account and organisation ids, or of its Codex user and
  workspace ids (read from `auth.json` for that alone; no token or email leaves it). Never
  by dir, which is each machine's own, nor by name, which two people in one organisation
  can share. A Codex login by API key, or kept only in the keyring, has no identity, so it
  stays the machine's own.
- A peer's profile on a login the hub already has joins it: its panes (prefixed) are the
  account's, so the chip, the filter, the graph's Account lens and Move all see one
  account. The profile keeps `on`, its dir on each machine (`""` is the hub), and `also`,
  those dirs as the phone names them, so a call to a machine names that machine's dir.
- A login only a peer has is its own account, named `Work · lab`, in a free colour, and
  listed read-only in Settings: its rename and removal belong to that machine.
- Usage is one meter per login: a peer's row for a login already metered is the same
  plan, so its panes join that meter and it is not counted twice.
- The New session sheet offers, for a window on a peer, the accounts signed in there,
  and sends that machine's dir. Those come from the machine's accounts reply, apart from
  its panes: a reply that times out offers none of its accounts, even while its panes
  are still listed.

The machine itself shows as a chip on a peer's panes and as a filter
([machine-chip.md](machine-chip.md)).

## Reaching a peer

The daemon has no authentication of its own: it trusts the network (docs/PRD.md).
Never bind a peer to a public address. [Reaching a peer](peer-reachability.md) has the
reasoning; in short, use one of:

- **Tailscale serve (recommended).** On the peer, `tailscale serve --bg 18030` publishes
  `https://lab.<tailnet>.ts.net` to the tailnet while the daemon stays on loopback; add
  that name to the peer's `TMUXRC_ALLOWED_HOSTS`, and give the tailnet an ACL that lets
  only your own devices (`autogroup:self`) reach it. On the hub:
  `lab=https://lab.<tailnet>.ts.net`.
- **An ssh forward** from the hub, for machines on one LAN:
  `ssh -N -L 18031:localhost:18030 lab`, then `lab=http://localhost:18031`. The peer
  keeps listening on loopback only. Run it as a `--user` unit with `autossh` (or
  `Restart=always`) so it comes back.
- **An identity-aware proxy** (such as Google IAP in front of a reverse tunnel with an
  owner-only gate): write the peer `lab=iap+https://lab.example.com`, point
  `TMUXRC_PEER_OAUTH_CLIENT` at a desktop OAuth client's JSON, and run `make peer-login`
  once on the hub. The hub then signs every request to that peer as you.

`make doctor` on the hub says, per peer, whether it is reachable, needs a login, was
refused, or has no route.

## Push notifications from peers

The phone subscribes only at the hub, so a peer has no device to push to. The hub raises
its peers' pushes itself, from the states it already follows: `PushManager.evaluate`
reads a peer's panes (`Fleet.current()`) beside its own, as the phone sees
them (`lab:%3`), and runs them through the same rules: an ask settles for 5s, a turn is
told about once (kept across a peer's absence, so it does not buzz again when the peer
comes back), a snooze (reminded once it ends), the rate cap, `waiting_on: external`. The
"Ready" quiet is the hub's own: it never sees a peer's Ready, so a peer's Scratch page
can still bring a plain Needs-you push. It skips a peer
that is unreachable, says its own state is stale or not booted, or marks the pane
`parse_ok: false` (a question kept over a failed reparse, which a local push skips too).
The tap opens `lab:%3` on the hub.

**Answering from the notification.** A local answer is guarded by the pane's input
generation, its question's fingerprint and its frame (`claim_question`). The hub cannot
check any of those for a peer's pane, and must not guess at them, so it adds no guard of
its own: it sends the menu digit or answer key to the peer's `/api/panes/%3/send` with the question
token (`question.fp`) the peer's `/api/state` carried, and the peer's own
`claim_question` accepts or refuses it, exactly as for an answer tapped in the app. A
refusal comes back to the tap as a 409. The peer issues that token for single-key
questions only (a menu or a letter key), so any other peer question (free text, a cursor
picker) notifies without answer actions and the tap just opens the pane.

A peer never doubles a push: the phone's subscription and its answers go to the hub's
`/api/push/*`, which name no pane and are never forwarded. Only a device subscribed at a
peer's own address (its app opened there directly) would hear from both.

## Not yet

- **Scratch pages and their pins, Recent and the activity history** (the heatmap) stay per
  machine. Usage is the exception: the meters and their past windows come from every machine.
  The hub does not serve a peer's pages, so a peer pane's card lists none rather than
  links that would resolve against the hub's own Scratch.
- **Live Mode** (voice) routes only to the hub's panes.
