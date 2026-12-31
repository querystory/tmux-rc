---
weight: 4
title: "Draw your fleet"
---

# Draw your fleet: one picture of a week of agent sessions

`tmux-rc history-graph` draws the last seven days of your agent sessions (`--days` for
more) as an SVG, and a PNG when `rsvg-convert` is installed. It is the chart format going
around for showing how one person runs many agents: you and your agents in boxes at the
top, every session a circle below, and lines for who started what.

![An invented week: 283 sessions in four repositories, the 70 the person typed into solid, the busiest of them ringed and titled, the rest pale, joined by green lines to "Me", slate lines to "My agents" and grey lines between sessions that share a pull request or branch](img/history-graph-example.png)

*An invented week, drawn from the test fixture.*

## What it reads

The [agent-history](https://github.com/querystory/tmux-rc/blob/main/agent-history/README.md) index, which already covers Claude Code,
Codex, Antigravity, Freehand, omp and opencode, and local git. There is no network call, no
GitHub call and no model call, so it works without `gh` and costs nothing. If the
agent-history binary is installed, the command refreshes the index first, since Codex
sessions only reach it that way.

## How a session becomes a circle

- **Colour is the repository**, with worktrees folded into the repository they belong to.
  The nine busiest get a colour; the rest share Other.
- **Size is the transcript's bytes**, on a log scale. Most of that is tool output, so it is
  a fair stand-in for how much work a session did, and it needs no token counts that some
  harnesses do not keep. A resumed Codex thread counts only its latest file: finding the
  earlier ones costs a directory search per thread, close to a minute for a busy week.
- **Solid circles are sessions you typed into**, pale ones were started by an agent: a
  subagent, a session with no message a person typed (Claude's `-p`, Codex's `exec`), a
  run Freehand marks headless, or a session in a system temp folder. Nothing on disk says
  who started an Antigravity run, and batch runs land in fresh temp folders where a person
  seldom works.
- **Headless runs and their subagents fold into one circle per branch** (else per PR, else
  one per repository). A review loop is dozens of passes on one branch; drawn separately
  they bury everything else, as CI charts fold the runs of one job.
- **Grey lines join sessions that share a pull request, a branch, or a parent.** `main`,
  `master` and `HEAD` join nothing: nearly every session has one. A key
  shared by more than twelve sessions links each only to the biggest, or the picture
  becomes a hairball.

The layout packs each repository's circles along a spiral, linked sessions next to each
other, rather than running a force simulation. That keeps it to the standard library, with
no numpy, and the same history always draws the same picture.

## Posting it: `--censor`

Session titles and repository names say what you work on, and titles often name customers.
`--censor` drops every title and renames every repository Project A, B, and so on.
`--censor names.json` takes a JSON object of repository to the name to show, so you can
group private repositories into areas ("Product", "Infra") and keep an open-source one's
real name by mapping it to itself. Branch names and people's names are not drawn as
fields of their own, but without `--censor` a session title can contain either, and
`--censor` shows whatever names your map gives.
