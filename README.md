# tmux-rc

[Website & documentation](https://querystory.github.io/tmux-rc/)

Steer your coding agents, don't scroll them. tmux-rc reads every agent in your tmux —
Codex, Claude Code, Gemini CLI, OpenCode, omp, Freehand, Copilot CLI, Qwen Code, or any
other program that prints text — and turns each question into a card you answer with a
tap, from your phone or desk. A small local service reads a `tmux` pane, figures out
what's happening, and shows a phone-native dashboard: status at a glance, alerts when an agent is blocked on
a question, tappable answers, and a snapshot timeline. [Which agents, and how
well](docs/agents.md).

**Away for the holidays?** Your agents keep working while you are away from the laptop: a
pane that needs you notifies your phone, and you answer it with a tap. And when the machine
reboots, the app offers the fleet back: one tap rebuilds the sessions, windows and splits
you leave ticked, with Claude Code, Codex and omp agents resumed into the conversations
the `agent-history` helper recorded before the reboot ([how](#reboot-without-losing-your-fleet), [service
install](#run-it-as-a-service)).

## Quick start

Two lines, on the machine where your tmux runs, with a key from
[openrouter.ai/settings/keys](https://openrouter.ai/settings/keys). Use a terminal outside tmux:
tmux-rc has a model read every tmux pane, and a key typed in one would be read too. (An
`export` also stays in your shell's history: the clone install keeps the key in a file.)

```bash
export OPENROUTER_API_KEY=your-key
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

Then open <http://127.0.0.1:18030> in a browser on that machine. That one key turns on
everything that needs a model: summaries, detected questions with answers you tap, chat, and
voice with GPT-Live 1.2. The text of every pane on this tmux server then goes through
OpenRouter to Google's Gemini, which reads it, and what a voice call says of them to OpenAI.
If OpenRouter refuses the voice, attach an OpenAI key at
[openrouter.ai/settings/integrations](https://openrouter.ai/settings/integrations).

Nothing to watch yet? `tmux new -d -s work` starts a session. `uvx` comes with
[`uv`](https://docs.astral.sh/uv/), and the [clone install](#install-it-from-a-clone) below
has install lines for it, `tmux` and `git`. To keep tmux-rc running after a reboot, clone it and
[run it as a service](#run-it-as-a-service).

### Or use your own provider keys directly

Just as good, and the way to go if your panes' text should not pass through OpenRouter: tmux-rc
then talks to Google and OpenAI itself. **Set either of the first two and nothing goes to
OpenRouter,** even if its key is set too.

| Set | For | |
| --- | --- | --- |
| `GEMINI_API_KEY` | summaries, answers, chat | a key from [aistudio.google.com](https://aistudio.google.com/apikey), no Google Cloud project. Google may use free-tier requests to improve its products: enable billing on the key for private work |
| `GOOGLE_CLOUD_PROJECT` | the same, on Vertex AI, and Gemini voice | for an org that already bills AI through Google Cloud ([setup](#run)). It wins over a Gemini key |
| `OPENAI_API_KEY` | voice with GPT-Live 1.2, straight to OpenAI | beside one of the two above, or an OpenRouter key, which does the background reading. A call sends your panes' text to OpenAI |

Chat and voice also want `TMUXRC_LIVE_MODE=1` here. `ANTHROPIC_API_KEY` or Azure OpenAI add
more models to them, and any [compatible endpoint](#config-env), a local one included, can do
the reading. For example, again in a terminal outside tmux:

```bash
export GEMINI_API_KEY=your-key OPENAI_API_KEY=your-key TMUXRC_LIVE_MODE=1
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

**No model at all?** This sends pane text to none: every pane, its live terminal and manual
control still work, with limited status hints. The first setting turns off the background
reading, the second Chat and Voice.

```bash
TMUXRC_NO_LLM=1 TMUXRC_LIVE_MODE=0 uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

### Install it from a clone

For daily use (verified on Ubuntu 24.04 and Fedora; on a Mac,
follow [Mac setup](docs/mac-setup.md)):

```bash
# 1. Prerequisites: tmux 3.4+, Python 3.12+, git, curl and uv
sudo apt update && sudo apt install -y tmux git curl python3   # Ubuntu 24.04+, Debian 13+
sudo dnf install -y tmux git curl python3                      # Fedora
tmux -V                                                        # older releases ship tmux below 3.4
curl -LsSf https://astral.sh/uv/install.sh | sh
export PATH="$HOME/.local/bin:$PATH"                           # where uv lands; or open a new shell

# 2. Clone and run
git clone https://github.com/querystory/tmux-rc.git
cd tmux-rc
uv sync
tmux new -d -s work          # skip it if tmux is already running
TMUXRC_NO_LLM=1 uv run python -m openbus.server    # then open http://127.0.0.1:18030

# 3. Add a model key, for summaries and tappable answers. Stop the server (Ctrl-C), then:
mkdir -p ~/.config/tmux-rc
(umask 077; touch ~/.config/tmux-rc/openai.env)    # owner-only from the start; an existing file is kept
chmod 600 ~/.config/tmux-rc/openai.env
${EDITOR:-nano} ~/.config/tmux-rc/openai.env       # add OPENROUTER_API_KEY=your-key, or your own
                                                   # providers' keys (above), one to a line
uv run python -m openbus.server                    # no TMUXRC_NO_LLM this time
```

Every key goes in that file, whichever provider it is for: the service reads it too, and does
not see what your shell exports. An editor keeps the key out of your shell history and the
other keys in the file as they were. In another terminal, attach to the session (`tmux attach -t work`,
or one of your own from `tmux list-sessions`) and start an agent in it (codex, claude,
gemini, opencode, anything) to see it on the dashboard. Still without a key when you
install the service? Put `TMUXRC_NO_LLM=1` in the checkout's `.env` first, since the unit
does not inherit what you typed in front of a command, and take it out again (then
restart) when you add a key: the flag wins over a key. Next: [reach it from your
phone](#run), [keep it running as a service](#run-it-as-a-service), and
[notifications](#phone-notifications-chat-and-voice). The daemon has no login of its own:
read the warning under [Run](#run) before you open it up to anything but this machine.

GitHub CLI (`gh`) is optional: signed in, it adds the state of your panes' pull requests
(reviews, open threads, CI) and the digest ([how to set it up](docs/getting-started.md#github-cli-optional)).

## What it does

- **Drive tmux from anywhere.** Every pane, any agent, from a phone or a browser: the live
  terminal, tappable answers to its questions, and the keys a phone keyboard lacks.
- **Talk to your fleet.** A plain-English summary of every pane, and a chat or voice
  conversation that relays your instructions and reports back
  ([Live Mode](docs/design/live-mode.md)). In a [Dive](docs/design/dive-mode.md) the voice
  works the whole desktop app itself while you watch from your phone.
- **Reboot without losing your fleet.** Sessions, windows, splits and names come back, and
  each agent resumes its own conversation, in one tap
  ([below](#reboot-without-losing-your-fleet)).
- **Review agents' work.** Where it happens: [Scratch](docs/scratch.md) pages are files on
  the machine your agents run on, with nothing to upload and no hosted, vendor-locked
  service. Artifacts for any model or harness: planning docs, drafts, mocks and reports, as
  HTML or in a Markdown viewer with tables, mermaid and callouts ([below](#review-agents-work)).
- **Compare agents side by side.** One prompt to two to four agents or models at once, each
  in its own worktree of the same commit. See what each one built, and how long it took
  and what it spent where its agent records that. A quick read says where they agree, where
  they differ and which it would pick ([below](#compare-agents-side-by-side)).

<p align="center">
  <img src="docs/img/eyes-on-screen.svg" alt="Three tmux panes on a desk run Codex, a shell and Claude Code. A model reads each one. Away from the desk, the Claude pane reaches the phone as a Needs you card asking whether to merge a pull request, with Merge and Not yet buttons, and the answer is typed back into the pane. Below, the rest of the app: Live mode answering a spoken question, Chat proposing a message for approval, the fleet graph, plan usage with a forecast, the activity dashboard, Scratch pages and restore after a reboot." width="382">
</p>

<p align="center"><em>A terminal only helps while you sit in front of it. Away from the desk, a model keeps
its eyes on every pane and tells you what each one says. Answer with a tap, talk it over in Live mode or chat,
and see the whole fleet at a glance.</em></p>

<p align="center">
  <img src="docs/img/mobile-list.png" alt="The phone session list: every tmux pane grouped by session, each row showing the agent's name, its state badge, and a one-line summary of what it is doing" width="240">
  <img src="docs/img/one-tap-pane.png" alt="Needs you in an agent's overview: it asks whether to merge two green, reviewed PRs, with a summary, both answers as buttons, and both PRs under Links with their titles" width="240">
  <img src="docs/img/mobile-scratch.png" alt="The Scratch tab on the phone: cards with a thumbnail of each page, its title, a one-line description, when it was made and which session made it; one card is marked Updating" width="240">
</p>

<p align="center"><em>Every agent at a glance, answers in one tap, and the pages they made.</em></p>

<p align="center">
  <img src="docs/img/hero.png" alt="The wide layout: the session list on the left with panes that need you highlighted, one pane's live terminal in the middle, and its Overview on the right with the headline, summary, links, tasks and sub-agents">
</p>

<p align="center">
  <img src="docs/img/mobile-pane.png" alt="A single pane on the phone: headline, plain-English summary, the model and how much of its context window is used, the sub-agents it spawned, a timestamped activity list, and a box to message the pane" width="280">
</p>

<p align="center"><em>Every screenshot here is the real UI rendering an invented fleet (<code>make screenshots</code>). The phone UI at <code>/m</code>. Left: every pane on the tmux server, grouped by state (Needs&nbsp;you, Working, Quota&nbsp;blocked, Just&nbsp;finished, Idle) or by session; the tab bar switches between Dashboard, Usage, Sessions, Needs&nbsp;you and Scratch, and the menu (☰) holds Chat, Voice and Settings. Right: one pane's Overview — what the agent is doing, and a composer to answer it.</em></p>

The Overview also lifts what the agent printed for you to use elsewhere: a commit
message, a command, a token, each under **From the terminal** with a **Copy** button. The
composer attaches any file from the phone, not only photos; the pane receives a path the
agent can open. Pane rows and places are links, so a middle or Ctrl-click opens one in a
new tab. Share a link from another app into a pane and the list asks which pane
([how](docs/iphone-setup.md#share-a-link-into-a-pane)).

<p align="center">
  <img src="docs/img/mobile-copy-block.png" alt="A pane's Overview on the phone with From the terminal: a commit command and a push command, each in a code block with a Copy button" width="240">
  <img src="docs/img/mobile-attach.png" alt="The phone composer with a file attached: a checkout-trace.zip chip in the message box, ready to send to the pane" width="240">
  <img src="docs/img/mobile-new-session.png" alt="The New session sheet on the phone: Session, Chat and Voice at the top, a session picker, then Claude, Codex, OpenCode, omp, Freehand, Gemini, Antigravity and Shell, each with a + button" width="240">
</p>

Switch a pane to the **Terminal** tab for the live screen, plus a key row for the
keystrokes a phone keyboard can't send (Esc, Tab, arrows, Page Up/Down, Enter, Ctrl
chords and the tmux prefix):

<p align="center">
  <img src="docs/img/mobile-terminal.png" alt="The Terminal tab on the phone, showing the live tmux pane rendered in colour above a horizontally scrolling row of Esc, Tab, arrow, Enter and Ctrl key buttons" width="280">
</p>

On a wide window the same page lays out as three columns — the session list, the
pane's Overview, and its live terminal — and `/` redirects to it. Start something new
without touching the machine: tap **+** (**New session**) beside Sessions and pick
**Session** (an agent or shell in a new tmux window, in an existing session or a new one
from a directory; `TMUXRC_LAUNCHERS` sets the agent choices), **Chat** or **Voice**
([Live Mode](docs/design/live-mode.md)). Agents' previews live under **Scratch**, and a
page can be pinned to the app's menu: [docs/scratch.md](docs/scratch.md).

**Why not `/remote-control`?** Every vendor's coordination story stops at its own
walls, and Claude Code's remote control is the clearest example: it is locked to the
Anthropic API (no Bedrock/Vertex) and only drives Claude Code. tmux-rc observes the
*terminal*, so it's vendor-agnostic on both axes — any agent, any model provider for
the summarization pass. See [`docs/PRD.md`](docs/PRD.md) and [`docs/design/overview.md`](docs/design/overview.md).

## Reboot without losing your fleet

A reboot, a crash or a `tmux kill-server` takes every session with it, and rebuilding forty
agents' windows by hand, then finding each one's conversation again, is an afternoon. So
tmux-rc records the workspace as it runs: the layout once a minute, and which conversation
each agent pane holds. When that tmux server is gone, the app offers it back.

<p align="center">
  <img src="docs/img/website-restore.png" alt="The Restore view after a reboot: two sessions with their windows and panes, each agent with its conversation's title, directory, idle time at shutdown and cost; most are ticked, a long-idle agent and a plain shell are not, and an agent already running elsewhere is greyed out with the reason">
</p>

- **What comes back:** each session, its windows at their numbers, the splits and their
  sizes, hand-set names, zoom and focus, at the window size it had. Every pane starts in
  its directory, and each agent resumes into its own conversation on the account it ran on.
- **What's ticked:** agents active recently, or waiting on you. A long-idle agent and a
  plain shell are there to tick but start unticked; one already running elsewhere, or
  whose directory or conversation is gone, is greyed out with the reason.
- **Nothing comes back without your tap,** which names the count ("Restore 5 agents in 2
  sessions"). **Start fresh** drops the offer.

Why it works this way: [docs/design/reboot-restore.md](docs/design/reboot-restore.md).

## Review agents' work

Scratch is Artifacts for any agent: you review the planning docs, drafts, mocks and reports
your agents make where the work happens, on their own machine. It is a folder on your own machine that any agent
in any pane writes pages into, and the daemon serves it at `/scratch/` behind the same
front door as the app, so a page is on your phone with no second server or tunnel.

<img src="docs/img/wide-scratch.png" alt="Scratch in the wide layout: a grid of cards beside the session list, each with the page's thumbnail, title, description, the agent and account that made it linked to its pane, and when it was made and updated; one card is marked Updating">

<p align="center">
  <img src="docs/img/mobile-scratch-page.png" alt="A scratch page open in the app's viewer, with a message box at the bottom addressed to the pane that made it, a Screenshot attached chip and a Send button" width="280">
</p>

- **A gallery that knows the fleet.** Each card shows a thumbnail, a title and which session
  made the page, linked to that pane while it runs; a pane's overview lists its pages.
- **A link before the page.** An agent writes the folder's `meta.json` first, so the link
  shows **In progress** and turns into the page when it lands, with a push. A page being
  revised reads **Updating**, and a Markdown page reloads itself when done.
- **Reply to the maker.** The viewer's message box goes to the agent that wrote the page,
  with a screenshot of the page at your screen's width.

### Where the work happens

You review a page on the agents' own machine, beside the repo, the build and the pane that
made it. There is nothing to upload and no hosted service in between, so private work can
go there (only a page without a description has its text sent to the parse model, for one
sentence). And nothing locks you to a vendor: any model, any harness, any script that writes
a file can publish one. The full comparison with claude.ai Artifacts, and setup:
[Scratch](docs/scratch.md#scratch-and-claudes-artifacts).

## Compare agents side by side

Which agent, or which model, is best at your work? Leaderboards rank them on other people's
tasks, and your own history says little, since each agent got different work. The fair test
is the same prompt, from the same commit, at the same moment, with you choosing the result.
tmux-rc runs that test for you, from the phone.

<img src="docs/img/website-compare.png" alt="A comparison in the wide layout: the prompt asked for a service map prototype, and three cards, Claude, Codex and Antigravity, each show a thumbnail of the page its agent built, its title and description, its time and tokens, and Open pane and Pick buttons; below them the Compare these box with Quick read and Send to an agent">

- **One prompt, several agents.** In New session, tap **Compare several agents**, write the
  prompt once and add two to four entries: different harnesses, or one harness on two
  models, each on an account of its own if you have several.
- **Each in its own copy.** Every agent works in a git worktree of one pinned commit, on a
  branch of its own, so none edits another's files. Only the files are separate: each is
  told not to push or deploy, and the sheet says so before you start.
- **Results you can see.** Each card leads with what its agent made: its Scratch pages as
  thumbnails with their titles and descriptions (with Scratch set up, every agent is asked
  for a short report page). Without a page it shows the agent's closing message or its
  pane's last headline where there is one. An agent that exited shows its exit code and
  whatever it last printed, and one with nothing at all to show says so. Time and tokens come from the agent's own records, where it keeps
  them (Claude, Codex, Freehand and Antigravity do).
- **Compare these.** Once two agents have a page or a closing message, and a model is set
  up, one tap under the cards gets a quick read of the results: where the agents agree,
  where they differ, what only some of them noticed, and, set apart, which one the model
  would pick and why. A phone shows the short summary, each split with the answers it has;
  a wide screen shows a table with the quote under each answer it has. The model is
  not told which agent is which, and a finding whose quote is not in that agent's own words
  is dropped. **Send to an agent**, also once two have results, starts an agent of your
  choice on the same commit to review them in depth: it can open their pages and folders and check what they
  claim, and writes its review as a Scratch page, or as its closing message without Scratch.

<img src="docs/img/website-compare-read.png" alt="Compare these in the wide layout: a table with a column for Claude, Codex and Antigravity. Under They split on, how each prototype shows a service's health and whether it shows the last deploy, each answer with its quote; under They agree on, that checkout-api is failing; under Only some noticed, its open alerts. Below, Its opinion: it would pick Claude, and a Send to an agent button">

- **Pick one, then keep going.** Pick records your choice and merges nothing. **Continue
  with** takes you to that agent: its pane, or its conversation resumed in its worktree for
  the agents that can resume one.
  When it has commits to push, a request to push the branch and open a pull request waits in
  the composer, unsent.

Why it works this way: [docs/design/side-by-side.md](docs/design/side-by-side.md).

> **Status.** In daily use on real fleets: every pane on the server is watched,
> classified and answerable from the phone, with push notifications, chat and voice over
> the fleet, restore after a reboot, scratch previews, agent accounts and a history
> dashboard. It is a single-user tool with no authentication of its own (see
> [Run](#run)); the [PRD](docs/PRD.md)'s non-goals stay out of scope.

Running dozens of agents? [Running a big fleet](docs/big-fleet.md) covers plan usage across
every agent, what to do when a plan runs out, and stopping old sessions to get memory back.

[Why tmux-rc](docs/comparisons/_index.md): the existing tmux workflow we wanted to
keep, the requirements other tools left open for us, and the alternatives we researched.

Want to help? [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, checks and what makes a PR easy to merge.

## Run

[Quick start](#quick-start) has the install commands; this section is the detail behind
them. Prereqs: `tmux` 3.4+, Python 3.12+, [`uv`](https://docs.astral.sh/uv/), and a way to reach
Gemini Flash Lite for the classification pass. The simplest is an **OpenRouter key**,
`OPENROUTER_API_KEY`, used only while neither Google route nor a compatible endpoint is set.
To reach Google directly instead, the simplest is a **Gemini API key**: get one at
[aistudio.google.com](https://aistudio.google.com/apikey) and put `GEMINI_API_KEY=…` in
`~/.config/tmux-rc/openai.env` (mode 600, outside every checkout; Quick start step 3 creates
it), with no Google Cloud project needed. With no classifier configured at all, start the
daemon with `TMUXRC_NO_LLM=1`: without it every classify attempt logs an error. The free tier works for trying it out, but Google may use free-tier requests to improve
its products, and your pane text is what gets sent, so enable billing on the key for private
work. The alternative is Vertex, which takes over whenever
`GOOGLE_CLOUD_PROJECT` is set and suits an org that already bills AI through GCP. Because the
daemon runs unattended for long stretches, Vertex authenticates with a long-lived **service-account
key** rather than developer ADC (which expires and needs a browser reauth — see
[docs/design/durable-vertex-auth.md](docs/design/durable-vertex-auth.md)). Point
`GOOGLE_APPLICATION_CREDENTIALS` at the key file — an **absolute** path, since google-auth
does not expand `~` (`.env.example` has the mint command).

**Live Mode (voice) with GPT-Live:** set `OPENAI_API_KEY` and `TMUXRC_LIVE_MODE=1`, and
voice uses `gpt-live-1.2` by default. An OpenRouter key in use needs neither: it turns Live
Mode on and reaches the same voice. With no key for it, voice falls back to Gemini on Vertex ([details](docs/design/live-mode.md#gpt-live)).

```bash
uv sync
cp .env.example .env          # optional, and works unedited: uncomment what you want to change
                              # (for Vertex, its three lines: project, region, key file)

# In another terminal, start a tmux session and run an agent in it:
tmux new -s work
#   ... run codex / claude / gemini / opencode / anything ...

# Start tmux-rc (config is loaded from .env automatically):
uv run python -m openbus.server
# or, with no classifier configured:
TMUXRC_NO_LLM=1 uv run python -m openbus.server
```

Then open <http://127.0.0.1:18030> on that machine: `/` redirects to the app at `/m/`.

> **The daemon has no authentication, so run it only on a single-user machine.** There is
> no login, no API key, no token — any client that can reach the port can call the API, and
> `POST /api/panes/{id}/send` types into a real terminal. It binds `127.0.0.1:18030`, but
> a loopback bind is not a permission check: anyone who can reach that port can control
> your terminal, which on a shared host means every other account on it.

To browse it from a phone on the same network, bind the machine's LAN address and allow
that origin, then open `http://<machine-lan-ip>:18030` (on the machine itself too:
loopback no longer answers). In the environment or in the `.env` the daemon loads (the
checkout's, or `~/.config/tmux-rc/.env` when run without cloning), here for a machine at
`192.168.1.20`:

```dotenv
TMUXRC_HOST=192.168.1.20
TMUXRC_ALLOWED_ORIGINS=http://192.168.1.20:18030
```

Without `TMUXRC_ALLOWED_ORIGINS` the page loads but anything you send from it is refused
with 403 `Browser origin is not allowed`. Binding `TMUXRC_HOST=0.0.0.0` instead listens on
every interface the machine has, trusted or not, and then also requires
`TMUXRC_ALLOWED_HOSTS=192.168.1.20`: without it every request to that address is refused
with HTTP 400 `Host is not allowed`. Either way this hands the same control to everyone
who can reach the port, and the allow-lists are not access control, so only do it on a
network you trust and firewall port 18030 to it. Plain HTTP at a LAN address is for
browsing and manual control: browsers offer push notifications and the microphone only
over HTTPS, so for those use one of the authenticated HTTPS routes below, and go back to
the loopback bind when you do, so nothing bypasses its login. For access from anywhere else, put something
authenticating in front of it: see [docs/deploy/](docs/deploy/) — Tailscale keeps it off
the public internet entirely, and there's a step-by-step Cloudflare Tunnel + Access
runbook if you need a public hostname.

### Run it as a service

Long term you don't want the daemon living in a terminal that might close — it should
survive reboots and restart itself if it dies. `systemd --user` units for the daemon and
the tunnel client ship in [`deploy/systemd/`](deploy/systemd/). On a Mac, use a LaunchAgent
instead: see [Mac setup](docs/mac-setup.md#run-it-as-a-service).

```bash
# first: your model key in ~/.config/tmux-rc/openai.env (step 3 of the clone install)
make install-units                        # copy units, enable + start them, enable-linger
make install-digest                       # optional, needs gh: daily + weekly digest pages and the Digest card
make install-agent-hooks                  # Claude Code hooks: agent-history index + safety guard
make link-instructions                    # optional: one AGENTS.md for Claude, Codex, Gemini, agy, opencode, omp, Freehand
make doctor                               # what this host is missing (hooks, guard, units)
journalctl --user -fu tmux-rc             # daemon logs (replaces watching a pane)
systemctl --user restart tmux-rc          # after a git pull or a .env change
systemctl --user restart tmux-rc.target   # both halves (daemon + tunnel)
```

`make install-units` stamps the unit's `WorkingDirectory` with the checkout you run it
from, so it works wherever you cloned, and builds the `agent-history` helper when Go is
installed. On a host with an encrypted `$HOME`, install with `make install-units
LINGER=0`: lingering units would crash-loop before you log in.

**Exposing it off-LAN** is optional and yours to choose — this repo doesn't ship a tunnel.
`tmux-rc-tunnel.service` is a slot for whichever reverse-tunnel client you use
(cloudflared, tailscale funnel, frp, something in-house): point its `ExecStart` at the
binary, put the client's config in `~/.config/tmux-rc/tunnel.env` (see
[`deploy/tunnel.env.example`](deploy/tunnel.env.example)), then
`systemctl --user start tmux-rc-tunnel`. The unit stays inactive until that file exists,
so you can ignore it entirely on a LAN-only setup. Whatever you pick should
**authenticate** — the daemon itself has no auth.

### Phone: notifications, Chat and Voice

Install the app from your daemon's address ([Install the client](docs/client-setup.md)),
then turn on **Push notifications** in its Settings: a pane that **Needs you** notifies
every subscribed device, and a tap opens that pane. iOS grants Web Push only to an
installed Home Screen app, so follow [iPhone setup](docs/iphone-setup.md) there; it also
covers Voice (Live Mode), lock-screen behaviour and what triggers a notification.

The checkout *is* the deploy — the unit runs this directory and loads its `.env`, so
upgrading is `git pull` + `restart`. For iterating on the daemon itself, stop the unit
and run `make dev` in a pane as usual; the two modes share the same command and config.
See [docs/design/deployment.md](docs/design/deployment.md) for why user units + linger
(and not containers, system units, or a supervising parent).

### Run without cloning

`uv` installs straight from the git repo — no manual clone or checkout to
manage. The wheel bundles the phone UI, so this is fully self-contained (`tmux-rc` is a
console script; reload defaults off when installed). You still need `tmux` and, for
summaries and answers, a model key or Vertex credentials **on the machine** — `uvx`
fetches the code, not your credentials. An OpenRouter or Gemini key in `~/.config/tmux-rc/openai.env`
([clone install](#install-it-from-a-clone) step 3) is read here too, with nothing else to set; with no
credentials at all, add `TMUXRC_NO_LLM=1` as Quick start does.

```bash
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
# or pin a branch/tag/commit:
uvx --from "git+https://github.com/querystory/tmux-rc.git@main" tmux-rc
```

The `docs/` site is checkout-only (not bundled); the phone dashboard and API work
without it.

Open <http://127.0.0.1:18030> once it is up.

**Setting the env vars.** There's no repo-root `.env` here, so for Vertex or any other
setting use one of (real shell env vars always win, `.env` never overrides them):

```bash
# 1. Exported shell env vars (simplest, persists across runs in the shell):
export GOOGLE_CLOUD_PROJECT=your-gcp-project
export GOOGLE_APPLICATION_CREDENTIALS=/abs/path/to/sa-key.json   # absolute — no ~
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc

# 2. Inline, for a one-off run:
GOOGLE_CLOUD_PROJECT=your-gcp-project \
GOOGLE_APPLICATION_CREDENTIALS=/abs/path/to/sa-key.json \
  uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc

# 3. ~/.config/tmux-rc/.env, the file an installed daemon loads when there is no
#    checkout: create it with GOOGLE_CLOUD_PROJECT + GOOGLE_APPLICATION_CREDENTIALS (see
#    the table below and `.env.example` in the repo)
uvx --from "git+https://github.com/querystory/tmux-rc.git" tmux-rc
```

> `GOOGLE_APPLICATION_CREDENTIALS` **must be an absolute path** — google-auth does not
> expand `~`. With no key or Vertex creds at all, `TMUXRC_NO_LLM=1` runs heuristics-only,
> with no summaries or answers (see the table below). All other `TMUXRC_*` vars work the same way.

### Config (env)

Loaded from `.env` at startup (real shell env vars still override). See `.env.example`.

`TMUXRC_SUMMARY_LANGUAGE` accepts any BCP-47 tag or language name. The eight built-in
names — English, German, French, Spanish, Japanese, Simplified Chinese, Traditional
Chinese and Portuguese — are conveniences, not a closed list. Any other value is sent
to the model unchanged (for example `ko`, `Korean`, `한국어`).

| var | default | meaning |
| --- | --- | --- |
| `OPENROUTER_API_KEY` | — | one key for everything: the LLM pass, Chat and Voice (which it turns on). Nothing goes to it while `GOOGLE_CLOUD_PROJECT`, `GEMINI_API_KEY` or a compatible endpoint is set. An OpenAI, Anthropic or Azure key does its own job, voice or chat, and leaves the rest to it. To keep it, use `~/.config/tmux-rc/openai.env` (mode 600), not `.env` |
| `GEMINI_API_KEY` | — | AI Studio key for the LLM pass, straight to Google, no GCP project needed. Used only when `GOOGLE_CLOUD_PROJECT` is unset. Keep it in `~/.config/tmux-rc/openai.env` (mode 600), not `.env` |
| `GOOGLE_CLOUD_PROJECT` | — | GCP project for Vertex, the alternative to `GEMINI_API_KEY`; when set, Vertex is used |
| `GOOGLE_APPLICATION_CREDENTIALS` | — | absolute path to the Vertex service-account key ([why](docs/design/durable-vertex-auth.md)) |
| `VERTEX_AI_REGION_GEMINI` | `global` | Vertex region |
| `TMUXRC_GEMINI_MODEL` | `gemini-3.1-flash-lite` | the classifier model; on OpenRouter, any of its model ids works too. A comparison's quick read uses `gemini-3.8-flash` instead (its box says about what one costs), or a compatible endpoint's own model where one is set |
| `TMUXRC_LLM_API` | unset | `openai` for Chat Completions or `anthropic` for Messages. With these settings unset or blank, the classifier uses Vertex or AI Studio, or OpenRouter when neither is set and its key is |
| `TMUXRC_LLM_BASE_URL` | unset | API base URL including any path prefix |
| `TMUXRC_LLM_MODEL` | unset | model ID as advertised by the configured endpoint |
| `TMUXRC_LLM_API_KEY` | unset | dedicated optional key for the configured endpoint. Keep it in `~/.config/tmux-rc/openai.env` (mode 600) |
| `TMUXRC_IN_PER_M` / `TMUXRC_OUT_PER_M` | Gemini `0.25` / `1.50`, compatible endpoints `0` / `0` | estimated USD per 1M input/output tokens. Compatible endpoints use a flat input rate including cached tokens |
| `TMUXRC_LLM_TIMEOUT_MS` | `20000` | HTTP timeout in milliseconds. The overall call deadline adds 10 seconds |
| `TMUXRC_NO_LLM` | unset | `1` runs heuristics-only (no model calls) |
| `TMUXRC_SUMMARY_LANGUAGE` | unset (English) | language for model-written summaries: any BCP-47 tag or language name. Built in: English, German, French, Spanish, Japanese, Simplified Chinese, Traditional Chinese and Portuguese; other values pass through unchanged |
| `TMUXRC_SUMMARY_UNVIEWED_S` | unset (300) | seconds between session-summary rereads of a busy pane while nobody has the app open and visible; under 300 keeps 300 |
| `TMUXRC_TARGET` | unset (all panes) | watch one pane: a pane id (`%3`) or `session:window[.pane]` by index. The derived labels `.env.example` describes also work; a card's title does not |
| `TMUXRC_TMUX_SOCKET` | unset (default server) | a `tmux -L` socket name, for a dev daemon that must not touch your real server |
| `TMUXRC_HOST` / `TMUXRC_PORT` | `127.0.0.1` / `18030` | HTTP bind |
| `TMUXRC_HOST_NAME` | the hostname, up to its first dot | this machine's name at the end of each app tab's title, to tell machines apart |
| `TMUXRC_ALLOWED_HOSTS` | loopback names and the bind address | extra `Host` names the daemon answers to, comma-separated: the tunnel's upstream host, a LAN name |
| `TMUXRC_ALLOWED_ORIGINS` | the local origins on `TMUXRC_PORT` | extra browser origins allowed to write and open Live sockets: your tunnel's `https://host`. Not auth |
| `TMUXRC_TUNNEL_SECRET_FILE` | unset | opt-in: the tunnel client must echo this file's secret before its `X-Tunnel-User` is trusted ([SECURITY.md](SECURITY.md)) |
| `TMUXRC_AUDIT_KEYS` | `1` | `0` logs actions without the keys typed (no-echo passwords would otherwise reach the journal) |
| `TMUXRC_API_DOCS` | unset | `1` serves `/apidocs` and `/apiredoc` (they load third-party JS); `/openapi.json` is always on |
| `TMUXRC_DOCS_DIR` | `docs-site/serve` beside the package | the built docs site served at `/docs/` (`make docs`); absent = no Docs button |
| `TMUXRC_ENTER_SETTLE_S` | `0.3` | pause between typed text and the Return that submits it; agent TUIs read a Return inside a paste burst as a newline. Raise it if a TUI swallows submits, `0` disables |
| `TMUXRC_LAUNCHERS` | Claude, Codex, OpenCode, omp, Freehand, Gemini, Antigravity, Copilot, Grok, Qwen Code, Devin, Amp, Droid, Kiro, Auggie, Shell | New session entries, inline JSON or a path to it: `[{"label":"Codex (high)","command":"codex -c model_reasoning_effort=high","icon":"codex"}]`. `icon`: a built-in logo (claude/codex/gemini/antigravity/opencode/omp/freehand/copilot/grok/qwen/devin/amp/droid/kiro/auggie/shell) or an image URL; `provider` (`claude`/`codex`/`antigravity`) picks whose [accounts](docs/design/agent-accounts.md) it runs on when the icon does not say; `models` (a list) replaces the ones a [side-by-side run](docs/design/side-by-side.md) offers |
| `TMUXRC_LIVE_MODE` | unset (off; on while an OpenRouter key is in use) | `1` enables Chat and Voice ([Live Mode](docs/design/live-mode.md)) |
| `TMUXRC_LIVE_REGION` | `us-central1` | Vertex region for voice models (needs one that serves them; not `global`) |
| `TMUXRC_LIVE_MODELS` | Gemini 2.5 voice on Vertex, plus the chat defaults | the models Chat and Voice offer, inline JSON or a path (`.env.example` has the shape, backends and rates) |
| `GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `AZURE_OPENAI_API_KEY` + `AZURE_OPENAI_ENDPOINT` | — | keys for the other Live backends, read from `~/.config/tmux-rc/openai.env`, never `.env`; Chat lists the models that can run, and the voice picker greys a configured one that can't, with what it needs |
| `TMUXRC_GPT_LIVE_VOICE` / `TMUXRC_GPT_LIVE_BACKEND` | `marin` / `gpt-5.6-luna`, in a Dive `gpt-6-luna` | GPT-Live's voice and backend model; `OPENAI_API_KEY` makes GPT-Live 1.2 the default voice model ([details](docs/design/live-mode.md#gpt-live)); `TMUXRC_GPT_LIVE_{INPUT,CACHED,OUTPUT}_PER_M` price a backend override |
| `TMUXRC_PUSH_SUBJECT` | `mailto:tmux-rc@openbus.io` | VAPID contact; a real `mailto:`, or Apple rejects delivery |
| `TMUXRC_PUSH_ALLOWED_HOSTS` | Apple, Google, Mozilla, Microsoft relays | push endpoints accepted at subscribe, hosts or `.suffix`es |
| `TMUXRC_SCRATCH_DIR` | unset (not served) | directory served read-only at `/scratch/` for agents' previews — [docs/scratch.md](docs/scratch.md) |
| `TMUXRC_SCRATCH_ADVERTISE` | unset (off) | `1` exports the scratch dir and URLs to tmux's global environment, so agents in new panes find it |
| `TMUXRC_SCRATCH_URL` | unset | the URL you open tmux-rc at, plus `/scratch`, advertised with the dir |
| `TMUXRC_THUMB_BROWSER` | Playwright's bundled headless Chromium | the browser that renders scratch thumbnails; never your own profile |
| `TMUXRC_MENTIONS_DIR` | unset (off) | a folder of Markdown notes: a line starting `@claude <request>` (or `@codex`, `@gemini`, `@omp`) in one of its `.md` files opens a window with that agent started on the request, once; the menu's Notes shows the folder and adds lines to its inbox — [docs/design/mention-trigger.md](docs/design/mention-trigger.md) |
| `TMUXRC_NOTES_INBOX` | `inbox.md` | the `.md` file (no part of its path hidden) under `TMUXRC_MENTIONS_DIR` that Notes' box appends a line to; Notes opens the folder's `index.md` |
| `TMUXRC_HISTORY_DB` | `~/.local/state/tmux-rc/history.sqlite3` | the history database (pane history, usage, layouts for restore) |
| `TMUXRC_AGENT_HISTORY` / `AGENT_HISTORY_DIR` | on `PATH` or `~/.local/bin` / `~/agent-history` | the `agent-history` binary Chat uses to find past conversations, and its index |
| `TMUXRC_PREFER_IPV4` | `1` | outbound connections prefer IPv4; `0` if your v6 works and v4 does not |
| `TMUXRC_RELOAD` | `1` from a checkout, `0` installed | restart on source changes (`make dev`); the unit sets `0` |
| `TMUXRC_LOG_LEVEL` | `INFO` | daemon log level |
| `TMUXRC_METRICS_LOG` | `/tmp/tmux-rc-metrics.jsonl` | per-call cost ledger (JSONL): tokens, cost and errors, no pane text |
| `TMUXRC_LLM_LOG` | unset (off) | a file to trace the model's inputs and outputs to, for debugging. It holds pane text: owner-only, and emptied whole by Expunge. Past 20 MB it starts over, keeping the first full log beside it as `<file>.1`. Older versions always wrote `/tmp/tmux-rc-llm.log`; tmux-rc no longer touches that file, Expunge included, so delete it if you don't want it |
| `OTEL_EXPORTER_OTLP_ENDPOINT` / `OTEL_EXPORTER_OTLP_HEADERS` | unset | OTLP/gRPC receiver for per-call telemetry, and its `authorization=Bearer <token>`; unset = off |
| `TMUXRC_QSDEBUG` | unset | `1` also sends raw pane text and model output to telemetry (privacy: content leaves the host) |

Set these three variables together in `.env` to use a compatible classifier endpoint.

```dotenv
TMUXRC_LLM_API=openai
TMUXRC_LLM_BASE_URL=https://api.example.com/gateway/v1
TMUXRC_LLM_MODEL=example-model
```

Replace the example URL and model ID with values supported by your endpoint. tmux-rc
appends `/chat/completions` for `openai` or `/messages` for `anthropic`. HTTPS is
required outside loopback. If the endpoint requires authentication, set
`TMUXRC_LLM_API_KEY` in `~/.config/tmux-rc/openai.env`.

These settings cover pane cards, idle summaries, the scheduled digest, and a pull
request's Explain, which sends its title, description and diff when tapped. Chat
Completions requires JSON-object mode for structured calls. Messages requests JSON in
the prompt and allows up to 8,192 output tokens for structured calls. Image input
requires a model that accepts PNGs. An invalid explicit configuration surfaces a
classifier error and uses heuristics. Live Mode uses its own settings.

The scheduled digest uses this endpoint and model when they are set. On the Vertex, AI Studio
and OpenRouter routes it uses `TMUXRC_DIGEST_MODEL`, or Gemini 3 Flash Preview. Its HTTP timeout
defaults to 600 seconds when `TMUXRC_LLM_TIMEOUT_MS` is unset. An empty `TMUXRC_LLM_API=` (or any
other blank value) leaves the Vertex, AI Studio or OpenRouter route in place.

### What it costs

Measured, not estimated — from a month of per-call telemetry on a real fleet (45 panes
across 3 hosts, agents running most of the day), at Gemini 3.1 Flash Lite list prices
($0.25/M input, $1.50/M output):

- **~$5/day for the whole fleet** (~$33/week). A classify call is ~10.5k tokens in /
  ~200 out (≈$0.003); calls fire only when a pane's content actually changes, so cost
  scales with how busy your agents are, not with pane count — idle panes are free.
- Voice (Live Mode) is billed per session and has been immaterial next to the
  classifier (a few dollars per month of daily use).
- A lightly used single-pane setup runs pennies per day. `GET /api/state` reports
  running totals, and the OTLP telemetry (above) records per-call tokens/cost if you
  want the real queryable ledger.

Through OpenRouter the pane reader's list price is the same, some other models cost a
little more, and OpenRouter takes a fee when you buy credits. tmux-rc records the price it reports for each call.

## API

The daemon serves the phone's PWA and an HTTP API on `:18030` — usable by anything
(curl, scripts, agents), not just the phone. The ones to start with:

| Endpoint | What it gives you |
|---|---|
| `GET /api/digest` | **"What's going on":** per pane — headline, activity, pending question, summary, recent events |
| `GET /api/state` | The phone's live view: current cards, usage totals, `llm_error` |
| `POST /api/panes/{id}/send` | Type text or keys, or answer a prompt, in a real tmux pane |
| `POST /api/panes/{id}/compose` | Send a draft of text and files to a pane |

The full list, and `/openapi.json` for the exact version you run:
[docs/api-reference.md](docs/api-reference.md).

## How it works

- **`tmux.py`** — non-disruptive `capture-pane` reads + `send-keys` writes.
- **`watcher.py`** — polls every 1.5s, tracks idle time, keeps a snapshot ring buffer.
- **`classify.py`** — heuristics first (tool, activity, context %, y/n & menu prompts);
  a Gemini Flash Lite pass reads the screen only when the pane changed, and decides the
  card: headline, question and answers, offers, copyables, links.
- **`server.py`** — FastAPI: the API, the PWA, `/scratch/`, `/docs/`.
- **`push.py`**, **`live.py`**, **`restore.py`**, **`history.py`**, **`scratch.py`**,
  **`accounts.py`** — notifications, Chat and Voice, reboot restore, the history
  database, previews, agent accounts.
- **`web/`** — installable vanilla-JS PWA.

The end-to-end tour, with diagrams: [docs/design/architecture.md](docs/design/architecture.md).

## Contributors

Thanks to the people outside the team whose pull requests have landed:

- [@doskoi](https://github.com/doskoi): configurable classifier endpoints, thinking effort
  and summary language, plus fixes to password-prompt detection on macOS, slow
  classifications and stale mobile bundles.
- [@ninjaa](https://github.com/ninjaa): renaming a pane and its session from the phone,
  and the fix for a tmux server memory leak.
- [@jacksonrafter](https://github.com/jacksonrafter): fixes to the Scratch header on phones.

Yours can be next: see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE) © QueryStory, Inc.
