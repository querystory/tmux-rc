# openbus: the narrative

**OpenRouter is one endpoint for every model. openbus is one bus for every agent.**

This is a definition, not a vision statement. tmux-rc is the bones — the perception
loop, the keystroke plane, the phone and desktop app, push notifications, Live Mode,
scratch pages and reboot restore all run today. This document names what they add up to
so we can finish building it, and says where the build went somewhere this document did
not predict. Unbuilt pieces are listed as work, not dreams.

## Day one: a real problem, solved

OpenRouter won because it solved a real problem the day it launched: getting
inference. One API key, every model, no waitlists, no per-vendor contracts. The
platform ambitions came later; the wedge was concrete.

openbus's wedge is the same shape: **remote control of any agent harness, without
vendor lock-in.**

You run coding agents in terminals. You leave your desk and they keep working — then
one blocks on a question and sits idle for an hour. The vendor answer to this stops at
the vendor's own walls, and today's clearest example is Claude Code's
`/remote-control`: it defines the problem by what it refuses to do — locked to the
Anthropic API (no Bedrock, no Vertex), and it drives exactly one harness. Your Codex
pane, your Gemini pane, your OpenCode pane — invisible. Your Claude-on-Bedrock pane —
invisible. The vendors will each ship their own remote control, each locked to their
own harness and their own billing, because that's what vendors do.

openbus works one layer down, where lock-in can't reach: it reads the *terminal*.
Any program in a pane — any harness, any provider, anything that prints text — shows
up on your phone: status at a glance, a push when an agent is blocked, tappable
answers that round-trip back into the pane. That works today, end to end. It is the
whole reason to install openbus on day one, and it doesn't require believing anything
else in this document.

But notice what the wedge quietly required: a daemon that watches every pane, parses
every screen into structured state, and can type into any of them. The remote control
is just the **first app on that bus** — the phone happens to be the first client.
Live Mode is the second. Agent-to-agent handoffs are the third. Memory is the fourth.
The product isn't the app; it's the bus underneath, and every new thing built on it
makes the bus worth more. OpenRouter ran the same inversion: the router was the
day-one app, the platform became the company.

The count turned out wrong in an instructive way. The first two clients shipped and
grew. The third and fourth are still design. Meanwhile clients nobody counted shipped
on the same bus, and one of them runs in the opposite direction: agents publishing to
the human (below).

## The insight the wedge uncovers

Watching one pane taught us the design principle for everything else: **openbus acts
like a person at the keyboard.**

The industry's answer to "give agents hands" is computer use — screenshots, pixel
coordinates, synthetic clicks. It works and it's miserable: slow, expensive, brittle
against every re-render. The terminal is the same capability without the misery —
text in, text out, no vision model in the loop. The terminal *is* computer use minus
the finicky UI.

But not the way harnesses use it. A harness types a one-shot
`grep | awk | xargs` incantation, fires it blind, and scrapes the output — the
terminal as a bad RPC channel, its weakest mode. A *person* at a keyboard does
something else: watches the screen, and mostly **talks to the agents running there.**
Types a sentence into a pane. Reads the reply. Notices one is blocked and answers it.
Nudges one that's drifted. Conversation with running processes, through a keyboard,
with the screen as shared state.

That's what openbus does — first on behalf of your thumb on a phone, then on behalf
of intent ("roll back window 3 to before the refactor"), then on behalf of the agents
themselves. It is a multiplexer for harnesses and the bus between them.

