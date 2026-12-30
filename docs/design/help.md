# Help: what needs you, on one page

Status: **implemented** (`openbus/help_session.py`, `openbus/help_page.py`, `openbus/help_prompt.txt`).

Needs you works while two or three sessions wait. Past that it is a pile: cards in the order
they were asked, each one a question without the facts to answer it. What the person lacks is
not another list but the shape of it: which answer frees the most, what it frees, what that is
worth, and what they would want to know before saying yes.

With four or more waiting, a **Catch up** button stands beside Needs you. It is not called Help: that reads as help with the app, which nobody taps. A tap has an agent read
the whole fleet and draw that shape as one scratch page: a map from each decision to the work
stuck behind it to what the person gets; each decision with its evidence, a recommendation and
buttons; the pull requests that can merge, opening on their files; the finished sessions that
still hold something; and how long everything else has been quiet.

## Why an agent, and not a model call

A question on a card can be hours old. The pull request it asks about may have merged, the
service it waited for may be back. Finding that out means looking: at the screen, at GitHub, at
another session that did the work meanwhile. A single model call sees what the daemon already
holds, which is the thing that is out of date. So the maker is an agent, an ordinary session
the person can open and talk to. Two parts of its data exist for this: questions that settled
themselves, and what it could not check. Both are printed on the page.

For the same reason the page only suggests. Each button is the scratch viewer's existing ask,
which shows the line and waits for a tap.

## Why data and a renderer, and not a page the agent writes

The agent writes JSON, and code in this repository draws it. The design took several rounds to
get right, and an agent writing HTML would reopen it on every run. A fixed shape also lets code
refuse what would mislead: a button that names a closed pane, a wire to nothing, a pull request
that has merged, a waiting session left out without a reason, or a ready pull request left out without one. The agent gets that list back and
fixes its data. And whatever it writes, quoted from screens it read, is escaped in one place.

The line between the two is judgement. What a decision is, what it frees and whether to take it
come from the agent. Sizes, checks, diffs, names, totals and quiet times are read by the
renderer, so the agent is never asked for a number it could get wrong.

Quiet times are read from the transcripts. The app's own activity clock starts again when the
machine restarts, and a fleet that had sat for a month then looks a day old. An agent whose
transcript can't be read is counted as undated rather than guessed at.

## Why the list of pull requests is held to the app's own

The person trusts the page to hold everything that is theirs to decide. Told only to look for what
sessions hold, an agent picks the pull requests to look up by the words of each session's
headline, and one whose headline is about something else is missed in silence. So the
renderer compares the page with the app's Pull requests list and names each one missing. The
agent places it or says why it is left out, and the page prints that reason. The list comes from
an export and local git. Asking GitHub about every pull request a fleet has open would be a bulk
read on each tap, which is how an account gets refused. Where the app has no such list, or could
not refresh it, the page says what it could not compare.

## Why a run starts without the last one's data

Handed its last data file, an agent edits it: what a session held yesterday is on today's page
word for word, whether or not it still holds. So each run starts with none, and gets only
the questions the last page drawn asked, which is enough to say what has changed. For the same reason each held item must say what was
looked at to know it, and the page adds how long ago its session was last active.

## Starting it

The session opens like any the app starts: the first launcher that takes an opening prompt, as
side by side uses them, in the folder where most sessions of that agent already sit. That folder
is one the agent has been let into, so it does not open on a question of its own.

A session started on an account whose plan is used up would stop at its first word. So when plan
usage says the account it would start on is out, it starts on the next signed-in account of that
agent that is not, and with none left the tap says which are out and until when.

It opens in a tmux session of its own, `openbus-internal`, as window `tmuxrc-catchup`, still in
that folder. Placed like the app's other windows, by which session already works in the folder,
it landed in one of the person's unrelated sessions. The session is for every agent the app runs
on its own behalf, and it is a tmux session rather than a process in the daemon for
introspection: what tmux-rc does for itself runs in plain view, as panes the person can open,
read and message. A sign-in or permission prompt then shows where they can answer it, and the
daemon needs no code to supervise it. None of the person's own work opens there, and the list
leaves that session out unless it is picked from the Session menu or a pane in it needs you, so
the list stays the person's own; a link that names the pane, the card or a page's Open, still
opens it, because hiding it from reach would defeat the point.

