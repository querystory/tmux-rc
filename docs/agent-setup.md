# Configuring your agents for tmux-rc

Status: **guidance for users** — how to set up the coding agents in your panes so
tmux-rc reads them well and cheaply. Nothing here is required: tmux-rc's founding rule is
that it watches what a pane *renders* and integrates with no agent in particular, so an
unconfigured agent works. These settings make it work *better*, and two of them make it
work considerably cheaper.

tmux-rc recognises Claude Code, Codex, Gemini CLI, Antigravity CLI (`agy`), OpenCode,
omp, Freehand (`freehand`), GitHub Copilot CLI (`copilot`), Grok Build (`grok`) and Qwen Code (`qwen`) ([how well each is
supported](agents.md)), and the **+** menu launches each of them. Devin, Amp, Droid (Factory), Kiro (`kiro-cli`) and Auggie are named and in the
**+** menu too, but untested, since each needs a vendor account. A `TMUXRC_LAUNCHERS` list (variants
such as a pinned model) comes first; each known agent it leaves out follows with its default entry
once tmux-rc finds its command, so an agent installed later gets its **+** with no config. It
looks on the PATH tmux was started with, then in the folders agents usually install to
(`~/.local/bin`, `~/.claude/local`, `~/.opencode/bin`, `~/.bun/bin`, `/opt/homebrew/bin` and
`/usr/local/bin`), then on the daemon's own PATH.
Anything else is read as a shell.

One of these that isn't installed sits under **Try another agent…** at the bottom of the **+**
menu instead, if this machine has what installs it (npm and Node, uv, or curl and bash).
Install runs the command its own docs give, shown before you tap, in a tmux session of its
own, so you watch it, see any error and sign in there. It installs into your home
(`npm --prefix ~/.local`, `uv tool`, or the vendor's script), never with sudo, and the agent
joins the menu once its program is in one of the places above.

## Why your agent's settings are tmux-rc's business at all

tmux-rc never asks an agent what it is doing — it looks at the pane, the same pixels you
would. Two consequences follow, and every recommendation below is one of them:

1. **Repainting costs money.** The daemon decides whether to re-run its LLM classifier by
   fingerprinting the pane text each 1.5s tick; a screen that differs from the one last
   classified gets re-read. Chrome that *moves on its own* therefore bills you for
   information you already had. See [parse cadence](design/parse-cadence.md) for why the
   trigger is change-based and what the fingerprint already strips.
2. **If the pane doesn't say who it is, the phone can't either.** A card is headed by
   whatever the agent published about itself. Publish nothing and the heading falls back
   to tmux-side names that were never chosen to tell two agents apart, so a fleet reads as
   a column of near-identical rows.

## Let the agent name itself

You do not have to name anything — *provided the agent says who it is on screen*. The
classifier reads the agent's own session title out of the captured text (that is what the
`session` field in the parser prompt is for) and it becomes the pane's **label**, so the
pane reads as *Review 4745* or *csv-export-retry* rather than as its command.

That is the one setting worth changing for Codex: **include `"thread-title"` in
`status_line`.** The parser will also take the title from a `Thread renamed to <name>`
line. Once observed, the watcher retains the name while the same agent remains, even
when that line scrolls away. Keeping it in the status bar also supports restart recovery.

Agents that set the *terminal* title get a second route. An explicit terminal title wins
over the classifier's retained conversation name and bootstrap fallback: the card shows
`title`, then `label`, then the window name, then the pane id. Keeping a session name on
screen still helps the classifier identify the work when the agent does not publish a
terminal title.

### Keep the model name on screen

Include the model in the status line too: it gives the classifier context and becomes
part of the card's subtitle. But a model is not an agent identity: OpenCode, omp and
Freehand can all run Claude, GPT or Gemini models. Keep the agent's own banner visible
as well; tmux-rc uses the foreground process as evidence where it can, rather than
relabeling a Freehand pane as Codex just because it runs a GPT model.

For Codex that is `"model-with-reasoning"` in `status_line`, next to the
`"thread-title"` above. A `~/.codex/config.toml` carrying both:

```toml
[tui]
status_line = [
  "thread-title",
  "model-with-reasoning",
  "session-id",
  "context-remaining",
  "git-branch",
  "current-dir",
  "run-state",
]
```

