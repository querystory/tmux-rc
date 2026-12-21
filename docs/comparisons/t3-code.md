---
title: T3 Code
weight: 20
---

**Checked December 14, 2026** (previously October 10, 2026). [T3 Code](https://t3.codes/)
is an open-source (MIT) agent control plane with desktop, web (`app.t3.codes`), iOS, and
Android clients. This comparison uses its public documentation and source code (latest
stable release `v0.1.16` and `main` on December 14, 2026; 100,032 GitHub stars observed),
not a local installation.
[Repository](https://github.com/pingdotgg/t3code).

## Session ownership

Environment servers (`apps/server`) own provider processes, integrated terminals, files,
Git operations, and turn-end checkpoints stored as hidden Git refs. Clients control them
over authenticated RPC through typed contracts. Structured provider adapters normalize
harness events into persisted thread state (Orchestration V2), and now cover Claude Code,
Codex, Grok Build, Google Antigravity, OpenCode, Kiro, Pi, Muse Code, fx, and any
strict-spec ACP agent.

The core boundary has not changed since October: T3's server owns its terminal PTYs rather
than attaching to an existing terminal multiplexer. We still found no integration that
discovers or controls an existing tmux fleet, and T3's `t3` CLI is a server/thread control
tool rather than a terminal coding-agent TUI that runs inside a tmux pane.
[Architecture](https://github.com/pingdotgg/t3code/blob/main/docs/internals/01_architecture.md),
[providers](https://github.com/pingdotgg/t3code/blob/main/docs/internals/03_providers.md),
[terminal](https://github.com/pingdotgg/t3code/blob/main/docs/user/terminal.md),
[terminal manager](https://github.com/pingdotgg/t3code/blob/main/apps/server/src/terminal/Manager.ts).

## Where it overlaps with openbus

Both projects have grown rapidly since October 2026:

| Capability | T3 Code (December 2026) | openbus (December 2026) |
| --- | --- | --- |
| Remote clients and multi-machine | Desktop, browser (`app.t3.codes`), iOS, Android; T3 Connect (3 free hosts; 10/100 with T3 Chat Pro/Premier), LAN/Tailscale/SSH multi-route failover, load balancing, linked environments with cross-machine delegation and idle thread moves, guest links (Labs). Background mobile push and Live Activities / Android Live Updates require T3 Connect. | Self-hosted browser/PWA with no vendor account or vendor-imposed cap on separate deployments; each daemon watches one tmux server behind your own authenticated tunnel, IAP, or tailnet (no unified multi-host fleet view); Web Push directly from your own daemon (including Declarative Web Push for supported iOS pane and Scratch notifications). |
| Parallel tasks and fleet views | Multi-model fanout into worktrees, Working section, cross-project/cross-machine Thread groups (beta), project folders (beta), side chats (`/side`, `/btw`), pop-out windows (beta), auto-settlement (7d idle or PR merge), and snooze. | Keeps existing tmux sessions in place; interactive [Fleet Graph](../design/fleet-graph.md) groups panes by Session, Account, Repo/dir, Worktree (flagging two busy agents in one checkout), or Tool/model; Idle/Stopped session tabs with session reports and stale verdicts; daily/weekly [digests](../design/digest.md). |
| Subagents | Interactive T3-delegated subagents (`delegate_task` across models, worktrees, or linked machines) plus read-only provider-native subagents shown inline and in a Subagents/Lineage panel. | Surfaces subagent details and counts that the harness exposes on screen — inline, in card state (counting active subagents as working), and as Fleet Graph satellites alongside any other tmux pane or shell. |
| Usage and limits | Token history (92d default), cache savings, API-equivalent cost, per-account balances and reset times across environments (Codex, Claude, Grok Build, OpenCode, Antigravity, Pi, Muse), CLIProxyAPI hubs, custom HTTP quota sources, banked reset credits (`Use reset`), and mobile widgets. | Tracks Claude, Codex, Antigravity, and Gemini CLI windows across local accounts, adds at-current-pace **burn-rate projections ("full in X" when projected to fill before reset)**, and marks `quota_blocked` panes ([plan usage](../design/plan-usage.md)). |
| Visual previews and browser | Sandboxed inline HTML renders (`html_render`), interactive MCP Apps, and a built-in preview browser (bundled headless Chromium, element picker, annotations, screen recording, port forwarding). | [Scratch](../scratch.md) gallery (HTML, Markdown, Mermaid, admonitions, thumbnails, live reload) with in-page feedback routed back to the authoring pane and optional publishing of selected pages to a configured GCS bucket and serving endpoint. |
| Automation and external tools | OAuth MCP server + MCP Events (streaming/webhooks), local host scripting (`t3 thread`), scheduled tasks (with zero-token gate scripts and cache-warm compaction), and durable TypeScript Workflows (Labs, `t3 workflow`) with webhooks, issue/PR triggers, and approval queues. | HTTP/JSON API with long polling, opt-in `@agent` [mention triggers](../design/mention-trigger.md) in Markdown notes, deterministic [PR CI/review loop](../design/pr-loop.md), and any CLI/script already running in tmux. |

Sources: [remote access](https://github.com/pingdotgg/t3code/blob/main/docs/user/remote-access.md),
[threads and recovery](https://github.com/pingdotgg/t3code/blob/main/docs/user/thread-sidebar.md),
[subagents](https://github.com/pingdotgg/t3code/blob/main/docs/user/subagents.md),
[usage](https://github.com/pingdotgg/t3code/blob/main/docs/user/usage.md),
[HTML renders](https://github.com/pingdotgg/t3code/blob/main/docs/user/html-renders.md),
[built-in browser](https://github.com/pingdotgg/t3code/blob/main/docs/user/browser.md),
[mobile notifications](https://github.com/pingdotgg/t3code/blob/main/docs/user/mobile-notifications.md),
[guest links](https://github.com/pingdotgg/t3code/blob/main/docs/user/guest-links.md),
[outside agents](https://github.com/pingdotgg/t3code/blob/main/docs/user/outside-agents.md),
[CLI reference](https://github.com/pingdotgg/t3code/blob/main/docs/user/cli.md),
[workflows](https://github.com/pingdotgg/t3code/blob/main/docs/user/workflows.md).

Usage estimates in T3 remain API-equivalent estimates, not subscription bills. Account
pooling shows each account's balance and reset time rather than auto-routing work across
accounts. Automatic continuation after usage limits still requires a provider-reported
reset time and an online host.

## Voice: per-thread dictation and playback versus fleet conversation

T3 Code's voice support has expanded well beyond iOS local dictation since October 2026:

<<<<<<< ours
The documented voice implementation transcribes locally on supported iOS devices,
inserts text into a draft, and waits for normal message submission. That provides
voice input; it does not establish spoken fleet conversation or proactive spoken updates.
openbus's voice interface can discuss state and take actions across its managed panes.
[T3 voice implementation](https://github.com/pingdotgg/t3code/blob/main/docs/internals/voice-input.md).
=======
- **Cross-platform dictation:** Web, desktop, and mobile support on-device or host-local
  speech models (Apple Speech, mobile speech, or downloaded local models) as well as cloud
  STT (OpenAI, Grok, OpenRouter, ElevenLabs), with streaming transcription, custom
  dictionaries, and optional LLM transcript cleanup. Transcripts land in the draft until
  submitted.
- **Raw audio attachments:** Users can record microphone audio directly into a draft and
  send `.wav` audio to models/harnesses that advertise audio input (Codex, Antigravity,
  and audio-capable ACP agents).
- **Read replies aloud:** Optional TTS playback across web, desktop, and mobile using
  system voices, host-local models (such as Kokoro, Qwen3-TTS, or Piper) with word-level
  alignment highlighting, or cloud TTS, including background playback on mobile.
>>>>>>> theirs

All three capabilities operate inside a single thread. They do not provide a real-time
spoken fleet assistant that answers cross-session questions, reads reports aloud on
demand, follows up on work requested through Live Mode, and dispatches instructions
across arbitrary panes — asking for confirmation first before typing into an inactive
pane that has been idle for over an hour and has not already been reached in that Live
session — which is what openbus's [Live Mode](../design/live-mode.md) is built for.
[T3 voice input](https://github.com/pingdotgg/t3code/blob/main/docs/user/voice-input.md),
[read replies aloud](https://github.com/pingdotgg/t3code/blob/main/docs/user/composer.md#read-replies-aloud).

## Import, handoffs, and recovery

T3's Welcome page can now install and sign into Claude Code, Codex, and Antigravity, and
scans recent projects from Claude Code, Codex, and Pi. Imported history remains
best-effort: up to 200 visible user/assistant messages per conversation (omitting tool
activity and attachments, up to 100 conversations and 4 GiB per pass). The importer
records native session references so T3 can resume them, but it still does not attach to a
running tmux process.
[Welcome page](https://github.com/pingdotgg/t3code/blob/main/docs/user/welcome-page.md),
[importer](https://github.com/pingdotgg/t3code/blob/main/apps/server/src/project/AgentSessionImporter.ts).

Switching providers mid-thread or continuing after a V1→V2 migration transfers a budgeted
selection of local history (default 16,000 tokens, configurable up to 64,000) without
reasoning traces, raw tool-call state, or attachments; omitted saved messages stay
retrievable locally via T3's thread-reading tool. Moving an idle Git thread between linked
machines (`Continue on another machine`, carrying unpushed commits, uncommitted edits, and
subagent branches up to 50 MB) separately copies a bounded slice of recent conversation
history (capped at 4 MiB on export), so older omitted messages are not guaranteed to be
retrievable on the destination host.
[Portable handoffs](https://github.com/pingdotgg/t3code/blob/main/docs/user/portable-handoffs.md),
[thread migration](https://github.com/pingdotgg/t3code/blob/main/docs/user/thread-migration.md),
[moving threads](https://github.com/pingdotgg/t3code/blob/main/docs/user/remote-access.md#continue-a-thread-on-another-machine).

openbus instead keeps every agent inside tmux, adds [reboot restore](../design/reboot-restore.md)
to rebuild a lost tmux layout and resume selected, recorded conversations on supported
harnesses (Claude, Codex, and omp, on their recorded account when available; unrecorded
panes come back as shells), and supports pulling `claude.ai/code` sessions into a local
pane via Teleport.

## How openbus differentiates

T3 Code is a strong choice if you want managed threads, polished native desktop/mobile
apps, built-in diffs/PR buttons, an embedded preview browser, and durable multi-stage
workflows. openbus differentiates on six axes that matter when your work already lives in
a large terminal fleet:

- **Existing fleet in place:** Drop the daemon onto a host and every running tmux pane —
  hand-started agents, agent-spawned windows, shells, builds, and scripts — appears
  immediately without importing or changing how you launch work.
- **Adapter-free pane access alongside built-in harness support:** Because openbus
  watches and drives the tmux pane directly ([architecture](../design/architecture.md)),
  any CLI, TUI, or interactive shell can be viewed and sent supported text/key input
  immediately without waiting for a provider adapter or ACP compliance (full-screen TUIs
  that rely on unsupported mouse/terminal features do not get full terminal parity).
  Named agent recognition and tailored prompt/picker controls cover its built-in
  harnesses (Claude Code, Codex, Gemini CLI, Antigravity CLI, OpenCode, omp, and
  Freehand) and vary by harness.
- **Fleet-level situational awareness:** The [Fleet Graph](../design/fleet-graph.md)
  (including amber warnings when two busy agents share a worktree), daily/weekly theme
  [digests](../design/digest.md), and stale-session verdicts answer what the entire fleet
  is doing and what landed overnight, rather than only listing threads to triage one by one.
- **Conversational fleet voice:** Live Mode speaks across the whole fleet — querying
  status, reading Scratch pages, and routing replies to any pane — rather than only
  dictating into or reading back one thread.
- **Pace-fitted quota forecasting:** Estimates at current burn rate when a subscription
  window is projected to fill before reset ("full in X") alongside `quota_blocked` pane
  detection, rather than showing only current balances and reset timestamps.
- **Self-hosted with no vendor account:** Runs each host behind your own tunnel, IAP, or
  tailnet with no relay account or vendor-imposed cap on separate deployments, direct Web
  Push, and optional Scratch publishing of selected pages to a configured GCS bucket and
  serving endpoint.

## Interoperability and ideas worth borrowing

<<<<<<< ours
**Why we built openbus:** T3 covers managed conversations, account quotas, and remote
clients well. We wanted the manager to discover work already running across our tmux
sessions and let us supervise it in place. That requirement led to fleet summaries,
attention states, spatial views, and conversational control built around panes.
Subagent visibility and quota tracking are capabilities both products offer.

To try both, give T3 a separate task/worktree first. For an imported conversation,
hand ownership over between turns and verify continuation before retiring the original
session. No bidirectional live synchronization with openbus has been established.
=======
Because T3 Code is a peer control plane rather than a TUI coding agent, running it inside
an openbus pane does not make sense, and two-way live synchronization over the same agent
CLIs is neither established nor recommended.

- **Clean coexistence:** Use T3 Code on separate worktrees or tasks where its GUI diff,
  preview browser, or workflows help, and keep the live tmux fleet under openbus; exchange
  work through normal Git branches and pull requests.
- **Narrow script/MCP seam:** T3's `t3 thread` CLI (`start` and `send` with
  `--wait`/`--json`, plus `list --json`) and OAuth MCP server
  (`io.modelcontextprotocol/events`) let an agent running inside an openbus pane delegate
  to or inspect T3 threads as an external tool without coupling the two daemons.
- **Patterns worth considering for openbus:**
  - *Quota-reset auto-resume and pane snooze:* T3's "snooze until reset / resume at reset"
    maps cleanly onto openbus's existing `quota_blocked` state and reset clocks, and
    time-bounded snoozing helps quiet noisy panes without killing tmux windows.
  - *Lightweight composer dictation and read-aloud:* Per-pane dictation and TTS playback
    for replies or Scratch reports would complement full Live Mode when a user wants quick
    voice I/O without an open conversational session.
  - *Custom HTTP quota sources:* T3's small JSON schema for user-hosted HTTP quota
    endpoints is a clean, vendor-neutral way to track additional budgets.
  - *Zero-token gate scripts and durable workflow steps:* Matches the direction of
    [pr-loop](../design/pr-loop.md) — deterministic code for plumbing, LLM calls only at
    judgement steps, and structured human approval gates.
  - *Dev-server port discovery:* Listing listening localhost ports per pane would
    complement Scratch's static and published previews.
>>>>>>> theirs
