# Stale sessions: where each ended, and whether it is done

The Stale view (stale-sessions.md) lists Claude sessions nobody has used for days, to stop
in bulk. A list of titles, ages and sizes says what each one costs, but not what stopping it
would cut short. With forty stale rows the user either opens every pane to look, or stops
none. This adds what they need to decide: where each session ended, and a verdict on
whether anything is left in it.

## What a row shows

- **Where it ended** is the pane's existing headline, or its summary when there is none. The
  watcher already keeps both up to date, so this line costs nothing.
- **A verdict chip** (Done, Unclear or Loose end) with a one-line reason, such as "PR merged"
  or "Offered a fix; no reply".
- **A tap opens the overview**: what the session was about, its last ask and answer, and every
  PR it worked on with its state.
- **Rows list Done first**, then Unclear, then Loose end, so the safe stops sit together.
  "N look done · Select them" ticks the Done rows and nothing else. The user still reviews
  the ticks and presses Stop; no tap stops anything on the model's word alone.

## Why the verdict is advisory

The model reads six turns and a few PR states. It can be wrong, and a wrong Done on a session
that held an unanswered question loses the user's place in it. Stopping keeps every session
resumable, so a mistake is recoverable, but it still costs the user a Resume and some
confusion. So the verdict only orders and pre-selects rows. It never stops anything and never
hides a row. Unclear is the honest answer when the turns do not settle it, and Select them
leaves those rows unticked.

## PR state is a fact, not a judgement

A PR's state comes from GitHub, through the lookup the Links already use. No model reads it,
so "merged" on a row is never a guess. Before this change the watcher dropped a PR from a
pane's list once it merged, since the Links hide finished PRs. A session goes stale days
after its PRs merge, so that is exactly the PR the verdict needs. A merged or closed PR now
stays on the pane's list with its state. The Links still hide it, and GitHub is not asked
about it again, because a finished state does not change.

The list belongs to the pane, though, and a pane outlives a conversation: start a new one
there and the last one's open PR would read as this one's loose end. So each PR carries the
Claude session last seen working on it, and the verdict reads only the stale session's own
(and any from before the tag existed, rather than drop them unseen).

## Cost: one cheap call per stale session, once

Each stale session gets one call to the parser's model (a flash-lite class model): about six
turns and a few PR states in, five short fields out. The result is cached on the transcript's
modification time, the PR states and the prompt's hash (an edited prompt judges again), and kept on disk beside the stopped list. A stale
session by definition rarely changes, so each one is judged once and survives restarts. A
PR merging, or the conversation moving, earns it one new call. Judging runs on its own
thread, one session at a time, so a fleet turning stale at once queues behind itself rather
than crowding out pane parses. A failed call is retried after fifteen minutes, not on every
tick. A row whose verdict is pending simply shows no chip.

A session waits for every PR's state before it is judged. Judging on half the facts would
only be judged again a second later. The cost is that a machine with no working `gh` never
judges a session that has PRs; those rows say GitHub gave no state rather than guess, in the session report's words: an
empty row reads as still being judged, for ever.

## The prompt says how a session ends

A first trial on a real fleet judged two sessions differently even though both ended with an
offer the user never answered: one came back Done, the other Loose end. The prompt now states
the rule outright. An offer, question or suggestion the user never answered is a loose end,
even when the work before it finished. Work handed to another session counts as done only
when that handoff is the session's last word. Overviews are paraphrased and keep at most a few
words of the transcript, since they show on a phone that others may see over a shoulder.

## Alternatives rejected

- **Show every overview inline, Done rows grouped under a fold** (the mock's variant B). Nothing
  hides behind a tap, but each row is twice as tall. That buries the list's purpose, which is
  scanning forty rows to pick some.
- **Decide with rules: no open PR and no question on screen means done.** This fails on what
  the screen cannot show, such as a session whose last turn offered more work or one that ended
  mid-investigation. A rule on the agent's wording would also break whenever Claude Code
  rephrases. Meaning stays with the model, as the parser rules require.
- **Reuse the parser's own read of the pane.** That read answers whether the agent is working
  now, from the last screen. Whether the work behind it is finished is a different question,
  and it needs the conversation and the PR states.
- **Judge every idle session, not just stale ones.** That would mean many more calls for
  sessions the user is still about to come back to. The verdict exists to make stopping safe,
  so it is spent only where stopping is on offer. The
  [session report](session-report.md) reads any session, but only when its card is opened.
- **Auto-stop sessions judged Done.** That would put a model's guess between the user and
  their sessions with no review. Stopping stays a deliberate tap.
