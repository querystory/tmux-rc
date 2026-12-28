# Design: Live screens

Status: **implemented, variant B** (`web/m/screens.js`, `POST /api/screens`). The user has not
picked between the mock's two variants yet; this records why B was built and what A would
change.

## What it is

The screens of the panes doing something, small, so "who is stuck, what is it doing" is
answered by looking rather than by opening panes one at a time. At the desk a Live screens
card heads the dashboard, under its filters: Needs-you tiles taller and ringed amber,
then the working panes; the idle and quota-blocked ones are only counted in the heading. On a phone the same tiles
form a strip atop the Sessions list that snaps a screen to a swipe, the next one peeking. A
tile opens its pane. Under two panes, or with nothing working or waiting, it is not drawn.

## Why on the dashboard and list (B), not a place of its own (A)

The mock (scratch `screens-wall`) offered A, a Screens row among the sidebar's places with
every pane in a grid (a full-height strip on the phone), and B. B was built because:

- **It is seen without asking.** A wall you have to go to is one more place to remember;
  the point is to notice a stuck pane, and the list and dashboard are where you already look.
- **It shows only what changes.** Idle screens look alike and do not move; folding them into a
  count keeps the wall short, and keeps a large fleet's refresh small.
- **Casual users see nothing new.** One pane, or panes all at rest, draw no wall.

The cost: while panes are busy it pushes the phone's list down by one strip, and the
dashboard's other cards by a row of tiles per few busy panes (more on a narrow window), and an idle pane that stopped by mistake is only counted, not shown (the list still has
it). If the user picks A, the module stays: A is the same render over every pane, mounted in a
page of its own.

## How the screens arrive

The live view streams one pane through its own long poll (`/api/panes/{id}/live`), capturing
every 250ms. Doing that per tile would be a capture loop and a held request per pane, and over
the tunnel the bandwidth is the risk. The wall makes one batched read instead:

- **No new capture and no LLM call.** The watcher already keeps a snapshot of each pane's
  screen each time it really changes (spinner and timer churn excluded); the wall reuses those
  and adds no capture of its own.
  `/api/screens` reads the visible screen of the newest snapshot of each pane asked for, never
  its scrollback, so an old prompt never passes for the current one. The snapshots are plain
  text, so tiles are monochrome; color would mean capturing again.
- **Only what a tile shows.** The client measures how many rows its tallest tile holds and
  asks for that many from the bottom; each row is cut at 100 columns, wider than any tile. A
  shorter tile shows the last rows it holds, and a short screen starts at the tile's top.
  A tile ends at the input, as the open terminal does: the card's input row, found again on
  this snapshot, and the status rows under it are left out (docs/design/live-view.md), since
  they are the same chrome on every agent and would fill a small tile. A snapshot newer than
  the card that no longer shows that row (a menu in its place) is shown whole.
- **Only what moved.** The request carries the snapshot id it already shows for each pane, and
  a pane still on that snapshot and cut is left out (the id carries the cut). Ids rather than a timestamp, because a snapshot is
  stamped at capture and appended after, so a `since` time could miss one. A POST, since the
  lists grow with the fleet.
- **Only what is seen.** At the desk the tiles on the card; on a phone the screen in view and
  its neighbours, read again as soon as a swipe settles. Every 4 seconds, one read at a time,
  and nothing while the wall is scrolled out of view, on another page or in a hidden tab.

Measured on the demo fleet (49 panes, 16 busy or asking): the desk card's first read is about
12KB, and a phone's about 2KB. A full 12-row agent screen is about 750 bytes, so a desk with
40 busy panes reads near 30KB first (about 6KB gzipped), then only the screens that changed;
a phone reads at most three taller screens, a few KB, whatever the fleet's size.

## Left out

- Panes on other machines (peers) have no snapshot here: their tile shows the card's
  headline until the wall learns to ask the peer.
- Color, and the dim marks the parser sees.
