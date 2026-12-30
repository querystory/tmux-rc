# Mac setup

tmux-rc runs on a Mac, with some gaps. The dashboard, live terminal, pane control and model
summaries work. Workspace restore and parts of Scratch do not yet: see
[what doesn't work yet](#what-doesnt-work-yet). This page covers what differs from Linux, from
install to a service that starts at login.

Checked on an Apple silicon Mac with macOS 27, tmux 3.5a and Homebrew. CI does not run on macOS.

## Install and try it

With [Homebrew](https://brew.sh):

```bash
brew install tmux uv git python@3.12
git clone https://github.com/querystory/tmux-rc.git
cd tmux-rc
uv sync --no-dev
tmux new -d -s work          # skip it if tmux is already running
TMUXRC_NO_LLM=1 uv run --no-sync python -m openbus.server
```

Open <http://127.0.0.1:18030> on the Mac. You should see your panes. Stop the server with
Ctrl-C before you set up the service below, since both use port 18030.

`TMUXRC_NO_LLM=1` leaves out summaries and suggested answers. To turn them on, put
`OPENROUTER_API_KEY=your-key` in `~/.config/tmux-rc/openai.env`, which the service below reads
too, and run it again without `TMUXRC_NO_LLM`. Create that file as step 3 of the
[clone install](https://github.com/querystory/tmux-rc#install-it-from-a-clone) does, so only you can read it. The text of your panes then goes through
OpenRouter to Google. To send it straight to Google, use
[your own keys](getting-started.md#use-your-own-provider-keys-directly) or
[Vertex AI](getting-started.md#use-vertex-ai-instead) instead.

Start tmux from your own terminal rather than from tmux-rc. tmux-rc looks for agents first on
the PATH tmux was started with.

## Run it as a service

`make install-units` is for Linux: it needs systemd. On a Mac, use a LaunchAgent, which starts
when you log in and restarts the daemon if it exits.

1. Put your settings in the checkout's `.env`, and model keys in `~/.config/tmux-rc/openai.env`,
   not in the LaunchAgent. The service does not see
   variables your shell exports, and a value set in the LaunchAgent overrides `.env`. With no
   model configured, add `TMUXRC_NO_LLM=1`.

2. From the checkout, write the LaunchAgent. launchd does not expand `~` or `$HOME`, so this
   fills in full paths:

    ```bash
    mkdir -p ~/Library/LaunchAgents
    cat > ~/Library/LaunchAgents/dev.tmux-rc.plist <<PLIST
    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
    <plist version="1.0">
    <dict>
      <key>Label</key><string>dev.tmux-rc</string>
      <key>ProgramArguments</key>
      <array>
        <string>$(command -v uv)</string>
        <string>run</string><string>--no-sync</string>
        <string>python</string><string>-m</string><string>openbus.server</string>
      </array>
      <key>WorkingDirectory</key><string>$PWD</string>
      <key>EnvironmentVariables</key>
      <dict>
        <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>TMUXRC_RELOAD</key><string>0</string>
      </dict>
      <key>RunAtLoad</key><true/>
      <key>KeepAlive</key><true/>
      <key>ThrottleInterval</key><integer>30</integer>
      <key>StandardOutPath</key><string>$HOME/Library/Logs/tmux-rc.stdout.log</string>
      <key>StandardErrorPath</key><string>$HOME/Library/Logs/tmux-rc.stderr.log</string>
    </dict>
    </plist>
    PLIST
    plutil -lint ~/Library/LaunchAgents/dev.tmux-rc.plist
    ```

3. Start it:

    ```bash
    launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/dev.tmux-rc.plist
    ```

4. Check it. The address should answer `307`, a redirect to the app:

    ```bash
    launchctl print gui/$(id -u)/dev.tmux-rc | grep -E 'state|pid'
    curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18030/
    ```

macOS lists it as `uv` under **System Settings › General › Login Items**. Turning it off there
stops tmux-rc from starting.

A LaunchAgent runs only while you are logged in, so after a restart nothing answers until you
log in. A sleeping Mac does not answer either.

| To | Run |
| --- | --- |
| Restart, after a change to `.env` | `launchctl kickstart -k gui/$(id -u)/dev.tmux-rc` |
| Read the log | `tail -f ~/Library/Logs/tmux-rc.stderr.log` |
| Stop it, or before you reload an edited LaunchAgent | `launchctl bootout gui/$(id -u)/dev.tmux-rc` |
| Upgrade | `git pull && uv sync --no-dev`, then restart |

Restarting the daemon leaves your tmux sessions running.

## Reach it from your phone

The daemon has no login of its own. Keep it on `127.0.0.1` and put something that authenticates
in front of it: [Remote access](deploy/_index.md) has the choices. Then tell the daemon the
address you use, in `.env`, and restart it:

```dotenv
TMUXRC_ALLOWED_HOSTS=tmux.example.com
TMUXRC_ALLOWED_ORIGINS=https://tmux.example.com
```

To keep a tunnel client running, give it a LaunchAgent of its own in the same way.

## Turn on Scratch

[Scratch](scratch.md) needs a folder and three lines in `.env`:

```bash
mkdir -p ~/.local/share/tmux-rc/scratch
cat >> .env <<ENV
TMUXRC_SCRATCH_DIR=$HOME/.local/share/tmux-rc/scratch
TMUXRC_SCRATCH_ADVERTISE=1
TMUXRC_SCRATCH_URL=https://tmux.example.com/scratch
ENV
```

Restart the daemon, then open a new pane: panes already open don't get the variables. Then give
your agents [the snippet](scratch.md#the-agent-snippet).

## What doesn't work yet

These come from code that expects Linux.

| What you see | Why |
| --- | --- |
| Your workspace is not offered back after a restart, and the log says `Could not record the workspace snapshot` | It reads the tmux server's start time from `/proc`, which macOS does not have. Pane history and checkpoints do work |
| A pinned pane's pin does not come back when its conversation is resumed in another pane | Pins follow a conversation with the same once-a-minute record as the workspace snapshot |
| A finished Scratch page's card says **In progress**, then **Stopped**. The page itself opens | The gallery lists files with GNU `find -printf`, which macOS `find` does not support |
| Scratch cards have no thumbnail | Playwright's browser is looked for where Linux keeps it |
| A pane can show the wrong agent or account | Both are read from `/proc`, so on a Mac they rest on what the screen shows |
| A pane stays marked as out of usage after its limit resets | Clearing it checks in `/proc` that the agent holds its terminal |
| `make doctor` says `tmux-rc.service is not running` | It checks for the systemd unit. Use the `launchctl print` command above |

## If something goes wrong

**An installed agent is missing from New session.** tmux-rc looks on the PATH tmux was started
with, then where agents usually install: `~/.local/bin`, `~/.claude/local`, `~/.opencode/bin`,
`~/.bun/bin`, `/opt/homebrew/bin` and `/usr/local/bin`, then on the service's own PATH. It cannot
see a shell alias to anywhere else. Link that program into one of those folders, then open New session again:

```bash
mkdir -p ~/.local/bin
ln -s /path/to/agent ~/.local/bin/agent
```

**An agent starts in one shell but is "command not found" in another.** tmux opens login
shells, which in bash read `~/.bash_profile` and not `~/.bashrc`, so an alias in `~/.bashrc` is
missing there. Add this to `~/.bash_profile` and open a new pane:

```bash
[ -r ~/.bashrc ] && . ~/.bashrc
```

**The page loads through the tunnel, but anything you send fails with 403.** The address is
missing from `TMUXRC_ALLOWED_ORIGINS`. It must match exactly, with `https://` and no slash at
the end.

**Summaries on Vertex AI stop working.** A login from `gcloud auth application-default login`
can expire. Run it again, or use a
[service account key](design/durable-vertex-auth.md), which suits a service better.
`gcloud auth login` is separate and does not renew it.

**The service keeps restarting.** Read the end of `~/Library/Logs/tmux-rc.stderr.log`. If the
port is taken, `lsof -nP -iTCP:18030 -sTCP:LISTEN` shows by what: often a server you started by
hand.
