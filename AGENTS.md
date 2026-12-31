# AGENTS.md — working conventions for tmux-rc

Repo-specific rules for AI agents (and humans). The harness's own philosophy still applies:
minimize LOC, DRY, KISS, docs that explain why.

## This repository is public

Everything committed here is readable by anyone, forever; the user's private work never goes in.

- **Fixtures, eval samples (`research/eval/samples`), demo data and screenshots are invented
  from scratch.** Redacting or renaming a real capture is not sanitizing: rebuild only the
  structure that triggers the bug, around an unrelated topic, as short as it can be.
  `tests/test_public_data.py` catches the usual tells but is no proof.
- **Never commit** transcripts, the user's prompts, costs or usage, product or client
  details, internal hostnames, or anything copied from a real pane, log or private repo.
- **Before every push, read your added lines for real content.** Never bypass the pre-push
  hook; rewrite what it catches.

## The repo root is the live deploy — and it is always the integration branch

`tmux-rc.service` (`make install-units`) runs from the repo root, checked out **detached at
`origin/integration`**: `origin/main` plus every open, non-draft PR merged together, so
in-flight PRs are field-tested together and PRs that fight show up before either lands.

- **Never edit files, `checkout`, `switch` or `reset` in the root.** Its only writes are the
  rebuild's detached checkout and `.env`. Try one PR alone in its own worktree.
- **Every change gets its own worktree off main:**
  `git worktree add --no-track .claude/worktrees/<name> -b <branch> origin/main`, then
  `git push -u origin <branch>`. Merge main in rather than stacking on another PR.
- **Rebuild integration to make a PR live:** in a worktree, reset `integration` to
  `origin/main` and merge each open PR (`gh pr list`), most conflict-prone last, resolving
  conflicts in the merge commit only. `make test`, force-push `integration` (the only branch
  ever force-pushed), then in the root `git checkout --detach origin/integration` and one
  `systemctl --user restart tmux-rc` per batch. Leave out only a PR whose conflict is not
  mechanical.
- **Integration is never merged to main.** PRs land one at a time, on the user's word.
- Provider API keys go in `~/.config/tmux-rc/openai.env`, never `.env` or a checkout.
  Logs: `journalctl --user -fu tmux-rc`. `make dev` is for worktrees, never the root. A
  brief "no tunnel connected" is the relay's hourly reconnect.
- Previews go in a `TMUXRC_SCRATCH_DIR` subfolder (`docs/scratch.md`), not a new server.
  A UI mock is variants of the real app (`make mock`; `docs/deploy/previews.md`), and its
  decision goes in `docs/design/`.

## Never kill the user's tmux server

Every `tmux` command inherits `$TMUX` and hits the user's live server (`TMUX_TMPDIR` does not
override it); one `kill-server` once took down 47 agent panes.

- Never run `tmux kill-server` or `kill-session`. Close a test window or pane by the id you created.
- Isolate a test server, cleanup included, with `env -u TMUX tmux -L <unique-socket>` or `-S <path>`.

`make doctor` shows the host hooks this repo relies on (`scripts/agent_guard.py` enforces the
rules above; agent-history needs its own); `make install-agent-hooks` installs them. A new
per-host step goes in `scripts/agent_hooks.py` so `doctor` checks it.

## Review before merge

Review until clean and resolve every thread. Then do one cut pass and review it until clean:
fold the rounds' special cases into one rule, merge their tests, drop prose that repeats the
code, keep every caught bug fixed. Only then mark the PR ready; merge on the user's word. Brief an
agent with the user's own words, quoted, plus where to look.

A PR description opens with one plain sentence of what changes for the person using the app;
the PR view shows it under the title.

## Contributors' PRs land as theirs

A teammate's or outside contributor's PR merges as their own PR once review is clean and the
user says go; our additions follow in a separate PR, never a superseding one (the repo
squash-merges, so a superseded PR can never show as merged). If we cannot push fixes to it,
ask them on the PR. Either way, thank them there.

## Shared UI pieces come from one rule set

A piece many pages share (the filter bar `.find-row`/`.find-bar`, and the like) is styled once in
`web/m/style.css` and used as is; a page never styles its own variant, because per-page copies drift
(one filter pinned, one hidden under the header, one scrolling away) and only the user sees all of them.

## UI iconography: no emoji — inline Lucide icons

**No emoji as chrome** (buttons, badges, menus): they ignore `currentColor` and differ per
device. Use the inline Lucide icons in `web/m/app.js` (`LUCIDE` map, `licon(name, size)`),
path data copied in, never a CDN. Emoji in content (pane text) passes through untouched.

## UI screenshots: the demo fleet, never the live one

Every screenshot that leaves this machine comes from the demo fleet (`scripts/demo_fleet.py`),
an invented organisation served by `scripts/demo_server.py`: the daemon's own app with tmux
unplugged, so a changed route breaks loudly instead of a mock drifting.

- `make screenshots` refreshes the images in `docs/img/`; only those are committed.
- `make screenshots-diff` (default `BASE=origin/main`) shoots both sides on one machine and
  diffs them. CI posts that diff on every PR touching `web/`; say in the PR body which
  changes are intended.
- `tests/test_demo_fleet.py` rejects anything private-looking; keep demo data fictional, URLs
  under `example-org`.

## Tests and lint

`make test` runs pytest and `node --test tests/*.mjs`; `make test PYTEST_PARALLEL=` runs
pytest serially. `make lint` (ruff, `select = ["ALL"]` with a reasoned ignore list in
`pyproject.toml`) must be clean; `make fmt` applies the safe fixes. A rule you turn off
carries its reason on its line.

- No mid-file imports in `openbus/` (PLC0415) unless deferring a slow or optional dependency,
  with the reason findable at the `# noqa: PLC0415`. Tests and scripts are exempt.
- `ruff format` is not used: the hand-aligned tables are deliberate.
- Complexity rules are off until issue #205.

## Parser

An LLM reads each pane and decides what it means (working or waiting, questions, options,
offers, headline); every such judgement stays with the model. A regex on terminal wording
breaks the day an agent rephrases its UI, and code that reclassifies the model's answer
cannot tell asking from mentioning. Code is plumbing (capture, ANSI, process detection) and
evidence gates that check what the model names is on screen. A state the screen cannot know
has ended (a usage limit that has since reset) may be cleared from the daemon's own data, such
as the usage meter: that checks a fact, not the model's reading of wording.

Every change to `openbus/parser_prompt.txt` or `openbus/classify.py` adds or updates a case in
`research/eval/samples/` and passes `python -m research.eval` on three full runs (A/B a prompt
with `--prompt <candidate>`; see `research/eval/README.md`). When the parser gets a pane wrong,
the fix is the smallest prompt change that says what the model should do.
`tests/test_regex_ratchet.py` holds the `openbus/` regex count to a baseline that only goes down.
