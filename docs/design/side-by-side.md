# Side by side

Status: implemented (`openbus/side_by_side.py`, `web/m/side-by-side.js`). Opt-in per prompt.
Judging the results is the next step, below.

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
one, or none. With several runs waiting, the view opens on a list of them.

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

## Not in this version

- **Judging.** Once the reports are in, a model could read them with the diffs, without being
  told which agent wrote which, and say where the approaches diverge and what each missed. The
  reports make that cheap, since each already says what was done and how to check it, and a
  judge is what turns several pages into one decision on a phone. It waits because it is a new
  model call per run, its answer is an opinion that must be kept apart from what git measured,
  and the reports should prove useful on their own first.
- **Running the project's tests in each worktree.** It needs a command per repository, and
  dependencies in each copy.
