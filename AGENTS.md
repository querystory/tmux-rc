# AGENTS.md — working conventions for tmux-rc

Conventions for AI agents (and humans) working in this repo. The philosophy notes in the
harness/session prompt still apply (minimize LOC, DRY, KISS, why-focused docs); this file
captures repo-specific workflow that isn't obvious from the code.

## This repository is public

Everything committed here is readable by anyone, forever. Agents see the user's private
work all day; none of it belongs in this repo.

- **Test fixtures, eval samples (`research/eval/samples`), demo data and screenshots are
  invented from scratch.** Renaming or redacting a real capture is not sanitizing: its
  shape, wording and details still describe the private work it came from. Rebuild only
  the structure that triggers the bug, around an unrelated invented topic, as short as it
  can be. `tests/test_public_data.py` rejects the usual tells (identity and credential
  shapes, provenance words like "real capture", an oversized capture), but it is no proof.
- **Never commit** session transcripts, the user's prompts, costs or usage, product or
  client details, internal hostnames, or anything copied from a real pane, log, or private
  repo.
- **Before every push, read your own added lines for real content.** A local pre-push hook
  may block a push for private terms; never bypass it. Rewrite the content and tell the
  user what it caught.

## The repo root is the live deploy — and it is always the integration branch

The daemon is a systemd `--user` unit (`tmux-rc.service`, installed by `make install-units`)
whose `WorkingDirectory` is the repo root. The root is checked out **detached at
`origin/integration`**: `origin/main` plus **every open, non-draft PR** merged together.
That merge is what the phone runs, so several in-flight PRs get field-tested at once
without merging any of them prematurely, and two PRs that fight each other show up here
before either lands.

- **Never `git checkout` / `switch` / `reset` in the root to try one PR.** That silently
  drops every other PR under test. Try a single PR alone in its own worktree.
- **To make a PR (or a new push to one) live, rebuild integration:** in a worktree, reset
  the `integration` branch to `origin/main` and merge each open PR branch (`gh pr list`),
  most conflict-prone last. Its history is disposable — rebuild from main rather than piling
  merges on the old tip, or a PR that was dropped or reworked lingers in the merge. Resolve
  conflicts in the merge commit only, never on the PR branch. `make test`, force-push
  `integration`, then in the root `git checkout --detach origin/integration` and
  `systemctl --user restart tmux-rc` (the unit runs with reload off, so nothing applies
  until the restart). Leave a PR out only when its conflict is not mechanical, and say so —
  its author fixes it against main.
- **Integration is never merged to main.** PRs land one at a time, via review and the user's
  explicit go.
- **Never edit files in the root.** All changes go through worktrees cut from `origin/main`
  (below); the root's only writes are the detached checkout and `.env`.
- `.env` (gitignored) lives in the root. Provider API keys do **not**: they go in
  `~/.config/tmux-rc/openai.env`, outside every checkout, so no worktree or commit can
  carry one. Logs: `journalctl --user -fu tmux-rc`. `make dev` (auto-reload) is for iterating
  in a worktree, never the root.
- The live instance is reached through the tunnel client (`tmux-rc-tunnel.service`). A
  momentary "no tunnel connected" is the relay's ~1h connection cap; the client reconnects
  within ~1min.
- To show the user a preview (mock, build, report), put it in a subfolder of the directory
  `TMUXRC_SCRATCH_DIR` names (served at `/scratch/<folder>/`) rather than starting a server
  or tunnel; see `docs/scratch.md`. A UI mock is variants of the real app in the shared
  harness (`make mock`, `make mock-check`; `docs/deploy/previews.md`, "Mocks"), never a
  hand-built page, and the decision it leads to is recorded in `docs/design/`.

## Develop in worktrees, off main

Each change gets a clean worktree cut from `origin/main`
(`git worktree add ../tmux-rc-wt/<name> -b <branch> origin/main`, a sibling of the
checkout). Stacking PRs on a
non-main base has repeatedly caused merge pain (features silently reverted when the base
squash-merges) — prefer branching off main and merging main in, over stacking.

## Never kill the user's tmux server

Agents run inside the user's tmux, so every `tmux` command inherits `$TMUX` and targets
the user's live server. `$TMUX` beats `TMUX_TMPDIR`, so setting `TMUX_TMPDIR` alone
isolates nothing. On 2026-09-30 an agent cleaning up a throwaway demo ran
`TMUX_TMPDIR=... tmux kill-server`; it hit the user's main server and 47 panes (Claude,
Codex, shells) had to be restored from transcripts.

- Never run `tmux kill-server` or `tmux kill-session`, for any reason. Close a throwaway
  window or pane only by the exact id you created.
- A test server isolates every command, cleanup included, with `env -u TMUX tmux -L <unique-socket>`
  or an explicit `-S <path>` (as `tests/test_capture_viewport.py` and `tests/test_live_history.py` do).
- A user-level Claude Code hook (`scripts/agent_guard.py`) blocks the unsafe forms, but
  the rule holds where it isn't installed.

## Machine setup lives outside the repo: check it

