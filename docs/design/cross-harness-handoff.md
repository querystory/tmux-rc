# Cross-harness session handoff

Status: implemented (`openbus/handoff.py`, `openbus/handoff_prompt.txt`, `web/m/handoff.js`).
Builds on [agent accounts](agent-accounts.md) ("Moving a session to another agent").

## Why

The Claude Code ↔ Codex port (`openbus/agent_move.py`) carries the conversation itself. That
leaves three gaps: every other agent tmux-rc runs has no move at all, a long transcript costs
the new vendor's quota on its first turn, and a failed import ends with nothing opened. A
short brief, written by a model and checked by the person, covers all three.

## Design

**AI Handoff** is the default for "Send to another agent…" unless the brief-writing
model is turned off, from any agent tmux-rc knows to any
that takes an opening prompt (`prompt` in `web/m/agents.js`). The sheet and the server read the
same registry, so the menu never offers a move the server refuses. Between Claude Code and
Codex the port stays one tap away as **Full transcript**, and the sheet offers AI Handoff, when
it is on, if it fails.

**Paste** is the third choice, for every target, and the default when the brief-writing model is
turned off: the same chosen turns (each cut to 8,000
characters) or the screen, word for word, as the opening message, the newest kept and the
oldest dropped to fit 10 kB, with the same facts and the same review step. No model writes it,
so it works when the daemon's model is off and nothing is paraphrased away; the target's own
model reads it once it starts, like a brief. The price is that 10 kB holds only the last few
turns of a long session, where a brief can cover all of it. Between Claude Code and Codex, Full
transcript keeps far more of the conversation (though it can drop older turns or shorten a
very long one) and is the better choice when it is offered; Paste is for every other pair,
and for when the full move is unavailable or fails.

1. **Reading the source.** Claude Code and Codex are read from their transcripts, once the
   pane's running agent shows which conversation is its own. Every other agent, and a Claude
   or Codex pane whose conversation can't be told or has no turn saved, is read from the
   **screen**: what is visible plus up to 2,000 scrollback rows, at most 32,000 characters. No
   tokens are spent on the source account, which matters most when its plan is used up.
2. **Choosing what to send.** The transcript is streamed, never held whole. It keeps the first
   ask, the newest turns, and before those the person's newest messages that fit, within about
   160,000 characters. The person's messages carry the changes of direction, so they outrank
   the replies between; the newest win because the latest direction is the one to follow.
   Claude Code's latest compaction summary has its own place, since it is the only account of
   everything before it.
3. **Facts come from code.** Working directory, git branch, status and diff stat, pull requests
   and the transcript's path are added by tmux-rc, so the model never has to guess them. A
   brief read from the screen names no transcript, as the sheet said only the screen is read.
4. **The daemon's model writes it,** as a call the person made, not a pane read: it neither
   waits on nor pauses the panes' calls, gets a longer timeout for its larger input, and its
   text reaches no trace log or debug export.
5. **Consent before sending.** The sheet names what is read and how it is cut, the model it
   goes to and the target's vendor (for an agent that runs any vendor's models, "the provider
   it is set to use"). The server refuses if the model or the evidence changed since.
6. **The person edits the brief**, at most 10 kB, before anything starts. It is the new
   agent's opening prompt: tmux-rc keeps no copy of it, but the target saves it, like any first
   message, in its own transcript, which expunging the source does not touch. A target with
   accounts (Claude Code, Codex, Antigravity) starts on the one picked.

## Safety

- **Bound to what was shown.** Preview and launch name the pane's process, agent process,
  conversation and account (its real path); if any differs by then, nothing is sent or opened.
- **Transcripts are untrusted.** The prompt marks them as data, and the evidence can't close its
  own data block early. The reviewed brief is the only thing the target receives.
- **The source pane is left alone** unless, with Full transcript, the person ticks "Close this
  window after it starts". Then the server closes its window by exact id and birth, the same
  guarded and audited path as the Close menu item, once the new window shows the session as
  its agent's own (read as Expunge reads a pane), the source still holds the agent,
  conversation and account the sheet showed, and its transcript has not grown since it was
  sent and ends in a finished record (the copy leaves out one still being written). A refused resume, a slow start, a changed source or a new turn closes nothing. AI Handoff and Paste offer no close: a fresh conversation gives the
  server nothing to prove the brief was taken up (a trust prompt or late startup error looks
  the same as a running agent). Typing `/exit` is never used: it could submit a draft.
- **Full transcript takes an optional next step.** "What should it do next?" goes after the
  move's own note in the resumed agent's opening prompt, in place of "wait for a reply", so the
  person can steer the new agent (rewrite this copy, say) with the whole history behind it. It
  rides the command line the note already uses, like a brief, so it arrives exactly when the
  agent is ready, with no keystrokes timed against its startup. Brief and Paste need no box:
  they are already the person's text.

## Alternatives rejected

- **The target's own CLI as the writer**, so no third vendor sees the transcript. Only Claude
  Code and Codex could be run tool-free, it spent the target's quota, and it was a second path
  to test; the daemon's model is already trusted with every pane.
- **A model picker and a focus note.** The new window can change its model, and the brief is
  edited before it is sent, which does what a focus note would.
- **Transcript readers for the other agents.** None keeps its transcript open while it runs, so
  which saved conversation a pane shows can't be proved, and a guess would send the wrong one
  to another vendor.
- **Asking the source agent to write the brief.** Fails when it is out of quota or mid-turn.
- **A `HANDOFF.md` in the repository.** One `git add` from publishing private notes.
- **Custom launchers.** The handoff starts the agent's own program; a launcher's extra flags
  can be added in the new window. Picking among several launchers per agent is left for later.
