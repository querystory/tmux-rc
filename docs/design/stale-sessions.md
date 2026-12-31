# Stale sessions

Status: **implemented.** A Stale group in the session list, one bulk action (stop and keep
resumable), and a dashboard warning when memory runs short.

## Problem

Every open Claude Code session is a Node process holding roughly 300 MB, whether or not
anyone has typed into it for a month. Agents are cheap to start and nothing ever closes
them, so they pile up: one machine with 89 GB of RAM reached 141 open sessions, filled its
swap, and systemd-oomd offered to kill the browser. Cleaning up by hand meant checking
each pane for three things: no input in a week, no message in its transcript in a week,
and nothing mid-task. That check could not see what tmux-rc already sees, a coordinator's
message to the session or a background agent still working, which is why it lives here.

## What counts as stale

A pane is stale when every signal of use has been quiet for `TMUXRC_STALE_DAYS` (7):

- **Nothing on screen is working.** The parser's reading is idle (not running, waiting,
  compacting, or unread), from a read this tick (a failed parse keeps the pane's last
  card, which may still say idle, so it judges nothing), it counts no running sub-agents, and lists none that are not
  done. A coordinator idle at its prompt while its background agents run is busy.
- **Claude does not call itself busy.** Its own registration (`sessions/<pid>.json`)
  carries a status; `busy` rules the pane out whatever the screen shows.
- **No input on the tty.** The pane's terminal device records when it was last read from:
  its access time moves when someone types (or tmux-rc sends) and not otherwise. Its
  modification time is useless, since the status line rewrites the screen constantly.
- **No message in or out.** The newest user or assistant entry in the transcript, by its
  own timestamp. Every user entry counts, not just a person's, so a peer's or
  coordinator's message, or a task notification, keeps the session live. Background
  agents write their own transcripts beside the parent's, and those count too. File
  mtimes are not used: they move without any message. A transcript whose latest message
  can't be read (one longer than the tail read) makes the time unknown, and unknown is
  never quiet: the others' older times don't stand in for it.

The tests run cheapest first, so most panes stop at the first one, and only a candidate's
transcript is read. The watcher stamps the result on each pane as it finishes a tick,
alongside the identity it already stamps, rather than in a separate tracker: the state
it reads (activity, sub-agents, the Claude registration and transcript the pane already
resolves for its reply and model) is exactly the state this decision needs.

