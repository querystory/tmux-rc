# Pull requests

Status: the list, what a change does, and the one move each line offers (Merge, Ask again, Check
threads, drafted to the session that works on it) are built. Assign and Adopt come next.

## What it lists

The pull requests that come from the panes: those on a pane's own list (the watcher's), and
those a session open in a pane opened (the agent-history index's). One stays after its pane
closes, until it merges or closes, so work isn't lost when a session ends (one the export
doesn't list yet returns once it does). It is never a list of
everything open under the user's name: with many open, old drafts bury the few that matter.

The open part is the user's move: a pull request on a pane's list that is Ready or Your call,
the last touched first, as that is the one in mind (or the longest wait, or the fewest lines: it is
the user's pick, kept on the device). The rest are behind one folded line that counts them, finished work
first, so nothing done is out of sight as a number. That rule is one function (`place`), as it
is the part most likely to change.

A search looks through all of them, the folded ones too, as a number is what people have in hand
and it may be on any. It searches what the panes brought here, not GitHub.

Each is one line that compares at a glance: lines added and removed and how long it has waited.
A tap opens it on its one move and its session. The move drafts a line for the session, and only
the user's tap in the send sheet sends it: the daemon merges nothing. Full cards were tried first
and read as a wall of text.

## Merging several at once

A Ready line shows its session's agent as a small disc where the Ready pill was; inside the Ready
group the pill only repeated the heading. Tapping the disc goes to the session. Holding a line
starts select mode: the discs become ticks, a tap picks a line, and a bar above the tabs counts
the picks and offers Merge. Lines that aren't Ready are dimmed and can't be picked. The confirm
lists the picks under the session each goes to, so a wrong destination is seen before anything
is sent; each pick then goes as its own message, the same one its Merge button sends, so there is
one merge path to trust. Merge and the session name left the shut lines: the user's rule was that
nothing takes width from the title.

The other mocks lost on that rule or on reach. A to D put a tick column or a button beside every
line, which narrowed every title for an action used a few times a day. F put an empty circle in
the pill's place, which costs the same width as the disc but says nothing until tapped, and moves
the session one tap deeper. G added nothing and relied on a hold alone, which nobody finds
without a hint, and the hint is one more line on the page.

## What a change does

Size says how much there is to read, not what is at stake. Three things do, and each shows on the
line only where there is something to weigh, as a page where every line says "none" hides the one
that matters:

- **Impact**, from the newest qs-review round: complexity, what can't be undone, AI cost and
  speed today, a word each. The review decides what it weighs, so every row of its table shows,
  and a row it adds later appears as "Name: word" with no change here; the four it has always had
  keep their short labels ("More complex"). "none", "same", "unclear" and "mixed" stay off the line. A model
  wrote it, so a word is one short word, its reason is escaped and cut short, and a table with a
  malformed row counts as not reported. It says when it judged an older commit. "Irreversible:
  none" reads "none found", its weakest answer.
- **Flags** for what a changed file proves by its path: a prompt, a lock file, a workflow.
- **The screen before and after**, from CI's screenshot comment. The comment names what moved and
  git holds the images (`refs/screenshots/pr-<N>`), fetched with the branches for the pull
  requests on a pane's list that moved something, and no others. Where CI compared and nothing
  moved the page says so; without a comment it says nothing, as it can't know. Read through `gh`
  there are none: only a repository running this one's own screenshot workflow has them, which is
  not worth reading every pull request's comments for.

## Live, and since when

Where the daemon runs from an integration branch, each line says whether the pull request's
current head is in it and for how long ("Live 3 h"), "Live, older head" when only an earlier push
is, or "Not live". It is what a reviewer asks first: has anyone actually run this? A repository
whose checkout is plain main shows nothing, as nothing is live there before it lands; that is the
whole configuration, found from git rather than set.

The time comes from git too, with no file of the app's own. Integration is rebuilt from main for
every change, so its merge commits are new each time and their dates only say when it was last
rebuilt. The pull request's own commits stay the same across rebuilds, so the checkout's reflog
says when each was first checked out, counting back through the unbroken run of checkouts that
held it. A head that left integration and came back counts from its return.

## Fields from the repository's template

What a description must say differs by repository, so the app does not decide it: the "## "
headings of the repository's pull request template, read from its default branch in the local
clone, are the fields, and the section of each description under the same heading shows in the
opened entry under that name. This repository's template asks for "How to test". A repository
without a template shows no fields, and a section left empty, or only its template's comment,
shows nothing. Headings were chosen over a setting in the app because the template is already
where a team says what a description holds, and it travels with the repository.

## Where it opens

The same entry (`pr-entry.js`) is on this page, in a pane's overview among its pull requests, and
on the question of a session that asks about one, above the answers, in its pane and on its Needs
you card. A question is where the decision is made, and a link to GitHub there was all it had to
go on. There it is text, never a shape: on a card a shape is an answer that gets sent, and drawn
as one the line read as an action. The question keeps its own answers: a second Merge beside them would be two ways to say
one thing. In a pane's overview a ready one has Merge, which asks the pane you are in, as any
message typed there would go. A question is about the pull request it links and every one it names, the session's own or not, up to eight (the linked one leads, the rest follow in the question's order; its Needs you card lists those with an entry first, then the plain links): which PRs a question concerns is the model's judgement, since matching numbers in its words also caught counts and colours and missed PRs the session never touched. One with no entry is a plain link with its title where a lookup found one. One proven to be no pull request is left out: a bucket export has passed its number, once the board has read it, or GitHub itself answered that there is no such PR after the question was read (a number may open as a PR later, so that answer never hides a mention made after it was asked). A link the screen itself offers stays, as the screen's own.

Opened, an entry reads in the order a change is judged: lines, impact, what its agent decided
without asking (the bullets under that heading in its description, where the shared agent rules
put them, so those choices are read where the merge is decided; none, nothing shown), its
template's fields, the screen before and after, then its files, each opening on its changed lines. Those come out of local git one file at
a time, on the tap, and only for a file the pull request changes; a long one is cut, and says by
how much. One that is merged stays the link it was. In a pane's overview an open one GitHub
or the export hasn't given yet, or can't, is the same entry with what its clone alone can say: its
lines, files and their changes ([pr-lines](pr-lines.md)), and no word for what isn't known.
A PR a Needs-you question asks about is an entry at once, merged or unknown to the export too,
then only its row, whose title opens it on GitHub. On a list card it is never a link box, which
there reads as an answer.

A pane waits for none of this: its PR list shows the link, asks for its own few, and draws the entry when
they come, with its clone's lines meanwhile once one ask has gone unanswered past the usual eight
seconds (an answer still being gathered is no such wait). A full answer about a PR is ordinarily asked again at the first redraw a minute on. An answer
still being gathered is asked again after five seconds; an ask that failed (a busy machine answers past the usual wait) once after five seconds,
then a minute after each failure until one comes. Such an ask has everything looked up again only
every five minutes, where the page itself does so every half.

## The session a line leads to

It is where Merge goes, so it has to be one that knows the work. In order:

1. **An agent's pane on its branch**: the best sign of who last worked on it.
2. **The session that opened it**, by the agent-history index, a subagent's counted
   as its parent's. The index links one to every session that touched it, so this is the first
   of them to have started, and none if even that began after the pull request did.
3. **A pane that lists it**, only with no opener known. Its session button then says "Listed in": a session that
   surveys pull requests has them all on screen and wrote none of them.

Where the opener has ended, its line opens to Resume it, and Merge is still there: what is ready
can always be merged from its line. The send sheet then opens on the session last picked for
that repository, or on nobody, and can't send until one is chosen.

Until the index has been read, no session is named. The user can pick another in the send sheet:
one who coordinates a repository's merges, say. The pick is remembered per repository on that
device, while that pane lives.

## Where it looks

GitHub's word on a pull request comes from one of two places, and the rest from local git:

- **GitHub itself, through the user's own `gh`** (pr_github.py), so the page needs no setup but
  `gh auth login`. The export was the only way in at first, which left everyone without a job of
  their own with a bare list where nothing was ever Ready. GitHub counts by the hour and a login's
  allowance is shared with every agent that uses it, so it asks only for the pull requests the
  panes brought and only while someone looks: an open one about every two minutes, its reviews
  again only once GitHub dates a change to it, a merged one never. Threads and checks are read each
  time, as GitHub doesn't promise that either counts as a change. It stops while a tenth of the
  allowance is left. A failed read keeps what was read before, says why, and waits longer each
  time; a pull request whose threads or reviews can't be read to the end is not updated at all, so
  what wasn't seen never passes for clean. It has CI: a failed check needs a fix and a running one
  waits, optional checks too, as GitHub's summary doesn't tell them apart. One with no review,
  where GitHub requires none and nobody was asked, is Your call once CI has passed or where there
  is none, never Ready: someone who works alone has no reviewer to wait for. Its move is Merge
  anyway, whose message says there was no review.
- **An export** (`TMUXRC_PR_EXPORT`), for a fleet too busy for that; with one set the page never
  asks GitHub: two CSV files some job keeps fresh, `github_prs.csv` with a
  row for each pull request and `activity.csv` with one for each review and comment. It is a lookup by
  repository and number for what the panes brought, never a source of pull requests. The job
  publishes each file whole (written beside, then renamed over the old one): read half written,
  activity could lack the round that keeps a pull request from Ready. A folder is read when its
  files change; a bucket is looked at every two minutes at most, and copied
  only when its generation is new, so a look at an unchanged file costs one small request. The watcher's own lookup of titles reads the same export, and asks GitHub only of a repository the export has nothing of.
- **Local git**, in the clones the panes work in or beside them: sizes, conflicts, and when the
  branch was last written to, after one ordinary fetch every five minutes at most. What the clones
  already hold is shown first, and they are fetched side by side after it: one whose login waits on
  a locked keyring once held every other up for two minutes. A clone that can't be fetched keeps
  its lines, as old ones beat none, but the page names it and when a fetch last worked: lines that
  look current and aren't are worse than either. That time is the app's own last fetch, kept over a
  restart; an agent may have fetched since, so the page says "may be old". Git is asked
  by one module for this and for pr-lines, so what keeps a clone safe is written once. Only the
  base differs: the export names the branch a pull request goes into, so one that conflicts,
  which GitHub makes no test merge of, still has its size here. The head is GitHub's own ref of the
  pull request, fetched into the app's refs, never a branch of the export's name: a fork's `main`
  is not the base repository's, and a ref in the user's namespace is theirs to keep. A pull
  request seen for the first time is fetched at once rather than after the five minutes.

Both only while someone looks, but for the watcher's titles, which check the export as it reads
panes, and the merge nudge (merge_nudge.py), which reads the list every five minutes from an
export and every half hour from GitHub, plenty for a wait counted in hours: a Ready PR nobody looks at is exactly the one it exists to bring up. The export is minutes old, which the page says, and has no word
on CI, which it says too rather than guess. The first answer is the panes' list as the watcher
knows it, at once, less what the export was asked for, lacks and rules out (a number at or
below the newest it lists for that repository: an issue, or a bare "#N" of another repository
filed under the pane's); the lookups fill it in, and the session index, the slowest, comes last.

## New work waits

Agents opened PRs faster than the user merged them. So the merge nudge also writes the whole Ready
list, less what the user held and however new, to work-cap.json beside its store: the count, the
cap (TMUXRC_WORK_CAP, 10), each PR's pane, and when the export it read was written, so a stalled
export ages out. Over the cap, on a list under an hour old, its title adds "new work waits", and
with none waiting long enough to be told, the item says just that, with no push. Agents
run in a vacuum, so tmux-rc cannot stop one opening a PR, and holding sends would block what the
user asked for; a rule in the machine's own AGENTS.md has agents read the file and land or fix
instead. A missing file, or one over an hour old, means no cap.

## After a merge

A merge used to linger as Ready, with its button, long after it landed: the page learnt of it only
from its source, and an export trails GitHub by the export job's own few minutes plus the time between two
looks at the bucket (fifteen minutes then). Three sources now close that gap, fastest first.

- **The send itself.** A draft "merge <link>" sent to any session, by a button or typed, marks that
  pull request Merging on the daemon. It lives there rather than in the page because the daemon is
  what fetches sooner for it, and so another device or a reload sees it too. It holds twenty
  minutes, a merge queue's run with CI and a fetch after it; a merge the session could not do then
  comes back as it was. It is held in memory only: after a restart git settles it within a minute.
- **Local git.** A squash merge lands on the base as a commit whose subject ends "(#N)", and a
  merge commit puts the branch's head in the base. Either, in the clone the page already fetches,
  marks the pull request merged whoever merged it, without asking GitHub. While one is Merging its
  clone is fetched every minute instead of every five, by the same fetch.
- **GitHub or the export**, whichever is read, every two minutes, for what git
  can't see: a pull request closed unmerged, or one whose repository has no clone here.

Rejected: an extra request to GitHub after each merge (git says it as soon, at no cost),
and dropping the line from the page the moment Merge is sent (a merge that fails, or waits in a
queue, would vanish with nothing to say so).

## What "clean" means

A review counts only where nothing was written after it, and merging the base in cleanly writes
nothing of the branch's own (a merge that resolves a conflict, or changes more, does). The export has no commit for a review, so this goes by time: a commit made
before a review and pushed after it passes unseen. That holds for qs-review too,
however many rounds it had, and for an approval GitHub still counts: it may keep one past a push.
Exporting each review's commit would let the page itself tell. Merge itself sends only
`merge <link>`: the agents run as a factory, and a message full of conditions only made them stop. A round that
counts something to fix keeps a pull request out of Ready even with no thread left open.

Where qs-review runs on a pull request, only its latest round makes it clean. Fixes for review
comments bring bugs of their own, and the one automatic Copilot review often predates the last of
them, so a Copilot review of commits the round never saw doesn't pass for clean.

## What is outstanding, above Merge

An opened line lists, right above its moves, everything that stands between it and a clean
merge: its state and why, the open threads, what the latest qs-review round found (each finding
by level, opening on its text and a link to its thread), and how many of the branch's own
commits qs-review and Copilot have not seen. With anything outstanding, Merge becomes an amber
**Merge anyway**: on a shut line it first opens the line, where it then stands under the list
(in a pane's list too, so the warnings are read before the tap that drafts it), and its message
to the session names what the user saw, so the agent merges rather than stopping on it. It stays tappable rather than
disabled: the user decides, and sometimes an open finding is one they accept. Lines that are
not Ready get it too, as that is where an override is needed. There is none for a draft or a
pull request with conflicts, which GitHub can't merge as they are, nor while GitHub and the clone
are on different heads, as what is listed may be of the other, nor while a hold of the user's
stands on it.

What the export can't say, the list says it doesn't know. It counts open threads but not which
ones, so the findings listed are the latest round's, matched to its review by time; it has no CI
state at all, which a page read from GitHub has.

A pull request into a branch that is no main one waits for that one: GitHub asks for no approval
to merge there, so it would otherwise look ready. Where the daemon runs an integration branch
(open work merged together for testing), a clean one whose last commit is not in there is **Not
live**: nobody has run it yet.

## Kept from the first design

An earlier proposal had every pull request owned by a session. What still holds of it:

- **A session that ended** can be resumed from its line. Not built: **Assign** the pull request
  to a live pane, or **Adopt** it in a new session on its branch.
- **No roll-call.** Asking every pane "who owns which PRs?" interrupts working agents and returns
  text nobody can check, when the watcher already knows.
- **The session that merges** is sent just `merge <link>` (Merge anyway adds what the user saw
  outstanding), so the agent merges with no conditions to check. With a merge queue it passes no strategy
  flag, as the queue picks the method. It never deletes a branch before the pull request is merged: a
  queue merges later, and deleting sooner closes it.
- **The PR steward** takes which session a pull request belongs to from this page's data instead
  of working it out again. One engine does the fixing, whoever started it, and it never merges.

Dropped: claims and matching a pane by its checked-out branch, which matched almost none as agents
work in other worktrees.