Order mostly does not matter to the parser — it reads each segment for what it says
rather than for where it sits, so segments you add or drop do not shift the meaning of
the rest. The one exception is `thread-title`: it is identified as the leftover segment
*before* the model, so keep it ahead of `model-with-reasoning` or the pane loses the
only per-window identity Codex has. Put `session-id` *after* the model for the same
reason: it lets Live find which window shows a Codex thread started fresh in it. The
shared app-server daemon, not the window, holds such a thread open, and a window
running `codex resume <id>` names its thread on its command line, but a window that
started a new one carries no trace of it; the status bar is what ties the two together.
Without it, Live reports such a thread as running elsewhere and won't point you at it. Claude Code prints its model by default; if you
have replaced its status line with a custom command, keep the model in what you emit.

This also feeds the card's subtitle, so you can see at a glance which model a pane is
burning tokens on without opening it.

### When nothing is parsed off the screen

The label falls back to `Pane.label` (`openbus/tmux.py`): the window name if it looks
deliberate, otherwise the session name — or the cwd basename, when the session name looks
like a default too — qualified with the **window index**. That qualification is the point
of the form: a session name is shared by every window in it, and cwd basenames repeat
across every pane working in the same checkout, so either one bare turns a fleet into a
column of identical headings.

"Looks deliberate" is judged on the name itself, not on who set it. tmux names a window
after the command that launched it, so the rejected set names the shells and runtimes
*and the agent CLIs it knows about* (every process name in `web/m/agents.js`, plus
`aider`): they
would otherwise be rows headed only by the command name, and a qualified coordinate tells
them apart. It is a literal list, so a CLI that is not on it is taken at face value and
its auto-name collides as before — one more reason to rename the window yourself. The
flip side is that `tmux rename-window claude` is rejected too — the check cannot tell your
rename from tmux's.

So name the window something that is not a command name:

    tmux rename-window 'db migration'

Two limits. tmux lets two windows share a name, so distinctness is on you. And the label
stops at the window: split panes in one window share it, so where you need a handle that
*cannot* be ambiguous, address the pane by id (`%3`) or numeric `session:window.pane`.

## Turn off your agents' animations

Settings, **Accounts** names each Claude Code and Codex account whose animations are on, with
a **Turn off** button that writes the settings below to that account and nothing else; `make
doctor` warns about those in your home folder too. An account that machine-wide settings
already cover (`/etc/claude-code/managed-settings.json`, `/etc/codex/managed_config.toml`)
isn't named. Accounts that share one settings file (a link, as Add account can make) share
this too. A Codex profile or a flag you launch with can still turn them back on.

### Claude Code: reduce motion

In `~/.claude/settings.json` (each account has its own, in its `CLAUDE_CONFIG_DIR`):

    "prefersReducedMotion": true

It is **Reduce motion** in `/config`, and stills the spinner's glyph and shimmer. Running
sessions follow it within seconds. Claude Code also has a seasonal snow animation, which
Anthropic switches on for some accounts. We have not confirmed that Reduce motion stops it:
if you see snow, type `/snow` in a session, once per account.

### Codex: the sparkle

Codex's TUI draws an ambient "sparkle" — scattered single-dot braille
(U+2801/02/04/08/10/20/40/80) on the rows around its input box, reshuffled every frame.
Unlike a spinner it is not one cell in a fixed spot; the dots *move*, so the surrounding
spaces shift with them and the whole band of lines signs differently every frame. Three
churning lines out of thirty made every 1.5s tick look like a brand-new screen, so idle
panes re-classified continuously. Measured here before it was understood: **42 classifier
calls per 10 ticks across six panes, and roughly $168 of Gemini spend in one day.**

In `~/.codex/config.toml`, under `[tui]`:

    [tui]
    animations = false
    whimsy = false

Keep it to one `[tui]` table: Codex refuses to start on a second. A running session keeps
animating until you restart it.

**tmux-rc already defends itself against this** — `_fingerprint` in `openbus/watcher.py`
flattens the band of lines the animation plays over, so you are not exposed if you skip
this. Turn it off anyway if you can: suppressing decoration at the source is strictly
better than pattern-matching it downstream, and the same reasoning applies to whatever
animated chrome your agent adds next, which tmux-rc will not know about.

