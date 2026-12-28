# Session report: what a session did, and what became of it

Status: **implemented** (`openbus/report.py`, `web/m/report.js`).

A pane's overview says what its agent is doing now. It does not answer the questions you have
on coming back to it days later: what did I ask for, where did it stop, did that work ever
land, and how much of my attention did it take? The answers exist, spread over a transcript,
GitHub and the session index. The report puts them in one folded card in the overview of
every Claude and Codex pane.

## Four parts, each with its own evidence

- **Asked** and **Where it ended** are a model's reading of the transcript alone: a sample of
  what the person typed, and the last turns.
- **What became of it** is the state, on GitHub now, of each pull request the session worked on.
- **You stepped in** is a count of the messages the person sent after the first.

A part with no evidence says "Can't tell" and why. A session with no pull request is the
common case: its work may have been used or dropped, and nothing here knows.

## A suggested title, set by the agent's own `/rename`

A session keeps the name its first message gave it, and the work moves on. The report has just
read what the session became, so the same model call also suggests a title, with no second call.
The button types `/rename <title>` into the agent instead of naming the tmux pane, because the
agent's name follows the session: it is there on resume and in the agent's own lists. A name
set by hand in tmux-rc still wins in the header, so there the new title shows only once that
name is cleared, and the card says so.

Claude Code and Codex both take the command, idle or mid-turn, and apply it at once, so a working
session can be renamed. What is unsafe is everything else that may hold the keyboard: after a
draft the command would be sent as part of it, and in a menu its Enter would pick a row. So while
the pane needs an answer the command waits until the question is gone, sent then by the open
page. A text question is included, though its composer is free, since a command under it would
read as your reply. The tap is not refused meanwhile: a greyed button read as "you can't rename
this now", when all you wanted was the new name. The card says the title waits for the question,
and it stays with that conversation if you look at another pane meanwhile; the page sends it the
next time it shows that pane free. The tmux pane is not named in the meantime: that would cover a
name you set by hand and hide the button while the agent's own name was still unchanged. If the
daemon finds a question first, the title waits again, for a newer reading of the pane; if the
command is refused otherwise, the button comes back, for whatever title the report suggests then
(a title Codex refused as taken would otherwise stand in the way). The daemon checks for itself
as it types: the pane must still run the session the report read, in the foreground, with no
question by its own latest reading (a text question leaves the box empty), its input box must be
proven empty, and, after a second look for a question, the command must be all the box holds when
the Enter goes, since a working agent can open a menu in between. Where a check fails the page says so. A title another
Codex session already has is refused too: a Codex pane without its session id on the status line
is told apart by that name alone, and a shared one would cost it its report.

The title is reduced to one printable line without `@` and `$`, which open Codex's file and
skill lists: the Enter would pick from the list instead of sending.

## Why the ending and the outcome are kept apart

A session often stops before its work lands: the review finishes later, another session merges
it, or the change ships through a different pull request. One combined verdict is wrong either way: it
calls finished work unfinished, or it rewrites how the session ended. So the model never sees
a pull request's state, and the page shows both, with the reader left to join them.

The Old sessions verdict ([stale verdicts](stale-verdicts.md)) does combine them, on purpose:
it answers "is anything left to do here?", which a merge settles. A session can therefore read
Loose end here, for how it ended, and Done there. The chips share their words because they
share a meaning; the question each sits under differs.

## A closed pull request is not a failed one

Work is often redone in a smaller pull request and the first one closed. The report follows
it: the candidates are the pull requests that mention the closed one or that its last comments
name, and a model says which one took the work over. The first version let the model judge by
likeness, and it picked two wrong ones, a docs audit that listed the closed change and a fix
for something noticed while testing it. Now it must quote the words that say so, and code
checks that the quote is there and names one of the two. That misses a replacement nobody
wrote down, which then shows as plainly Closed. A wrong link would be worse: it claims work
shipped that did not.

## Which pull requests are the session's

Claude Code records the ones it links. Codex records none, so the index reads them off the
`gh pr create` commands that opened them (`agent-history/codex.go`), and ignores any the
session only viewed. Subagents' count as the session's: a delegating session opens few itself.
The watcher's own associations ([PR/session associations](pr-session-associations.md)) add those
the session worked on without opening, when they carry its id. One without an id may belong to
an earlier conversation in the same pane, so it is left out. A Codex association carries the
thread its screen or title named when it was read. Where neither did, or the association is older
than that tag, it stays without one until a later read sees the session work on the PR again.

## Stepping in is a count, not a score

Notifications, hooks, other agents' messages, headless prompts and bare slash commands are left
out. What remains is every message the person sent after the first, and many of those are new
requests rather than corrections. Telling the two apart by wording was tried and rejected: it
missed too many corrections and flagged too many ordinary requests.
Answers given by picking from a menu leave no message, so they are not counted. Text another
agent typed into the pane looks like the person's and is.

For the same reason the report compares nothing: no harness, no ranking. The person chose which
agent got which work, so a difference between them would mostly describe that choice.

## Cost

Nothing is asked for until the card is opened. One small call then reads the session, kept
until what it read changes, so reopening a quiet session costs a GitHub read and no model call.
An open card is read again when the session next goes quiet, never while it works, and in a
hidden tab only once the tab is seen, so nothing is spent on a report nobody reads. A second call
runs only when a closed pull request has candidates. Merged is final and never asked about
again, so a session with hundreds of pull requests is slow once.

## GitHub never holds the report up

`gh` can wait for minutes, on a locked keyring for one, and the relay in front of the daemon
gives up on a page after one. So the model reads the session while GitHub is asked, and GitHub
gets five seconds for the whole report. What it has not said by then reads "Can't tell" under
its own heading, and the title and the rest stand. Where the daemon has an export of GitHub, the
states come from there and cost no API call; GitHub itself is asked only about repositories the
export does not cover and what took over a closed pull request. While the export cannot be
refreshed, its old copy vouches only for merged pull requests; the rest read "Can't tell".
Reports of different sessions share only the session index refresh; their GitHub and model
lookups do not wait for each other.

The readings sit beside the stale verdicts, in a file only its owner can read, and Expunge
removes a session's from it even when another step of it fails. The daemon's log of its model
calls is separate: it keeps the end of what was sent and the whole answer, for every call the
daemon makes, and Expunge does not clear it.

## Alternatives rejected

- **Extend the stale verdict to every session.** It is judged in the background for panes idle a
  week. Running it on every idle pane would spend a call on each of dozens of sessions nobody
  opens, and its answer mixes in the pull requests' states.
- **A report page listing every session.** Useful later, and it needs this card first. The
  question comes up while looking at a session, so that is where the answer is.
- **Read the answer off the pane's headline.** The headline describes the last screen. It does
  not know what was asked at the start, or that the work has landed since.
- **Show corrections instead of messages.** See above: the number would be precise and wrong.
