---
title: "Dive mode"
---

# Dive mode: voice that uses the app itself

Live mode answers through tools written for it: one to read a pane, one to type in it, one for
scratch pages. Every feature of the app needs its own tool before voice knows of it, so most of
what went wrong in Live was the same bug: it could not see something the user was looking at.

A Dive has no such tools. The daemon opens tmux-rc's desktop app in a headless browser of its
own, the voice model watches it as live video, and a backend model works it with a mouse and
keyboard. Whatever the app can show or do, a Dive can, with nothing to wire up. The user watches
the same picture on their phone, and can put a finger on it at any time.

## Who does what

- **The browser** runs on the daemon's machine, in a throwaway profile, from the moment a Dive
  starts until it ends. It dies with the daemon.
- **The voice model** (GPT-Live) hears the user and sees the video. It answers at once what the
  screen already shows, and hands over anything that needs doing or finding.
- **The backend model** (GPT-6 Luna) is its hands. Live mode already has one, GPT-5.6 Luna, with
  written tools; a Dive's has one tool, `ui`: click, type, scroll, press a key, go back. It gets
  pictures of the screen, and an outline of it: each control with its name and a reference.
- **The phone** sends the microphone, plays the reply, and shows the picture zoomed in on
  wherever Dive is acting, since a whole desktop is unreadable at a phone's width.

Video needs WebRTC, and the daemon speaks WebSocket. The browser is already there, so a blank
page in it holds the call. The phone keeps the one connection it has always had to the daemon,
which works through a tunnel and on an iPhone, and the API key never leaves the daemon.

## Seeing instead of checking

Live mode guards its sends: the words must be the user's own, and one window a request. Those rules exist because the model could not see where it was typing, and they
refuse good requests along with bad ones. A Dive opens the agent first, so the target is on
screen, and then passes on what the user said.

The model never writes those words. Told to quote word for word, it still tidied, reordered and
dropped lines, and then said it had sent all of it, even when asked for the exact text. So it only
names the line where the request starts, and tmux-rc pastes the call's own captions from there to
the newest. It does not name the end, as it then left out a limit that came last. Too much goes
rather than too little, so a remark made to Dive on the way goes too. Words in quotes are as good as the captions, mishearings included.

Beside the quotes stands what the words point at, only as names tmux-rc has for its agents and
their pull requests: given room for a sentence, the model wrote orders there the user never gave
("do not merge"). A message the model worded itself is refused; a shell and an agent's own
/commands take one, with the user's Allow. The phone lists each message as it went. All this is in
one place that Live mode can use too.

The user talks to Dive, not to the agents. "Can you look into" and "summarize" are Dive's to answer.
For work only an agent can do, with none named, it asks which one to tell. The prompt alone did not
hold: a wish still went to whichever agent seemed to fit. So a message goes without a tap only when
the step quotes the user's words that pick that agent, and they said its name since the last
message: all of it, or two words of it in a row. The quote alone is no proof, as for a guess the
model quotes the words it guessed from. If they did not, nothing is typed and the model is told to
ask, and only what the user says after the voice asked by that name counts as their yes. A question
that tmux-rc did not call for proves nothing, so then a card asks. A title that states the very
subject can still be matched by a wish about it, which leaves that one case to the model.

"What's going on?" is not answered by the lists, which hold names and counts. The model has to open
the agents and read them. It did open several in one call, but only the last screen came back, and
it made up a summary from the lists. So a call now returns a picture of each page it opened, as far
as they fit: a note takes the place of the oldest, and such a page is opened again by itself. A
scratch page reads as if written today, so its outline says when it last changed, and the prompt
gives today's date.

The model reads the screen, so the text must be large enough to read, and the window large enough
that a list shows more than its first rows. The window is 1440 by 1300, drawn at 1.25 times its
size. That is the largest that still read right: at 1600 by 1200 and 1.1 times, and at 1920 by
1200 and normal size, the voice misread numbers and made up what the sidebar said. At 1120 by 700
it read as well, but with a search typed the one match lay below the edge.

The provider hands the call's video to the backend only as a request starts, so by itself the
backend would never see what its own steps opened: asked for the last line on an agent's screen, it
gave a heading from the list. So each call of its tool ends with a picture of the screen it left.

Those pictures go inside the call's own result. The provider holds 128 messages and 4 MB of ours in
a session, and its docs name neither limit. Measured, a message counts for good and nothing takes
it back, while a result counts only until the reply that reads it. As messages, 17 pictures ended a
call. All the results one reply reads share 2.5 MB, about four or five pictures. What is left to run out is typed turns with their images: one that would not fit is refused
on the phone, and the call goes on.

For smaller print than the app's own, as in a chart on a scratch page, the backend can ask for a
sharp close-up of one area. In tests on an invented table it read right where each whole-page size
misread some, for a tenth of a second and half as many picture tokens again. Only the backend gets
it. Pointing the voice's own video at an area made the voice answer by itself, at once and with
wrong numbers, where it would have asked the backend.

The outline is why a click lands where it was meant to. Each control has a number, never given
twice in a call, and a step gives the number and the name. The number is resolved again at the
moment of the click. If that control is gone, or is now called something else, the only one on
the page with the step's name is meant; with none, or two, the step is refused, and the refusal
carries the screen as it is, to choose from.

The name matters most late in a call. The backend is given every step it ever took and none can
be taken back, so it copies old ones: in a long call, half of its steps named a control that had
since been redrawn or was not listed. The outline knows nothing of
any feature: it lists what is on the page, the inside of a scratch page included.

## What needs a tap

