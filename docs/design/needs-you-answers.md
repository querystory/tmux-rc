# Needs-you answers: raised buttons on a white card

Status: implemented.

## Problem

A question used to fill its card with a yellow band, and its answers were round pills of
the same weight as the Reply and Snooze pills beside them. The band shouted on every screen
that had a question, the pills did not read as the one thing to tap, and the actions that
do not answer anything (Snooze, Reply) looked exactly like the answers that do. The same
amber tint coloured every Needs-you row in the list and the sidebar, so a fleet with three
questions was mostly yellow.

## Decision

The question is a white panel on the page. Orange stays only where a small label or dot
says "needs you"; the card itself carries no tint, and neither do the list rows and
sidebar cards.

Every answer is a raised white button of equal weight: a firm border, a bold label, a soft
shadow, and a pressed look when tapped. Short answers stretch across one row as chips; if
any answer runs past about 22 characters (or there are more than four), the whole set
turns into stacked tiles with an arrow, because a half-chip, half-tile set reads as two
different kinds of thing. Each answer carries a small grey number: on a numbered menu it is
the answer's row, so "the second one" on the phone is the second one in the terminal; on
other questions it is the order the answers came in. A reply the agent merely offered in its
last message has no number. When
chips wrap to a second row and dropping the numbers would fit them back on one, the
numbers go: one row beats the numbers there. When dropping them would not help, they stay.

Things that are not answers are quiet text: Snooze, Reply, Change, Wake, and Copy beside a
command's Send it. Only what
sends something gets a button's shape, so the eye lands on the answers.

A permission prompt shows the rows the pane read off the agent's prompt (the command, its
folder and arguments, as far as the capture holds them) under the question instead of
folding them behind "Details": what a Yes approves should be on screen when the thumb is
over Yes, not a tap away. A question that points at a page leads with that
page's row, with its thumbnail when the session made it, in a neutral frame that reads
"open this" rather than as another answer. A free-text question says where the answer
goes ("Type your answer in the message box below") instead of looking unfinished. The
PR rows a merge question names are not repeated inside the card: they sit right below
under Pull requests, first and all of them, with their line counts. The list's Needs-you
card still shows them above its answers: it has no Pull requests section to send them to.

## Alternatives rejected

- **A: scratch-page buttons**, stacked full width with the first answer filled dark. The
  first answer is only the agent's order, and for a permission prompt it is "Yes": the
  dark button made the risky answer the loud one.
- **B: numbered grey tiles for every ask.** Consistent, and good for long menus, but a
  Yes or No grew to a 250px card against 186px, and the borderless grey tiles read as soft
  blocks rather than buttons.
- **C: chips, tiles when long**, with a thin grey outline and regular weight. The lightest
  card, but Yes and No looked like labels, not things to tap. D is C's layout with
  buttons that look pressable; it costs a few pixels of height.

The cost D keeps from C: the same kind of ask can look different depending on how long
the agent's labels are. A fixed style for all asks would trade that for either B's height
on short asks or chips that wrap badly on long ones.
