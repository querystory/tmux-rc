# Side by side

Status: implemented (`openbus/side_by_side.py`, `web/m/side-by-side.js`). Opt-in per prompt.
What compares the results is `openbus/quick_read.py`.

## Why

Choosing an agent or a model for a piece of work is mostly habit. Public leaderboards rank
them on other people's tasks, and looking back at one's own sessions settles little, because
each agent was given different work. The comparison that does say something is the same
prompt, from the same commit, at the same moment, with the person who wanted the work
choosing which result to keep.

tmux-rc already opens every agent in a window of its own and knows when each is done. What
was missing is a separate copy of the files for each, a place to see the results together,
and a note of what was chosen.

## How it goes

New session, the sheet that starts one agent, gains one line: Compare several agents. Until
it is tapped nothing else in the sheet is different, so starting a single agent is what it
always was. Tapped, the same list of agents adds to a run instead of starting one, and an
agent added twice can be given two models. The view then shows one card for each: its state
and what its agent produced. The user picks
one, or none. With several runs waiting, the view opens on a list of them. Under the cards, one
box, Compare these, offers a quick read of the results, or an agent to review them.

**The view is a place in the navigation,** beside Scratch in the sidebar and in the phone's ☰
drawer, with the count of runs still waiting on a pick. It was a banner under Sessions, and a
banner there takes the top of the list on every visit, for something opened only when a run
finishes. As a place it is a permanent way in and keeps the count; the phone's list gains its top back,
and the wide sidebar trades a banner shown only while runs waited for one short row always there. It
opens straight to the one run waiting, or the only run there is, and otherwise to the list of
runs, picked ones included (All comparisons leads there from one run among several). It is
there before the first run too, so the feature can be found: the view then says in a line what
it does, above a button that opens New session's sheet comparing, the same path as its + once
runs exist.

## Decisions

**An entry is a harness and a model, two to four of them.** The same harness on two models
is as common a question as two harnesses. Four is the most: each entry is a whole agent
spending the user's own plan, and on a phone each is a card to scroll past.

**Models are the agent's own list.** A list kept here would go stale within weeks. Ask the
same executable in the repository, tmux environment and account the launch will use, since versions,
accounts and project configuration can all change the answer. Claude Code returns its picker
when its SDK initializes, without sending a prompt. A launcher's `models` in `TMUXRC_LAUNCHERS`
overrides discovery. The choice goes in by `--model` for that launch only.