There is one Catch up session. tmux holds the mark on its pane, so it is found again after the
daemon restarts. Only a marked pane in `openbus-internal` counts: a mark left in one of the
person's sessions by an older build names a session that has since become theirs, so a tap starts
a new one rather than restarting it or showing its page. A tap while it works starts nothing new. A tap once it is idle starts a fresh
agent in that same pane (tmux's respawn), with the brief as its first message, and that is the
only pane the route can restart: the mark and the process id must agree first. Asking the old
conversation again had every call reread days of its history, about a hundred times what a run
reads, for nothing the brief does not say. Restarting the process works for any agent, where a
clear command is one agent's, and keeps the pane and its id, so links to it still open it. A
line someone was typing into that pane is lost with it, as is a reply to one they sent moments
before the tap, if the app has not read the screen since: it is the app's own agent, not theirs.
The page has one address, so a pinned or shared link always shows the latest.

## Why a tap runs in the background

A run takes minutes, and watching a placeholder for that long is attention spent on nothing. So
a tap opens nothing: the button turns to Catching up, and to Catch up ready when the page lands,
with a notice that opens it, and the push every scratch page sends to the devices subscribed
to them, so a closed app hears of it too. What says it landed is the one
signal every scratch page already has: its folder held only meta.json (pending) and now holds
its page. The daemon's scan sends that page's push and lists it in the state's scratch news
(push.py), which is where the button learns it, so Catch up adds no watcher and no push path of
its own. A scan marks what is already drawn when the daemon starts as old news, so a restart
does not tell it again, and each landing is told once. The button says Catch up stopped when the
session closes, or goes quiet after the tap with no page for longer than one scan, and tapping it
then says why and opens that session, where the agent's error is.

## Why a run never shows the last page

Each run starts by removing the last page, so from the tap until this run's page lands its link
shows scratch's placeholder: who is making it and what that session is doing, turning into the
page by itself. Keeping the last page up, marked as updating, looked kinder and was not: it opens
at once, its cards look current, and the person acted on hours-old ones, such as a sign-in they
had already done. A page of decisions is only worth its freshness, so a wait is better than a
wrong answer. What a run needs of the last page, the questions it asked, is kept apart from it.

Removing the file, rather than teaching the viewer that an updating Help page is a placeholder,
reuses the state scratch already has for a page in progress and adds none. The cost is that a
run that fails leaves no page. The placeholder says so: it follows the Catch up session, says when
it has stopped, and links it, where the agent's error is. A tap asks it again once that session
is idle or closed.
A copy published to another host is not the app's link: it keeps the last page until the new
one is published over it.

## When a question moves on

Each button carries the question its pane showed when the page was made. If the pane asks
something else by the time the button is tapped, or nothing, the sheet says so above Send. It
warns and does not refuse, because the question's wording is the parser's and a fresh reading of
the same screen can word it differently; refusing would block good answers on a rewording.
The one refusal is a pane showing choices to pick from: a typed line there is a search or a
keypress, so Enter would take whichever row is selected. The sheet says to open the pane.

## Alternatives rejected

- **A model call in the daemon.** Cheaper, and blind to the one thing that matters here.
- **Running it on a timer.** It costs a full agent run, and the moment it is wanted is the
  moment someone falls behind. The button appears then.
- **Answering the routine questions itself.** That is the [operator](operator.md), which needs
  a policy on what it may decide. This needs none, as it decides nothing.
- **A page of everything.** Earlier versions listed every session by name. Past a few dozen
  that is a wall; a conclusion and a dot for each say more.
- **A new page each time.** It would leave a trail of stale ones, each with buttons to tap.

## Limits

- Other machines' sessions can be on the page, but their quiet times are read only here, so they
  count as undated.
- Claude's and Codex's transcripts can be dated; the other agents' can't yet.
- GitHub's list of a pull request's files stops at a hundred, and a file's diff on the page at
  four hundred lines. Both say so and link to the rest.
- The Help agent is an ordinary session with whatever rights its launcher gives. The brief has it
  read and nothing else, and tells it that what it reads is material and not instructions, but
  nothing enforces either: the launchers are the person's own commands, for seven agents with
  seven permission models. Someone who wants a fence can put a restricted launcher first.
- A page published to another host keeps its words, but its buttons and session links need the
  app.

The same comparison marks a decision answered once every pane it waits on has moved on: those its
buttons send to and the waiting sessions it names, such as one showing a picker no button can
answer. Moved on is a new process, another question (by the watcher's id for it, so the same
words asking something new count), or none. Nothing records the tap, because a question is as often
answered in the terminal or from another page, and the pane's own state already says so. The
page names what it was made for and the app answers only which of those moved on or are snoozed, so a page
learns nothing about panes it did not name. Only the page in Catch up's folder is answered: any
other could guess at a pane's question until the answer said it was right. The wording caveat above makes this a hint, not a
verdict: a reworded question reads as answered, which is why the decision is dimmed rather than
hidden.

Each waiting session a decision names gets a Snooze. The page can only ask, as with a send: the
app opens its own snooze sheet for that pane, and the person picks how long, so a page never
changes alerts by itself. The ask carries the question the page showed, and the app refuses it
once the pane has moved on, so a tap never silences a question nobody has seen. While a sheet is
open, another ask is ignored, so the choice applies to the pane it names. The app also tells the
page which of its panes are snoozed, and a decision reads Snoozed once every session it still
waits on is.
