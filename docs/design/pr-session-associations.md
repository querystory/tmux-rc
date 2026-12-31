# PR/session associations

This describes the shipped baseline. The proposed [context and lifecycle follow-up](pr-association-lifecycle.md)
replaces lifetime accumulation with session-specific context and active/done/removed states.

## Goal

When a request names a pull request — for example, “review landed on example-app PR 4955;
please address it” — tmux-rc should know which live pane already has that work's
context. The same data should later support a dashboard of PRs currently being worked.

This is pane/session tracking in the core watcher. It is independent of Live Mode and
does not belong in agent history. Live Mode is one consumer of the result.

## Meaning

An association means the pane's session actually worked on the PR: it implemented,
created, or updated the change; addressed review feedback; reviewed it; tested or
debugged it; or actively shepherded its checks or merge.

A PR does not become associated merely because its number or URL appeared. Open-PR
lists, searches, dashboards, notification summaries, triage, comparisons, examples,
related changes, release notes, and logs are not work on those PRs. In particular,
`gh pr list` can fill a screen without adding a single association.

False positives are costly because associations are sticky for the pane lifetime, so
the classifier is deliberately conservative: ambiguity means no association.

## Data flow

```text
tmux capture + recent frames + local repository context
                         │
                         ▼
           Flash-Lite semantic classifier
              `working_prs` evidence
                         │
                 validate and bound
                         │
                         ▼
           watcher pane-lifetime union `prs`
                 │          │          │
                 ▼          ▼          ▼
             /api/state   digest   Live prompt
                                      │
                                      ▼
                              future PR dashboard
```

The classifier emits `working_prs`, a list of `{repo, number}` objects supported by the
current frames. This is an evidence channel, not public accumulated state. The watcher
validates each reference, removes `working_prs`, unions it into the pane's accumulated
`prs`, and publishes only that accumulated list.

There is intentionally no regex or URL scraping. Code cannot tell whether `#4955` is
the change being fixed, one row among fifty open PRs, or an unrelated example. That
decision stays in the semantic classifier that already reads the pane trajectory.

### The number must be in the conversation

An agent's status line can name the pull request of whatever branch its folder has checked
out, and the model took that for the session's work, so every session started in the folder
was linked to it. The status line is never written to the agent's transcript. So a PR is
linked to a Claude or Codex session only once its number appears in that session's own
transcript. This judges no wording: like the repository check, it asks whether what the model
names has evidence, and the model still decides what is work.

