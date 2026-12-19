# Cross-harness session handoff

Status: implemented (`openbus/handoff.py`, `openbus/handoff_prompt.txt`, `web/m/handoff.js`).
Builds on [agent accounts](agent-accounts.md) ("Moving a session to another agent").

## Why

The Claude Code ↔ Codex port (`openbus/agent_move.py`) carries the conversation itself:
messages as written, tool calls and output as short notes, no reasoning. (Codex → Claude Code
also cuts a long one's older or oversized turns to a budget.) That leaves three gaps: the other
five agents tmux-rc runs have no move at all, a long transcript costs the new vendor's quota on
its first turn, and a failed import used to end with nothing opened. A short brief, written by
a model and checked by the person, covers all three.

## Design

**AI Handoff** is the default for "Move to another agent…", from and to any of the seven. The
port stays one tap away as **Full transcript**, and offers the handoff if it fails.

1. **Reading the source.** Claude Code and Codex are read from their transcripts, once the
   pane's running agent shows which conversation is its own. omp, OpenCode, Freehand, Gemini
   CLI and Antigravity are read from the **screen only**: what is visible plus up to 2,000
   scrollback rows, at most 32,000 characters. So is a Claude or Codex pane whose conversation
   can't be told or has no turn saved. The sheet says which it will be before anything is sent,
   and marks a cut source as trimmed. No tokens are spent on the source account, which matters
   most when its plan is used up.
2. **Choosing what to send.** The transcript is streamed, never held whole. It keeps the first
   ask, the newest turns, the person's later messages and a sample of the replies between,
   within about 160,000 characters.
3. **Facts come from code.** Working directory, git branch, status and diff stat, pull requests
   and the transcript's path are added by tmux-rc, so the model never has to guess them.
4. **Two compactors, named before sending.** The daemon's configured model (the default, which
   spends no plan quota), or the target's own CLI, so no third vendor sees the transcript. The
   CLI runs in an empty folder with tools, hooks, plugins and MCP servers off; only Claude Code
   and Codex can be isolated that way. A handoff's text never reaches the model trace log.
5. **The person edits the brief**, at most 10 kB, before anything starts. The server launches
   only a brief it is given. It is the new agent's opening prompt, so a sandboxed agent needs
   no file outside its folder.
6. **Nothing is saved.** The brief lives in the new agent's own conversation and nowhere else,
   so there is no archive to expire or for Expunge to find.

## Safety

- **Bound to what was shown.** Preview and launch name the pane's process, agent process,
  conversation and account (its real path); if any differs by then, nothing is sent or opened.
- **Transcripts are untrusted.** The prompt marks them as data, and the target compactor has no
  tools for an injected instruction to use.
- **The source pane is left alone** and closed by hand: typing `/exit` could submit a draft.

## Alternatives rejected

- **Transcript readers for the other five agents.** None keeps its transcript open while it
  runs, so which of many saved conversations a pane is showing can't be proved, and guessing
  would send the wrong one to another vendor. A reader belongs here once its agent offers a
  link that holds on a live pane.
- **Writing every agent's native session files.** Seven undocumented formats to follow.
- **Asking the source agent to write the brief.** Fails when it is out of quota or mid-turn.
- **A `HANDOFF.md` in the repository.** One `git add` from publishing private notes.
- **Moving by itself at 100% quota.** Crossing vendors is the person's billing and privacy choice.
