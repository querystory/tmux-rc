# openbus: the narrative

**Agents do the work; a person steers it. openbus is the steering loop, for every agent.**

This is a definition, not a vision statement. tmux-rc is the bones — the perception
loop, the keystroke plane, the phone and desktop app, push notifications, Live Mode,
scratch pages and reboot restore all run today. This document names what they add up to
so we can finish building it, and says where the build went somewhere this document did
not predict. Unbuilt pieces are listed as work, not dreams.

## The bottleneck is steering

Nobody can fully specify agent work upfront. You learn what you want by doing the work:
a recon pass, a first draft, and then taste applies at the decision points the draft
exposes. The way you specify changes too: prompting co-evolves with the model and the
harness, and what one model needed spelled out the next one does unasked.

The "Bitter Wall" argument (Daniel Miessler, danielmiessler.com/blog/bitter-wall, Nov
2026) says that once models stop being the limit, human articulation becomes it. We
agree the human becomes the limit, not about where. If the limit were articulating
intent upfront, the fix would be better specs: templates, planning modes, longer
prompts. Those help, but they move decisions earlier, before the information they need
exists. The scarce step is later and repeated: **noticing that work was underspecified
or has drifted, and correcting it** — across many agents, from wherever the person is.

The vendor's own practice converges on this. Boris Cherny, who leads Claude Code, posted
twelve tips (@bcherny, X thread, Dec 2026): work in Projects, run it in the cloud, auto
mode, let it check its work, schedule chores, stop micromanaging, plug in tools, write
down principles, automate code review, optimize to a target, ask for a video, ask for
harder things. Read as a steering loop: auto mode, self-checks and automated review
remove the low-level asks; written principles are the record a judge answers from; a
video is evidence for the human; harder asks are what only the human supplies. What is
left for the person is taste and approvals. A PM replied that it "is starting to look a
lot like running a team", and Boris agreed. Another reply said the agent loses the big
picture after a few hours, which argues for steering at decision points over autonomy.

## The loop is the product

Steering a fleet is a loop, and every part of tmux-rc is one of its four steps:

- **See.** Agents keep a scratch page of their progress (a plan, a mock, a report) that
  the person reads on a phone ([scratch previews](scratch-previews.md)). The
  [Fleet graph](fleet-graph.md) and pane cards show where everything stands; the
  [digest](digest.md) says what got done and what waits on you.
- **Get pulled in.** The work comes to the person at its decision points, not on a
  schedule: Needs you, and a push per turn that needs an answer
  ([push notifications](push-notifications.md)). An earlier Open loops card tried to pull
  by workstream from the dashboard and was replaced by the digest.
- **Correct.** Answer a menu from the notification where the platform has buttons (iOS
  opens the pane instead), or anything from the phone (a menu
  tap is keyed to the screen it was read from, a typed reply is plain text); tell a pane
  what to change in Chat or [Live Mode](live-mode.md);
  message the agent that made a page from the page itself.
- **Remember.** Missing. Every answer to an agent's "should I…?" is a rule that used to
  live only in someone's head, written down by accident in one transcript and never read
  again. So every ask comes back to the person, including the ones they already answered.

The loop is as fast as its slowest step, and the person is that step by design. The goal
is not to take them out of it, but to spend them only where their judgement is new.

## Remember: a judge before the human

One founder's self-report shows the shape (Jacob, @jsnnsa, Spawn, "How I Built the Most
AI-Pilled Company in the World", X, Oct 28 2026). Their last bottleneck was the
founder's taste: some 700 asks in one morning. They turned two years of recorded calls
and chats into judges that see each ask first. An ask ends one of three ways: it was
already decided on the record, so the judge answers and cites where; the question is
wrong, so it goes back to the agent that asked; or it is genuinely new, so it is held for
a human. They report 11k verdicts in 8 days, 27 of them answered by the founder, and
output rising from about 1k to 7.25k changes a day.

For openbus that judge sits between Needs you and the phone. It reads the ask, the
pane's place, and what was decided before, and the phone buzzes only for judgement that
is actually new. Three choices make it safe enough to try:

- **It cites, and the person can see every answer it gave.** A precedent applied
  silently and wrongly is worse than a buzz. The reason a judge can be trusted is that
  "decided on the record" points at the record. Each answer is bound to the pane and
  question it read, and both are checked under the same send lock that types it, as
  [notification replies](push-notifications.md) are; a stale one is dropped.