Telling the model about the status line was tried first (#891). Rules did not hold, and the
wording that did cost unrelated reads. Cutting the status line out of the screen would need
code to know where it begins.

- The number must stand alone in the record's text, not inside an id, a hash, a date (dashes or slashes), a time
  or a longer number; the transcript's own numeric fields (token counts) are not text. A small number can still turn up by
  chance, which leaves things as they were before the check.
- A first look reads only the last 500 records of each of the session's files (its
  transcript, Codex rollouts and subagents', all newest first), then only what was added
  since, and one check reads no more than 8 MB across them. The screen the model read holds just the
  latest turns, so the agent's own mention of a number on it is there, while reading whole
  transcripts (one ran to 819 MB, another session had hundreds of subagent files) per link
  froze the daemon. Records rather than bytes, so a screenshot after the mention leaves it in
  reach; only a record's text is searched, not an image's or a signature's encoded bytes. A
  check that runs out of budget, or meets the number in a record not yet whole or broken,
  can't tell, and the PR is linked as before.
- A refused PR comes back when the transcript names it and a read reports it again.
- A Claude session just started is registered before it has a transcript. Nothing was said in
  it, so nothing is linked. A Codex thread without a file yet counts as one that can't be read.
- Where any of its transcript can't be read, or the session can't be told, the PR is linked as
  before, unless a readable part names it with this repository.
- A link made while no transcript could tell goes once one can and lacks the number.
- A found number is marked on the link (`named`) and never looked for again. A moved session's
  links keep their mark, since a transcript carried to another agent leaves things out.
- A conversation that prints another pane's screen has that pane's PR in its transcript, so
  the check can't tell the two apart.

The pane's summary is the model's prose and can still mention the folder's PR.

## Repository identity

The watcher resolves the pane cwd's local `origin` with `git remote get-url origin` and
passes an exact GitHub `owner/name` into the classifier. This uses no network access and
is cached by working directory for 5 minutes (300 seconds): changing directories switches
the pane to the destination directory's cached result, and only a missing or expired entry
runs `git`. Failures expire too, so transient Git errors do not
disable tracking for the rest of a pane's lifetime. Repository
lookup is skipped when LLM classification is disabled. The model
uses that value for bare PR numbers; it may name another
repository only when the screen gives the complete owner/name unambiguously, or when it
is one of the known checkouts below. If no GitHub origin is available, it must not guess
an owner.

### Work in another checkout

An agent often works in a checkout other than its pane's directory and writes only the
other repository's short name beside a bare `#N`. The model reads that correctly as
another repository's PR, but it is told never to infer an owner, and the validation
accepted another repository only when `owner/name#N` was on screen, so such a PR could
only ever land on the pane's own repository, where the number is someone else's or
nobody's.

The context line therefore also lists the GitHub repositories of the fleet's other
panes, and validation accepts those as well. Which repository a PR belongs to remains
the model's judgement from what the screen says; the list only supplies exact,
locally-proven `owner/name` values to choose from, so no owner is ever guessed. The
source is the shared cwd lookup above, refreshed once per distinct working directory
before a tick reads any (one local git call every 5 minutes per distinct cwd that
remains in use). It is capped at 20 repositories. A card is not
read again merely because the list changed: that would spend a model call on every pane
each time a checkout opens or closes, to correct the rare idle pane whose PR was waiting
for it, which its next screen change corrects anyway.
Scanning the directories beside the checkout was rejected: a projects folder can hold
hundreds of entries, each a git call, to find repositories no agent is running in. The
cost of the choice is that a repository with no pane open is not offered; its PRs fall
to the pane's own repository as before and the existence check below removes them.

The prompt says nothing about the list: with the candidates in its context the model
follows the standing instruction not to attach a PR to the cwd repository when the work
names another. Eval sample 331 holds this, failing without the list and passing with it.

A wrong pick between known repositories cannot survive as a dead link, because the
lookup below retires a PR its repository does not have. What remains is a number that
is a real PR in both the pane's repository and another known one. There the model's
choice stands, and code adds no tie-break: the only evidence is the screen's wording,
which is exactly what the model reads, and any rule in code (prefer the cwd, prefer the
repository named nearest) would overrule it on the screens where it is right. The
visible title beside the link is the user's check.

## Lifetime and restart behavior

Associations persist for one tmux pane lifetime, retaining up to 64 of the most
recently evidenced PRs (repeat evidence refreshes retention order). Repository strings
are limited to 256 characters; together these bounds prevent untrusted model output
from growing state and Live context without limit. Multiple PRs may be associated
with a pane, and multiple panes may be associated with the same PR. Closing
a pane clears its set. If tmux recycles a pane id with a different pid, the old set is
cleared before the new pane is observed.

The set is saved in the pane's checkpoint and comes back after a daemon restart whatever
the pane shows by then, and whichever parser version wrote it. A parser change
(`CARD_VERSION`) or a new screen invalidates the saved card, which is the model's reading
of one screen. The set is not such a reading: it accumulates over the session, each
entry was checked against the screen when it was added, and GitHub retires it. Dropping
it with the card kept only the PRs still on screen at the restart, though the rest were
still open. The cost is that a wrong association is no longer purged by a parser bump
and lasts until GitHub retires it or the pane closes, or, for a link the transcript check
never confirmed, until a read reports it again and the transcript lacks it. A restart
checks nothing, so its cost does not grow with the stored links. This is restart recovery for a
live pane, not a durable historical database. Durable cross-session PR history, if ever
needed, is a separate design rather than an accidental dependency on agent history.

## Consumers and routing

`/api/state` exposes each pane's accumulated `prs`. The digest includes the same field,
and the Live prompt receives a readable “PRs this pane has worked on” line. A request
naming a repository and PR should prefer panes with an exact association.

The `/m` session sidebar (on phone and desktop) searches accumulated `prs`, not just
the current headline. Search by `4955`, `#4955`, `example-app#4955`, `example-app PR 4955`, the
full `owner/repo#4955`, or a GitHub pull-request URL. All matching panes remain in
the results, including several sessions for the same PR. Existing status filters still
apply; select **All** to find an idle pane. Search does not create associations.

The pane overview's **Links** section also offers every tracked PR as a tappable
GitHub title with `owner/repo#number` beneath it, on mobile and desktop. Titles come
from one GitHub GraphQL lookup through `gh`, not the LLM. The same lookup carries the PR's GitHub
state: once it reports merged or closed, the PR is retired from the pane's published `prs`
(and the accumulator) so finished work stops cluttering Links, search and routing. This is a
interim, state-only retirement until the lifecycle follow-up's per-session status lands; a failed
lookup keeps the last known state.

The lookup is also the last evidence gate on the repository. A bare `#N` the model
cannot place elsewhere falls to the pane's own origin, so an agent discussing a PR of a
repository with no pane open yields a link to a PR that was never there. When GitHub answers that the repository has no pull
request with that number, the PR is dropped from the pane's set. Only that answer counts: a
network, authentication or rate-limit failure, or a repository the login cannot see, proves
nothing and keeps the link. This is why the lookup is a GraphQL query rather than
`gh pr view`, whose not-found is told apart from its other failures only by the wording on
stderr. Attributing the PR to the right repository is the classifier's job (see "Work in
another checkout"); this check only removes what it got wrong. Two background workers fetch titles with
an eight-second timeout; a shared 512-entry cache refreshes successes after 15 minutes
and retries failures after one minute. Failed refreshes retain the last title. If gh,
authentication or network access is unavailable, the link falls back to the reference.
Title updates participate in the state change signal even while a pane is idle.
These links survive the URL
scrolling off-screen, open externally like existing links, and deduplicate matching
links from the current frame. Unrelated preview/auth links remain available.

When several panes match, routing considers their current titles, activity, cwd, and
screens. If those do not distinguish the intended pane, Live Mode asks the user rather
than silently choosing. This permits several sessions per PR without pretending there
is a one-to-one owner.

A future dashboard can invert the same live state into PR → panes, then enrich it with
GitHub review/check state. That enrichment is deliberately out of scope here: first the
system needs a trustworthy semantic association to join against.

## Failure behavior and validation

- Failed classifier calls add nothing and never erase prior associations.
- Malformed references, non-positive numbers, and non-`owner/name` repositories are
  dropped; one classifier response is capped to bound untrusted output.
- Bootstrap and live classification use the same validation and accumulation path.
- Prompt evals pin both sides of the semantic boundary: real review work associates a
  PR, while an open-PR list associates none.
- Unit tests cover reference validation, repository resolution, accumulation across
  frames, cleanup on pane death/reuse, state publication, and Live prompt context.
