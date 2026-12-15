# Pull requests

Status: built. Replaces the status pages agents kept writing to scratch, one per repository
or question, each stale as soon as its builder stopped.

## What it is for

The user decides on a pull request by its effects, not its code: how much it adds, how
little it touches, what it looks like before and after, whether it changes a prompt, a
dependency or a workflow. So a card leads with those, and the files stay closed.

The page opens on what the user can act on. "Your call" and "Ready" are cards; every other
group is one folded line with its count. A pull request is on the page once. An earlier view
of open work failed because most of its rows were noise, so two kinds are kept out of the
way: one that only waits to be sent for review (no decision, though the old pages counted it
as one), and one untouched for three weeks. A Ready one never parks: it waits for the user,
so the longest wait comes first.

## Which session

A pull request leads to the session that touched it last, not to a pane. Most outlive the
pane they were opened in, and the agent-history index still knows the conversation, so an
ended one offers Resume. The index records when each session linked a pull request and which
branches its `git push` commands named. That is read once, as the transcript is indexed, so
a refresh never scans one. A link from a session started in a repository's own checkout is
no evidence when that checkout is on the pull request's branch: every session there has it.

## What "clean" means

A review counts only where it covers what would merge: the head commit, or the commit under
a head that merely merged another branch in. GitHub says cheaply that a merge has two
parents, not what it changed, so a merge that resolved a conflict passes too. qs-review is
the exception: at its last round the findings are fixed and answered and not read again, by
design, so past it the last fixes stand. Where GitHub makes its own decision on approvals,
that decision is used as is.

A pull request stacked on another open one waits for it. GitHub asks for no approval to
merge into a feature branch, so it would otherwise look ready.

## Reading GitHub

A full read of a few hundred pull requests takes GitHub over a minute, so it is a sweep
every fifteen minutes; in between, a read asks only for what changed, and by name for what
changes without saying so (checks ending, a merge test). Nothing is read unless a page
asks, and a failure keeps the last values with their age.

## Not here

- **No model is asked.** "What it does" is the description's opening sentence. Complexity, and
  irreversible, model-cost and speed effects, take a reviewer that has read the diff: the
  card shows the block qs-review's summary ends with, and says "not checked" without one.
  Paths prove none of those. "None" for irreversible reads "none found", as a review can
  miss one.
- **The daemon merges nothing.** Merge drafts a line for a session, and only the user's tap
  in the send sheet sends it. Who gets it can be changed there, and is kept per repository.
- Workstreams (several pull requests with one explanation and an order), deployments, and
  other people's pull requests beyond a requested review. A card links the scratch pages
  that name it, which is where those live today.