- **It judges the work, never permissions.** Precedent can settle a question of taste
  or direction ("same layout as last time?"); it never grants a tool or command
  permission, which stays an explicit delegation per action class and pane, as the
  [operator](operator.md) requires. Spawn likewise hard-codes gates for what cannot be
  undone, such as payments, which is this design's tiered confirmation (below).
- **Its rules are harvested, not written.** The operator proposes answering routine
  prompts under rules the user writes in advance. That is the upfront-spec fix again; the
  person's answers about the work exist already, as the answers they gave.

Only the substrate can feed it. Every existing tool indexes *messages*; none can answer
"what did we decide about this" by reconciling a Claude session with the Codex review of
the same branch and the commit that came out of it, because none of them know those three
things are related. openbus is positioned to know. Half of that is recorded today:
agent-history indexes each session's place, what the human asked, its PRs and how to
resume it, and the daemon binds each pane to its worktree, PRs and conversation. Ranked
search across harness formats is `cass`'s job and is not wired in. What nobody records is
the decision: the daemon parsed the question and carried the answer, and keeps neither as
a pair. That pair, with its provenance, is what turns transcripts into institutional
memory.

## How it works for every agent

The loop has to reach every agent the person runs, or it is one vendor's feature. That
is the original wedge, and it still holds.

OpenRouter won because it solved a real problem the day it launched: getting
inference. One API key, every model, no waitlists, no per-vendor contracts. openbus's
wedge is the same shape: **remote control of any agent harness, without vendor
lock-in.** The vendor answer stops at the vendor's own walls; Claude Code's
`/remote-control` is locked to the Anthropic API and drives exactly one harness. Your
Codex pane, your Gemini pane, your Claude-on-Bedrock pane — invisible.

The vendor now ships the loop's shape too: Claude's desktop app has a Tasks panel with a
per-task "Waiting on you" status, a plain summary with finished steps folded away, a reply
box, linked outputs, and a digest message that replaces earlier ones and groups changes
by what they need from the person. That is Needs you, the digest and the PR view, which
says the product is right. It also sharpens the wedge: the panel sees one harness and,
once you run it in the cloud, the vendor's cloud.

openbus works one layer down, where lock-in can't reach: it reads the *terminal*.
Any program in a pane — Claude Code, Codex, Gemini CLI, OpenCode, omp, Antigravity,
Freehand, anything that prints text — shows up on your phone: status at a glance, a push
when an agent is blocked, tappable answers that round-trip back into the pane. That
works today, end to end, and it doesn't require believing anything else in this document.

The wedge quietly required a daemon that watches every pane, parses every screen into
structured state, and can type into any of them. The remote control is just the **first
app on that bus** — the phone happens to be the first client. Live Mode is the second.
Agent-to-agent handoffs are the third. Memory is the fourth. The count turned out wrong
in an instructive way: the first two shipped and grew, the third and fourth are still
design, and the clients nobody counted (scratch pages, the digest, restore) turned out to
be steps of the loop.

