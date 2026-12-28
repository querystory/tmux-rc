# Control-mode reads: tmux says which panes printed

The watcher reads every pane once a tick (1.5s) and asks tmux before each read whether
the screen could have changed. It used to answer that from `#{window_activity}`, a
per-window clock with one-second resolution, and it found focus moves by asking tmux for
the focused pane ten times a second. Both are guesses made by polling. Now tmux tells us
directly: one control-mode client (`tmux -C`) per session reports each pane's output and
every focus move as they happen.

## What changes

- **Focus follows at once, and nothing polls it.** Every control client gets
  `%window-pane-changed`, `%session-window-changed`, `%client-session-changed` and
  `%client-detached` for the whole server, whatever session it is attached to. Any one of
  them runs the same cheap focus check the 0.1s poll ran, on a thread of its own, so it
  also works while a long tick is busy with model calls (the poll only ran between ticks).
  The `FAST_POLL` loop stays for when control mode is not running, and while terminals
  are attached to more than one session: they take focus from each other by whoever typed
  last, which no notification reports.
- **A pane is recaptured because it printed, not because its window did.** A client sends
  `%output %<pane>` for every write in its session; we keep only the time of the latest per
  pane. A pane is skipped when it printed nothing since its last capture began. The old
  clock was the window's, so an idle pane beside a busy one was recaptured every tick,
  and same-second bursts needed a timing rule of their own. Geometry, copy mode, a dead
  pane and the tty checks still guard the skip; the 30s reconciliation stays because a
  terminal reset (`send-keys -R`) changes the screen without printing.
- **No control mode, no change.** A session without a live client (tmux older than 3.2,
  which lacks `-f`, a client that died, a session just created) falls back to the activity
  clock for its panes, and a failed attach is retried after a minute. Nothing is rechecked
  at startup beyond attaching.

## Measured

Isolated tmux 3.8 server, 18 panes in two sessions (six spinners, two floods, nine idle
shells, one of them beside a spinner in a split window), daemon with `TMUXRC_NO_LLM=1`
and its own database, 60s after a 15s warm-up; tmux calls counted through a logging shim,
CPU taken in a second run without it.

| | before | after |
|---|---|---|
| tmux processes per second | 20.0 | 9.5 |
| daemon + children CPU | 9.5% | 7.7% |
| tmux server CPU | 2.8% | 3.6% |
| focus move to `/api/state`, median (max) | 109 ms (123) | 38 ms (92) |
| captures of the idle pane beside a spinner, per minute | 47 | 3 |

What remains is one capture per busy pane per tick: those panes really did change. The
server spends a little more sending output to the two clients. The focus figure includes
the benchmark's own 5ms polling of `/api/state`.

## The clients are nobody at a terminal

A control client is an attached client, which is what kept control mode out before
([go-port.md](go-port.md)): tmux, and tmux-rc, would take it for a person. Each is
attached with `-f ignore-size`, and that flag is how everything tells it apart (`-E`
also keeps attaching from applying `update-environment` to the session, and `-N` keeps it
from starting a server):

- It never sizes a window.
- `Pane.is_attached` counts only terminals (the `TERMINALS` format), so a grouped pane is
  still filed under the session someone is in, and fitted windows are not given back.
- `fit` ignores ignore-size clients when it asks whether a terminal is in use (the same
  rule tmux-ide's viewers need).
- `active_pane_id` takes the most recently used terminal's pane. tmux's own answer counts
  an attach as use, so one of our clients would otherwise take focus from the person at
  the desk.

iTerm2's `-CC` is a real person in control mode and does not set ignore-size, so it still
counts; we never filter "control clients" as such.

Attaching also counts as use of the session, and with no terminal attached tmux's focused
pane is the most recently used session's. So new clients attach least recently used
first and tmux's own pick last (session activity has whole-second resolution), one at a
time (two attaching at once land in either order), and the order tmux had is the order it
keeps. A client that reattaches alone later (after its session was
renamed, say) does move that session to the front; a command run outside tmux with no
target would then land there.

Each client also counts toward `#{session_attached}` in a user's own status line and fires
`client-attached` hooks. A session with `destroy-unattached` is never watched: our client
leaving would be its last client leaving, and tmux would kill it. Nothing attaches while
tmux's own pick has no card (one pane watched with `TMUXRC_TARGET`, or another member of its
group on the deck), since attaching would put a session ahead of it; those fall back to
polling. These are the price of push; none of them changes what a terminal shows.

## Alternatives rejected

**Rendering the `%output` stream.** That is a terminal emulator. `capture-pane` already has
tmux's rendered grid; the stream is used only as "this pane changed".

**Capturing over the control connection.** Commands sent down the same pipe come back in
order with the `%output` around them, so a capture and the output after it cannot overlap,
and it would remove the capture forks too. It needs a command writer, `%begin`/`%end`
matching and timeouts on a pipe shared with notifications, and moves every capture off
`tmux._run`, the one seam the demo server and tests swap. Ordering costs little here:
output is stamped when we read it, which is always after tmux applied it to the grid, and
compared with the time the capture started. A capture racing output only adds a capture;
output still queued in the pipe when a tick decides is picked up by the first tick after
it is read, since it is stamped later than the last capture whenever that is (a long
backlog can hold a pane's screen back for several ticks). Worth revisiting if capture forks
become the cost.

**Waking a tick on output.** A working agent repaints its spinner ten times a second, so
either ticks run constantly or a quiet-period gate decides, and any gain then disappears
behind the second capture that confirms a question and the model call. Content stays on
the tick; focus, which the user sees move, is what reacts at once.

**One client for every session.** A client gets `%output` only for windows in its own
session. Linking every window into a hidden session of ours would show up in the user's
session list and change what `kill-window` does. Subscriptions (`refresh-client -B`) are
per session too, and checked once a second.

**`-f no-output`.** It turns off the very notifications we want.