A corollary took longer to learn: a person reads a screen with judgement, not
patterns. Code that overrode the model's reading of a pane grew one regex per
counter-example and read only one harness's phrasing, so those overrides were deleted
(#469). Code carries plumbing and checks that what the model quoted is on screen; the
reading is the model's.

## What the bus carries today

The original existence proof was a pane-management agent on the tmux server that Live
Mode directed in plain language: open a pane, start an agent, type a handoff into
another window. That ran, and a coding agent later orchestrated three siblings the same
way ([the agent client](agent-client.md)). It did not become the product's shape. The
control session it implied is designed ([control session](control-session-routing.md))
and unbuilt; Live Mode types into panes itself. What got built instead:

- **Perception for every harness.** Claude Code, Codex, Gemini CLI, OpenCode, omp,
  Antigravity and Freehand are first-class; anything else is still text on a screen.
- **Answers that land.** A tapped answer is keyed to the frame it was read from, and a
  command an agent hands over becomes one "Send it". Where the platform offers
  notification buttons, a menu answer goes from the notification itself; typed replies
  with images and files go from the phone or desktop app.
- **Pushes that don't cry wolf.** One per turn that needs you, kept across restarts;
  tapping it opens the pane ([push notifications](push-notifications.md)).
- **Agents publishing to the human.** Not in the original narrative, and now among the
  most used parts. An agent writes a page — a mock, a report, a plan — into a scratch
  folder; it appears in a gallery and a viewer on the phone, pushes when ready, and the
  reader can message the agent that made it from the page itself
  ([scratch previews](scratch-previews.md)). Pages can be published beyond the machine.
- **Fleet views.** A daily and weekly [digest](digest.md) of what got done and what waits
  on you (it replaced an earlier Open loops card that grouped the same facts less
  usefully), the [Fleet graph](fleet-graph.md), plan usage per account, and several
  accounts per harness ([agent accounts](agent-accounts.md)).
- **Live Mode and Chat.** Voice and text conversations about the whole fleet that relay
  into one pane at a time ([Live Mode](live-mode.md)).
- **Lifecycle.** [Reboot restore](reboot-restore.md), [Expunge](expunge.md), moving a
  conversation to another account or another agent, [Teleport](teleport.md) from a cloud
  session, a session started by a mention in a notes file
  ([mention trigger](mention-trigger.md)), export and import.

The work left on the bus itself is making agent-to-agent traffic first-class instead of
prompt-shaped: addressable instead of described, cheap instead of ceremonial, observable
instead of ad hoc.

## Why a bus and not an orchestrator

Run five agents and you have five islands. They can't see each other, can't hand work
off, can't ask what a sibling learned. The human alt-tabbing between panes is the
slowest component in the system.

The reflex fix is a supervisor: one orchestrator that decomposes, assigns, collects.
That reflex fails the way it fails in an engineering org — a manager who routes every
message is the bottleneck and the single point of failure. Good organizations run on
direct peer contact, with hierarchy for direction and escalation. Not everything
transits the boss.

So openbus carries both kinds of traffic and has no opinion about which you use:

**Top-down (C2).** You state intent; openbus plans concrete keystrokes against the
live parse of the screen, confirms at a risk-appropriate tier (auto-advance known-safe
steps, one-tap for real effects, typed confirm for destructive), and executes. The
planner is still unbuilt ([control plane](agentic-control-plane.md)). The confirm half
shipped first: in Chat every pane-changing call waits on a consent card, and a tapped
answer on a pane card or notification is checked against the screen it was meant for.
Chat's cards bind to the pane's process, not yet to the question on screen.

**Peer-to-peer (A2A).** Any agent on the bus addresses any other directly, without
you in the path. The session that changed the auth module asks the session reviewing
it what it found. A stuck agent asks the sibling that solved the same problem an hour
ago. Work moves sideways at machine speed; you find out because you can watch, not
because you had to route it.

Both are necessary. Pure top-down makes your attention the fleet's clock rate. Pure
peer-to-peer is unsteerable. Real organizations run both channels at once — peers for
throughput, hierarchy for direction — and the substrate should make both cheap. Use
whichever gets the best result.

History added a caution. The one time peer traffic happened unplanned, Live Mode relayed
a fleet-wide question to several panes, and each agent broadcast its own roll-call: one
sentence became a flood reaching panes idle for days ([Live Mode routing](live-routing.md)).
Peers without addresses and limits amplify. That is why build items 1 and 2 come before
any agent is given the channel.

## What tmux is for

tmux is not the product. It's load-bearing three ways:

- **Zero adoption cost.** Every terminal agent already runs in a pane. No SDK, no
  integration, no cooperation from harness vendors — if it runs in a terminal, it's
  on the bus, including harnesses that don't exist yet. Every harness added since
  launch arrived this way.
- **Addressing for free.** Sessions → windows → panes is project → task → agent.
  Addresses turn a pile of processes into a network: *the agent in window 3 of the
  auth-refactor session.*
- **The only honest view.** Not the agent's self-report, not a status API a vendor
  chose to expose — the actual screen. Perception grounded in what's really there is
  what makes action safe.

If something replaces tmux, openbus survives. The name describes the layer, not the
multiplexer.

## Memory: the fourth client on the bus

Agents that can talk but can't remember repeat themselves forever. Every harness
writes transcripts — Codex in `~/.codex/sessions`, Claude Code in
`~/.claude/projects` — each in its own format, in its own hidden directory, indexed by
nobody. An enormous corpus of decisions and dead ends that no agent can consult,
including the agent that produced it.

What got built first was identity, not retrieval. agent-history indexes each session's
place, what the human asked, its PRs and how to resume it, because restore, Expunge,
moving a conversation and Chat's "search previous sessions" all need to know exactly
which conversation a pane holds. Ranked, cited search across two dozen formats is
still `cass`'s job and still not wired in. Agents can read the fleet through the
anonymous digest API, but nothing gives them a scoped, audited identity or the history;
who may query what, and how an agent opts in, is designed in
[cross-agent connect](cross-agent-connect.md).

The unclaimed piece is the one only the substrate can build. Every existing tool
indexes *messages*; none can answer "what did we decide about this" by reconciling a
Claude session with the Codex review of the same branch and the commit that came out
of it — because none of them know those three things are related. openbus is the only
thing positioned to know. Half of that is now recorded: each pane's worktree, its PRs,
and the conversation it holds. Recording what was decided, and where, is not —
and that's what turns transcripts into institutional memory.

## Why this wins

Three properties compound, and each is hard to copy without the others:

1. **Lock-in-proof by construction.** openbus operates one layer below where any
   vendor controls anything. A harness would have to stop being a terminal program to
   opt out — and the more harnesses proliferate, the more the neutral layer is worth.
2. **Perception before action.** The screen is parsed into structured state first;
   actions are planned against that state, not fired blind. A system that only sends
   keystrokes is a macro recorder; one that sees is a control plane.
3. **The graph is free — to the substrate.** Who works on what, where, on which
   branch, and what they concluded: nobody has to instrument anything, because the
   substrate already watches it all. The Fleet graph draws the first half today; the
   conclusions are build item 3.

## What to build

The distance between today's bus and the first-class one, in order:

1. **Addressing and messaging as primitives.** Not started. "Tell window 4 to hand this
   off" is still a paragraph of prompt; make it one cheap, observable operation with a
   real address. [The agent client](agent-client.md) records what breaks when an agent
   does this with raw `send-keys`.
2. **Consent on the peer channel.** Designed, not built. Who may address whom, whether
   messages are announced, what a human can veto: [cross-agent connect](cross-agent-connect.md)
   extends the tiered confirmation that Chat's consent cards already use for humans.
3. **Memory on the bus.** Half built. agent-history and the pane's worktree, PR and
   conversation bindings exist for the human; decision provenance, and any agent-facing
   access, do not.
4. **Attention economics.** Largely built for the human: pushes deduped per turn, Needs
   you, and the digest. Still open: Live Mode that summarizes and escalates rather than
   relays ([Live Mode routing](live-routing.md)), milestone pushes beyond "a page is
ready", and an
   [operator](operator.md) that moves routine work along under a policy the user set.
5. **Cost and cadence.** Built where it bit: parse only on change
   ([parse cadence](parse-cadence.md)), measured caching ([LLM caching](llm-caching.md)),
   and a backoff that says why it is braking. It stays load-bearing as fleets grow.
6. **Surviving the box.** Built: [reboot restore](reboot-restore.md) records each tmux
   server's workspace and brings it back in one tap. Claude Code, Codex and omp resume
   their own conversations on their own accounts; other agents come back as shells in
   the right place. Several machines in one fleet, one list on the phone, is the next form of
   the same item and is in review.

Items 1–3 meet in [agent history and cross-agent connect](cross-agent-connect.md), which
also serves as the map of every design doc that touches them. It covers what the
agent-history index and the daemon already know about each agent, and who besides the
human may query that. It also covers how an agent opts in to seeing and messaging its
siblings. By default every agent stays pure and unaware of the others. A per-agent
Connect grant adds the daemon's MCP endpoint with explicit scopes, injected at launch
and revocable at once. Every call takes the same consent and audit path as the phone.

## The bet

Terminal agents are proliferating and every vendor's coordination story stops at its
own walls. The layer between harnesses cannot be built inside one — a harness that
tried would be building its competitors' integration surface. It has to be built one
layer down, where every agent already runs: at a keyboard, in a terminal.

Day one, openbus is the remote control every harness refuses to be. That earns it the
seat at the keyboard. Everything after — Live Mode, scratch pages, the digest, handoffs,
memory, whatever gets built next — is another client on the same bus, and each one makes
the bus more worth plugging into. The apps come and go; the bus is the product. We're
building it. tmux-rc is the bones.
