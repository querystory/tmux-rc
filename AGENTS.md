# AGENTS.md — working conventions for tmux-rc

Repo-specific rules for AI agents and humans. Keep code small, DRY, KISS, and write docs
that explain why.

## Keep PRs small

- Check open PRs (`gh pr list`) before starting so you do not duplicate in-flight work.
- Ship the smallest working diff: prefer deleting and reusing to adding, and pay for added
  lines by cutting others.
- Decline theoretical P2 bloat — fix real bugs, not speculative edge cases.

## This repository is public

Everything committed here is public forever; none of the user's private work belongs in it.

- **Fixtures, eval samples (`research/eval/samples`), demo data, and screenshots are invented
  from scratch.** Redacting or renaming a real capture is not sanitizing: rebuild only the
  minimal structure that triggers the bug around an unrelated invented topic.
  `tests/test_public_data.py` catches common tells but is no proof.
- **Never commit** session transcripts, user prompts, costs or usage, product or client
  details, internal hostnames, or anything copied from a real pane, log, or private repo.
- **Before every push, read your added lines for real content.** Never bypass a pre-push
  hook; rewrite what it catches and tell the user.

## Live root, integration, and worktrees

`tmux-rc.service` (`make install-units`) runs from the repo root, checked out **detached at
`origin/integration`** (`origin/main` plus every open, non-draft PR).

- **Never edit files, `checkout`, `switch`, or `reset` in the root.** Its only writes are
  the detached checkout and `.env`. Test one PR alone in its own worktree.
- **Develop in worktrees off `origin/main`:**
  `git worktree add --no-track ../tmux-rc-wt/<name> -b <branch> origin/main`, then
  `git push -u origin <branch>`. Merge `origin/main` in rather than stacking PRs.
- **Rebuild `integration` to make a PR live:** in a worktree, reset `integration` to
  `origin/main`, merge each open non-draft PR (`gh pr list`) most conflict-prone last
  (resolve conflicts in the merge commit only; skip non-mechanical conflicts and note them),
  run `make test`, force-push `integration` (the only branch ever force-pushed), then in the
  root run `git checkout --detach origin/integration` and `systemctl --user restart tmux-rc`.
- **Integration is never merged to `main`.** PRs land one at a time on the user's word.
- Provider API keys live in `~/.config/tmux-rc/openai.env`, never `.env` or any checkout.
  Logs: `journalctl --user -fu tmux-rc`. Use `make dev` only in worktrees. A brief
  "no tunnel connected" is `tmux-rc-tunnel.service` reconnecting at the relay's ~1h cap.
- Previews go in a `TMUXRC_SCRATCH_DIR` subfolder (`docs/scratch.md`), not a new server.
  UI mocks are real-app variants (`make mock`, `make mock-check`; `docs/deploy/previews.md`),
  with decisions recorded in `docs/design/`.

## Never kill the user's tmux server

Every `tmux` command inherits `$TMUX` (`TMUX_TMPDIR` does not override it) and hits the
user's live fleet.

- Never run `tmux kill-server` or `tmux kill-session`. Close throwaway windows or panes
  only by the exact id you created.
- Isolate test servers (cleanup included) with `env -u TMUX tmux -L <unique-socket>` or
  `-S <path>`.
- **Check host hooks (`make doctor`):** `scripts/agent_guard.py` and agent-history hooks
  live in `~/.claude/settings.json` outside the repo. Run `make doctor` on any unchecked
  host or before relying on a guard; tell the user what it reports and offer
  `make install-agent-hooks` (ask first). Register new per-host checks in
  `scripts/agent_hooks.py`.

## Review, PRs, and contributors

- **Review until clean, resolve every thread, then do one cut pass and review the cut until
  clean** — fold review rounds' special cases into one simpler rule, merge their tests, drop
  prose repeating code, keep every caught bug fixed (tiny changes extend an existing test).
  Mark the PR ready only after the cut is clean; merge only on the user's explicit word.
- **Brief an agent with the user's own quoted words** plus where to look. Your own ideas go
  back to the user as one line, not into the brief.
- **PR descriptions open with one plain sentence** of what the user will notice, with no
  jargon or internal names (the PR view displays it under the title).
- **Contributors' PRs land as theirs:** merge teammate or outside PRs under their own PR
  once clean and approved; put follow-up polish in a separate PR, never a superseding one
  (squash-merge leaves superseded PRs unmerged). If we cannot push fixes, ask on the PR and
  tell the user; always thank them there.

## UI chrome and screenshots

- **No emoji as UI chrome** (buttons, badges, menus, toggles): use inline Lucide icons from
  `web/m/app.js` (`LUCIDE` map + `licon(name, size)`), copied inline (never a CDN or
  external fetch), with static buttons empty in `web/m/index.html` and injected at boot.
  Pass emoji in terminal/pane content through untouched.
- **Every published screenshot comes from the demo fleet** (`scripts/demo_fleet.py`, served
  by `scripts/demo_server.py` with tmux unplugged), never the live daemon.
  - `make screenshots` refreshes `docs/img/`; only README and `website-*` images are
    committed.
  - `make screenshots-diff` (`BASE=origin/main`) shoots both sides on one machine; CI
    (`.github/workflows/screenshots.yml`) posts the diff on PRs touching `web/` — state in
    the PR body which visual changes are intended.
  - `tests/test_demo_fleet.py` rejects private-looking data; keep everything fictional and
    URLs under `example-org`.

## Tests and lint

- `make test` runs `pytest` and `node --test tests/*.mjs` (`make test PYTEST_PARALLEL=` runs
  pytest serially).
- `make lint` and `make fmt` (ruff `select = ["ALL"]` + reasoned ignore list in
  `pyproject.toml`) must be clean before opening a PR; every ignored rule carries its reason
  on its line.
- No mid-file imports in `openbus/` (`PLC0415`) unless deferring a slow or optional
  dependency with a findable `# noqa: PLC0415` reason (tests and scripts are exempt).
- `ruff format` is not used (hand-aligned tables and guard ladders are deliberate).
  Complexity rules stay off until #205.

## Parser

An LLM reads each pane and decides what it means (working/waiting, questions, options,
offers, headline); keep all such judgements with the model. Do not match terminal wording
with regexes or reclassify the model's answer in code — code is limited to plumbing
(capture, ANSI, process detection) and evidence gates verifying what the model names is on
screen.

- Fix wrong parses with the smallest edit to `openbus/parser_prompt.txt` that says what the
  model should do.
- Every change to `openbus/parser_prompt.txt` or `openbus/classify.py` must add or update a
  case in `research/eval/samples/` and pass `python -m research.eval` on three full runs
  (A/B prompt edits with `--prompt <candidate>`; see `research/eval/README.md`).
- `tests/test_regex_ratchet.py` holds the `openbus/` regex count to a baseline that only
  goes down; raising it requires explicit reviewer acceptance.