The browser reaches the daemon through a listener of its own, and a request is a Dive's because
it arrived there. A mark in a header fails the wrong way: a request that lost it would pass as
the user's own.

One function decides each request:

- **Runs:** reading. A download, above all the export, is refused, as Dive's browser has nowhere to
  put it. The user gets it in their own app.
- **Runs:** a message in exactly the words Dive has just typed, sent once from that box to the agent open on
  screen. The user asked for it aloud, sees who gets it, and has it in the conversation once it
  is sent. A message from a button, as Merge, an offer or a canned reply sends it, is held, and
  so is one from a scratch page, which does not show the agent.
- **Only seems to run:** what would change the user's own view of a real pane (its size, its
  focus, its scroll), or speak for a real device, such as push alerts.
- **Does not run:** a step's action on another agent than the one whose page is open. A list
  beside that page holds other agents' answers, two agents often ask alike, and a tired user
  allows what looks right. The model is told to open that agent first. The user's own tap there
  asks like any other.
- **Does not run until asked for again:** the very request that was already made, or that the user
  cancelled. GPT-Live splits one spoken order over several handoffs and repeats old speech at the
  end of new, and each time the model acted on it anew, even after a Cancel. A repeat therefore has to quote the user's words from after the first one ended that ask
  for it. That there are such words, and that they are the user's, is checked here; whether they
  ask for it is the model's to judge. For the same reason its prompt ends on what was said and
  done, in order. A message put in other words is another request, which only the prompt covers.
- **Waits for the user to finish:** anything a step sends or changes. The voice hands an order over
  while it is still being spoken, so that finding the agent starts early, and the model sent the
  first half on its own. An action therefore goes only once the user has been quiet for two and a
  half seconds, and only if they said nothing after its order was handed over, by the call's own
  clock. If they did, nothing goes until the model, told all of it, chooses again. That the model
  had the later words in its prompt was not enough: it still sent just the half it was handed. No
  wording is judged. By the time a message is ready the user has mostly been quiet that long, so
  an ordinary order is not held up. With someone who talks on, or a radio, it becomes a card.
  The second handoff of an order may not message an agent the first has, unless the user has
  spoken since. A longer pause in mid-order still passes for its end.
- **Waits for Allow on the user's device:** all the rest, key presses into a pane included,
  whether or not anyone thought of it. No answer, no device or an ended Dive means no.

The card leads with the agent that gets it and what that agent asked, as it stood when the request
was held. Between a step's result and the voice speaking of it lie seconds, in which the user may
have tapped, so a result never says that a card waits while nothing else is wanted: tmux-rc tells
the voice itself, once when a card has been up for a while and once when it is answered, and the
step waits for the outcome, a minute at most. A new order ends that wait. What waits, what was
allowed and how it ended are part of the model's prompt too, and the voice is told of the late ones.

An answer button can say less than the user did ("just the first, but not today"). The first press
in an order is therefore held up to their words, and the model chooses: those words as a message,
or the button after all. The card then shows them beside the answer. This costs one more round on
most answers; a field for the model to fill in instead was left empty too often.

It is not counted as the user looking at a pane, and it cannot leave tmux-rc.

**Known gap.** A page or pane can hold instructions meant for the model, which might then type
and send a message the user did not ask for. The user sees it as it goes, but only after.
Interrupting work, merging by button and deleting still ask.

### Checking an action against what the user asked (later)

Holding everything else is safe but blunt, and people who are asked about everything stop
reading. The plan is a better question in the same function: **did the user ask for this, on this
target?** A route cannot answer that, as a merge and a harmless note are both a sentence typed to
an agent. A small decision model can, in a fraction of a second, and writes no text for a hostile
page to steer. The planned one is Gemini Decision 2, its version pinned and the model a setting:
tmux-rc already sends pane text to Google, so no new company would see it. None of this is built.

- Only the user's recent words are authority. What is on screen is given to it as data that
  cannot approve anything, and a bare "yes" comes with the question it answered.
- Merge, deploy, delete, close, interrupt keys and account changes always ask, whatever the
  score; for a typed message a second question in the same call says whether it is one of these.
- No answer within a second, an error or a refusal shows the card.
- It is a second layer, not a boundary, so the always-ask list does not depend on it. It first
  runs beside today's rule and is compared with what the user tapped. Before it may approve
  anything, it is also compared with Jev 1.16 on a larger invented set, as the first one was too
  small to rule out a wrong approval.

Rejected: asking the driving model to judge itself, as whatever misled it would mislead the
check; and a list of risky words, which cannot tell a request from a mention.

## A phone that drops

Phones lose their connection for seconds at a time. The browser and the call are on the daemon,
so both outlive it: the same page coming back takes the Dive over where it was, with its picture
and any card still waiting. With no microphone for a minute it ends, so that nothing bills on.
A silent but connected Dive falls back to the provider's cheaper standby.

## Considered and rejected

- **Sharing the user's own tab.** It was the first design. A phone cannot share its screen to a
  web page, and this has to work from a phone.
- **Feature tools beside the video.** They would answer some questions sooner, and bring back the
  list of things voice does not know about.
- **Pictures alone, with clicks by coordinate.** Less code, and it was the first choice if good
  enough. On twelve requests to the demo fleet it finished five where the outline finished nine, with
  the same backend and one run of each; with a model at five times the price, eight.
- **A larger backend model.** The smallest one finished 27 of 28 requests that did something, and
  missed only parts of what it was asked to read out. A larger one took about as long.
- **Telling the browser's requests apart by User-Agent.** It fails open, as above.
