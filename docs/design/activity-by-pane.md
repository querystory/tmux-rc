# Design: Activity by pane

Status: **implemented** (`web/m/field.js`, `GET /api/history/panes`, `History.pane_runs`).

## What it is

The Activity card says how many panes ran over time. It cannot say which ones, when, or what
they were waiting on. Activity by pane answers that for today: one row per pane in each session
and tool it had (a pane that moved keeps each stretch where it ran), grouped by
tmux session, time across from midnight to now, each stretch in the state the daemon saw
(the chart colours and state names every other surface uses). A cursor plays the day back:
press play, drag the slider or tap across the rows, and each row's dot and a line of fleet
counts show the moment under it. A tap on a stretch reads it ("session · tool · title,
Running 11:50–12:45").

It opens from the Activity card, by its **By pane ›** link or, once the card is open, a tap on it
outside its controls and chart (folded to the bottom strip, a tap elsewhere unfolds it), as Running by hour opens from its card. The idea came from Agensh's
"agent activity field".

## Decisions

**Panes idle all day fold into one line.** A large fleet keeps dozens of quiet panes open;
one row each would bury the handful that did anything. They still count in the fleet's
totals under the cursor.

**Titles come from the live fleet.** History records each pane's identity, session, tool and
state, never its title, and recording titles would grow every inventory row for a label that
changes as the agent works. A row whose pane is still open, matched by its whole identity
(the response names the live tmux server, since after a reboot a new pane can reuse an ended
one's id and pid), shows its current title; one that ended shows when ("ended 14:36"). On a
phone the tool's logo stands in for its name.

**Blank means the row has no run there.** A run ends where the daemon stopped covering it
(the same COVERAGE the Activity chart uses for its gaps), so a restart or a sleeping laptop
that outlasts it shows as a blank, never as a state carried forward. A blank also follows a pane that closed,
or precedes one not yet open; a tap tells them apart: Not open here where the daemon was watching (the
pane was closed, or in another session or tool), No observation where it was not.

**Opens at the busiest minute.** The cursor starts where the most panes were running, the
moment most worth reading; play rewinds to midnight from the end.

**Today only.** Five-minute or coarser cells over several days blur a pane's stretches into
noise, and the Activity card and Running by hour already cover the longer view.

## Why a per-pane query

`/api/history` sums each sample into counts per session and tool before it leaves the
server, which is what the charts need and all they can afford over 90 days. The field needs
the opposite cut: one pane, every change, one day. So `GET /api/history/panes?since=<ms>`
reads the day's inventories (an index range on `snapshot_intervals`, plus the interval open
at `since`), and collapses consecutive ticks into runs on the server: a day comes back as a
few hundred runs, tens of kilobytes, instead of a thousand inventories. The client sends its
own midnight, so a phone in another timezone still sees its day; the server holds it to the
last 26 hours, which bounds the work.

The cost is decoding each distinct inventory of the day once per request, a few hundred
milliseconds on a busy machine's day. That is paid only while the view is open and shown, at
most once a minute (a failed read retries after half that), so it was not worth a cache or a new table. Recording per-pane runs as they happen
would make the read free, but would add a second write path that has to agree with the
inventories forever.

## No new LLM call

Everything drawn is already recorded by the daemon or on the live card.

## Rejected

From Agensh, the KPI tiles, the claim board and the chat graph. Each depends on agents
reporting into a shared service. tmux-rc installs nothing in agents and observes them from
outside, so only the field, built from what the daemon already sees, carried over.

The field on the dashboard itself (rather than its own view) was rejected: forty rows do not
fit a card, and a card-sized field shows only the busiest few, which the Sessions cards
already do.
