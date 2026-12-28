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

One row per ask: the pane (its restart-proof key), the tmux session, the working
directory, the pane's pull requests, when it was asked, when it ended, whether a reply
went from tmux-rc, and, for a menu answer, the key that picked it.

It holds no words. The question and the answer are already kept, whole and in order, in
the agent's own transcript, which agent-history indexes. A second copy here would drift
from the original, grow without bound, and, worst, keep whatever the user typed into a
new store: a password typed at a prompt, a token pasted into a reply. A menu key ("1",
"y") is the only input kept, because it is one of the choices the agent drew, never
free text. The ask's identity is the same digest the snooze uses, so a question's text
never reaches the database by that route either.

## Why the watcher writes it, and only from a full inventory

An ask can end anywhere: on the phone, from a push action, at the desk, or because the
pane closed. Only the watcher sees all of those, as the card leaving Needs you, so it
opens and ends rows from the same published cards the dashboard draws. It writes from the
final inventory of a tick, as the pane history does, never from the progressive
publishes during a tick, which mix old and new cards.

A pane whose screen went unread this tick, or has no first reading yet after a restart,
keeps its ask as it was, and so does a pane the daemon does not watch (single-pane mode)
on a tmux server still running, whose absence from the inventory says nothing. Otherwise a failed parse would end an ask that is still on
screen, and the next read would open it again as a new one, splitting one long wait in
two. The open asks are read back from the database once at startup for the same reason:
a restart does not repeat an ask the last daemon already logged. Open asks of a tmux
server that is provably gone (a reboot) end when pane history last saw their pane, the
nearest known time to when it went; counting the downtime as waiting would make
every overnight reboot look like hours of neglect.

A new ask that replaces an open one on the same pane starts when it is first seen. The
dashboard's waiting clock does not restart when a menu's choices change under the same
prompt, but the ask's identity does, and reusing that clock would count the same minutes
twice.

The table is not a numbered migration step, unlike the rest of the history schema. It is
created, if missing, on every start, outside the migrations, so a disk too full even for
it, or a payload rebuild deferred for space, leaves out only the ask log while the rest of
history runs on, and an older tmux-rc still opens the database after a revert.

## Why "answered here" is captured at the send, and written by the tick

Every reply tmux-rc sends to a pane already passes one place, the input wrapper that
ends a snooze. Marking the ask there is exact. Inferring it from the screen afterwards
would need a guess about who changed it. The reply is tied to the ask the pane's card
showed as the keys went out, by its identity and when its wait began, so a quick answer
never credits the question it brings up next, nor an earlier ask of the same question.
The send only notes it in memory; the tick that logs asks writes it with them in one
transaction, so there is one writer. A reply whose ask the tick never logged (shown and
answered between two full ticks) is logged as an ask of its own that has ended, rather
than lost.

What counts as a reply from here is what already ends a snooze: an answer button or push
action, and a submitted typed reply. A key is kept only for the first two, and only when
it is one of the question's own one-key answers (a menu digit, a listed key); both are
checked against the screen under the send lock before they go out. Keys pressed in the
browser's terminal and Live Chat's one-key presses are keystrokes, not answers: crediting
them would need the same screen check, which those paths deliberately do not make, so an
ask they answer counts as answered elsewhere.

A reply from here marks the ask but does not end it: the ask ends when the card leaves
Needs you, so a reply the agent ignores still counts as waiting.

## Why no branch column

The branch looked like the obvious join to the work, but agents commonly sit at a
repository root and work in a worktree through `git -C`, so the pane's directory names
the wrong branch (the digest learned this joining effort). The pane's pull requests are
what the rest of tmux-rc already trusts for that join, so those are kept instead, with
the directory beside them.

## Alternatives rejected

- **Storing the question and answer text.** Duplicates the transcript and copies typed
  secrets into a new store. The link to the transcript is the pane, its directory and the
  time, which is what agent-history looks a turn up by.
- **A judge that answers from this record.** That is a new model call and a decision to
  act for the user; it stays a later, separate choice. This log only records.
- **Logging from the push service.** Pushes cover only the asks a notification went out
  for and miss every answer given at the desk.