**openbus acts like a person at the keyboard.** Computer use gives agents hands through
screenshots and synthetic clicks: slow, expensive, brittle. The terminal is the same
capability as text in and text out. But a harness uses it as a bad RPC channel, firing a
one-shot command blind and scraping the output. A *person* at a keyboard watches the
screen and mostly **talks to the agents running there**: reads a reply, answers one that
is blocked, nudges one that drifted. That is steering, and it is what openbus does on the
person's behalf. A corollary took longer to learn: a person reads a screen with
judgement, not patterns. Code that overrode the model's reading of a pane grew one regex
per counter-example and was deleted (#469); code carries plumbing and checks that what
the model quoted is on screen.

tmux is load-bearing three ways: **zero adoption cost** (every terminal agent already
runs in a pane, including harnesses that don't exist yet), **addressing for free**
(sessions → windows → panes is project → task → agent), and **the only honest view** (the
actual screen, not an agent's self-report). If something replaces tmux, openbus survives.
The name describes the layer, not the multiplexer.

## Shared state, not agent chatter

Run five agents and you have five islands, and the person alt-tabbing between them is
the slowest component. Two fixes are on offer, and we take neither as the pitch.

**A supervisor** that decomposes, assigns and collects fails the way a manager who routes
every message fails: it is the bottleneck and the single point of failure.

**Agents talking among themselves** is the "AI operating system" pitch: the fleet
coordinates, the human watches. Evidence runs against it. Spawn's first bottleneck was
agent chatter, with announcements growing roughly with the square of the fleet; they
removed it and coordinate through shared, observable state instead, the way ants leave
trails. Ours happened unplanned: Live Mode relayed a fleet-wide question to several
panes, and each agent broadcast its own roll-call, one sentence becoming a flood that
reached panes idle for days ([Live Mode routing](live-routing.md)).

So the bus is shared, observable state first: pane state, scratch pages, PRs, and the
decision record. Pane state is readable by any agent through the digest; the decision
record only with an opt-in grant, limited to the agent's repository unless widened. Agent-to-agent messages are
for rare, explicit handoffs, addressed and consented to (build items 1 and 2), and the
person stays at the decision points because that is where the value is. Top-down intent
still matters: a planner that turns "roll back window 3" into keystrokes, confirmed at a
risk-appropriate tier (auto for known-safe steps, one tap for real effects, typed confirm
for destructive), is designed ([control plane](agentic-control-plane.md)) and unbuilt.
Its confirm half shipped: in Chat every pane-changing call waits on a consent card.

## Why this wins

1. **The loop, not a feature.** Each step makes the others worth more: a decision
   remembered is an ask never sent; a page seen early is a correction made before the
   drift compounds.
2. **Lock-in-proof by construction.** A harness would have to stop being a terminal
   program to opt out. The honest caveat: the leading edge is happily single-vendor
   (Spawn says only one model works for them). Neutrality is the hedge for everyone else,
   who runs several harnesses and will run the next one, not the headline.
3. **Provenance is free — to the substrate.** Who works on what, on which branch, what
   was asked and what was answered: nobody has to instrument anything, because the
   substrate already watches it all.

A second caveat: Spawn's permanent fleet runs outside terminal panes. openbus is for the
layer a person steers, where agents run in terminals because a person is reading them.
"Run it in the cloud" moves work there too, where no pane can be read. openbus covers
agents at a keyboard you own; cloud sessions are a gap today, or a future adapter.

## What to build

Numbers are stable names other design docs cite; the order to build is 3, 8, 7, 4, then
the rest.

1. **Addressing and messaging as primitives.** Not started. For explicit handoffs, make
   "tell window 4 to take this over" one cheap, observable operation with a real address
   instead of a paragraph of prompt. [The agent client](agent-client.md) records what
   breaks when an agent does this with raw `send-keys`.
2. **Consent on the peer channel.** Designed, not built: who may address whom, and what a
   human can veto ([cross-agent connect](cross-agent-connect.md)).
3. **Remember.** Record each ask with its answer and provenance (pane, worktree, branch,
   PR, transcript), then run new asks through a judge that answers from that record with
   a citation, returns a wrong question to its agent, or holds a new one for the person.
   agent-history and the pane bindings exist; the decision record and the judge do not.
4. **Attention economics.** Largely built: pushes deduped per turn, Needs you, the
   digest. Open: Live Mode that summarizes rather than relays, and milestone pushes beyond
   "a page is ready".
5. **Cost and cadence.** Built where it bit ([parse cadence](parse-cadence.md),
   [LLM caching](llm-caching.md)); load-bearing as fleets grow.
6. **Surviving the box.** Built ([reboot restore](reboot-restore.md)); several machines
   in one fleet shipped in #751 ([multi-machine](multi-machine.md)).
7. **Progress pages as a convention for every harness.** Agents keep a scratch page of
   their progress because the user's own AGENTS.md tells them to, and side-by-side runs
   with scratch enabled ask each agent for a report. openbus should offer that to every
   agent it launches, so See works without a hand-written prompt.
8. **Measure the loop.** Ask-to-answer latency, agent-minutes idle waiting on a person,
   the share of asks resolved without the person, and a sampled check that the judge's
   answers match the decisions they cite. The daemon sees every ask and every
   answer it carries, and none of these is computed yet. Without them we cannot tell
   whether Remember helps or just answers wrongly faster.

Items 1–3 meet in [agent history and cross-agent connect](cross-agent-connect.md), which
also maps every design doc that touches them, including how an agent opts in to seeing
the fleet. By default every agent stays pure and unaware of the others; a per-agent
Connect grant adds the daemon's MCP endpoint with explicit scopes, and every call takes
the same consent and audit path as the phone.

## The bet

Agents will keep getting better at doing the work, and nobody will get better at knowing
in advance exactly what they want. The person steering stays the limit, so the product is
whatever makes one person's steering reach further: see the fleet, get pulled in only
where judgement is new, correct from anywhere, and never be asked the same thing twice.
That loop has to reach every agent the person runs, so it is built one layer down, at a
keyboard, in a terminal. tmux-rc is the bones.
