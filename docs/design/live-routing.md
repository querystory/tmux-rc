---
title: "Live Mode routing: gates first, a controller behind a flag"
---

# Design: Live Mode routing

Status: **proposed**. Weighs where a voice request's send decision should be made, after
voice relays were seen reaching wrong or stale panes. The examples below are invented to
show each failure's shape. Builds on [Live Mode](live-mode.md) and
[the control session](control-session-routing.md); it links to them rather than
restating them.

## What goes wrong, by cause

The wrong sends could be explained without any recognition error, so this is a routing
problem, not an audio one. The causes fall into four kinds:

- **Fan-out.** A fleet-wide question ("which of my PRs are waiting on me?") is relayed
  to several panes, because the prompt says to ask the pane that would know. Each
  receiving agent takes "ask all the panes" literally and broadcasts its own roll-call,
  so one sentence becomes a flood of agent-to-agent messages that reaches long-idle
  panes. The answer was already in the pane list the model held.
- **A stale target.** With no name given, the model matches on topic and picks a pane
  idle for days whose history happens to be about the same subject. The prompt's ladder
  already says a long-idle pane needs confirming; at low reasoning effort the model
  skips that rung.
- **A bare "yes" with nothing to answer.** "Sounds good, do it" is typed into a pane
  with no pending question. Text mode has a rule for this (a bare yes only answers a
  question this conversation asked); the voice prompt does not, and the correction that
  follows goes to the same wrong pane.
- **The model's words under the user's label.** In GPT-Live, the voice front end hands
  off to a backend model that only sees the handoff. It writes its own briefs and sends
  them as "From the user (via voice)", so the receiving agent cannot tell instruction
  from paraphrase.

The backend is a small model at low effort. That makes "use a bigger model" the obvious
fix, and it is part of the answer, but three of the four causes are not intelligence
failures: they are missing rules and missing checks that a bigger model would also
sometimes skip.

## The options

### (a) Gates only

Keep the current path (voice front end, backend model, `type_in_pane`) and add checks
where a send leaves the daemon:

