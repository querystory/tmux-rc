---
title: Get started
weight: 1
---

openbus runs on the machine where your tmux sessions live. Open its web app on your
desktop or phone to see what your agents are doing and answer them through chat or
direct dashboard controls.

## Run it

Install tmux 3.4 or newer, Python 3.12 or newer, and [uv](https://docs.astral.sh/uv/).
Keep an existing tmux session running, or start one and launch your preferred agent.
Get a Gemini API key from [aistudio.google.com](https://aistudio.google.com/apikey)
(no Google Cloud project needed), then run:

```bash
GEMINI_API_KEY=your-key uvx --from "git+https://github.com/querystory/openbus.git" openbus
```

Open `http://127.0.0.1:18030/m` on that machine. The key powers the parse model (Gemini
Flash Lite) behind pane summaries, Needs-you answers and copy blocks. The free tier works
for trying it out, but Google may use free-tier requests to improve its products, and your
pane text is what gets sent, so enable billing on the key for private work.

No key? `TMUXRC_NO_LLM=1` in place of `GEMINI_API_KEY` runs heuristics-only: basic
activity and prompt detection, no summaries or answers.

## Use Vertex AI instead

Alternatively, use Vertex AI: configure a Google Cloud project and durable credentials as
described in [Vertex authentication](design/durable-vertex-auth.md), then supply these
environment variables (Vertex is used whenever `GOOGLE_CLOUD_PROJECT` is set):

```bash
GOOGLE_CLOUD_PROJECT=your-project \
GOOGLE_APPLICATION_CREDENTIALS=/absolute/path/to/service-account.json \
  uvx --from "git+https://github.com/querystory/openbus.git" openbus
```

Pane content is sent to the classifier provider. Classification calls are metered;
the dashboard reports usage. `TMUXRC_NO_LLM=1` disables that pass.

For configuration, service installation, and development from a checkout, see the
[repository README](https://github.com/querystory/openbus#run).

## Connect your phone

The daemon binds to loopback and has no built-in login, so run it only on a machine you
alone use: every other account on the host can reach a loopback port. Put an authenticating front end
in front of it before making it reachable remotely. Follow the [remote access guides](deploy/_index.md)
for Tailscale, Cloudflare Tunnel with Access, and other options.

On iPhone, follow [iPhone setup](iphone-setup.md) to install the PWA, enable push
notifications, and configure Live Mode. [Agent setup](agent-setup.md) covers optional
agent settings that improve the dashboard's observations.

## Move to another machine

`openbus export` writes one `.tgz` with everything another machine needs: the history
database (pane history, plan usage, and the tmux layout, which the new machine then offers
back as a workspace to restore), accounts, mocks, scratch pages, and every `~/.claude*`
and `~/.codex*` dir, so agents can resume their conversations. It runs while the daemon
does. On the new machine, clone the checkout, then:

1. Copy the archive over, stop tmux-rc there if it runs (`systemctl --user stop tmux-rc`),
   and quit every Claude and Codex session there: a running agent rewrites `~/.claude.json`
   and its settings from memory, over what the import put there. The import warns if it
   sees one.
2. `uv run openbus import tmux-rc-export-<host>-<date>.tgz`. Whatever it replaces is kept
   beside it as `*.pre-import-<time>`, and paths under the old `$HOME` are rewritten. If it
   fails part way, it puts back everything it had replaced.
3. `make install-units` and `make install-digest`, and `make docs` if you serve the docs.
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
leaves a file behind, `uv run openbus export --with-secrets -o - | ssh newhost 'cd <checkout>
&& uv run openbus import -'`, with `<checkout>` its clone there. `--no-scratch` and
`--no-agents` make the archive smaller.

Settings › **Export all…** makes the same archive from the app: tick the parts to include,
each shown with its size before compression, and download.

## What this website serves

This is the public project website and documentation. Your live dashboard and terminal
controls are served by your own daemon at `/m`; no running agent sessions are hosted here.
