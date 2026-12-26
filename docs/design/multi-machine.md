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

## Scratch: listed and forwarded, never copied

Each page stays on the machine that made it, beside the repo and the agent that wrote it.
The hub only lists and forwards:

- **Listing.** The hub's Scratch gallery adds each online peer's pages, read from that peer's
  `GET /api/scratch` (the gallery as data, cards resolved there, where the panes and
  transcripts are). A peer's folder `wip` is `lab:wip` on the hub, and the pane that made it
  `lab:%9`. Listing a gallery makes its missing previews and descriptions, so nothing else
  reads it: Recent asks each peer's `GET /api/scratch/recent`, and a peer pane's Links are
  that peer's own `/api/panes/%9/scratch`, both read-only. A peer offline, slow (5s) or without scratch adds nothing. The
  open gallery's five-second check compares the hub's tag with every peer's, so a page
  landing on any machine reloads it.
- **Serving.** `/scratch/lab:wip/...` goes to lab's `/scratch/wip/...` through
  `PeerProxy`, and `/api/scratch/lab:wip/...` (the viewer's maker, version and move) to
  lab's `/api/scratch/wip/...`. The folder must be one folder name and no segment may be
  `.` or `..`, so nothing climbs out. The hub's own `no_cache` middleware runs outside
  the proxy, so a forwarded page gets the hub's sandbox and `no-store`, never the peer's
  headers. A peer's redirect into its `/scratch/` is renamed under `lab:`.
  A colon is legal in a folder's name, so a folder of the hub's own already called
  `lab:wip` (live or archived) wins the name: its link and its Archive, Restore and Delete
  stay on the hub, and lab's `wip` is left out of the hub's lists until the name is free
  (`Fleet.folder`). Local first, so adding a peer never takes over a page that was there.
- **Ready and Updated.** The hub already follows each peer's `/api/state`, which carries
  that peer's news (push.py). The hub adds it to its own, renamed and marked with its
  machine (its times are on that machine's clock, so the app keeps a mark for each), so
  every open app shows
  the notice, and pushes each one that is new since it last looked: the phone subscribes
  only at the hub. What a peer lists as it comes online is old news.
- **Feedback.** The viewer's composer asks the page's machine for its maker, so a peer's
  page answers with a peer pane (`lab:%9`) and the message goes there, its `Re scratch
  wip: ` naming the folder as that agent knows it. The To chip offers only that machine's
  panes. Archive and Delete of a peer's page go to the peer. The gallery sends whose each
  page was as it was picked, and Undo keeps it, so a folder made here since under the name
  `lab:wip` is never archived in its place.

## Accounts: one login, one account

Each daemon lists its own accounts and meters their plans, since both read local files.
The hub asks each answering peer for its `/api/accounts` and `/api/usage` whenever the
phone asks it, and merges them (`peers.merge_accounts`, `peers.merge_usage`):

- A login is matched by `identity`, a digest of its Claude account and organisation ids
  that `accounts.py` reports for each signed-in profile. Never by dir, which is each
  machine's own, nor by name, which two people in one organisation can share.
- A peer's profile on a login the hub already has joins it: its panes (prefixed) are the
  account's, so the chip, the filter and the graph's Account lens all see one account.
  The profile keeps `on`, its dir on each machine (`""` is the hub), and `also`,
  those dirs as the phone names them, so a call to a machine names that machine's dir.
- A login only a peer has is its own account, named `Work · lab`, in a free colour, and
  listed read-only in Settings: its rename and removal belong to that machine.
- Usage is one meter per login: a peer's row for a login already metered is the same
  plan, so its panes join that meter and it is not counted twice. A quota-blocked
  Antigravity pane is still offered its own machine's launcher (`adc_on`), and told its own
  machine's credits setting (`credits_off_on`).
- The New session sheet offers, for a window on a peer, the accounts signed in there,
  and sends that machine's dir. A machine that does not answer is left out, as its panes
  are.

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

## Not yet

- **Move to another account or agent** is for the hub's own panes, between the hub's own
  accounts: a peer's pane shows neither, however many accounts that peer has. Its own app
  moves it.
- **Push notifications** come from each daemon's own watcher, and the phone subscribes
  only at the hub, so a peer's pane that needs you shows up in the list but sends no
  push. Next step: the hub raises pushes from the peer states it already follows.
- **Codex accounts** are never merged across machines: Codex keeps no non-secret file
  that names its login, so a peer's Codex account is always its own, labelled with the
  machine, and its meter is shown beside the hub's even when it is the same login.
- **Pins, the Archived shelf and history** (the heatmap and usage) stay per machine. A
  peer's page can't be pinned on the hub, and its archived pages are listed only on the
  peer (Undo after an Archive still works from the hub).
- **A peer's placeholder** (its page still in progress) links its maker as `/m/#pane=%9`,
  the peer's own id, and its newer pages under the peer's `/scratch/`: rendered by the
  peer, it does not know the hub's names for them.
- **Live Mode** (voice) routes only to the hub's panes.
