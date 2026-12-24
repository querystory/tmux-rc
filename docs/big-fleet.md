---
weight: 3
title: "Running a big fleet"
---

# Running a big fleet

Three agents need watching. Thirty need managing: they spend a week's plan by Thursday,
they pile up until the machine swaps, and a reboot takes all of them at once. This page is
about the screens you reach for once that is your problem. They need no setup beyond what
[Get started](getting-started.md) and [Configure your agents](agent-setup.md) cover, with
one exception: resuming a stopped session, and restoring after a reboot, need the
`agent-history` helper, which `make install-units` builds
([Run it as a service](https://github.com/querystory/tmux-rc#run-it-as-a-service)). They
do need the model that reads each pane: with `TMUXRC_NO_LLM=1` no pane is classified, so
nothing reaches Blocked or the Idle list.

<p align="center">
  <img src="../docs/img/website-usage-phone.png" alt="Plan usage on the phone, last 7 days: a 5-hour chart with the Claude plan at 15% and Antigravity's two pools, its Gemini line solid at 100% and its Claude & GPT pool dotted under it, red triangles along the top where past windows hit the limit, and a Weekly chart with the Claude plan at 89%, its Fable quota dotted in the same colour at 52%, and Codex at 40% with a forecast in red, full Fri 3:36a, beside its reset time" width="280">
  <img src="../docs/img/website-stale-phone.png" alt="Old sessions on the phone: Idle and Stopped tabs under a search box, a banner reading 3 look done, nothing left to do in them, with a Select them button, then a row per session with its folder, days idle, memory held, where it ended and a Done, Unclear or Loose end chip with the reason, such as Done: Records removed; PR merged" width="280">
</p>

<p align="center"><em>The real UI over an invented fleet (<code>make screenshots</code>).</em></p>

## Plan usage: which plan has room

It is Sunday, your weekly limit reads 69%, and you are about to start a sweep across ten
panes. Will it finish, and if not, which other agent's plan has room for it?

**Usage**, in the phone's tab bar, opens **Plan usage**, which puts every plan on one screen,
one meter per agent vendor: Claude, Codex, Antigravity (as two pools, "Gemini" and
"Claude & GPT") and Gemini CLI. The same meters ride along as a strip above the session list, so the answer is
in view while you work.

- **One chart per kind of limit**: 5-hour, Weekly, and Daily for Gemini CLI. Every plan is
  a line on it, because the comparison you make is across plans on the same limit. A
  separate quota within a plan (Claude's weekly Fable limit, Antigravity's Gemini and
  Claude & GPT pools) is another line in its account's colour, each quota with its own
  pattern (solid, dotted, dashed), and its row names it: "Work · Fable".
- **Tap a row** to pick its quota out of a busy chart; tap again to let go.
- **Each plan's row** gives the percent used, the time to its reset, and, when the
  current pace would fill the window before then, a forecast in red: "full Fri 3:36a".
- **The line is the history.** Each window climbs and drops to zero at its reset. A red
  triangle marks every time a window hit its limit, and a hollow one where the current
  window will at this pace. 1d, 7d, 30d and All set how far back you look.

What to do with it: when a forecast lands before the reset, pause the sweep, let a pane
idle, or [move the work](#when-a-plan-runs-out) to the agent whose line is lowest.

### What the meters can and cannot know

No vendor documents a way to read these limits, so each meter comes from the best source
there is, and says so when it has nothing:

- **Codex** is read from Codex's own session logs: exactly what Codex was told, but only
  as of its last turn.
- **Claude** comes from the endpoint Claude Code's own usage screen uses, asked every five
  minutes. A failed read keeps the last number, marked "as of 6m ago", for fifteen
  minutes and then reads "unavailable" rather than show a stale figure. On macOS, where
  the login sits in the Keychain, it always reads unavailable.
- **Antigravity and Gemini CLI** come from the quota calls those tools make themselves.
  The login is read from the desktop keyring, or Gemini CLI's own credentials file; a pane on gcloud
  ADC bills a cloud project and has no plan window to show.
- **The forecast is a pace, not a prediction.** It is a straight line through this
  window's readings, so it answers "at this rate" and is slow to notice a sudden burst.
- **A meter that cannot be read says "unavailable", never 0%.** All of these sources are
  undocumented and can change shape or disappear.

The details per tool are in [Configure your agents](agent-setup.md#plan-usage-for-antigravity-agy-and-gemini-cli),
and the reasoning in the [plan usage design note](design/plan-usage.md) ("Sources, and why
each").

## When a plan runs out

An agent hits its limit mid-task. Its pane leaves Working for a group of its own, **Quota
blocked**, labelled with the reset time the agent printed ("resets 4:10pm"). It is not
under Needs you, because there is nothing for you to answer: you can wait for the reset,
or carry the work elsewhere.

To carry it, open the pane's "…" menu: **Move to another agent…** takes a Claude Code
conversation to Codex, or a Codex one to Claude Code, in a new window beside the old one.
The item shows only when the other agent is signed in on this machine. Your messages and
the replies go over word for word, and each tool call and its output as a text note cut
to 4,000 characters, so the other vendor sees those too. Images become a placeholder, and
the model's private reasoning is not copied. On its way to Claude Code, a very long Codex
conversation also loses middle turns, and a very long single turn its end.

The new agent starts by checking where things stand. It gets a short note with the git
branch, the first lines of `git status` (a new folder is one line), recent tool calls that
may have been cut off, and the path of the full transcript. It can search that for what
did not carry over, the full tool output and any saved reasoning included, and what it
reads there goes to its vendor too. The note asks it to tell you what is done and what is
left, then wait for you. That is one turn on the account it moved to.

The move is a copy. The old pane keeps running until you exit it, and the original
conversation stays readable where it was. What a move copies:
[the design note](design/agent-accounts.md#moving-a-session-to-another-agent).

A full account usually strands more than one session. Once a plan's meter beside the
session list reaches 90%, it has a **Move…** button: tick the account's sessions, pick
where they go, and watch them move one at a time. Each moved session then has its own
**Exit the old pane** button. A session that can't move says why on its row and the rest
carry on.

No button? The account has no sessions open on this machine (one being closed does not
count), the meters are hidden (the sidebar is collapsed, or **Settings → Plan usage** is
Off), or the agent has no second signed-in account here. It needs one because only a move
between accounts keeps the whole transcript. To add a Claude or Codex one, open
**Settings → Manage accounts…** and tap **Add account**; it opens the agent's own sign-in.
An Antigravity one is signed in from a terminal, as
[Configure your agents](agent-setup.md#antigravity-agy-accounts-and-gcloud-adc) describes.
Claude Code and Codex also offer each other, if the other is signed in; Antigravity sessions
move only to another Antigravity account. Nothing else needs setting up: moving uses no
GitHub, no `gh` and no git repository.

## Old sessions: get the memory back

Nothing ever closes an agent. Each open Claude Code session holds a few hundred megabytes
whether or not anyone has typed into it this month, and one day the dashboard says
**Memory is tight**. You have forty idle sessions and no idea which ones still matter.

**Old sessions** opens from that warning, or from the row that heads the session list once
some sessions have sat for a week. It has two tabs under one search box.

**Idle** lists the sessions with no work, sub-agents, input or messages for days. Each row
has the folder, how long it has been idle, the memory it holds, one line on where it
ended, and, once the model has read it, a verdict with its reason:

- **Done**: nothing is left in it ("PR merged").
- **Loose end**: it stopped on something unanswered ("Offered a fix; no reply").
- **Unclear**: the last turns do not settle it.

Done rows come first, under a banner such as "6 look done · Select them". Tick what you
want gone and tap **Stop and keep resumable**. The agent exits and its memory comes back;
the pane stays where it was, at a shell prompt.

**Stopped** lists what you stopped. Tap a row to read where it ended and its last few
turns, then **Resume** it in the folder it ran in, or **Forget** it
(the conversation stays on disk either way).

What to keep in mind:

- **The verdict is a cheap model's reading of the last few turns and the state of the
  session's pull requests.** It can be wrong. It orders the rows and offers the Done ones
  to select; it never stops or hides anything. Tap a row to read it yourself before you decide.
- **Pull request states are facts** from GitHub, not a model's guess. Until GitHub gives
  one, an Idle row says so and has no verdict, and a session stopped meanwhile keeps none.
  On a machine without `gh` that is every session with pull requests
  ([set it up](getting-started.md#github-cli-optional)).
- **A row without a verdict yet** can still be read and stopped by hand.
- **Nothing is stopped automatically,** however long it has been idle.
- **Only Claude Code sessions are listed** today.

Why it works this way: [stale sessions](design/stale-sessions.md) and
[verdicts](design/stale-verdicts.md).

## More for a big fleet

- **A fleet graph you can read.** With a hundred panes the graph is a hairball, so it
  leaves out panes idle for more than three days (pick 1, 3 or 7 days, or All). A pane
  that is running or asking always shows, and the card says how many are left out.
  [Design note](design/fleet-graph.md).
- **Reboot without losing the fleet.** tmux-rc records the layout and which conversation
  each pane holds, and after a reboot offers it back: you tick what returns, and each
  Claude Code, Codex or omp agent whose conversation was recorded before the reboot,
  and is still on disk, resumes into it. Anything else comes back as a shell in its folder.
  [What comes back](https://github.com/querystory/tmux-rc#reboot-without-losing-your-fleet),
  and [the design](design/reboot-restore.md).
- **A digest of what got done.** With [Scratch](scratch.md) set up and [`gh` signed in](getting-started.md#github-cli-optional), `make install-digest`
  adds a daily and a weekly page there, and a card on the dashboard, that sort the
  fleet's changes by theme of work and say what needs you. [Design note](design/digest.md).
- **Reading panes without a process each.** While a terminal of yours is attached to tmux
  on its current session (the one you used last), tmux-rc reads panes through one tmux
  client sitting read-only beside it instead of starting a `tmux` process for every look,
  which on a few hundred panes is most of its load. It leaves when your terminal does, and
  stays away while `exit-unattached` or `destroy-unattached` is on, since it must never keep
  a server or session alive. tmux lists it among the session's clients; if
  that gets in your way, `TMUXRC_TMUX_CONTROL=0` in `.env` goes back to a process per read.
  [Design note](design/overview.md#why-polling-rejected-tmux-control-mode-for-the-poc).
