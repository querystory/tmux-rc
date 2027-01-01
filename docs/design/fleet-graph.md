# Design: the Fleet graph

Status: **phase 1 implemented, with the observatory look** (`web/m/graph.js`, the
`worktree` field on `/api/state`).
The Files lens, Lineage, conflict links and replay are deferred (below).

## What it is

The fleet as a graph you can move around in. Every pane is a node, its running sub-agents
are satellites, and hubs group the panes by a lens:

- **Session**, the default: the tmux sessions, as every other surface already groups them.
- **Account**: the agent account each pane draws on. With one account this lens says
  nothing, so it is hidden until there are several.
- **Repo / dir**: the repository a pane works in, then the directory inside it.
- **Worktree**: the git checkout a pane sits in. A checkout with two agents busy in it is
  ringed in amber, since that is where two agents' edits collide.
- **Tool / model**: the agent, then the model it runs. Each agent's hub shows the agent's
  logo inside its status ring, the same image the session list uses, so the hub is
  recognised before its label is read. A model hub shows its vendor's mark only under a
  tool that runs any vendor's models (opencode, omp, Antigravity), the session list's
  model-badge rule. Under Claude, Codex or Gemini the mark would only repeat the parent
  hub, so the model hub keeps its dot.

You pan by dragging (one finger on a phone), zoom with the wheel or a pinch, and Fit puts
the whole graph back in view. Tapping a pane opens a popover with its state, model,
account, tokens when known, what it is doing now, how long it has been at it and where it
works, plus Open pane. Tapping a hub folds it into a single counted ring, and tapping it
again unfolds it.

Fit wears a crosshair rather than the four corners it first had: on a phone those corners
read as "fill the screen", and a tester pressed it expecting exactly that. That button now
exists beside it. Full screen pins the view over the page with CSS, inside the safe area;
Esc or the button leaves it, and it refits both ways. The toggle heads the control column in
the top-right corner and stays there in both states, its icon swapped, so the way out is
exactly where the way in was. A phone once opened the view full screen by default, with
that button closing the view; in use it lost the app's title bar and back button, and a
close button where the full-screen toggle belonged sent people hunting, so for a while it
opened inline with full screen one tap away. That in-between state earned nothing on a phone:
inline, the graph sat in a strip under the title bar too small to pan, and the first thing
everyone did was tap full screen. So a phone opened it full screen again, the toggle's place
taken by a close, and the filter in a strip of its own over the canvas, since full screen
covered the bar that held it. That left the graph the one view with an X in its control
column and a tall band holding only a funnel, where every other view has the same bar. Now a
phone has no full screen at all: the view sits under that bar (Back, the title, the filter
and its chips) and runs edge to edge below it, with no card border or gutter, so it gets
nearly all the room full screen gave without being the odd view out. Back is the way out,
as everywhere; a wider screen keeps the toggle. The Fullscreen API was passed over because an iPhone grants it to
video only, so it would add a code path that does nothing on the device that wanted this.

## The look

The first version read as a diagram: thin grey lines, small icon circles, plain labels. A
mock put five looks over the demo fleet, each one the real graph code with its renderer
swapped, so pan, pinch and the popover behaved as they would ship:

- **A, Observatory**: a fixed navy canvas, a glowing hub, curved edges carrying particle
  streams, a monospace HUD, in a warm palette (gold running, coral needs you).
- **B, Theme-aware**: the same craft on the app's own colours, in light and dark.
- **C, Observatory + Pulse**: A, plus a spark up the edges and an event feed on every state
  change.
- **D and E**: A and B with a detail layer (below).

**E shipped.** A made the prettier screenshot, but its gold-for-running contradicts the
rest of tmux-rc, where amber means *needs you*, and a navy slab inside a light app jars on a
phone in daylight. E keeps the state colours identical on every surface and works in both
themes. A briefly survived as a **dark canvas** toggle (a moon among the view's buttons), and
was removed: one stray tap left a navy slab on the Dashboard's card too, remembered per device,
in an app used light, which read as a theme bug rather than a choice. C's sparks and feed
were dropped: the most motion and code for the least information, and a pane's events
already have a home in its timeline.

The detail layer is what answers "show me more" without clutter: a node's size and the arc
round it are the context it has used, hot past 80%; a badge counts sub-agents, every one not
finished or idle, each satellite in its state's colour (the sidebar lists only the busy
ones, but a pane waiting on six background agents should show six); a needs-you
pane pulses and says how long it has waited; idle panes fade with age, so stale ones
recede; past fading, a pane idle longer than a pick (1, 3 or 7 days, or All; 3 days unless
changed, per device) is left out, card and view alike, with the hubs left empty. A fleet of a
hundred and fifty mostly idle panes otherwise draws a hairball that buries the few at work, so
the default hides, rather than waiting for the viewer to find a toggle; a pane running or
asking always shows, whatever its age, and the card's count says how many are left out. The
pick sits in the card's heading, where the hairball is seen, and in the view's filter menu,
not a new chip in an already crowded Group by row, where its other scoping already lives. Wide, the filter button sits atop the graph's own buttons, not beside the
sidebar's search, so full screen, which covers the sidebar, keeps it; a dashed ring marks the account once there are several; running edges carry the
current verb and its elapsed time; hubs sum their running, needs-you and cost; the HUD
counts sessions, running, needs you, sub-agents, tokens in flight, cost and the oldest
pane; and two callouts, Longest waiting and Most expensive, glide to the pane and open it.
More words arrive as you zoom in: the headline or the question, then model, context,
tokens, cost and account. The hub sparkline the mock invented was left out until a
per-session history query exists to feed it, rather than shipped as decoration.