Only Claude Code panes are judged. Codex and the others keep their state elsewhere
(an app server holds Codex's process), and the incident was Claude's; extending it means
teaching `check` where each harness keeps the same three facts.

## Stop and keep resumable

The view lists the stale panes, each with its idle time and resident memory, none ticked.
The user ticks some and taps **Stop N and keep resumable**. Nothing is ever stopped
automatically: a session idle for a week may be one the user means to come back to
tomorrow, and the cost of being wrong (a lost in-flight thought, a confused coordinator)
is worse than the cost of waiting for a tap.

Stopping sends SIGTERM to the Claude process, which Claude handles as a clean exit.
Alternatives considered:

- **Typing `/exit`**, as Move does for the pane it leaves behind. Rejected for bulk use:
  it depends on the prompt being empty and focused, and a half-typed draft in one of
  forty panes would swallow it.
- **Killing the window** (the existing Close). Rejected: it loses the pane, its place in
  the layout and its name, which is what the user navigates by.

The server judges each pane again at the moment of stopping, and refuses one whose pane
was replaced, whose latest read failed, or whose session changed or stopped being stale
since the list was drawn. It opens a pidfd on the process first and judges again holding
it, then signals through it, so a pid recycled meanwhile is never hit (plain `kill` only
where pidfd is unavailable). The list itself picks a pane by pane, process and session
together, so one replaced under a tick is unticked rather than stopped.

When the pane's own process ends with Claude (Claude itself, as in Resume's new windows,
or an account launcher's `sh -c`), the exit would close the pane, and the window or
session with it. So every stopped pane is kept (`remain-on-exit`) through the exit, and
one left dead is respawned as the user's shell, leaving a prompt for Resume to type into;
the pane's own setting is put back once its shell is. A Claude slower than that to exit
leaves its pane kept, so it never takes the pane with it. A pane whose interactive shell outlives Claude
is untouched.

Before signalling, it records the session id, working directory, Claude config dir,
pane, tmux session and title in `stopped.json` beside the accounts store. The record is
what makes Resume possible without agent-history, and survives a daemon restart.

## Resume

**Resume** runs `claude --resume <id>` on the account and in the directory the session
ran in. If the original pane is still there, is the same pane (same process), and is back
at a shell prompt, the command is typed there, so the pane keeps its name and place.
Otherwise a new window opens in the session's tmux session, or the first session there
is. With no tmux server at all (after a reboot), Resume starts one, with a session of the
saved name, as Restore does; a raw "no server" error from tmux helps no one. Resume refuses a session agent-history finds a live process for (its
`live` scan, which an unindexed session can't slip past), or any while it can't answer, so one resumed by hand meanwhile is never started twice, and
Stops and Resumes run one at a time, so two taps can't, nor
can one Stop turn a pane's input back on while another still reads its prompt.

A shell keeps no record of a half-typed line that tmux can read, and typing after one would
run both as a single command. So Stop remembers where the cursor sits once Claude has
exited and the shell's prompt is drawn, with the pane's input off meanwhile (tmux's
`select-pane -d`) so nothing typed in those seconds can be taken for the prompt, and Resume types into the pane only while the
cursor is back on that column, after the same prompt text, with nothing after it: text typed there either moves the
cursor or, after Ctrl-A, sits after it, and a line long enough to wrap back to that column
leaves the row above it joined to the cursor's. A line left open (Enter after `&&`) shows
the continuation prompt instead of the one recorded. Otherwise it refuses and
says why, rather than guessing at the prompt's wording: the check is byte-for-byte
equality with what the shell itself drew, not a reading of it. A prompt that redraws
differently (a clock in it) is refused too, and its pane must be closed to resume in a
new window; typing into input that can't be proven empty is the worse failure. A pane
whose prompt never settled within a few seconds of Stop gets a new window instead. A
session whose directory is gone is refused before anything is typed or opened, and stays
on the list. **Forget** drops the record; the conversation
stays on disk like any other.

## Memory warning

The dashboard warns when swap use passes 75% or memory pressure (the share of the last
minute some task stalled on memory, from `/proc/pressure/memory`) passes 10%. oomd's
default is to act at 90% swap, so the warning comes while stopping a few idle sessions can
still head that off. It links to the Stale view and says how much the stale sessions hold.

## Where it shows

Stale is a state in the list's filter and a group in the wide sidebar, between Just
finished and Idle, each row's age reading as idle time plus memory. A row heading the
list, like Restore's, opens the view with the checkboxes and the stopped sessions; the
view reuses Restore's layout rather than adding selection to the main list, whose rows are
links into panes and would need a second interaction mode for one occasional action.

## Old sessions: read before deciding

The view is titled **Old sessions**, with two tabs, both narrowed by the app's search: **Idle** (the stale
panes and their bulk Stop) and **Stopped** (the records). Before this, a stopped session
was a title and two buttons: nothing said what it had been doing, so Resume and Forget
were guesses. A tap on any row now opens a read-only reader: the overview from the
verdict (about, where it ended, the verdict, its PRs) and the session's last few turns,
with "Show earlier turns". Its buttons follow the state: an idle one gets Open pane and
Stop, a stopped one Resume and Forget. Stop keeps the verdict, PRs and headline in the
record, so a stopped session reads as it did idle.

The turns are one new read: the last N of a session's transcript by id, found through the
agent-history index, which already maps an id to its file. Text only, the person's and the
agent's, each tool call folded to one line: the reader is for recognising a session, not
auditing it, and tool output would bury the few turns that say where it ended. It answers
only for a session in this view, never an arbitrary transcript.

Rejected: a History list of every session agent-history has indexed, with a Closed filter.
It would cover sessions closed outside tmux-rc, but it is a new list over the whole index,
and the job here is deciding about the sessions this view already holds.