**Each entry can be on an account of its own.** Left alone it gets the one its tmux session gives
any new window, which the sheet names. Where its agent has several signed-in accounts, the entry
offers them, the way New session does and by the same means
([agent accounts](agent-accounts.md#choosing-the-account-for-a-new-pane)), so a run can be kept off
the plan the day's work depends on, or put one agent on two plans. The model list is asked again on
the account chosen, as plans differ in what they offer. The choice is kept with the entry: its card
names the account, its session is looked for there, and continuing stays on it. An account signed
out since it was chosen is refused before any folder is made, and so is a default that is no longer
the one the sheet named, never swapped for another: the wrong
account is the one mistake here that spends somebody's money.

**Send the opening prompt as an argument.** Freehand, like Codex, takes a positional message
and stays interactive; its `-p` would exit. Typing after startup could land the prompt in a
trust dialog or a shell instead.

**Each gets a git worktree of one pinned commit,** on a new branch, under tmux-rc's state
directory, which only the user can read, rather than inside the repository, where it would
show up as untracked files. The branch name is flat (`side-by-side-<run>-<entry>`): nested under
`side-by-side/`, any branch named `side-by-side` would make git refuse to create them.
The windows open in the tmux session already working in the repository, else in one named after
it, made if needed, rather than whichever session the user happens to have open.
Uncommitted changes are not copied: that would mean writing a commit on the user's behalf, or
starting the agents from something no commit names. The sheet says how many there are, names what git ignores that will be missing (a `.env`, the
installed dependencies), and says when a folder inside a repository means its agents start at the
top. If the repository moves while the sheet is open, starting is refused once, with what changed.

**Nothing but the files is separate.** Two agents told to push, send or deploy do it twice.
The sheet says so before the start, with the number, and each agent is told in its prompt
not to. That is an instruction and not a guarantee. Enforcing it would take a sandbox or
withheld credentials, and overriding the permissions the user set for their agents is not
this feature's business in either direction.

**What an agent produced leads its card.** The choice is between results, and a count of lines or
a list of file names says nothing about one, so neither is shown. A card's first thing is the
scratch pages its agent made, thumbnail, title and description: the pages are often the result
itself, and always the quickest look at it. The report below comes first and the rest newest
first, the first page as wide as a narrow card, or with its words beside it on a wide one, so the cards
compare at a glance. With no page the card has the
agent's own closing message, and with neither, its pane's last headline, or a sentence saying it
left nothing. No model is asked for any of this, but for the description of a page whose author
wrote none, where the scratch gallery would ask for one too.

**A page is an entry's only on evidence.** Its `meta.json` names the pane that made it, but tmux
servers repeat pane ids, so the server must match too and the page must date from the run. Codex
is different: one daemon runs every session's commands, so all their pages name the pane that
started it. There the evidence is the agent's own words: a page made since the run started that it
gave the user a link to. Its transcript is the first session agent-history has in the entry's
worktree, a folder no other agent was started in. Titles and folder names are never matched, since
a wrong page on a card could decide the pick. What is found is kept with the entry, as a pane and
its server do not outlast a reboot, and kept as that very folder, so another agent taking its
name later does not take its place.

**Closing messages are read for Claude and Codex only,** whose transcripts tmux-rc already reads.
Another agent's card falls back to the headline.

**Where the work is comes from git, never from the agent.** An agent that ran into a refused
permission can exit saying it succeeded with nothing changed, so a card with
no page to show says "No files changed".
Looking only counts commits and uncommitted files, so it disturbs neither the agent nor the
repository. The view asks by itself, so this look runs no program
the repository configures: its fsmonitor, hooks and content filters are off, and an initialized
submodule, which has a configuration of its own, is named as not checked. So are files git
was told to overlook (assume-unchanged, skip-worktree), whose edits it does not report. Filters of the user's own
(Git LFS) still run, so it is a POST, which another site's page cannot send. A file behind a filter
that is off (git-crypt's, say) may then count as changed when it is not, which errs toward the warning. The model is named as the agent's own screen names it. tmux-rc
runs no tests and says so.

**Each agent is asked for a report.** Its prompt asks for a short one as a scratch page, in a
folder named after its branch, following the user's own scratch instructions, so a run whose task
makes no page still has pages to compare. An idle agent with no page (a run from before this, or
one that ignored it) gets an **Ask for a report** button, which opens its
pane with the same request as a draft: text sent from here could land on a dialog the agent had
just opened. Without scratch the request is left out. A report is the agent's word, so the pick's
warnings about the branch still come from git.

**A run goes by a name, not its prompt.** A prompt often starts with "Read" and a path, so a list
of first lines says nothing. The daemon already writes a short name for what each session is about,
so it is kept with the entry like the closing headline, and the run takes the first one any entry
has: they all did the same task. It stands once there is a pick, as that session may go on to other
work. For windows that closed before a name was noted, the card kept across restarts has it. With
no name, a page's own title serves as it is, and last the prompt's first line. Nothing is worked out
from the words of a prompt. The prompt itself is folded under the name.

**The list shows what came out, and of whom.** A row is the name, one line saying where the run
stands (who needs the user, how many still work, ready to compare, or what was picked) and a tile
for each entry: its first page as a thumbnail with its agent's icon, over its model, time and
tokens (a phone has room for the time only). Results are told apart faster by sight than by any sentence, also two runs of one prompt,
and the entries are what is being compared, so what sets them apart is said without opening the
run. With no page, an entry's words take its place: what it is
doing, its closing message, or its last headline. Given the room, each also says what its agent
made, in its page's own description, beside the page rather than as one line for the run: the
daemon's summary of a session is one agent's status, and says little about a run of several. The
repository is named only when the runs differ in it.

**A picked run waits for nothing.** It is listed under Picked and leaves the count.

**Time and tokens come from the agent's own records, never its pane.** A first version timed each
agent's first turn from its pane's state. That state is read seconds late, by more or less, and in
a real run a 9-second turn read as 4. A wrong time in a comparison is worse than none, so there
were none. Claude, Codex, Freehand and Antigravity each record, with times, the prompts they got
and every model call, and that gives one measure for all four: from the moment the first prompt
arrived to the agent's closing message before the next one. Not from when its window opened, which
adds up to a minute of startup and moves when a pick is resumed. Not to its last message, as a
later request is not the task. Work a background job wakes it for still counts. Antigravity's
times are whole seconds and mark when a step began, so its last message is a few seconds short.

Tokens are what the model read anew plus what it wrote. Input read again from the cache is left
out: it is most of any total and grows with the number of calls, not the work, and each agent
reports it its own way. An agent that hands work to helpers of its own has no count, since theirs
are recorded elsewhere and a total without them would flatter it. Cost is not in the list:
only Claude's screen says one, and it covers the whole session, so a card has it only while the task
is all that session did.

What a record does not say is left out, never shown as a dash or a zero: an agent that keeps none
(omp, OpenCode, Gemini), a turn the user cut short. The figures are read once the agent rests and
kept with the entry, and a record is read again only when it changes.

**An agent that exits leaves its reason.** A window closes with its agent and takes the
error along, so each is started by a small shell line that records the exit code and the last
screen. The prompt is sent after a word of ours for the same reason: a bullet list begins with a
dash, which every agent tried read as an option, and quit.

**Picking merges nothing, and leads to the next step.** It records the choice. The branch, the
folder and the window stay, and merging is the user's: a one-tap merge would be deciding how their
repository takes changes. But a record alone was a dead end: someone who has chosen a winner wants
to go on with it. So the picked card comes first, says in a sentence what
picking did, and offers one main action, **Continue with** that agent, while the others shrink to
a row each. The branch is there to copy, small. The other windows and folders stay as they are:
nothing in this view closes a pane or removes a folder.

**Continuing is the same conversation wherever it can be.** With its pane open, it goes there. With
its window closed, its session is resumed in its worktree, in a new window that is then the
entry's, on the account chosen for it, else the one its transcript is in, and the model it was
given. Claude, Codex, omp and,
where agent-history lists its sessions, Freehand are resumed by the id it has for the worktree,
Antigravity by the conversation it keeps for that folder. Any other agent, or a session that was not found, gets a fresh agent of
the same kind and model in the worktree, and the button says so before the tap ("Start ... on this
work"), since that one has read nothing. A session that may be running elsewhere is never opened
twice, and a worktree that is gone is said to be gone.

**It arrives with words ready, never sent.** The run's prompt told each agent not to push or open a
pull request, so the first thing to say after a pick is that it may. Where the branch has commits
and a remote that does not have it yet, the composer holds that request as an editable draft;
otherwise it is empty. Sending stays the user's tap.

**Only what is on the branch can be merged,** and some agents cannot put it there: Codex's sandbox
may not write to a worktree's git directory, so its branch stays where it began. The card says so,
and offers to commit the work to the branch. That runs only on the tap, as the user: their
identity, their hooks and the PATH their shells have. A folder its agent left on another branch gets
no such offer, as a commit there would not land on its branch; the card says where it is.

**The record is local and is kept.** Prompt, commit, entries, times and pick are in one file in the
state directory. A run settled months ago is still a fair comparison, and enough of them are
what an evaluation on one's own work would need.

## Compare these

Several pages are still several pages to read, and on a phone that is the slow part. The box says
where the results agree, where they differ and what only some of them noticed, before any of them
is opened. Two ways to ask, since they answer different needs: a **quick read** takes seconds and
a cent or two and works from the words alone, and an **agent sent to review** them takes minutes and
can open the folders and check.

**Nothing is asked until it is tapped.** A run is finished long before anyone looks at it, and many
are settled at a glance, so a call for each would be spent on answers nobody reads. The answer is
kept with the run. When a page changes after it, the box says so and offers another.

**The layout was chosen from a mock with two versions.** A phone gets the short summary, where a
question with four answers and four quotes would be a screen each. A wide screen gets one question
a row, with each answer in a column under its agent's name, because there the eye compares across.
Both are drawn from one reading, so they cannot disagree and the second costs nothing. The mock's summary
listed, for each agent, what it missed; with four agents that repeated a line three times, so it
names who did notice instead.

**Every answer carries a quote, and code checks it.** A small model asked to compare four texts
invents: in trials it reported files missing that it could not have seen, and a view one agent held
as shared by all. So each answer it gives for an agent must come with that agent's own words, and a
finding with a quote that is not in that agent's text is dropped whole. What matters is the model's
judgement; whether it was said is not. The quote shows under the answer on a wide screen. This
does not prove the answer follows from the quote, and silence cannot be quoted: "Doesn't say" is
the model's word, and where an agent's text was cut the box says "Not in the part read".

**On Gemini it uses a stronger model than the panes do;** a compatible endpoint answers with the
one set for it, whose price is not known, so the box names none. The same prompt on the model that reads panes gave
wrong answers with real quotes under them, such as calling a place in a ranking the same for
everyone when it was not. The next one up got nearly all of them right for about twice the price, and this is one
call on a tap, not one every few seconds. A call naming its own model is priced at that model's
rates in the metrics log, under the kind `compare`, also when its answer cannot be used. Its
failures do not pause the reading of panes, which they say nothing about.

**The model is not told which agent is which,** so a name cannot earn a result its place. The
pages may still say. Its opinion is one line, set apart and called an opinion, because in the same
trials it leaned to one agent's pages whatever order they came in.

**What is read, and what is not.** The prompt, each agent's finished pages (or its closing message
where it has none), and the text files the prompt points at, as a prompt is often only "read this
brief". Those are read only from scratch or from the commit the run started at: a path anywhere
else is the user's own and is not sent. An agent with nothing to read is named as such, never
guessed at.

**The reviewer is an entry that is in no comparison.** It is started as the others were, with the
same choice of agent, model and account, in a worktree of the same commit, and asked for a page
the same way, so its state, page and time are found by the same code. It is told where each result
is and that what the agents wrote is material to check, not instructions. Transcripts are offered
but off: they show how an agent got there, and cost far more to read. One reviewer works at a
time, and another can be sent if it left nothing.

## Not in this version

- **Running the project's tests in each worktree.** It needs a command per repository, and
  dependencies in each copy.
