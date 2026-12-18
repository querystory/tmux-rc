# Cross-harness session handoff

Status: implemented (`openbus/handoff.py`, `openbus/handoff_prompt.txt`, `web/m/handoff.js`).
Builds on [agent accounts](agent-accounts.md) ("Moving a session to another agent").

## Why

The first cross-agent move (`openbus/agent_move.py`) translates transcripts natively between
Claude Code and Codex. That works when verbatim history is wanted, but leaves three gaps:

- **Harness coverage:** tmux-rc watches and launches seven harnesses (Claude Code, Codex,
  omp, OpenCode, Freehand, Gemini CLI, Antigravity). Maintaining private format writers for
  all seven means chasing fourteen undocumented JSONL and SQLite schemas across CLI upgrades.
- **Cold-cache quota shock and context rot:** Crossing vendors drops prompt-cache hits to
  zero on turn one. Sending 100k+ raw tokens into a new vendor burns its quota immediately
  and brings stale dead ends along with it.
- **Fragility without fallback:** If Codex's experimental importer times out or Claude's
  undocumented JSONL rules reject a long project path, the move used to fail with nothing
  opened.

## Design: hybrid handoff with universal read, zero private writers

**AI Handoff** is the default for "Move to another agent…". The existing Claude ↔ Codex
native port stays available one tap away as **Full transcript**, and any native import
failure offers a one-tap **Fall back to AI Handoff** instead of ending at an error.

1. **Read-only extraction off disk (plus screen fallback):** Claude Code, Codex, omp,
   Freehand, Gemini CLI, and Antigravity read local transcripts off disk when the live
   foreground process proves which conversation is open. When no transcript can be verified
   for the pane (a fresh turn, an unbound Codex pane, or **OpenCode**, whose session picker
   switches conversations in-process without a per-pane session file), handoff falls back to
   `tmux capture-pane` (the visible screen plus up to 2,000 scrollback rows, capped at
   32,000 characters, disclosed in the consent screen and marked trimmed when cut —
   scrollback can include earlier terminal output still in that pane, and off-screen
   OpenCode history does not carry over). Zero tokens are spent on the source account,
   which is critical when moving off an exhausted plan.
2. **Deterministic grounding:** Live `cwd`, git branch, `HEAD`, `git status --short`,
   `git diff --stat`, pull request links, title, and the read-only source transcript path are
   assembled directly by Python (with `GIT_OPTIONAL_LOCKS=0` and hooks/fsmonitor disabled).
   The model never has to guess repo state, and the new agent can pull exact earlier output
   from the source transcript on demand.
3. **3-zone evidence selection:** Rather than dropping the middle of a long thread, the
   extractor keeps turn 1 (up to 8k chars), subsequent human steering messages (up to 4k chars
   each, 40k total), the newest 12 turns (up to 8k chars each), and sampled middle assistant
   conclusions within a 160k-character budget, flagging `truncated` whenever any turn is cut
   or omitted.
4. **Two compaction backends, disclosed before send:**
   - **Daemon LLM (default):** Uses the daemon's configured model (`openbus/llm.py`,
     tagged `kind="handoff"`, with off-screen transcript content redacted from trace logs and
     `TMUXRC_QSDEBUG` OTLP exports). Fast (~3s), cheap, and spends zero plan quota. Compatible
     endpoints disclose their configured host rather than protocol name.
   - **Target only:** Runs verified isolated target CLIs inside an empty temporary working
     directory with hooks, plugins, MCP servers, and tools disabled
     (`codex exec --ephemeral --sandbox read-only --ignore-user-config --disable hooks --disable plugins --disable shell_tool --disable apps -c mcp_servers={}`,
     `claude -p --no-session-persistence --strict-mcp-config --setting-sources "" --settings '{"disableAllHooks": true}' --disable-slash-commands --tools ""`)
     and a minimal environment so transcripts never touch a third vendor or project
     customizations. Harnesses without verified isolated compaction do not offer target-only
     compaction.
5. **Human-in-the-loop review:** Following Sourcegraph Amp's handoff lesson, the brief opens
   in an editable text area before launching so the user can correct a detail or steer the
   next step with an optional focus note and optional model pick.
6. **Inline delivery + private archive:** The brief is capped at 10 KB and passed inline as
   the target harness's opening prompt (reusing `side_by_side.AGENTS`), so strict sandboxed
   agents receive it without reading outside `cwd` and tmux's 16 KB argv cap is respected.
   A `0600` copy and lineage entry are kept under `$XDG_STATE_HOME/tmux-rc/handoffs/`
   (entries and briefs older than 30 days are pruned on handoff activity, and Expunge
   removes a session's briefs and lineage rows immediately) — never inside the git working
   tree, where a stray `HANDOFF.md` could leak into a public commit.

## Safety

- **Untrusted transcript data:** The compaction prompt frames `<transcript>` and `<screen>`
  as untrusted historical data; target-only compaction disables tools or enforces read-only
  sandboxing so prompt injections in tool output cannot execute.
- **Non-destructive:** The source pane stays untouched and is always closed manually by the
  user (never via automated `/exit` keystrokes that could submit an unsent draft).
- **No silent failover:** Moving across vendors is always user-initiated with explicit vendor
  disclosure.

## Alternatives rejected

- **Writing native session files for all 7 harnesses:** High ongoing maintenance across
  undocumented formats while keeping cold-cache token shock.
- **Source-agent self-handoff (`/handoff` typed into the source pane):** Fails when the
  source account is out of quota or mid-turn.
- **Writing `HANDOFF.md` inside the repository:** Pollutes `git status` and risks committing
  private session notes to public repositories.
- **Automatic failover on 100% quota:** Crossing vendors is a billing and privacy choice.
