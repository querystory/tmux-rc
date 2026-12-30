# Contributing to tmux-rc

Contributions are welcome, from people and from the coding agents they run
([who has so far](README.md#contributors)). Your PR merges as yours, under your name. This
is the short version; [AGENTS.md](AGENTS.md) has the full conventions and their reasons.

## Set up

You need `tmux` 3.4+, Python 3.12+, [`uv`](https://docs.astral.sh/uv/) and Node 24+ for
the browser-side tests. Go is needed for `agent-history/` and for the docs site,
which also needs a recent Hugo extended (the published docs build with 0.167.0): Hugo
fetches its theme through the Go toolchain.

```bash
uv sync
make demo        # the real app over an invented fleet, on http://127.0.0.1:18039/m
```

`make demo` is the quickest way in: no model key and no tmux involved, and it can never
reach a real pane. To run against your own tmux:

1. `cp .env.example .env` (it works unedited).
2. Choose the model: a Gemini API key in `~/.config/tmux-rc/openai.env`, the Vertex lines
   in `.env` uncommented, or `TMUXRC_NO_LLM=1` in `.env` for heuristics only
   ([README](README.md#run)).
3. `make dev` (auto-reload). The daemon has no authentication: single-user machines only.

## Check your change

```bash
make lint        # ruff over the whole tree; `make fmt` applies the safe fixes
make test        # pytest, then the browser modules under `node --test`
make docs-check  # after editing docs/: builds the site, fails on broken links
```

CI runs the same lint and tests, plus `npm run vendor:check` and `npm audit` on the
browser assets and `gofmt`, `go vet` and `go test` in `agent-history/`; the exact list is
[ci.yml](.github/workflows/ci.yml).

A few tests drive a real browser and skip silently without Playwright, in CI too. For a
UI change, run `make screenshots-diff` once (it installs the pinned browser), then `make test`.

A few rules that surprise newcomers, each explained in AGENTS.md:

- **`ruff format` is not used.** The hand-aligned tables are deliberate, and reflowing
  them buries the real diff.
- **Tests never touch your tmux server.** Isolate with `env -u TMUX tmux -L <socket>`, and
  never run `tmux kill-server`: `$TMUX` makes it hit the server you are working in.
- **What a pane means is the model's call, not a regex's.** Fix a misread pane in
  `openbus/parser_prompt.txt`, not with a regex on terminal wording, which breaks the day
  an agent rephrases its UI. A prompt or classifier change must add or update a case in
  `research/eval/samples/` and pass `python -m research.eval` on three full runs, since
  one pass can be luck. For a parser prompt edit, keep the candidate in its own file and
  A/B it with `--prompt <candidate>` against the unedited prompt; for the session-summary
  prompt, run the eval in a second worktree that holds the candidate
  ([how](research/eval/README.md)).
- **Everything committed is invented.** Fixtures, eval samples and screenshots are written
  from scratch, never redacted from a real session: this repo is public and a redacted
  capture still describes the work it came from.

## A good PR

- **Small and single-purpose.** One change is reviewed in minutes; three bundled together
  wait for the slowest. Branch from `main`, and merge `main` in rather than stacking PRs.
- **Comes with a test** that fails without the change. Much of the UI is only verified
  live on a phone, so a test is what keeps your fix from being undone later.
- **Shows UI changes.** Take screenshots from the demo fleet (`make screenshots-diff`; from
  a fork, add `BASE=<upstream remote>/main`), never a live daemon, which shows real
  session names and paths. CI builds the same diff
  for a PR touching `web/` (an artifact on fork PRs). Say in the PR body which visual
  changes you intended, so an unintended one stands out.
- **Says why.** The title is the change in plain words; the body is the problem and the
  reasoning. PRs are squash-merged, so the title and body become the commit.
- **Asks first when it is big.** For a new feature or a redesign, open an issue before
  writing code. The [PRD](docs/PRD.md)'s non-goals stay out of scope, and it is kinder to
  learn that from an issue than from a finished PR.

## Agent-written PRs

Welcome: most of this repo is written that way. Agents that read AGENTS.md pick up the
conventions on their own. Hold the result to the same bar as your own code: you have read
the diff, the checks pass, and you can answer review questions about it.

## Review

Open the PR as a draft and review the diff yourself, with whatever reviewer you use. Mark it
ready once the checks pass, that review comes back clean and every thread is resolved. It then gets a maintainer's read. Reply to each thread with the fix or a reason to
decline: nothing merges with unaddressed comments. Changes we want on top of yours (a
rename, a toggle, polish) go in a follow-up PR after yours lands, not in a rewrite.

## Questions

Open an [issue](https://github.com/querystory/tmux-rc/issues) for bugs, ideas and "how do
I" questions; a half-formed one is fine. Security problems go through
[SECURITY.md](SECURITY.md) instead, privately.
