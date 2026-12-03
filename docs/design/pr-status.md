# PR status

Status: draft proposal; placement not yet chosen (mock `pr-status`, three variants).
Builds on [PR/session associations](pr-session-associations.md), which said the same data
"should later support a dashboard of PRs currently being worked".

## Goal

One live view of the pull requests the fleet is working on, one row per PR, answering what
otherwise takes a GitHub tab per PR: does CI pass, has anyone reviewed it, are threads
still open, does it merge cleanly, is it in the build I am running, and which pane do I
talk to about it. A tap on a pane opens that session.

## What a row shows

| Field | Source | Shown as |
| --- | --- | --- |
| Title, `owner/repo#N`, draft | GitHub | title links out to GitHub; draft icon |
| CI | `statusCheckRollup` on the head commit | passed/total, failing count, or running |
| Review | `reviewDecision`, pending review requests | Approved, Changes requested, Review requested, No review |
| Unresolved threads | `reviewThreads.isResolved` | a count, only when nonzero |
| Merge | `mergeStateStatus` | Mergeable (CLEAN, HAS_HOOKS, UNSTABLE), Behind main, Conflicts (DIRTY), Blocked; UNKNOWN shows nothing and is refetched |
| Live build | local git, this deployment's repo only | Live, Live: older push, Not live |
| Worked by | the watcher's per-pane `prs` | one chip per pane with its activity and "needs you"; tap opens `#pane=` |

Rows are grouped by what the PR needs next, worst first: **Needs work** (failing CI,
conflicts, changes requested or open threads), **Waiting** (CI running or review
outstanding), **Ready to merge**, **Drafts**. Grouping is a pure function of the fields
above, so it needs no model. The same chips replace the bare Open badge on the pane
overview's Pull requests links, whichever placement wins.

## Which PRs

Exactly the PRs some live pane has a published association with. The watcher already
publishes each pane's `prs` (open PRs only, retired once GitHub says merged or closed); the
view inverts that into PR → panes and adds no association logic and no scraping. When the
[lifecycle follow-up](pr-association-lifecycle.md) lands, the view lists `active` records
and dims `done` ones, with no other change. Two panes on one PR are one row with two chips.

## Fetching GitHub data

- **One fetcher, not two.** `PRTitles` already runs `gh pr view` per PR for title and state.
  It becomes the status fetcher: one GraphQL query also carries title, state and draft, so
  titles and status cannot disagree and there is no second poll.
- **`gh api graphql`, through the existing `run_gh`.** The daemon keeps using the user's
  `gh` auth, holds no token, and falls back to bare refs when `gh` is missing, as today.
  One query per repository fetches every tracked PR in it by alias
  (`pr413: pullRequest(number: 413) {...}`): `reviewThreads(first: 100) { nodes {
  isResolved } }`, the head commit's `oid` and `statusCheckRollup { state contexts {
  totalCount } }`, `mergeStateStatus`, `reviewDecision`, plus `rateLimit { remaining
  resetAt }`.
- **Cadence follows attention.** While a client shows the view (or its card), it says so
  over the state socket it already holds, and PRs refresh every 30 seconds; otherwise the
  current 15-minute title cadence stands. GitHub computes `mergeStateStatus` lazily, so an
  UNKNOWN is retried once after 5 seconds.
- **Rate limits.** A query over ~10 PRs costs about one of the 5,000 GraphQL points an
  hour, so 30-second refreshes across a few repos use well under 10% of the budget. Below
  20% `remaining` the fetcher falls back to the idle cadence until `resetAt`. A failure
  keeps the last good values, and the view says how old they are ("GitHub 20s ago").
- **No webhooks.** They need a public endpoint and an app registration per user; polling
  only while someone is looking is cheaper than that machinery for a single-user daemon.

## Live build

Only for the repository the daemon runs from (its own checkout's `origin`). At startup the
daemon records the commit it booted from, which is the build it is running whatever the
checkout has moved to since. For a PR in that repo with head `H`:

- `git merge-base --is-ancestor H <boot commit>` succeeds: **Live**.
- Else, if an integration merge in the boot commit's history brought in an earlier head of
  the same PR branch: **Live: older push**, the case that matters most, since a rebuild is
  due.
- Else **Not live** (drafts, and PRs left out of the merge).

All local, cached by `(H, boot commit)`, no network. Other repositories get no live chip
rather than a guess.

## Placement

The open decision, and the main axis of the mock:

- **Its own place.** A Pull requests row under Dashboard in the wide sidebar and a sixth
  phone tab; a full page, a table wide and cards on a phone.
- **Dashboard card.** A compact card leads the dashboard, one line per PR with four status
  marks and its first pane; "All ›" opens the same full page as a card's own view
  (`#view=prs`, like `#view=heat`). No new nav entry.
- **Sessions grouped by PR.** A Panes | PRs switch on the session list: each PR is a header
  with its chips and the panes working on it beneath as the usual rows. No new page.

## Out of scope

Acting on a PR from the view (merge, re-request review, rebuild integration): actions stay
in the pane that owns the work, one tap away. PRs no pane is working on: this is the
fleet's work, not a GitHub inbox.
