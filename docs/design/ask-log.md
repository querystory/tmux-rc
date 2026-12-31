# Design: the ask log

Status: **implemented**. The `asks` table in the history database, written by the watcher,
read at `/api/history/asks` and summed in the daily digest.

## What it is for

The digest could say what got done but not what it cost the user in waiting: how many
times agents stopped to ask, how long each sat before an answer, and how many of those
answers went from tmux-rc rather than the desk. That is the "Remember" and "measure the
loop" steps of the openbus narrative: before anything can answer for the user, or be
judged to have saved them time, there has to be a record of each ask.

## What a row holds, and what it never holds

One row per showing of an ask: the pane (its restart-proof key), the tmux session, the
working directory, the pane's pull requests, when it was shown, when it ended, whether a
reply went from tmux-rc, and, for a menu answer, the key that picked it.

It holds no words. The question and the answer are already kept, whole and in order, in
the agent's own transcript, which agent-history indexes. A second copy here would drift
from the original, grow without bound, and, worst, keep whatever the user typed into a
new store: a password typed at a prompt, a token pasted into a reply. A menu key ("1",
"y") is the only input kept, because it is one of the choices the agent drew, never
free text. The ask's identity is the same digest the snooze uses, so a question's text
never reaches the database by that route either.

## One tracker, fed by the cards the dashboard draws

An ask can end anywhere: on the phone, from a push action, at the desk, or because the
pane closed. Only the watcher sees all of those, as the card leaving Needs you. So the
log has one tracker, in the same place and under the same lock that stamps each
published card's ask identity for the snooze. Every card read from a screen either keeps
the pane's showing (the same ask), or ends it and, if it asks something new, opens the
next one at that same moment, so two waits meet and no minute counts twice. A card from
a screen that could not be read, or one still waiting on its confirming capture, changes
nothing, so a failed parse or a flicker never splits one wait in two.

The tracker records what happened as a list of events (opened, ended, replied), and
each publish, the tick's and an input-driven reread's alike, writes them in order, one
writer at a time and in one transaction, so a pane whose screen keeps failing holds up no
other pane's. Each event names its showing by pane and
start, so a reply credits exactly the showing it went to: never the question it brings up
next, nor an earlier showing of the same question. A question shown and answered between
two writes, a question that comes back, a second reply: each falls out of the order of
the list, with no rule of its own.

A showing starts when the dashboard first showed it, not at the dashboard's waiting
clock, which does not restart when a menu's choices change under the same prompt.

## Restarts and closed panes

At start, the open rows the last run left are read once, before any card is published,
alongside the snooze and checkpoint preload. The read only reads, so a database too busy
or full to write still answers it; if even that fails, the next write tries again with a
fresh pane listing, and the log starts then. A showing still up carries on with its
start; one whose pane is gone (absent from the full pane listing, or on a tmux server
that no longer exists, as after a reboot, even before a new one starts) ends, as an event
like any other, when pane history last saw the pane, the nearest known time to when it
went. Counting the downtime as waiting would make every overnight reboot look like hours
of neglect. On shutdown the events not yet written are written; showings still up stay
open for the next run.

A daemon watching a single pane (`TMUXRC_TARGET`, a development mode) keeps no ask log:
its view cannot tell a closed pane from one it stopped watching, and a label it follows
can move between panes, so every ending it recorded would be a guess.

## Why the table sits outside the migrations

Unlike the rest of the history schema, the table is not a numbered migration step. It is
created whenever it is missing, by the history endpoint and by every write of events.
The start only reads it, and takes a missing table as nothing left, so it works with no
room to create one. A disk too full to create it leaves out only the ask log (its events
wait, the newest thousand, and retry a minute on), the rest of history runs on, and the
log returns once space does. An older tmux-rc still opens the database after a revert.

## What counts as answered here

Every reply tmux-rc sends to a pane already passes one place, the input wrapper that
ends a snooze. Noting the reply there is exact; inferring it from the screen afterwards
would need a guess about who changed it. The showing is read as the keys go out, and
only while the card still asks it: once an answer has taken the question off the card,
a later Enter answers nothing. "Answered here" therefore means a reply went from tmux-rc
while the dashboard showed that question; if it was answered at the desk a moment before
and the dashboard has not yet read the screen again, tmux-rc cannot know, and the next
reply sent while it still shows counts.

What counts is what already ends a snooze: an answer button or push action, a submitted
typed reply, and Enter pressed in the browser's terminal. A key is kept only for an
answer button or push action, and only when it is one of the question's own one-key
answers (a menu digit, a listed key); both are checked against the screen under the send
lock before they go out. Other keys pressed in the browser's terminal, and Live Chat's
one-key presses, are keystrokes, not answers: crediting them would need the same screen
check, which those paths deliberately do not make, so an ask they answer counts as
answered elsewhere.

A reply from here marks the showing but does not end it: it ends when the card leaves
Needs you, so a reply the agent ignores still counts as waiting. An answer the dashboard
sees land (a cursor walk's picker gone) ends it at once, so the same question asked again
is a showing of its own.

## Why no branch column

The branch looked like the obvious join to the work, but agents commonly sit at a
repository root and work in a worktree through `git -C`, so the pane's directory names
the wrong branch (the digest learned this joining effort). The pane's pull requests are
what the rest of tmux-rc already trusts for that join, so those are kept instead, with
the directory beside them. The digest copies none of them: it keeps only the times and
whether each was answered here.

## Alternatives rejected

- **Storing the question and answer text.** Duplicates the transcript and copies typed
  secrets into a new store. The link to the transcript is the pane, its directory and the
  time, which is what agent-history looks a turn up by.
- **A judge that answers from this record.** That is a new model call and a decision to
  act for the user; it stays a later, separate choice. This log only records.
- **Logging from the push service.** Pushes cover only the asks a notification went out
  for and miss every answer given at the desk.
- **Reconciling the deck against the log once a tick.** Every showing that came and went
  between two ticks, and every reply racing a tick, needs a rule of its own there. An
  ordered list of what the tracker saw needs none.
