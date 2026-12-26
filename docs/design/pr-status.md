# PR status

Status: draft proposal, not implemented. Placement chosen: its own place (mock `pr-status`).
Builds on [PR/session associations](pr-session-associations.md), the per-PR
[PR loop](pr-loop.md), and the PR steward (a timer-driven fleet layer, in review).

## Goal

One place to see and drive every open PR you have in flight: what it needs, who owns it,
what the loop is doing about it, where it is running, and a Merge button. Today this takes
a GitHub tab per PR, a separate steward board, and sessions that ask the fleet "who owns
which PRs?" by hand. Those roll-call requests and hand-kept PR dashboards in agent sessions
are the demand this page answers.

Three rules shape everything below:

1. **Every open PR has an owner, or is visibly an orphan.** A PR only showing up because a
   pane happened to work on it is not enough to route "merge this" or "fix this".
2. **One engine, one scheduler, one view.** `pr_loop` works one PR; the steward decides
   which PRs get work and when; this page shows both and sends your taps to them. The page
   adds no third loop.
3. **Deterministic data stays deterministic.** GitHub fields and git ancestry are read, not
   judged. A model is used only where a judgement is really needed, and only as a fallback.

## The three pieces

```mermaid
flowchart LR
  subgraph daemon[tmux-rc daemon]
    page[PR page<br/>view, actions, routing]
    owners[(owner registry<br/>pr-owners.json)]
    fetch[PR status fetcher<br/>gh api graphql]
    watcher[watcher<br/>pane prs, worktrees]
  end
  steward[PR steward<br/>timer: classify + act]
  loop[pr_loop<br/>one PR's engine]
  gh[(GitHub)]
  panes[[owning panes<br/>local and peers]]

  watcher --> owners
  page --> owners
  fetch --> gh
  page --> fetch
  steward -- reads owners --> owners
  steward -- writes --> sstate[(steward state.json)]
  steward -- runs --> loop
  loop -- writes --> lstate[(pr-loop state, one file per PR)]
  loop --> gh
  page -- reads --> sstate
  page -- reads --> lstate
  page -- "Run / Pause / Retry<br/>(steward subcommands)" --> steward
  page -- "Merge / Fix this<br/>(send sheet)" --> panes
```

| Piece | Owns (single writer) | Does | Never does |
| --- | --- | --- | --- |
| **PR page** (daemon) | the owner registry; its cache of GitHub status | shows every PR; resolves owners; routes actions to the owner or to the steward; merges directly only when no live owner | runs a fix loop; writes steward or loop state |
| **Steward** (timer) | `state.json`: each PR's class, reason, next action, attempts today, pause flag | classifies every open PR; requests Copilot and reviewers; starts fixes, headless or by asking the owner; pushes notifications | merges; picks an owner by itself |
| **pr_loop** (per PR) | `pr-loop/<repo>/pr-N.json`: rounds, threads, CI attempts, blocker, verdict | one PR to clean: fix CI, triage threads, push, re-request Copilot, stop at the human gate | decides which PR to work on |

Two changes this asks of the steward (in review, owned by another session; done as
follow-ups after it lands, not in it):