- one pane per user request; a send to a second pane in the same request is refused
  with a reason the model can say aloud, which tells the user it goes to one window per
  request and to say the next one as its own request. "Request" needs a real identity:
  in GPT-Live a backend completion is not a spoken turn, and a tool result can start
  another completion for the same request, so the count is keyed to the delegation. The
  other providers keep no order between the user's transcript and the model's tool calls,
  so there a request starts at the user's first words or tool call after the model's turn
  ended or was talked over, not at every transcript fragment. A response that called a
  tool does not end the turn: its result starts a continuation of the same request, which
  keeps that request's one pane. A refused text stays held from that window by its words,
  not by its request: the user's next utterance can start a new request, and a "why?"
  once let the same text through seconds after its refusal. Keys to a window wait while a
  text refused there is held (exactly as typed), so an Enter cannot submit what is already
  at its prompt; a key the model marks confirmed in a later request goes, unless its own
  request had a text refused there that it has not delivered since (a later request's
  delivery may be a draft, which the old request's Enter must not submit). The text goes
  there only on the user's yes, as below, and once a later request has sent it, the refused
  request can do nothing more there: its queued copy would act on a yes given to another;
- a send to a window idle for more than about an hour, not on the user's screen and not
  reached earlier in this session, is refused once with its idle age and a reason that
  sends the model to ask the user. Every call to that window stays refused until the user's
  yes, so an Enter queued behind the refused text cannot act alone. Speaking alone opens
  nothing (a protest or a cleared throat once did): a send from a later request than the
  refused one, after their words, that the model marks `confirmed` goes, so whether the
  words were a yes is the model's judgement, never a rule on wording. A confirmed send that
  beats the user's caption is told to come again rather than to ask again. Opening the
  window frees nothing either: a new instruction there after the question is the model's
  to mark confirmed too, and each refused text stays held until it is itself confirmed.
  The evidence of words is any transcript fragment since the refusal, because GPT-Live
  marks no end to an utterance: the yes itself is the model's `confirmed`.
  An agent parked on a question is waiting, not idle, and passes;
- the bare-"yes" rule moves into the shared prompt, so voice and text say the same thing;
- a fleet question is answered from the pane list when the list holds the evidence, and
  says what it does not know otherwise (the list carries each pane's associations, not a
  complete account of the user's PRs); no relay asks an agent to contact other panes;
- a voice relay goes under "From the user (via voice)" (or the bare "From the user", in
  any case) and under no other "From the ..." label ("From the assistant" once carried the
  voice's own requests to agents, which take that label as the user's authority); a send
  under another such label, with an "(assistant's note" in it (how the voice once added
  requests of its own), or the user's label with nothing after it, is refused at once.
  Text without a "From the ...:" label (a command, a menu digit) is not read. What follows the
  label is the model's call: the user's words, plus what they point at in square
  brackets ("merge those [the snooze and talk-over fixes]"). A word-match against the
  transcript used to refuse anything else, and in practice it stripped exactly that
  context: a relay of a bare "those" reached the agent with nothing it pointed at, and
  the list arrived minutes late, once the user had dictated it as one self-contained
  sentence. A relay that adds a [...] reference is held like any refused send: the model
  reads the whole message to the user and asks, and the same text goes when it resends it
  marked confirmed after their yes, in a later request. The brackets are the model's words beside the
  user's, and the user decided those wait for their yes; the rule is the bracket pair
  itself, not a reading of the words, and a relay of their words alone goes at once. A
  bracketed relay to a long-idle window can take two yeses: the idle check asks first;
- every refusal, hold or cancel puts a one-line note on the phone ("Not sent to docs:
  one window per request"), because the voice may not say so: GPT-Live's stays quiet
  while its backend retries.

**Why voice has no approval card.** Text mode shows every send as a card and lets the
next typed message supersede it. The same card cannot hold a voice send for a stale
window or an unverified relay, for two reasons. A spoken "yes, send it" is not a tap: the
voice model hands it off as a new request, which supersedes the very card it answers,
and the backend then sees a bare yes with nothing pending, so voice could never approve
the card and every attempt would start the loop again. And on Gemini and the other
providers behind the seam, the receiver would wait on the card inside its event loop, so
audio, transcripts and the next turn would stop until someone tapped. So voice confirms
by voice: the gate refuses, the model asks aloud, and the user's answer is the next
request, which goes through. The seam answers tool calls off its event loop, in order,
so no slow call stalls the conversation either. Text keeps its card and its supersede,
and none of these voice gates.

**Fit with the rule that the model owns meaning.** This is the reason (a) is safe to ship
first. Every check is plumbing or an evidence gate: counting targets per request, reading
a window's idle age, reading a relay's label. None judges what the
user meant, and whether the user's words keep their meaning stays the model's call. The
two that are about meaning (what a bare yes answers, when to relay a question) go in the
prompt, where the model owns them. The only new UI is the note row, which the phone
already draws.

**Latency:** none added on the common path; a stale-window send, and a relay that adds a
[...] reference, waits for a spoken yes, which is the point. **Cost:** none on the common
path; a bracketed relay costs one more model reply and the user's confirming turn. **Failure mode:** a gate refuses a send the user wanted; the
model says why and the user names the pane. That is recoverable; a misplaced instruction
in a live agent is not. **What it leaves open:** the backend can still pick the wrong
fresh pane, and it still cannot run a multi-step dispatch (open a window, start an agent,
hand off). The fan-out rule is a prompt rule on both ends, which mitigates rather than
prevents: a receiving agent can still call tmux itself, outside any daemon gate.
Preventing that needs agent-to-agent sends mediated and tied to the originating
request, which is [cross-agent connect](cross-agent-connect.md)'s territory. Gates
remove the worst sends; they do not make routing smart.

### (b) A stronger model for the send decision, inside the daemon

Before a send leaves, the daemon asks a stronger model (Opus through the provider seam
that text mode already uses for Claude) whether this target is right, with the fleet
directory and the request.

**Latency:** one extra model call per send, a few seconds with a cached prompt, which is
noticeable in a voice turn but tolerable for an action. **Cost:** small per send, since
the fleet prompt caches. **Failure mode:** the API is slow or down; the send falls back to
asking the user, which is a fine default.

The problem is the shape. The verifier sees one send, not the conversation: it does not
know the user corrected the target two turns ago, or that "it" means the PR just
discussed. So it is a second judge of meaning with less context than the first, and
when the two disagree there is no principled tiebreak except asking the user, which is
what (a)'s refusals already do. It also cannot repair the deeper limit, that the GPT-Live
backend is chosen from OpenAI's own models: Opus can review a send but cannot become the
model holding the conversation. The cheaper version of this idea is to raise the existing
backend's reasoning effort or pick a larger backend model. The model is already a
configuration setting; the effort is fixed at low in the adapter and has to be exposed
first, a one-line change. That is worth measuring on the replay suite before writing any
code.

### (c) A dedicated controller pane

Every voice request goes to one long-lived agent pane (a Claude Code session, opt-in per
user), which reads the directory and dispatches. This is the control session already
proposed in [control-session-routing](control-session-routing.md), with voice as its
front end. It reuses a pattern that already works by hand: a coordinator pane the user
addresses by name routes well, because that agent has the context to know where work
lives.

**What it buys.** The best model available, with the whole conversation, the fleet
directory, and the ability to run a sequence (find, open, start, hand off) instead of a
single keystroke. Clarifying questions come from one place with the most context.

**Latency:** a full agent turn, tens of seconds when the controller is idle. In a voice
conversation that is long enough that the front end must say "handed to the controller"
and move on, then report the result when it lands. **Cost:** an agent turn per request,
far more than a single routing call, though on a subscription plan it is plan usage rather
than API spend.

**Failure mode, and the reason it is not the whole answer.** A controller is a single
point of failure that is often not idle. It can be mid-turn on the last request, waiting
on its own permission prompt, compacting, or crashed. A request typed into a busy agent
queues behind its current work with no deadline; one typed into a wedged agent goes
nowhere, and the voice user hears nothing. A cached "idle" from the watcher is not
enough to hand off on: two requests can both see it before it refreshes, and an agent
that exited leaves a shell that would run the text. So admission is serialized (one
request holds the controller until a correlated completion or failure), and delivery
checks the controller's process is still the agent it was. A controller that is not
ready gets no hand-off.

The controller also sends to other panes, through the daemon's verbs, and those sends
need gating too, or fan-out moves one hop down. But (a)'s one-pane limit cannot apply
as is, since dispatching to several panes is the point: the hand-off to the controller
does not count as a destination, and a plan that touches more than one pane is shown
as one card listing its targets and what each receives, approved once; a deviation needs
a new card. As with
any agent, a controller that calls tmux directly is outside the gates; its charter
forbids that, which is a convention, not a boundary.

**Fit with the rule.** Good: the controller is a model making the meaning call, and the
daemon only delivers, gates and watches. The return path (how the controller's answer gets
back to the voice) is the open problem: the controller-routing design expects
conversation threads for it, which do not exist yet.

### (d) Hybrid: voice answers, the controller acts

The voice path keeps what it is good at: answering fleet questions from the pane list,
and the one confident send ("tell the review pane to add a test") to a named or active
agent pane, gated as in (a). Anything multi-step, ambiguous, involving more than one pane,
or creating or resuming panes goes to the controller, with an immediate spoken
acknowledgement.

This is the controller-routing design's fast path made concrete, and it pays (c)'s
latency and cost only on the requests that need its intelligence. When the controller is
busy or wedged, a request falls back to the direct path only if it would have qualified
for that path anyway (one named or active agent pane, a plain sentence); anything
ambiguous or multi-pane gets "the controller is busy" and a question instead, since
the direct path has no confident target for it. The cost is two
paths to understand and test, which is why the replay suite has to cover both before it
ships.

### (e) A Claude chat loop behind the voice

A variant worth naming: instead of OpenAI's managed backend, the voice front end's only
tool is a handoff to the daemon's own text-mode loop, which can already run Claude with
the same prompt, tools and approval cards. This puts a strong model on the whole
conversation at a few seconds per step, without a separate pane. It would replace the
managed delegation that GPT-Live is built around, so it is a larger change than it looks,
and it still cannot run long multi-step work. It is the fallback if the controller's
latency proves too slow for voice.

## What every send keeps

Whichever option routes, the send itself keeps the guarantees the existing designs
already ask for, because a send into a live agent cannot be undone:

- **Delivery rechecks the target.** The pane's process, agent and screen must still be
  the ones the decision was made on, for direct sends as well as carded ones, checked
  under the pane's send lock; a pane that exited to a shell, or moved on to a new
  question, refuses the send. A pane can still change in the instant between check and
  keystroke, so the result is observed afterwards, and one that cannot be confirmed is
  reported as unconfirmed, never replayed.
- **Nothing touches an unseen draft.** Typing into the input box (text or an image)
  needs the model's read that the box is empty, covered by an eval case, and a separate
  Enter submits only a draft that is fully on screen, unchanged, and what this request
  put there. When the box's state is unknown the send waits or is refused, because a card
  shows the payload, not a draft nobody has seen. Keys that answer a question are bound
  to that question; other keys (interrupt, scroll) to the pane's process and state.
- **Risk tiers still apply.** A plain sentence to one named pane is the fast path only if
  it asks for nothing destructive or outward-facing (a push, a delete), as the
  control-session design specifies; those go through confirmation on every path,
  fallbacks included.
- **Approval is for what was shown.** A card binds the concrete action, text and target
  it displayed; anything different, added, or riskier needs a fresh card.
- **No silent waits.** A hand-off has a deadline. Past it, the user hears that the outcome
  is unconfirmed, the request is not replayed, and the controller stays unavailable until
  it shows ready again.

## Tradeoffs at a glance

| | Latency added to a send | Cost | When it breaks | Model owns meaning? | Reuses |
|---|---|---|---|---|---|
| (a) Gates | none; a spoken yes for stale windows | none | refuses a wanted send; user names the pane | yes, gates are evidence only | note rows, shared prompt |
| (b) Verifier | a few seconds | small | API down: ask the user | splits meaning across two models | provider seam |
| (c) Controller | tens of seconds | an agent turn per request | busy or wedged controller: nothing happens | yes | coordinator pattern, control-session design |
| (d) Hybrid | none for answers; controller time for actions | agent turns for actions only | fast-path requests fall back to (a); the rest ask | yes | all of the above |
| (e) Claude loop | a few seconds per step | small to moderate | API down: no backend | yes | text mode's loop and cards |

## Recommendation

Ship (a) now: it addresses all four causes, adds no latency, and fits the meaning rule
without exceptions. Measure it with the conversation-replay suite, built from invented
conversations with the same shapes as these failures.

Then, in order:

1. **Turn the backend's knobs.** Rerun the replay suite with a larger backend model (a
   setting today) and at higher effort (once the adapter stops fixing it at low). It tells
   us how much of the remaining error is the model.
2. **The hybrid (d), behind a per-user setting, off by default.** The controller is the
   control session from the controller-routing design, with a narrow charter and the
   daemon's gates on its sends. The daemon hands off only to a controller it has
   reserved and verified, and says so aloud when it cannot.
3. **Everything through the controller (c)** only if the replay suite and real use show
   the gated direct path still sends to wrong panes after step 1.

(b) is parked: its value over (a)'s ask-the-user refusals is small, and it judges meaning with
less context than the model already holding the conversation. (e) is the alternative to
step 2 if a controller turn proves too slow for a voice conversation.

## Alternatives rejected

- **Code that decides targets** (keyword matching on titles, refusing sends by topic).
  It judges meaning with word matching, which is the model's job; text mode tried it
  and dropped it for that reason.
- **A mandatory controller for every user.** It makes the simple one-session setup pay
  for a second agent and its failure modes; casual users would get slower voice for
  nothing.
- **Dropping direct sends entirely.** The one confident send to the pane you are looking
  at is most of voice's value; routing it through a controller trades seconds of latency
  for no gain in correctness.

## Open questions

- How the controller's result reaches the voice session before conversation threads
  exist: a watcher event on the controller pane's next idle summary may be enough.
- Whether "idle for about an hour" is the right staleness line, or whether it should be
  the pane's last activity relative to the conversation's start.
- How the replay suite scores a hand-off to the controller, whose outcome is not a single
  send.