The general rule this is an instance of: **anything that repaints on a timer rather than
on progress is pure cost.** Elapsed timers, token counters, cost and context readouts, and
an enumerated list of spinner glyphs (`_VOLATILE_RE`) are already stripped, so those are
safe to leave on. Note *enumerated*: a spinner drawn with a glyph nobody has added to that
list still signs differently every frame — which is the same argument again for
suppressing decoration at the source rather than relying on it being recognized.

## Codex: don't use the alternate screen

Add `alternate_screen = "never"` to the **same** `[tui]` table as above — TOML allows each
table to be declared only once per file, so pasting a second `[tui]` header stops Codex
from loading the config at all.

A full-screen TUI runs on the terminal's alternate screen, which has no scrollback —
`tmux capture-pane` can only return the rows currently visible. Measured on this machine:
asking for 200 lines of an alternate-screen pane returns 41, the visible height, while the
same request on a normal pane returns everything it has. The daemon's bootstrap read wants
800 lines of history to reconstruct the story so far, so on an alternate-screen pane it
gets a fraction of that and the card's summary starts thinner than it should.

Claude Code's full-screen mode (`"tui"` in `~/.claude/settings.json`) has the same effect:
its panes report `alternate_on=1` and truncate to the visible rows. Check `/config` in
Claude Code for the value that keeps it on the normal screen.

## Terminal width: narrower panes are cheaper

Capture is bounded in *rows*, not characters, so a wider pane sends a proportionally larger
payload to the classifier on every call. Measured across two live panes here: a 178-column
pane captured ~3.7k characters where a 238-column pane captured ~23.9k. Width is not the
only factor in that gap — the wide pane also held denser output — but the direction is
real, and you pay it again every time the pane is classified. Not every tick: the pane is
captured each tick either way, but on the normal path an unchanged screen is not sent to
the classifier, so width taxes activity rather than mere existence. (Sending input forces
a reparse regardless — a cost you asked for.)

The honest tradeoff: this is a reason to prefer a reasonable width, not to cripple your
terminal. A pane too narrow to render your agent's diffs is worse for you than the token
saving is good for your bill. Ordinary widths are fine; a maximized 24-inch pane running
an agent all day is worth a second thought.

## Don't watch panes that repaint forever

A pane running a constantly-repainting non-agent program is the worst case the change
detector has, because every tick is a *genuine* change and there is no decoration to
strip. `top`, `htop`, `watch`, and a live log tail all qualify. One `top` pane cost **$38
in a day** here.

The classifier learns nothing from the fourth re-read of `top` that it didn't know on the
first. If you keep such a pane around, scope what the daemon watches:

    export TMUXRC_TARGET=%3

The daemon reads this once, at startup, so it has to be in the daemon's own environment by
then — and how it gets there depends on how you start it. From a shell: `export` it, or
prefix the command. From the systemd user unit: put it in the repo `.env`, which the
daemon loads for itself at import — the unit sets no `TMUXRC_TARGET`, and a
`systemctl --user` service inherits nothing from your shell. Either way, a
daemon that is already running keeps its old setting until you restart it
(`systemctl --user restart tmux-rc`) — otherwise it goes on watching every pane.