- **Its fixes run `pr_loop`** instead of a second fix prompt, so a PR has one engine, one
  lock (`pr_loop`'s `flock`) and one state file, whoever started it.
- **It reads owners from the daemon** (`/api/prs`) instead of its own `owners_of`, so the
  page, the steward and Merge routing agree on who owns a PR.

The page writes no steward state. Run, Pause and Retry call steward subcommands
(`pr_steward kick|hold|release <repo> <N>`), so attempt limits, concurrency and locks stay
in one place.

## Ownership

An owner is an agent session, bound to a pane while it is live. It is not the GitHub author.
A PR has at most one owner and any number of helpers (other panes that worked on it).
Actions route to the owner; helpers are shown and can be promoted.

### Where an owner comes from

Strongest evidence first. The first source that answers wins, and the row says which one
("owner · claimed", "· on its branch", "· worked on it").

```mermaid
flowchart TD
  pr[open PR] --> c{explicit claim<br/>in the registry?}
  c -- yes --> own[owner]
  c -- no --> b{a live pane whose worktree<br/>is on the PR's head branch?}
  b -- one --> own
  b -- several --> busy[the busiest of them;<br/>the rest are helpers] --> own
  b -- none --> w{a live pane with an<br/>active association?}
  w -- yes --> busy
  w -- no --> h{an ended session in<br/>agent history worked it?}
  h -- yes --> orphanR[orphan, with Resume]
  h -- no --> orphan[orphan]
```

1. **Claim.** You pick an owner (Assign), adopt the PR into a new session (Adopt), or an
   agent claims it through the API when it opens the PR. Stored in the daemon's
   `pr-owners.json`, beside `pins.json`. Claims beat inference and survive restarts.
2. **Branch.** A pane whose worktree has the PR's `headRefName` checked out, in a clone of
   the PR's repository. The watcher already knows each pane's cwd and worktree, for peers
   too. It is deterministic, and it is the strongest evidence short of a claim: the pane
   is where commits to that PR come from.
3. **Worked on it.** An active association from the classifier (the pane's `prs`). With
   several, a running pane beats an idle one, then the most recent one wins (as the
   steward already does).
4. **History.** The newest ended session in agent history that worked on the PR. It is not
   an owner (it cannot take a message), but it makes the orphan row offer **Resume**.

Inference is recomputed on every state change. A claim is kept until it is released,
reassigned, or its session is gone for good (below).

### An orphan

A row with no live owner reads **No owner**, sorts second (after Needs you), and offers:

- **Resume**: restart the last session from its transcript (the restore path), then claim.
- **Assign…**: a picker of live panes in the same repository, closest first (on the branch,
  then in a clone of the repo, then idle panes), plus Adopt and Steward only.
- **Adopt**: open a worktree on the head branch, start an agent there with a short brief
  ("You own PR #N: what it needs now is …"), and claim it.
- **Steward only**: no pane; the steward may still fix it headless within its limits.
  Actions that need an owner (Fix this, Merge via owner) then fall back to direct ones.

### Rejected: a fleet roll-call

The page does not send "who owns which PRs?" to every pane. That interrupts working agents,
spends a turn per pane, and returns free text that has to be parsed and cannot be checked.
The watcher already reads every screen, and the branch match is exact. A roll-call stays
possible by hand: send it to a few candidates, and their answers come back as associations
through the normal classifier.

### Across machines, restarts and session ends

- **Peers.** The hub's state already includes peers' panes (`machine`, `worktree`). The
  registry lives on the hub, keyed by session identity, not pane id, and an action for a
  peer's pane goes through the existing peer send path. GitHub is fetched once, on the hub.
- **Identity.** A claim names the agent conversation plus machine (the composite identity
  in the [lifecycle follow-up](pr-association-lifecycle.md)), so a pane id reused by tmux
  never inherits it.
- **Restore.** A restored session gets a new pane id with the same conversation, so its
  claims rebind with no prompt.
- **Session ends.** The claim is marked *ended* and the row becomes an orphan with Resume
  aimed at that session. After the PR merges or closes, the claim is dropped.
- **Several panes.** One owner, the rest helpers. A second explicit claim moves ownership
  and leaves the previous owner as a helper. The row shows both, so a hand-off is visible.

## Routing actions

| Action | With a live agent owner | Without one |
| --- | --- | --- |
| **Merge** / **Add to queue** | the send sheet, prefilled: "Add #N to the merge queue (head `abc1234`). Keep the branch until it is MERGED." The owner knows the repo's after-merge steps | the page runs `gh pr merge` itself after the same confirmation |
| **Fix this** (on a needs-fix row) | the send sheet, naming the failing checks or threads | `pr_steward kick`: a headless `pr_loop` run |
| **Update branch** | the page calls GitHub's update-branch with `expected_head_sha` | same |
| **Retry / Pause** a loop | steward subcommands | same |
| Open the session | `#pane=` (a peer pane opens through the hub) | Resume / Assign |

Nothing is ever sent to a pane without your tap on the send sheet, as with the steward's
Merge today.

## Merge

Shown only on rows in **Ready to merge**: CI green, approved, no unresolved threads, and
mergeable or behind.

- **The repo's method.** The fetcher reads `viewerDefaultMergeMethod` and the allowed
  methods, and whether the base branch has a merge queue. With a queue the action is **Add
  to queue**, run as `gh pr merge <N>` with no strategy flag: queue repos reject
  `--squash`, and the queue picks the method. Without one, it is **Merge** with the
  default method's flag.
- **Confirm.** The sheet shows the title, the checks and review chips, the head commit, the
  method, and the owner it will go to. The merge carries `--match-head-commit <sha>`, so a
  push made after you looked fails it instead of merging unseen code.
- **Afterwards.** The row shows "Queued · 2nd of 3" from `mergeQueueEntry { position
  state }` until it is MERGED or ejected. An ejection drops the row back into Needs you,
  with the reason.
- **Branches.** Never `--delete-branch`. The branch is deleted only after the PR is MERGED,
  by GitHub's own "delete head branch" setting or by the owner. A queue merge lands
  asynchronously, so deleting earlier closes the PR.
- **Update branch** (behind, no queue): GitHub's update-branch, a merge from base, never a
  rebase.
- **Authorization.** Every write runs as you, through your `gh` credentials on the machine
  that runs the daemon, after an explicit tap per PR. There is no bulk merge and no
  auto-merge. The daemon re-reads the PR just before acting and refuses if it has left
  Ready. The page sits behind the app's own login, which can already type into every pane,
  so it adds no new class of access.
- Left out on purpose: **Re-request review.** The steward already asks Copilot on each new
  head and the default reviewer once a PR is clean, and asking again by hand rarely helps.
  A per-reviewer button can come later if the loop line shows it is needed.

## What a row shows

| Part | Source |
| --- | --- |
| Title, `owner/repo#N`, draft | GitHub |
| CI | `statusCheckRollup` on the head commit |
| Review, unresolved threads | `reviewDecision`, review requests, `reviewThreads.isResolved` |
| Merge | `mergeStateStatus` (UNKNOWN is refetched; GitHub computes it lazily) |
| Running at | deployments, check URLs, checkouts (below) |
| Owner | the registry (above), plus helpers |
| Loop line | steward class and reason, plus `pr_loop` state: round, attempts, blocker |
| Actions | Merge or Add to queue, Update branch; loop controls |

Groups follow the steward's classes: **Needs you**, **No owner**, **Ready to merge**,
**Being fixed**, **Waiting**, **Drafts** (dormant PRs fold under a "Dormant" toggle).

### The loop line

One line per PR saying what the machinery is doing, with its controls:

- *Triaging 3 review threads · round 2 · attempt 1 of 3 today* (running): **Pause**.
- *Copilot round 3 is reviewing the head* (waiting): **Log**.
- *Blocked: 2 checks still failing after 3 fix attempts* (needs you): **Tell owner**
  (send sheet), **Retry** (`kick`).
- *1 thread to answer; no owner* (orphan): **Fix headless**.
- *Clean · loop finished · 3 rounds* (done), then the Merge button.

Round, attempts, thread steps and blocker come from the `pr_loop` state file. The class,
reason, pause flag and daily attempts come from the steward's state. The page only reads
them, so a loop started from a terminal shows up the same way.

## Where it is running

A per-PR list of chips, each a link, from generic signals:

1. **GitHub deployments** (primary): the latest status of each environment for the head's
   deployments: `environment`, `state` and `environment_url`. Preview, Staging,
   Production, or whatever the repo calls them. `success` is a link chip; `in_progress` and
   `queued` are "deploying"; `failure` and `error` are red. Most hosting integrations
   (preview environments, platform deploys) already create these.
2. **Check URLs**: a commit status or check run whose target URL is a running build, such
   as a Storybook or a docs preview, rather than a log.
3. **Checkouts** (optional provider): for a repository that this machine or a peer runs
   from, "Running here" when that checkout's HEAD contains the PR head
   (`git merge-base --is-ancestor`), or "Here: older push" when it contains an earlier
   push of the branch. It runs locally on each machine, and each peer reports its own.
   There is no assumption about how that checkout was built.

### Is a model needed here?

The fixed mapping covers deployments completely: the environment name is the label. The
hard case is item 2: of a PR's checks, which URLs are running builds and which are CI logs,
and what to call them. That is a judgement (the repo's rule: judgements belong to the
model), but a narrow one:

- **Recommended: a deterministic first pass and a cached model fallback.** Deployments and
  statuses whose context names a deploy are labelled by code. For any other check with a
  target URL, a small model call gets `(check name, app, URL host)` and answers `{deploy:
  bool, label}`. The answer is cached per `(repo, check name)` until the repo's checks
  change, so it costs a handful of calls per repository ever, not one per poll. It never
  sees or decides a state, only whether a URL is a deployment and what it is called.
- **Not recommended: pane evidence.** The classifier could attach "deployed to X" from a
  screen, but screens are stale the moment the agent moves on, carry no head commit, and
  cannot be checked. A wrong live chip is worse than none. If it is ever added, it shows as
  "owner says: …", never as a deployment.

## Fetching GitHub data

- **One fetcher.** `PRTitles` becomes the status fetcher: one `gh api graphql` query per
  repository, through the existing `run_gh`, with every tracked PR as an alias. It covers
  title, state, draft, head, checks, review, threads, `mergeStateStatus`, merge-queue entry,
  deployments with their latest status, and `rateLimit { remaining resetAt }`. The daemon
  holds no token.
- **Which PRs.** Your open PRs (the steward's search: author is you, optionally narrowed to
  some owners), plus every PR a pane is associated with. Both lists are joined on
  `repo#N`.
- **Cadence follows attention.** Every 30 seconds while a client shows the page, otherwise
  the current 15-minute pace. The steward keeps its own 10-minute run; when it moves to
  `/api/prs`, it can reuse the daemon's cache instead of searching again.
- **Rate limits.** A query covering ~10 PRs costs about one point of GraphQL's 5,000 an
  hour. Below 20% remaining, the fetcher drops to the idle pace until `resetAt`. A failure
  keeps the last good values, and the page shows their age ("GitHub 20s ago · steward 3m
  ago").

## Placement

Its own place: a Pull requests row under Dashboard in the wide sidebar, and a PRs tab on
the phone. The page is a table when wide and cards on a phone. A pane's overview links its
PRs with the same chips. Rejected:

- **A dashboard card.** Too small for owners, loops and actions.
- **The session list grouped by PR.** It cannot show orphans, which have no pane to group
  under.

## Out of scope

- Reviewing others' PRs (contributors' PRs land as theirs, per AGENTS.md; their review
  sessions are panes like any other).
- Bulk actions.
- Webhooks: polling while someone is looking is cheaper than an endpoint and an app
  registration per user.