Glow is pre-rendered sprites stamped onto the canvas, never canvas blur, and particles are
stateless (a position is a hash of the index and the time along the edge), so nothing is
allocated per frame. Past about 7 ms a draw, the renderer sheds particles down to a
quarter, and wins them back under 3.5 ms; a phone under a 4x CPU throttle settles there at
about 6 ms a frame.

## Delegated work is work

A pane can sit idle at its own prompt while the background agents it started do the work.
The first version drew that pane as idle and its sub-agents as specks. On a phone, a
session with two agents busy read as "2 idle" and the HUD said nothing was running while
hundreds of thousands of tokens were in flight. Now a pane whose sub-agents are at work
counts as waiting, which is what it is doing: it is coloured, ringed and counted that way
everywhere in the graph. A working sub-agent is drawn as a small pane of its own, about six
tenths of its parent's size, glowing in its state's colour, with its job and elapsed time
beside it where there is room. Finished or idle ones stay small. The parent's own words move
out past its satellites rather than covering them.

For the HUD, we chose counting the parent pane as running over bringing back a separate
sub-agents count. "Running" is the question people actually ask the HUD ("is anything
happening?"), and a pane that is waiting on its agents answers yes. The phone's row of
counts also has no room for a sixth figure. The exact sub-agent number stays in each hub's
sum, on the badge and in the popover, which is where the detail is wanted.

## Words that give way

On a phone at fit zoom there is room for perhaps a dozen labels, and labels at the screen
edge were being cut off. Rather than hide names by zoom level alone, every label is queued
with a rank and drawn after the marks, most wanted first: the selected pane and panes that
need you (always), hub names, hub sums, working panes, then the rest. A label that would
land on one already drawn, or under the HUD or its controls, is dropped; a pane's label
that runs out of room on its side flips to the other side of the node; one near an edge slides inward
while its node is on screen, and one wider than the screen is cut. A hub whose full sum has
no room says only its most urgent part ("2 need you"). The result is that the fitted phone
view names every pane that needs you and most of the working ones, and nothing overlaps or
falls off the edge, without a layout solver: a greedy pass over a handful of rectangles is
cheap enough to run every frame.

The layout also takes the shape of its room. The ring of panes is an ellipse stretched to
the space Fit frames it in, so a tall phone screen fills top to bottom instead of leaving a
band empty above and below a circle sized to its width.

## Why it is a drill-in, not the dashboard

The prototype weighed a graph as the dashboard's main picture and rejected it. At card size
the graph mostly repeats the session cards and the list: you can see that a session is busy,
but not which pane needs you, and nothing in it can be read without zooming. What the graph
adds is regrouping. The same panes can be viewed by repository, checkout, account or model,
and no list can show that.

So the Dashboard gets a compact card (the Session lens with no pane labels, still live), and
the card opens the full view, as Running by hour already does. On a phone, ☰
lists it beside the Dashboard. A view of its own also gives the graph the whole screen,
which pan and pinch need, and keeps the dashboard's scroll free of a canvas that would
capture it.

## Why a hand-drawn canvas

The app already ships ECharts, whose graph series has pan, zoom and touch built in. It would
fight the one thing the graph is for, though: switching lens glides every node from its old
place to its new one, and folding a hub collapses its subtree into it. Those transitions
need each node to keep its identity across layouts, and that is easy to own in a small
canvas and awkward to bend a chart library into. A canvas is invisible to the keyboard and
to screen readers, so every node is mirrored as an offscreen button: focusing one selects it
on the canvas, and Enter does what a tap does. The cost is code with no JS test harness
behind it, so the interactions are checked in Playwright against the demo fleet (mouse,
wheel, CDP touch pinch and pan, tap, fold, lens) and by hand on a phone.

## Live without jank

The graph updates from the same `/api/state` poll as the rest of the app. A poll that
changes nothing structural (the same panes, groups and satellites) only recolours the
nodes. Nothing moves and the view keeps its pan and zoom. When a pane or sub-agent appears
or leaves, the existing nodes glide to their new slots and the new ones ease in from their
hub, again without re-framing the view. Only a lens change re-fits. Particles flow only along
edges that lead to work in flight. They stop under prefers-reduced-motion, and frames stop
altogether while the canvas is off screen.

## Where Repo and Worktree come from

The daemon scans every worktree of every repository a pane sits in, on its own cadence and
off the request path (the scan outlived Open loops, the card it was built for). The state
endpoint joins each pane's cwd to that scan
(the innermost worktree holding it) and adds the repository name, worktree path and branch.
That adds no git process per poll. The tradeoff is
freshness. A pane that moves into a repository the scan has not seen yet sits under "no
repository" until the next scan, at most a quarter of an hour later. Running a separate git
lookup per pane on every poll was rejected: it would put subprocesses on the hot path for a
view that is opened now and then.

## Live and History, radial or sessions

The card and the view switch between two modes. Live is the panes open now; History is your
agent sessions of the last days. Either can be drawn as the radial above or as the sessions
picture: you and your agents in boxes on top, a circle per session packed with its group's
(a branch's headless runs share one, below).
Live starts as the radial and
History as the picture, because each reads best that way at its usual size, but the range
menu's "Draw as" group switches either. The style lives in that menu, not a row of its own,
so the card's title, the switch, the menu and Details share one line on a phone (a card
narrower than 300px wraps them, in order).

Radial History draws only the sessions you typed into, as idle panes faded by age. A week is
hundreds of sessions, nine in ten an agent's, and a radial of a thousand reads as a smudge; the
sessions picture is where the agents' sessions are. A timeline (a lane per repository, time
along the bottom) was mocked and rejected: a busy repository's lane turns into a solid bar
within a week.

