# Lists that change on their own

Status: implemented in `web/m/live-lists.js`.

## Why

A pane that starts asking puts a card at the top of Needs you, and everything under it jumps down
by the card's height between two frames. Nothing shows what moved, and a finger already on its way
to an answer lands on whatever took its place, which can be another agent's answer.

## What it does

- What moved slides from where it was; a pane that goes from a row to a card, or from one group to
  another, is still one thing moving. Of two that change places, the one going further passes over.
- What is new slides in from the side, once the room for it has opened.
- For 450 ms after a change, a tap is taken only if its target was already under that point. That
  outlasts the slide, because a tap in flight was aimed at the list as it had been. The tap is
  dropped, not redirected: a second tap costs a moment, and a wrong answer to an agent can't be
  taken back. What did not move takes every tap, however often the rest changes, and a scroll is
  not a move. New actions on empty space are in nobody's way.
- A list just opened shifts a few times in its first second as rows arrive, and a hold after each
  would swallow the reader's first tap. For its first three seconds only a tap within 250 ms of a
  shift, sooner than anyone reacts to one, is dropped, and only where another action had been.
- A press counts only for the action it began on, so one that slides under a resting finger is not
  tapped when the finger lifts.
- An answer is to its question: a tap meant for one never answers the next, though that offers the
  same words in the same place.
- A tap that was taken ends the hold, and so does a search or a sort: what moves next is the reader's.
- Keyboard and screen reader clicks are not held: they go to the focused control wherever it is.

With reduced motion nothing travels. New items, and those that passed over another, get an outline that
fades (not what they pushed along, or the whole list would flash), and the hold is the same, since a list that jumps is where it matters most.

## Where

The sidebar (and its rail), the phone's Sessions and Needs you with the rows above them, a pane's
overview, the PR view, and the dashboard's session cards. Only paints nobody asked for are shown
this way: a filter, a search, a fold or another page is a new list, not a change to this one, and
the first list to load is not news. What a tapped answer itself moves, as its card turns to Sending, does
slide, and is held like any other change.

## Alternatives

- **View Transitions**: the browser animates a picture of the page and takes no input meanwhile,
  so every change in the list would interrupt typing and scrolling elsewhere.
- **Holding a change back until the pointer leaves**: a phone has no resting pointer, and a list
  that is quietly out of date is worse than one that moves.
- **Pinning new cards at the end**: it keeps things still, but the newest question is the one to see.

## Cost

Each live paint measures the lists before and after, so this must stay small beside the paint. In a
group of more than 30, rows over a screen away are not measured, only known to be above or below, and
slide in from that edge; only what is on screen has its actions measured, since nothing else can be tapped. The rows
are read from their boxes, as searching the whole page for them cost more than measuring them did.
