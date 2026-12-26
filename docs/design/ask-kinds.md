# Design: what kind of ask, and the agent's pick

Status: **implemented** (card and push log); the matching rule for agents is a separate step.

## The problem

Read by hand, about a quarter of the questions agents ended their turns with were things the
agent could have decided alone: a local, reversible step inside work already approved, or one
a standing rule already settles. Fewer than one in ten named the answer the agent would choose,
and an ask with no answer named tends to come back reworded for hours.

## What the card shows

The pane read reports two more things about a typed question:

- **Its kind**, one of seven words: what answering needs from the user. Six are decisions only
  the user can make (merging, their hands, reaching other people, a step that can't be undone,
  a fact only they know, taste or a standing rule); everything else is "other". The card shows
  it as a small grey word above the question ("Could decide" for other). Grey, not orange: the
  card already reads as Needs you, and the word only informs.
- **Its pick**: the answer the agent's own message recommends, written as one of the card's
  answers exactly. That answer is the card's black button. A message that leans neither way
  has no pick. Where the reply buttons are written by their own call (a yes/no ask), that
  call is told the recommendation and names the button that gives it, in the same call.

An ask of kind "other" also gets **Your call**, which tells the agent to take its pick and list
it under "Decided without asking", in the PR description if there is one. It handles agents that ask out of
habit, whatever rules they run with.

Each Needs-you push logs its kind, so asks per kind can be counted before and after agents get
a rule that lists the six. The log counts deliveries: a silent refresh is marked, while a
reminder after a snooze counts again, so both weeks are counted the same way.

## Why these choices

- **Six kinds, not a longer taxonomy.** The list is the set of decisions an agent must not make
  alone, so it stays short enough to check against and to read on a card. Anything else is one
  bucket, because what matters about it is only that the agent could have chosen.
- **Prose plus a measure, not a gate.** Agents run with nothing of ours installed, so a rule for
  them is text they may skip. The label never hides a card or skips a push: a wrong label costs
  a misleading grey word, and an ask wrongly called "other" also offers Your call, which the user
  can leave alone, while a wrong gate would hide an ask the user needed. The log
  measures whether the rule took; Your call handles the habit directly.
- **In the existing pane read.** Two small fields in the read that already finds the question,
  rather than a second model call per ask. Code only checks them: the kind must be one of the
  seven, and the pick must be one of the answers the card already shows. A pick that only
  quoted the screen ("Merge" beside "Yes, merge it", "A" beside "Build A") became a button
  of its own, a third answer the agent never offered.
- **An agent's typed questions only.** A numbered menu answers with a digit, a tool's permission
  prompt is the tool's, not the agent's choice to ask, and a shell's program reads its own input,
  so none gets a kind or a pick. Nor is a `! command` a pick: it is sent through its own offer.

## What it does not settle

Some steps sit on a boundary: opening a draft PR is local work to one reader and posting to
another, and the model may call it either. The eval pins one clear case of each common kind;
the counts by kind are what show whether the boundary needs moving.
