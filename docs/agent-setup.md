# Configuring your agents for tmux-rc

Status: **guidance for users** — how to set up the coding agents in your panes so
tmux-rc reads them well and cheaply. Nothing here is required: tmux-rc's founding rule is
that it watches what a pane *renders* and integrates with no agent in particular, so an
unconfigured agent works. These settings make it work *better*, and two of them make it
work considerably cheaper.

tmux-rc recognises Claude Code, Codex, Gemini CLI, Antigravity CLI (`agy`), OpenCode,
omp and Freehand (`freehand`), and the **+** menu launches each of them (`TMUXRC_LAUNCHERS` adds variants such as a
pinned model). Anything else is read as a shell.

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
*and the agent CLIs it knows about* (`claude`, `codex`, `gemini`, `agy`, `antigravity`,
`opencode`, `omp`, `freehand`, `aider`): they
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

## Codex: turn off the sparkle animation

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

## Freehand: instructions, Scratch and the limits of integration

Freehand works as a watched pane without installing an agent plugin. The default **+**
menu already includes `freehand`. Install and sign into the CLI separately, for example
with uv and Freehand's interactive login:

```sh
uv tool install freehand-ai
freehand --version
freehand login
```

New windows run with the **tmux server's** environment, not the daemon's, so `freehand`
must be on the PATH of the tmux server (set it in your login shell before tmux starts, or
`tmux set-environment -g PATH ...`). Adding it only to the daemon's unit silences the
availability check while the window still fails with "command not found". Alternatively,
give an absolute command in `TMUXRC_LAUNCHERS`. The pane keeps its Freehand identity whichever model backend it uses. tmux-rc
also filters its pen spinner and elapsed timer from change fingerprints, so those alone
do not trigger a new classifier call.

### Give it the shared instructions

Freehand reads `$FREEHAND_HOME/AGENTS.md` (default `~/.freehand/AGENTS.md`) for every new
session. Follow [one instruction file for every agent](deploy/previews.md#one-instruction-file-for-every-agent)
to link it to your shared instructions, including [the Scratch snippet](scratch.md#the-agent-snippet).
For a machine that already has the shared file:

```sh
mkdir -p "${FREEHAND_HOME:-$HOME/.freehand}"
ln -s "$HOME/.config/agents/AGENTS.md" "${FREEHAND_HOME:-$HOME/.freehand}/AGENTS.md"
```

Check that the shared target exists first. Do not overwrite an existing instructions
file: merge its contents into the shared one before linking. `ln -s` deliberately refuses
to replace it. Check with both `test -f "${FREEHAND_HOME:-$HOME/.freehand}/AGENTS.md"` and
`readlink -f "${FREEHAND_HOME:-$HOME/.freehand}/AGENTS.md"`: a symlink alone can be broken.
Start a new Freehand session after changing instructions; they enter context at the start,
not on each shell `cd`.

For project instructions, Freehand walks from the Git root down to the starting directory,
reading the first of `AGENTS.md` or `CLAUDE.md` in each directory. It does not scan child
repositories. Start in the repository or worktree whose guidance you want, and accept its
trust prompt only if you trust it. Declining trust leaves project instructions and
project skills out, but does not disable your global instructions. For this repository,
develop in a worktree off `origin/main`, not the live deploy directory (see `AGENTS.md`).

### Check Scratch independently of instructions

Knowing *where* to write and knowing *what* to write are separate setup steps. Enable
[Scratch advertising](deploy/previews.md#telling-agents-about-it), then open a **new tmux
pane** and check:

```sh
command -v freehand
env | grep '^TMUXRC_SCRATCH_'
test -f "${FREEHAND_HOME:-$HOME/.freehand}/AGENTS.md"
```

Advertising puts `TMUXRC_SCRATCH_DIR`, `TMUXRC_SCRATCH_URL` and
`TMUXRC_SCRATCH_LOCAL_URL` in new panes' environment; it does not create an instructions
file. Have the agent write `meta.json` first, then an `index.md` or `index.html` under a
new Scratch subfolder, as the snippet describes. Check its local URL for **200** (not
202, which means still in progress), and open the public URL from your device. Neither
step needs another server or tunnel.

### Hooks are a different integration

`make install-agent-hooks` installs **Claude Code** hooks into Claude's settings, not
Freehand's. `make doctor` checks those hooks, the helper and units on **this host only**
(it never contacts peers, so check each peer separately); it does **not** verify Freehand's instructions, hook settings or transcript support.
A clean doctor result is not evidence that Freehand has the safety guard.

Freehand's native hooks, as implemented in Freehand 0.1.3, live under `hooks` in
`$FREEHAND_HOME/config.json`: `on_session_start`, `pre_bash`, `post_bash` and `post_turn`.
A failing `pre_bash` blocks the command; the others are observational. These are user
settings, never repository hooks. The event shapes are different:

```json
{"event":"pre_bash","session":"example-session","cwd":"/tmp/example-worktree","command":"git status"}
```

The Claude guard expects `tool_name: "Bash"` and `tool_input: {"command": ...}` instead.
**Do not point a Freehand hook straight at `tmux-rc-agent-guard`: it ignores that event
shape and allows the call.** tmux-rc does not yet ship a Freehand adapter, installer or
check. An adapter would need to translate the event, preserve its working directory and
blocking result, and be tested with synthetic events before being enabled. Even adapted,
the current guard checks command text and selected Git operations, not arbitrary shell
writes; it is a mistake catcher, not a security sandbox. Repo safety rules apply with or
without a hook.

### Watched panes are not transcript history

Freehand's launcher, classification, model subtitle and pane-history recording are
supported. The separate `agent-history` helper currently reads **Claude Code, Codex and
omp** transcripts only. Freehand therefore has no transcript-backed search/resume,
closed-conversation Scratch resume, or conversation binding for fleet restore through
that helper. A live Scratch page can still name its maker with `meta.json`'s `pane`.
To resume manually, use Freehand's own `freehand --resume <session-id>` from the right
directory; this is not automatic tmux-rc recovery. Its account picker also does not
isolate Freehand logins: authenticate with Freehand itself.

## Antigravity (`agy`): accounts and gcloud ADC

Unlike Claude Code (`CLAUDE_CONFIG_DIR`) and Codex (`CODEX_HOME`), Antigravity CLI does not
offer a config-dir environment variable or profile flag to isolate logins per pane: its
settings live at `~/.gemini/antigravity-cli/settings.json`, its Google OAuth login lives in
a single OS keyring slot (Secret Service / D-Bus on Linux, Keychain on macOS), and panes
share a local daemon under `~/.gemini/antigravity-cli/daemon/`. Because there is no way to
pin two separate Google OAuth logins to two panes at once (overriding `HOME` still hits the
same keyring and breaks `git`/`ssh` in the pane), Antigravity does not participate in
tmux-rc's [account picker](design/agent-accounts.md).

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