See the `TMUXRC_TARGET` row in the [README](https://github.com/querystory/tmux-rc#config-env)
for the accepted forms — a pane id is the one that is always unambiguous. Note that this
restricts watching to a *single* pane, so it is a blunt instrument: today it is the
right answer when you have one agent you care about, and the wrong one when you have a
fleet plus a stray `top`. Closing the `top` pane is often the better fix.

## Freehand

Install the CLI and sign in:

```sh
uv tool install freehand-ai
freehand login
```

The **+** menu already includes Freehand. Its command must be somewhere tmux-rc looks for
agents: the PATH tmux was started with, a folder agents usually install to such as
`~/.local/bin`, or the daemon's PATH. Otherwise use an absolute command in
`TMUXRC_LAUNCHERS`.

Freehand reads `$FREEHAND_HOME/AGENTS.md` (default `~/.freehand/AGENTS.md`) at session
start. Link it to your shared instructions using
[the shared-file setup](deploy/previews.md#one-instruction-file-for-every-agent),
checking that the target exists rather than just the symlink. Start a new session after
linking it.

Project instructions load from the Git root down to the starting directory, not from
child repositories or a later shell `cd`. Start in the intended repository/worktree;
untrusted projects omit their own instructions and skills, but not global instructions.

For previews, follow [Scratch setup](deploy/previews.md#telling-agents-about-it) and
[the agent snippet](scratch.md#the-agent-snippet). Environment advertising supplies the
location, not instructions; only new panes inherit the advertised variables.

`make install-agent-hooks` configures Claude Code, not Freehand safety hooks. **Do not
point Freehand directly at `tmux-rc-agent-guard`: their event formats differ and the
Claude guard ignores Freehand's payload.** A clean doctor result does not prove
Freehand policy enforcement.

For supported transcript readers, refresh hooks and resume limitations, see
[agent-history](https://github.com/querystory/tmux-rc/tree/main/agent-history).
Pane recognition alone does not imply automatic conversation recovery.

## Antigravity (`agy`): accounts and gcloud ADC

Antigravity CLI documents no config-dir variable, but tmux-rc runs several of its accounts
side by side on two switches it does not document (see [agent accounts](design/agent-accounts.md#antigravity)).
Your usual `agy` login stays as it is. To add another account, sign it in from any window:

```sh
SSH_TTY=1 agy --gemini_dir="$HOME/.gemini-work" login --no-browser
```

Open the link it prints, sign in to the other Google account, and paste the code back.
`~/.gemini-work` then appears under Settings › Accounts, named by its email, with its own
plan meters. With two or more signed in, the + menu asks which account each new
Antigravity window runs on; with one, a new window runs on it. A pane's menu can move its
conversation to the other account. An update to `agy` can break this in
two ways: a window on another account exits with agy's error (run plain `agy` in a shell
window to use your usual login), or it opens on your usual login instead;
`SSH_TTY=1 agy --gemini_dir="$HOME/.gemini-work" login --status` says which login that dir gets.
No conversation is lost.

You *can*, however, launch Antigravity with either your personal Google OAuth login or
`gcloud` Application Default Credentials (`gcloud auth application-default login`, requires
`agy` 1.4.7+) by adding a second entry to `TMUXRC_LAUNCHERS` in `.env` with
`AGY_ADC_AUTH=true`:

```json
[
  {"label": "Antigravity", "command": "agy", "icon": "antigravity"},
  {"label": "Antigravity (gcloud)", "command": "AGY_ADC_AUTH=true agy", "icon": "antigravity"}
]
```

Prefix `GOOGLE_CLOUD_PROJECT=<project>` or `GOOGLE_APPLICATION_CREDENTIALS=<path>` on the
`gcloud` command if you want it pinned to a specific GCP project or credential file, then
restart the daemon (`systemctl --user restart tmux-rc`). Leading `VAR=value` assignments are
accepted by the launcher preflight check as-is. Because `agy` still runs a shared local
daemon under `~/.gemini/antigravity-cli/daemon/`, test both entries side by side if you plan
to keep personal OAuth and ADC panes open simultaneously.

That entry is also the way on when a personal-login pane runs out of quota. When the parser
marks an `agy` pane quota-blocked, its card names what tmux-rc can tell without reading the
screen (a pool the meters show spent, or the credits setting below) and offers to restart
that pane on the ADC launcher in the same directory. It restarts the pane rather than opening
a window beside it, because the blocked one can do nothing until its pool refills. The
launcher is found by its `AGY_ADC_AUTH` assignment, so whatever you name it works; with no
such entry the card gives only the reason. Both come from the plan meters of your personal
login, so they need that login to be metered (below): with the keyring unreadable the card
shows only the parser's "Quota blocked".

### Google One AI credits are off until you turn them on

A Google One AI plan's credits can carry `agy` past a spent 5-hour or weekly pool, but `agy`
uses them only when `useG1Credits` is `true` in its `settings.json`, and it leaves that unset
(off) until you set it. So an account with credits still blocks when a pool runs out, with
nothing on screen saying why. tmux-rc reads that setting in each account's dir and says
"credits off" on its Antigravity meters in the session list's strip and the dashboard's Plan
usage card, and `make doctor` prints a warning (for the default `~/.gemini` only). Both are
about the personal login only: an ADC session bills a Google Cloud project and has no credits
to use.

### Approval prompts in auto mode

`agy`'s auto mode is not "approve everything": a reviewer still stops to ask about commands
it judges irreversible, such as a push, a post to GitHub or a network call outside the
sandbox. From a phone every such prompt is a pane in Needs you, and "Always allow in this
conversation" does not help for long: it stops applying once a background task wakes `agy`
in a later turn, so a loop like repeated review rounds asks again every round. A rule in the
account's `antigravity-cli/settings.json` (`~/.gemini/antigravity-cli/settings.json` for the
default login) is what lasts. Merge these entries into the file's existing `permissions`
lists and keep its other keys (`useG1Credits`, `v2Migrated`, any `deny` rules):

```json
{
  "permissions": {
    "allow": ["command(*)"],
    "ask": ["command(gh pr merge)"]
  }
}
```

`command(*)` stops the prompts, so the reviewer no longer stops a push or a post you did
not expect either; that is the trade. `deny` rules still block and `ask` rules still
prompt, so list under `ask` every command you still want to approve yourself, like the
merge above (or `command(git push)` and `command(gh pr comment)` if those should ask too).
Three things decide whether it takes effect:

- Each account dir has its own `settings.json`, so add the rule to every one
  (`~/.gemini-work/antigravity-cli/settings.json` too).
- `agy` reads settings only when a session starts. Restart open sessions after a change;
  `agy --conversation <id>` resumes the same conversation (for another account, with the
  same `SSH_TTY=1 agy --gemini_dir=...` it was started with).
- On a Google Workspace login, `agy`'s first start runs a one-time permission migration that
  deletes `command(*)` and sets `permissions.v2Migrated: true`. Re-add the rule after that
  first start; once `v2Migrated` is set it survives later starts. Consumer accounts skip the
  migration.

## Plan usage for Antigravity (`agy`) and Gemini CLI

The plan meters (Settings › Plan usage) cover Antigravity CLI and Gemini CLI logins as well
as Claude and Codex ones. Nothing needs setting up, but a few things decide what shows:

- **Each CLI's own sign-in, from the OS keyring.** `agy` keeps its Google login in one
  keyring slot for the whole machine, as does Gemini CLI (or in `~/.gemini/oauth_creds.json`
  on older builds), named by its email. The daemon reads the slot over the desktop's Secret
  Service; a locked keyring, or a machine with none (a headless box without
  `gnome-keyring`), shows no meter for it. Each further Antigravity account (above) keeps
  its login in its own dir's token file instead, which is metered with or without a keyring,
  as is the default dir's when `agy` signed in there to a file.
- **The token is the CLI's, and only the CLI refreshes it.** An access token lasts about an
  hour and `agy` renews it while it runs. With no `agy` pane and an expired token the account
  drops out of the strip until `agy` runs again; with a pane, it reads "unavailable" until
  then.
- **gcloud ADC sessions are not metered.** An `AGY_ADC_AUTH=true agy` pane (or Gemini CLI on
  ADC) bills a Google Cloud project, which has no plan window to show.
- **A 5-hour and a weekly meter per pool for Antigravity**, as its `/usage` screen shows:
  "Antigravity · Gemini" and "Antigravity · Claude & GPT" (one pool), on the same charts as
  Claude's and Codex's. Gemini CLI has a daily meter per model family ("Gemini CLI · Pro"). A
  family shows once it has been used (in the last 30 days); a pool nothing has started reads
  "not started".

The numbers come from the same undocumented Cloud Code endpoints the CLIs call, so they can
change shape or vanish; see [plan usage](design/plan-usage.md) ("Sources, and why each").

## What this all adds up to

Let your agent put its title on screen (and name the window yourself when it can't) so the
phone can tell your agents apart; turn off decoration that moves on a timer; keep agents off the alternate screen so their history is readable; and don't
point the watcher at something that repaints forever. The first is about whether tmux-rc
is *usable* from a phone. The rest are about what it costs you per day, and the numbers
above are what that bill looks like when nobody is paying attention.

All of that is about making a pane *readable*. If you also drive agents from another
agent — one session typing into its siblings' panes — see
[orchestrating agents from an agent](agent-orchestration.md), which covers the mechanics
that fail without telling you.
