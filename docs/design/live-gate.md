# The Gate for Live

Status: built (`scripts/live_gate.py`, Settings' "Go back to the last good version"), and
used only once the user has switched it on: until then live moves by hand (AGENTS.md).

## Why

Live is a merge of every open PR, moved many times a day, mostly by agents. Asking the user
about each move does not scale, and not asking means a bad one reaches their phone. One
such move changed the history's format, after which the version before could no longer open
it: there was no way back. The gate lets a move through without a person when three questions
have good answers, and when the third doesn't, undoes it by itself.

## The three checks

**Can we step back?** The new version opens a copy of the live history, then the version live
would fall back to opens the result. If it can't, the new version's own way back has to run on
the copy, lose no row the older version knows, let the older version open it, and let the new
one go forward again. A way back sits next to its migration in `openbus/history.py`, and a test
requires one for each migration from now on. A missing one is an agent's job to write. Only
lost rows are a question for the user.

The copy is opened by a process that imports the history module and nothing else, with an
empty environment: no daemon starts, so nothing is sent and no model is called. That keeps the
app's own code quiet. It is not a sandbox: a migration written to reach further could. The copy
lives in a private temporary directory and goes at once.

A PR can also leave integration and take its migration along. The new version is then the older
one, and the same proof decides whether live can be taken back to its format. Rows only the leaving
migration kept are the user's to give up. Two PRs can also each bring a format with the same
number, so the tables are compared with what a version makes of no history, not the number alone.

**Does it reach outside?** A revert undoes code, not a message sent, a page made public or a
door left open. So each PR a move brings in needs an answer to whether it changes what is sent,
what is public or who can sign in. The review already reads the whole change and says what is
irreversible, so it answers this too, in its Impact table's Outside row, and no model call is
added. A PR that says yes stops, by name. The rest can go live without it. The user's yes is
passed on as `--allow`, tied to the commits they said yes to.

Reviews come from the export of GitHub on disk, never its API. Anyone can review a PR on a
public repository, so a "none" counts only from the review bot, while a "yes" counts from
anyone. A "yes" holds until the bot says "none" of the PR's latest commits, so after a push it
is back until the next review. Without an answer about the PR's latest commits, a
short list of files decides, as it does for a change no PR accounts for.

Which PRs a move brings in is read from integration's merges, which people word by hand. One
that names a single PR brings it. Where one names several, a PR counts as its current commit if
that merge brought it, and otherwise answers for the whole merge: it was pushed to since,
rewritten, or only mentioned, and telling those apart is a guess that can lose a warning. So
such a merge can ask once too often, and a review made after it settles that. Merging one PR
at a time avoids it.

**Does it still work?** After the restart the app has to answer, publish its sessions and write
to its history, within three minutes. Some sessions stay unread after any restart, so they are
compared with what was read before the move, and only none at all is a failure. A version that
passes is marked good, in a local git ref. One that fails is replaced by the last good version,
once. If that fails too, the gate stops and says so rather than trying further.

## Going back

Going back is the last good code, plus the migration's way back on the live file. It never
restores a copy: sessions keep writing, and people edit some of these files. The last good
version is checked against the history as it is now, not as it was when it was marked.

The copies are for a person to recover from. The small state files are copied before each
move, and the history only when its format is about to change, the last two kept. A step back
that undoes a format makes one too, if there is room: a live that doesn't work can't wait for
disk space.

The daemon is stopped for the moment it takes to check out the version and then run the
history's way back, since it would migrate the file again. The history comes second because a
checkout can be reversed. So after a step back that was cut off, the older code can be there
with the newer format, which the next try finishes.

Two versions are remembered, the last good one and the good one before. A version can pass
every check and still be wrong on a phone, and by then it is itself the last good one. Going
back forgets the version it left, so the button never offers to return to it.

A restart cuts off an open voice or chat session, so a move refuses while there is one. A step
back waits ten minutes, then gives up and says so, unless the app does not answer at all. A
change to `web/` alone needs no restart.

## A second way to move live

Agents are kept off the live checkout by `scripts/agent_guard.py`, which allows one command
there: checking out `origin/integration`. It reads the text of a command, so it does not see a
checkout made inside this script. The gate is therefore a deliberate second way to move live,
and switching it on is agreeing to that.

What it can check out is fixed in one function, `Live.switch`: what `origin/integration` is
after a fetch made in the same run, or one of the two versions marked good. It refuses anything
else. It marks a version good after the third check, and also the version it finds running and
healthy when a move starts, even one put there by hand, as that is what a failed move has to
return to. With neither, there would be no way back, so it doesn't start. The marks are local refs: someone who can write to the repository can move them, as
they can move live itself.

The script does not depend on the daemon. It runs in a systemd unit of its own, so the restart,
a closed pane or a timeout in the agent that started it can't stop it half way. If it is cut
off all the same, a ref records the unfinished move, and the next move or step back finishes it.

## Switching it on

The gate has to ask the running app whether a voice or chat session is open, and a version from
before this one can't answer. So the version that brings the gate goes live by hand, and the
gate takes every move after it.

## Alternatives rejected

- **Only a list of risky files.** Over a month it would have stopped 13 of 144 changes, most of
  them harmless by their titles. It remains the fallback where no review answers.
- **A copy of the history before every move.** It is close to a gigabyte, and a few days of
  moves would fill the disk. Nearly no move changes the format.
- **Restoring the copy to go back.** It drops everything written since.
- **Comparing contents, not row counts.** A migration may rewrite values on purpose, so a
  difference proves nothing. A wrong value gets through, and the copy is the safety net.
- **A health check in the daemon.** It is gone in the very case it is for.

## What it does not catch

- Two changes that bring the same format number and differ only in a constraint: the tables are
  compared by their columns, since older histories spell the same table in other words.
- A value changed to a wrong one, or anything in the smaller files, which are copied but not
  checked.
- A wrong review, or one posted after a push but made of the commits before it. The export says
  when a review was posted, not which commit it read.
- A voice or chat session opened in the instant between the last look and the restart.
- A version that can no longer read a screen, while none has changed: sessions keep their saved
  cards over a restart, and those count as read.
- A page that does not open on a phone: the third check asks the app, not a browser.
- A change made while resolving a conflict inside an already live PR's merge.
- A PR that one merge of several brings in two versions, then force-pushed back to the first:
  only that one is asked about, and the file list decides for the other.
