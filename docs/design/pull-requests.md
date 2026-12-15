# Pull requests

Status: the list is built. What a change does beyond its size, and deciding on it, come next.

## What it lists

The pull requests that come from the panes: those on a pane's own list (the watcher's), and
those a session open in a pane opened (the agent-history index's). One stays after its pane
closes, until it merges or closes, so work isn't lost when a session ends. It is never a list of
everything open under the user's name: with many open, old drafts bury the few that matter.

The open part is the user's move: a pull request on a pane's list that is Ready or Your call,
the longest wait first. The rest are behind one folded line that counts them, finished work
first, so nothing done is out of sight as a number. That rule is one function (`place`), as it
is the part most likely to change.

Each is one line that compares at a glance: lines added and removed, how long it has waited, the
session to go back to, and the one move it needs. That drafts a line for the session, and only
the user's tap in the send sheet sends it: the daemon merges nothing. A sentence opens under the
line on a tap. Full cards were tried first and read as a wall of text.

## Where it looks

Not GitHub's API, whose quota a page that refreshes would keep drawing on. Instead:

- **An export** (`TMUXRC_PR_EXPORT`): two CSV files some job keeps fresh, `github_prs.csv` with a
  row for each pull request and `activity.csv` with one for each review. It is a lookup by
  repository and number for what the panes brought, never a source of pull requests. A folder
  is read when its files change; a bucket is looked at every fifteen minutes at most, and copied
  when its files are new. The watcher's own lookup of titles reads the same export.
- **Local git**, in the clones the panes work in or beside them: sizes, conflicts, and when the
  branch was last written to, after one ordinary fetch every five minutes at most.

Both only while someone looks. The export is minutes old, which the page says, and has no word
on CI, which it says too rather than guess. The first answer is the panes' list as the watcher
knows it, at once; the lookups fill it in, and the session index, the slowest, comes last.

## What "clean" means

A review counts only where nothing was written after it, and merging the base in writes nothing
of the branch's own. The export has no commit for a review, so this goes by time: a commit made
before a review and pushed after it passes unseen. qs-review is the exception: at its last round
the findings are fixed and answered and not read again, by design, so past it the last fixes
stand. GitHub's own decision on approvals, where it makes one, is used as is.

A pull request into a branch that is no main one waits for that one: GitHub asks for no approval
to merge there, so it would otherwise look ready. Where the daemon runs an integration branch
(open work merged together for testing), a clean one whose last commit is not in there is **Not
live**: nobody has run it yet.