The sessions picture groups its circles by repository, worktree or tool. Its top row breaks the
sessions down by who started them, their account and their tool, ticked in any combination: Who
and Tool together give a box per pair, "You · Claude", "Agents · Codex". An account is named by
its config folder, not its sign-in, so it shows only what the folder's name says (an address in
it is cut off). Boxes are as wide as their share. As many fit as hold a name at the width, about
five on a phone and six at most anywhere; past that the smallest fold into one Other box. The app's account and
agent filters scope History as they scope the panes: each session carries the config dir it was
written in, which is what an account is in the app.

History reads the agent-history index and local git only: no network, no GitHub and no model
call, so it works without `gh` and costs nothing. A circle's size is its transcript's bytes on
a log scale: mostly tool output, so a fair stand-in for work that needs no token counts some
harnesses do not keep. Solid circles are sessions a person typed into; pale ones an agent
started (a subagent, Claude's `-p`, Codex's `exec`, a run in a temp folder). Headless runs and
their subagents fold into one circle per branch, tool and account: a review loop is dozens of
passes that would bury everything else, as a CI chart folds one job's runs. Grey lines join
sessions that share a PR, a branch other than trunk, or a parent; a key shared by more than
twelve links each only to the biggest, or the picture becomes a hairball.

History opens on a day, not a week: a week of a busy machine is a thousand circles and
seconds of reading, and a day is what one glance wants. A quiet day would draw nearly empty, so
the day reaches back to the 30th latest session you typed into and says from when; the longer
ranges stay exact. The app keeps each range's last answer on the device and draws it at once,
saying how old it is while it refreshes, and the server brings the index up to date in the
background rather than making the first opener wait the minute that takes.

The server sends the sessions and their links (`/api/history-graph`), and the app lays them
out at the width it has, so the same data draws at card width and full screen, which a fixed
SVG from the server could not do. An earlier `tmux-rc history-graph` command drew that fixed
SVG for posting; it was dropped once the app drew the same picture, rather than keep two
renderers in step. Circles shrink together until their area fits the space, so
one repository of hundreds cannot push the rest off the card, and titles are placed in screen
space where they cover no circle and no other title, or wait for a closer zoom.

## Deferred

- **Files lens.** This lens would show panes and the files they touched, with two writers
  of one file marked. It needs new collection: the changed paths from the worktree scan's
  `git status` (today only their count is kept), and edits attributed from each agent's
  transcript, for two agents in one checkout.
- **Conflict links.** These are red links between panes that write the same file. They build
  on the same collection, and the warnings belong on the cards and rows first, where they
  are seen without opening a graph.
- **Lineage.** This lens would show a conversation's history: resumed, copied to another
  account, forked or restored. It needs a parent link per session, which is not recorded yet.
- **Replay.** This would be a scrubber that recolours the graph from history. History keeps
  states but not titles, tools or files, so a replayed popover would mostly say "not
  recorded". A scrubber on the Activity chart answers "what was running then" more cheaply.
