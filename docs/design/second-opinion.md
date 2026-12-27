# Second opinion

Status: implemented (`web/m/handoff.js`, the `review` flag on `/api/panes/{id}/handoff`).

## Why

An agent's own account of its work is the least reliable review of it. Another vendor's agent
reads the same files with different habits and blind spots, and several tools built around
coding agents converged on that one step: StaysUp has Codex check Claude's work, OpenFactory
pairs a builder with a reviewer, Agently gives review its own column.

## How it goes

The pane menu gains **Second opinion…**, beside Move to another agent. It lists the other
agents that take an opening prompt, then the account if that agent has several, then shows the
message the reviewer will start with, which the user can edit. Start opens the reviewer in a new
window of the same tmux session, in the same folder as the pane's agent. The user reads its
findings there and decides what, if anything, goes back to the original agent.

## Decisions

**One review per tap, never a loop.** OpenFactory measured its automatic build and review loop
at nearly four times as long, and not right more often. A reviewer that hands findings straight
back invites exactly that loop, and an agent arguing with an agent spends two plans while the
user is away. So tmux-rc starts one reviewer and stops: forwarding a finding is the user's
choice, made by typing it into the original pane or tapping again for another round.

**The same folder, not a copy.** Side by side's reviewer gets a worktree of a pinned commit,
which suits comparing finished results. A second opinion is usually wanted mid-work, and what
matters most is often uncommitted, so the reviewer must see the folder as it is. It is told to
only read, since two agents writing one folder would trip over each other. That is an
instruction, not a guarantee, as with every other agent tmux-rc starts.

**Built on Move to another agent, not a new launcher.** Handoff already lists the other agents
that take an opening prompt, checks each is on the session's PATH, offers its signed-in
accounts, binds the request to the pane incarnation and agent it showed, and opens the window in
the pane's own cwd. A second opinion is that path with a different opening message, so it reuses
all of it. The server takes a review flag in two places: its list of agents then skips reading
the transcript, which a review never sends, so a transcript Move cannot read does not stop a
review; and its launch names the window and the audit line as a review, so the user can tell
the reviewer's window from a handoff's.

**No model writes the message.** Handoff's brief is written by the daemon's model from the
transcript. A review needs no brief: the reviewer reads the diff and the branch itself, which
is the point of an independent look. So the message is a fixed request the user can edit, and
no model call prepares it. The reviewer runs on the user's own subscription for that agent,
and its window is read by the parser like any other pane's. Nothing from the transcript is sent, so the consent question
Handoff asks does not arise.

**The findings stay in the reviewer's pane.** Its window is an ordinary pane, so the parser
already shows when it finishes and what it asks, and the user can steer it. Parsing its findings
into the original pane's card was rejected: it would need either a new model call or wording
rules on another agent's output.

## Not done

Starting it from a PR entry. The pane that made the PR carries the menu; a PR with no live pane
would need its worktree and session worked out first.
