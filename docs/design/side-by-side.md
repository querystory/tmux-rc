# Side by side

Status: implemented (`openbus/side_by_side.py`, `web/m/side-by-side.js`). Opt-in per prompt.
A written analysis of how the results differ is the next step, below.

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
agent added twice can be given two models. The view then shows one card for each: its state,
what it changed, how long its first turn took, its model and cost if it shows them, and the
diff. The user picks one, or none.

## Decisions

**An entry is a harness and a model, two to four of them.** The same harness on two models
is as common a question as two harnesses. Four is the most: each entry is a whole agent
spending the user's own plan, and on a phone each is a card to scroll past.

**Models are the agent's own list.** Codex, OpenCode, omp and Antigravity can print the models
they accept, and the one chosen goes in by the agent's own `--model` flag, for that launch only. The list is asked for in the
chosen repository, whose own configuration may add models.
Claude Code prints no list, so it runs on its default unless the launcher names `models` in
`TMUXRC_LAUNCHERS`. A list kept here would be wrong within weeks.

**Only agents that take an opening prompt can join,** the same line the
[mention trigger](mention-trigger.md) draws. Freehand does not, so it is greyed out and says
so when tapped. Typing its prompt in after it loads would mean guessing when it is ready.

**Each gets a git worktree of one pinned commit,** on a new branch, under tmux-rc's state
directory, which only the user can read, rather than inside the repository, where it would
show up as untracked files.
Uncommitted changes are not copied: that would mean writing a commit on the user's behalf, or
starting the agents from something no commit names. The sheet says how many there are.
What git ignores is missing too, so a project that needs its dependencies installed needs
that done again in each.

**Nothing but the files is separate.** Two agents told to push, send or deploy do it twice.
The sheet says so before the start, with the number, and each agent is told in its prompt
not to. That is an instruction and not a guarantee. Enforcing it would take a sandbox or
withheld credentials, and overriding the permissions the user set for their agents is not
this feature's business in either direction.

**Facts come from git, never from the agent.** An agent that ran into a refused permission
can exit saying it succeeded with nothing changed, so a card with no changes says "No
changes". The comparison reads each worktree through a copy of its index and a throwaway
object store, so looking disturbs neither the agent nor the repository. Model and cost are what
the agent's own screen shows, and "Not reported" otherwise. tmux-rc runs no tests and says so.

**First turn, not total time.** A card times the first turn, from when the agent starts
working: a trust prompt before it and the turns after it are the user's time, and a card says
when the agent stopped to ask during it. The daemon notes the moment itself, so it is right when nobody is looking.

**Picking changes nothing.** It records the choice. The branch, the folder and the
window stay, and merging is the user's: a one-tap merge would be deciding how their
repository takes changes.

**Discarding loses no tracked work.** It is offered only after a pick, asked for twice, and
never for the pick itself. Before the folder goes, everything in it that git does not ignore
is committed to its branch, including commits the agent made elsewhere, and the branch stays.
If that fails, or anything is still running in the folder and could write to it, the folder
stays too; so it does for a submodule or a clone inside it, whose files no branch here holds.
Only the agent's own pane is closed, never others the user put in its window, and
only while it holds the process this run started, because tmux reuses pane ids.

**The record is local and is kept.** Prompt, commit, entries, times and pick are in one file in the
state directory. A run settled months ago is still a fair comparison, and enough of them are
what an evaluation on one's own work would need.

## Not in this version

- **A written analysis.** On demand, a model could say where the approaches diverge and what
  each missed. It should read the diffs without being told which agent wrote which, and its
  answer should be marked as an opinion and kept apart from the measured facts.
- **Running the project's tests in each worktree.** It needs a command per repository, and
  dependencies in each copy.
- **Choosing an account per entry.** Each runs on its tmux session's account, like a new window.
