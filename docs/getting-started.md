---
title: Get started
weight: 1
---

tmux-rc runs on the machine where your tmux sessions live. Open its web app on your
desktop or phone to see what your agents are doing and answer them through chat or
direct dashboard controls.

## Run it

Install tmux 3.4 or newer, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/).
Keep an existing tmux session running, or start one and launch your preferred agent.
Get a key from [openrouter.ai/settings/keys](https://openrouter.ai/settings/keys), then, in a
terminal outside tmux (a model reads every tmux pane, so it would read a key typed in one):

```bash
export OPENROUTER_API_KEY=your-key
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

Open `http://127.0.0.1:18030/m` on that machine. The key powers the parse model (Gemini
Flash Lite) behind pane summaries, Needs-you answers and copy blocks, and turns on chat and
voice, with GPT-Live 1.2. The text of your panes then goes through OpenRouter to Google, and what
a voice call says of them to OpenAI. If OpenRouter refuses the voice, attach an OpenAI key at
[openrouter.ai/settings/integrations](https://openrouter.ai/settings/integrations), or set
`OPENAI_API_KEY` as well: voice then goes straight to OpenAI, and the rest stays on OpenRouter.

No key? This runs heuristics-only: basic activity and prompt detection, no summaries, answers,
Chat or Voice.

```bash
TMUXRC_NO_LLM=1 TMUXRC_LIVE_MODE=0 uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

## Use your own provider keys directly

To keep your panes' text off OpenRouter, give tmux-rc a Gemini key, a Google Cloud project or a
compatible endpoint. With any one of them set, nothing goes to OpenRouter, even if its key is
set too. Again in a terminal outside
tmux, so no pane shows the keys:

```bash
export GEMINI_API_KEY=your-key       # summaries, answers and chat
export OPENAI_API_KEY=your-key       # optional: voice with GPT-Live
export TMUXRC_LIVE_MODE=1            # chat and voice
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

A Gemini key comes from [aistudio.google.com](https://aistudio.google.com/apikey), with no
Google Cloud project needed. Its free tier works for trying it out, but Google may use
free-tier requests to improve its products, and your pane text is what gets sent, so enable
billing on the key for private work.

## Use Vertex AI instead

Or reach Gemini on Vertex AI: configure a Google Cloud project and durable credentials as
described in [Vertex authentication](design/durable-vertex-auth.md), then supply these
environment variables (Vertex is used whenever `GOOGLE_CLOUD_PROJECT` is set):

```bash
GOOGLE_CLOUD_PROJECT=your-project \
GOOGLE_APPLICATION_CREDENTIALS=/absolute/path/to/service-account.json \
  uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

Pane content is sent to the classifier provider. Classification calls are metered;
the dashboard reports usage. `TMUXRC_NO_LLM=1` disables that pass.

On a Mac, follow [Mac setup](mac-setup.md) to install it and run it as a service. For
configuration, service installation on Linux, and development from a checkout, see the
[repository README](https://github.com/querystory/tmux-rc#run).

## GitHub CLI (optional)

tmux-rc reads pull requests on github.com through [GitHub CLI](https://cli.github.com)
(`gh`). If you do not use GitHub, skip this: panes, summaries, answers, chat and voice do
not need it, and a folder that is not a git repository, or whose remote is on another
host, works like any other.

Without `gh` signed in, work on GitHub pull requests loses only what GitHub itself has to say:

- A pane's **Links** show a pull request as `#123` with its repository, not its title. One
  that merged or closed stays listed, since nothing says it is finished.
- The **Pull requests** page lists what your panes brought by number, all Waiting, with no reviews
  or CI, unless you gave it an export to read (`TMUXRC_PR_EXPORT`). Signed in, it needs no setup.
- In **Old sessions**, a session with pull requests gets no Done or Loose end verdict. Under
  **Idle** its row says "Can't tell: no state from GitHub yet for 1 pull request." instead of
  guessing, as the **Session report** does. One you stop then keeps no verdict, even after
  you sign in.
- The daily and weekly **digest** cannot be built, since it is made of your pull requests.

To set it up, [install `gh`](https://cli.github.com) on the machine the daemon runs on,
then run `gh auth login` there as the user the daemon runs as. Over SSH, choose to log in
with a web browser: it prints a one-time code to enter at github.com from any device. To
use a token instead, put `GH_TOKEN=...` in the `.env` the daemon loads and restart it. That
file is the checkout's `.env`, or `~/.config/tmux-rc/.env` when you run without a checkout;
create it if it is missing, and make it readable only by you (`chmod 600`) before the token
goes in.

tmux-rc sends GitHub only queries, so read access to the repositories you work in is
enough. The digest looks for pull requests you opened or are asked to review, so it needs
your own account, and it also reads their commits, checks and reviews.

Nothing needs a restart after `gh auth login`: a lookup that failed is tried again, a
minute or more later, for every pane still open. If titles still do not appear, the
[service](https://github.com/querystory/tmux-rc#run-it-as-a-service) may not see the `gh`
your shell does. It runs as you, with your home directory, but looks for programs only in
`~/.local/bin`, `/usr/local/bin`, `/usr/bin` and `/bin`, and it does not see variables
your shell exports, such as `GH_TOKEN` or `GH_CONFIG_DIR`. This asks `gh` from where the
service stands:

```bash
systemd-run --user --pipe --wait --quiet \
  --setenv=PATH="$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin" sh -c 'gh auth status'
```

If it says `gh` is not found, link yours into `~/.local/bin`. It does not read the
daemon's `.env`, so a `GH_TOKEN` kept there does not show.

## Connect your phone

The daemon binds to loopback and has no built-in login, so run it only on a machine you
alone use: every other account on the host can reach a loopback port. Put an authenticating front end
in front of it before making it reachable remotely. Follow the [remote access guides](deploy/_index.md)
for Tailscale, Cloudflare Tunnel with Access, and other options.

On iPhone, follow [iPhone setup](iphone-setup.md) to install the PWA, enable push
notifications, and configure Live Mode. [Agent setup](agent-setup.md) covers optional
agent settings that improve the dashboard's observations.

## Move to another machine

`tmux-rc export` writes one `.tgz` with everything another machine needs: the history
database (pane history, plan usage, and the tmux layout, which the new machine then offers
back as a workspace to restore), accounts, mocks, scratch pages, and every `~/.claude*`
and `~/.codex*` dir, so agents can resume their conversations. It runs while the daemon
does. On the new machine, clone the checkout, then:

1. Copy the archive over, stop tmux-rc there if it runs (`systemctl --user stop tmux-rc`),
   and quit every Claude and Codex session there: a running agent rewrites `~/.claude.json`
   and its settings from memory, over what the import put there. The import warns if it
   sees one.
2. `uv run tmux-rc import tmux-rc-export-<host>-<date>.tgz`. Whatever it replaces is kept
   beside it as `*.pre-import-<time>`, and paths under the old `$HOME` are rewritten. If it
   fails part way, it puts back everything it had replaced.
3. `make install-units`, `make install-digest` if you use GitHub, and `make docs` if you serve
   the docs.
   Then `make doctor`, and `make install-agent-hooks` for any Claude Code hook it reports
   missing.

Import only an archive you made yourself: it holds agents' hooks and settings, which run
code on the machine that imports them.

Logins stay out unless asked for: the agents' logins, `~/.claude.json`, the push keys,
`~/.config/tmux-rc` and the checkout's `.env`. Without them, sign in again on the new
machine. Only those are kept out: agents' settings (an `env` block, an `apiKeyHelper`,
Codex's MCP servers' tokens), their conversations and the history database go in by default
and may still hold keys, so treat every archive as private. `--with-secrets` adds the
logins, and the file then holds every sign-in and key: move it in one pipe that never
leaves a file behind, `uv run tmux-rc export --with-secrets -o - | ssh newhost 'cd tmux-rc
&& uv run tmux-rc import -'`. `--no-scratch` and `--no-agents` make the archive smaller.

Settings › **Export all…** makes the same archive from the app: tick the parts to include,
each shown with its size before compression, and download.

## What this website serves

This is the public project website and documentation. Your live dashboard and terminal
controls are served by your own daemon at `/m`; no running agent sessions are hosted here.
