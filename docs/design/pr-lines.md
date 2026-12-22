# A pull request's changed lines, in the pane

A pane's overview lists its pull requests. Each row says how many lines the PR adds and
removes, and opens in place on its files, each of which opens on its changed lines, so the
size and content of a change can be judged without leaving the app.

**Local git, not GitHub's API.** The numbers come from a clone of the PR's repository that
some pane already sits in. An ordinary `git fetch` of the PR's refs uses the login that clone
has and costs no API quota. Each PR is fetched at most every five minutes, only while a pane that
lists it is open, and on a thread: the row is a plain link until the numbers are there. The refs it fetches are under a name
of the app's own (`refs/tmux-rc/pull/`), so they can be pruned, or deleted, without touching any
other; they hold a PR's commits in the clone until then.

**The base is GitHub's test merge.** `refs/pull/N/merge` merges the PR into whatever branch it
targets, so its first parent is the right base even for a PR stacked on another. Comparing with
the default branch instead would count the other PR's lines too. GitHub makes no test merge
while a PR conflicts with its base: it withdraws the last one or leaves it on older commits, and
the row then shows no numbers rather than wrong ones.

**It is the [pull request view](pull-requests.md)'s entry, less what only an export knows.** One
the view has more on is drawn with that instead, and these numbers aren't asked for.

**A row that can't know stays a link.** With no clone here, a failed fetch, or a conflict, it is
the link it always was. The link to GitHub is the first thing inside a row that opens.

The server answers only for a PR on that pane's list and a file that PR changes, and runs no
diff program or text filter that a clone's configuration names.