Some rules here are enforced by user-level Claude Code hooks (the guard above, which also
refuses edits and branch moves in the live root) and agent-history's index needs its own
hooks. They live in `~/.claude/settings.json`, which no checkout carries, so a second
machine silently has none of them. `make doctor` reports what this host lacks. Run it at
the start of work on a host you haven't checked, and before relying on a guard. If it
reports anything, tell the user and offer `make install-agent-hooks` (it edits their
settings, so ask first). When you document a new hook or per-host step, add it to
`scripts/agent_hooks.py` so `doctor` checks it too. A rule that exists only in a doc on
one machine is the failure this section is for.

## What the user says no to

Each rule here came from the user holding a PR (the PR view's Not yet): its session fixed the
PR and wrote the reason down as a rule, so the same no does not come back. Add one as a single
line of what to do, then its why; if a rule already covers the case, sharpen that one instead.

- **A prompt says what to do.** A model follows a described task better than a pile of "don't"
  patches, each of which only covers the one case that prompted it.
- **A speed fix removes the slow work.** A cache, thread or extra state around slow work keeps
  the cost and adds a way to be wrong; deleting the work is faster and smaller.
- **The parser always gets everything on screen that could hold the user's question or the PR
  the agent opened; a cost cut may drop only old history.** A question or PR cropped away is a
  silent miss the user never sees, which costs far more than the tokens saved.
- **A PR that waits on something outside the code is held with its reason, and nothing asks to
  merge it until the user releases it.** A push cannot clear an outside wait, so an ask that
  comes back anyway trains the user to ignore every ask.

## Review before merge

No PR merges with unaddressed review comments. Review the diff with whatever reviewer your
setup has, rerun until it comes back clean, resolve every thread, then mark the PR ready.
Merge only on the user's explicit word.

**Once review is clean, do one cut pass, then review the cut until clean.** Rounds find real
bugs, but each fix arrives as its own special case and its own test. Fold those into one
simpler rule, merge the tests, and drop prose that repeats the code; every bug review caught
stays fixed. A tiny change extends an existing test.

**Brief an agent with the user's own words**, quoted, plus where to look. An idea of yours
goes back to the user as one line; it does not go in the brief.

## A PR description opens with what the user will notice

Its first paragraph is one plain sentence of what changes for the person using the app, with no
jargon or internal names; headings, stacking notes and the why come after it. The PR view shows
that sentence under the title, so it is what the user decides on.

## Contributors' PRs land as theirs

We want contributions, so a teammate's or outside contributor's PR merges as their own PR,
under their name, once review is clean and the user says go. Anything we want on top
(renames, a toggle, polish) goes in a follow-up PR after theirs lands, never in a
superseding PR that copies their commit in: co-author credit inside our squash is not
their PR merging, and since the repo only squash-merges, a superseded PR can never be
marked merged afterwards. If their fork blocks maintainer edits, or the PR needs fixes we
cannot push, ask them on the PR (with thanks) and tell the user rather than routing around
them. Either way, thank them on their PR.

## UI iconography: no emoji — inline Lucide icons

Never use emoji glyphs (🎙 ⌨ 📎 ☀ …) as UI chrome (buttons, badges, menus, toggles).
Emoji render as platform-colored bitmaps: they ignore `currentColor` so they can't
theme (glaring since light mode), they clash with the chrome, and they look different
on every device.

Instead, use the inline Lucide icons in `web/m/app.js`: the `LUCIDE` path map +
`licon(name, size)` helper emit stroke-`currentColor` SVGs that theme for free and
render identically everywhere. To add an
icon, copy its path data from lucide.dev into the map — **inline only, never a CDN or
external fetch** (the app stays self-contained behind IAP). Static buttons ship empty
in `web/m/index.html` and get their icon injected at boot.

Emoji in *content* (terminal captures, transcripts, pane text) is data, not chrome —
pass it through untouched.

## UI screenshots: the demo fleet, never the live one

Screenshots of the live daemon show real session names, paths, PR numbers and costs, and
the README carried exactly that until it was regenerated. Every screenshot that leaves
this machine — README, docs, a PR body — comes from the demo fleet instead
(`scripts/demo_fleet.py`): an invented organisation with every pane state the UI draws, a
seeded month of chart history, and a browser clock started at one fixed instant.

It is served by `scripts/demo_server.py`, which is the daemon's own FastAPI app with the
watcher, history database and tmux seam swapped out, rather than a separate mock of the
API. That is deliberate: a hand-written mock drifts from the real routes and silently
stops showing what users see, while this one breaks loudly when a route changes shape.
Mutations answer `{"ok": true}` without running (but for Scratch's and PR holds' own temp
copies), and tmux is unplugged, so it can never reach a real pane.

- `make screenshots` shoots the set in `scripts/screenshots.mjs` into `.screenshots/` and
  refreshes the README and website (`website-*`) images in `docs/img/`. Only those are
  committed; the rest exist to be diffed, and committing them would make every UI PR churn
  binary files.
- `make screenshots-diff` (default `BASE=origin/main`) shoots the base and this tree with
  the same fleet and writes per-shot diff images plus `summary.md`, whose image table
  links the PNGs relative to itself. A pixel counts as changed only if no pixel next to it
  in the other shot explains it, so antialiasing jitter doesn't register; a shot under
  0.05% is marked as noise and counts as unchanged.
- **CI posts that diff on every PR touching `web/`** (`.github/workflows/screenshots.yml`):
  one comment, updated in place on each push, with the changed-% table and base/head/diff
  images of the shots that moved. The images live on `refs/screenshots/pr-<N>`, one commit
  replaced each run and linked by its SHA: a ref outside `refs/heads` is never cloned, so
  the shots don't bloat anyone's checkout. Fork PRs get the table and the artifact but no
  comment, since their token cannot push. A changed shot never fails the build, a shot that fails to render does.
  The comment is not the review: read it, and **say in the PR body which changes are
  intended**, so an unintended one stands out to the reviewer.
- Same tree, same machine gives the same bytes. Across machines fonts differ, so compare
  shots from one machine; that is why the diff tool, and CI, shoot both sides in one run.
- `tests/test_demo_fleet.py` fails on anything in the fleet that looks private (home
  paths, real project names, emails, tokens). Add new demo data freely, but keep it
  fictional and keep URLs under `example-org`.

## Tests

`make test` runs `pytest -q -n auto --maxprocesses 6 tests/` and `node --test tests/*.mjs`
(browser-side modules under Node, against real DOM shapes); the rest of the UI is verified live
on the phone. `make test PYTEST_PARALLEL=` runs pytest one test at a time.

## Python lint

`make lint` runs ruff over the whole tree; `make fmt` is the same rules with the safe
fixes applied. Both must be clean before a PR goes up. The ruleset lives in
`pyproject.toml` and is shared with our other Python codebase so one style covers both.

It is `select = ["ALL"]` plus a curated ignore list, rather than a short opt-in list, so
that a rule ruff adds later shows up and gets an explicit decision instead of silently
never running. Every entry in that list carries its reason on the same line; if you turn
one off, say why there.

Two conventions worth knowing before you hit them:

- **No mid-file imports in `openbus/`** (PLC0415). An import inside a function is a real
  decision — deferring a slow or optional dependency — so it needs a `# noqa: PLC0415`,
  and the reason has to be findable: either on the noqa itself or in the surrounding
  comment or docstring (deferring `google.genai`, ~0.9s to import, is the canonical case).
  An import that is merely far from the top of the file is a bug: hoist it. Test and
  script files are exempt, so a single case can keep its import next to the code that
  needs it.
- **`ruff format` is not used**, and `make fmt` does not run it. The hand-aligned constant
  tables and short guard ladders in this repo are deliberate, and reflowing them would
  bury real diffs under whitespace churn.

Complexity rules (C901, PLR0911/0912/0915) are off: dozens of functions exceed them
(`uv run ruff check --select C901,PLR0911,PLR0912,PLR0915 openbus docs-site` lists them),
and that refactor belongs in its own PRs rather than inside a lint change. Issue #205
tracks turning them back on.

## Classifier / prompt changes

Any change to `openbus/parser_prompt.txt` or the classifier logic (`openbus/classify.py`)
MUST be validated with the prompt-eval harness and MUST add or update a case in
`research/eval/samples/` covering the behavior being fixed or changed — a prompt/classifier
fix without a matching eval case is incomplete. Run `python -m research.eval` (all samples
must pass); for a prompt edit, A/B it with `python -m research.eval --prompt <candidate>`
to confirm the fix without regressing other cases. See `research/eval/README.md` for the
scoring model, adding a sample, and `--model`/`--prompt`.

## LLM cost of a change

A PR that adds an LLM call, or changes one's prompt, model or rate, comes with what the
feature costs a month at the user's own usage: run `make llm-costs` in the live root (its
`.env` names the ledger; it only reads), which prices each `kind` from the daemon's metrics
log (a new kind: `--like` a similar feature, with an expected calls/day). For a new prompt
or model, scale the kind's row by the candidate's cost per call over the current one's: the
tokens each spends on the same few inputs, priced at its model's rates. A per-call price hides that a call made on every tick
costs a thousand times one made per session, and only the user's own log knows the rates.
The figures are the user's private spend and this repo is public, so they go only on the
user's scratch decision page and in your report to the user, never in a PR body, commit or
comment. The PR body says only that an estimate was made and where it lives, or "no LLM call".

## Parser

An LLM reads each pane and decides what it means: whether the agent is working or waiting,
which questions, options and offers it shows, and the headline. Keep every such judgement
with the model. A regex on terminal wording (spinners, banners, "finished" lines, prompts)
breaks silently the day Claude Code or Codex rephrase their UI, and code that reclassifies
the model's answer fights it with a rule that cannot tell asking from mentioning. When the
parser gets a pane wrong, fix `openbus/parser_prompt.txt` with the smallest change that
says what the model should do, and prove it on three runs of the full eval. Code is limited
to plumbing (capture, ANSI, process detection) and evidence gates that check what the
model names is really on screen. `tests/test_regex_ratchet.py` holds the regex count in
`openbus/` to a baseline that only goes down; raising it is a diff a reviewer must accept.
