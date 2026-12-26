# Agent accounts: several Claude, Codex or Antigravity logins on one machine

Status: implemented (`openbus/accounts.py`, `web/m/accounts.js`). Approved from the
playable prototype in the scratch previews (`accounts/`).

## Why

The motivating case is one person with a personal Claude plan for open-source work and a
company plan for company work, running both at once, never logging out and back in.
Claude Code and Codex already support this: each config dir (`CLAUDE_CONFIG_DIR`, default
`~/.claude`; `CODEX_HOME`, default `~/.codex`) is its own login, settings and transcripts.
A pane's account is fixed by the environment its agent started with, so nothing ever
"switches". tmux-rc already read that variable from each agent process, and meters,
transcripts and Expunge followed it. What was missing was naming the accounts, choosing
one for a new pane, and adding a second one without leaving the phone.

Other agents stay out of this model when they do not support per-dir isolation. Antigravity
CLI (`agy`) is in it on switches Google does not document; see "Antigravity" below.

## The model: a profile is a provider plus a config dir

Profiles are discovered, not configured: `~/.claude`, every `~/.claude-<name>`,
`~/.codex*`, any dir a live pane uses, and any dir added through the UI. A dir is listed
once someone is signed in there, or once it was added here (then it shows as "not signed
in" until the sign-in finishes).
A pane running on another HOME's default dir is not one of them: that is someone else's
setup, whose name tmux-rc could not read (its `.claude.json` sits beside the dir, under that
HOME) and which no launch could pin with the config variable alone, so it is left out
rather than listed half-working.

A profile is named by the user's label, else by the non-secret `oauthAccount` fields in
the dir's `.claude.json`: the organisation name, with a personal plan's
"<email>'s Organization" shortened to the email, then the display name, then the email. Two
unlabelled accounts that would read the same (two people of one organisation) add the
display name or the email's local part ("QSI · sam"), and the full email only if that
clashes too.

Names alone hide one failure: a `/login` run in a pane without `CLAUDE_CONFIG_DIR` signs
the default dir in to whatever login was chosen, and a labelled dir keeps its label while
holding the same login as another. Nothing then shows that two "accounts" are one, or that
a login has vanished. So each profile also carries its login's email, shown as secondary
text wherever an account is listed, and two dirs on one login (the same account and
organisation ids) flag each other: the Accounts sheet warns on both rows, and the Move sheet keeps
such a target listed but says the copy would stay on the same login and its limits. Hiding it instead would leave
the user wondering where the account went. Neither the email nor the shown name is the key:
one email in two organisations is two plans, and names are display values, so without an
organisation id no match is claimed.
Codex keeps no non-secret identity file, so its login is signed in when `auth.json`
exists, and that file is read for one thing only: the user and workspace ids in its
id_token, digested into the `identity` a hub merges accounts on
([multi-machine.md](multi-machine.md)). No token, id or email is kept, logged or returned. The old meter labels (the email's
local part, or the full email on a clash) are gone: for one person with two plans they put
the same full email on every meter.

The store (`$XDG_STATE_HOME/tmux-rc/accounts.json`) holds only what discovery cannot
know: labels, a colour index per dir, and forgotten dirs. Colours are handed out on first
sight (the lowest unused) and kept, so adding a third account never recolours the first
two.

## The single-account rule

Account UI appears only once a provider has two or more signed-in accounts, and the test
is per provider. With one Claude and one Codex account nothing changes from before: no
badges, no picker, no filter, no grouping in Plan usage, no account on the consent card.
With two Claude accounts and one Codex, Claude panes get badges and Codex panes do not,
because the Codex icon already says which account it is. Most people have one account
each, and for them account chrome would only be noise and something to misread.

The one addition everyone sees is **Accounts** in Settings, because adding a second
account has to start somewhere. It lists each account and opens the Accounts sheet from
Manage accounts…, on a phone (the header's gear) and a wide screen (the sidebar's Settings)
alike; see [sidebar.md](sidebar.md).

## Showing it

- **Badges** ("● Work") on the phone's rows, the sidebar's rows and the pane header, in
  the account's colour. The pane header puts it first on a phone, which ellipsizes the
  end. Every place that names an account draws this one chip, so the same account never
  looks two ways on one screen; a long name truncates inside it.
- **Session cards** on the dashboard carry the chip of the session's own default (the
  dir its tmux environment sets), and nothing when it sets none or sets what the global
  environment already does: a session that starts new windows on an account other
  sessions do not is worth seeing at a glance; a default every session shares is not.
- **Usage strip:** one card per window (plan-usage.md) in one row that swipes, most urgent
  first (full soonest, then the highest pace at the reset). Each card names its account by
  the rows' chip, then the window ("● Work · 7d") on its own short line, rather than a chip in
  a meter's corner. On a real
  phone, a chip under every bar gauge read as noise, and a heading per account over a grid
  made the strip two thirds of the screen. A name in the window's title was tried first: it
  was truncated first and read as part of the window ("7d QSI"). The card's line has room for
  both, and it never truncates.
- **Dashboard Plan usage:** wide, every meter on one line, grouped per account with one thin
  divider between groups. Each group is headed by its chip, flush left over its first meter,
  with the details (who, plan, dir, panes) in its tooltip, and Codex gets a chip like the
  rest. The meters share the line evenly, down to 130px each, which fits ten on a 1500px
  card; below that the line scrolls with the strip's edge fades rather than wrapping. A
  wrapped second row looked broken: its chips floated in the gap, and its groups did not
  line up with the first row's. Chips centred over their groups, on the heading line to
  save a row, read as loose labels rather than headings, so they now take a row. The chip
  names the account once over its meters, so the meters carry none. A phone's dashboard
  uses the strip, a chip on each meter.
- **Filter** is a list filter, so it sits with the list's other one rather than in Settings:
  on wide, an "Account" group (All accounts, then each account, several at once) under
  "State" in the filter button's menu beside the search box, combining with it (Working +
  Work is Work's working panes), the button counting what is on. A phone has the same
  button beside its search, opening the menu as a bottom sheet. While on, the account's chip shows under search, labelled "Account"
  beside the "State" and "Search" chips (`State ● Working ✕  Account ● Work ✕  Search "api" ✕`,
  the search in the URL as `q=api`), so one line says everything narrowing the list; a phone's
  list shows no chips (the button's count and the list's foot say it), and on its dashboard
  (no search there) the account's chip sits under the header. It applies to the list, the strip and the dashboard.
  It lives in the URL beside the state filter as comma lists
  (`#filter=working,finished&acct=claude-work,claude`, each account its dir less its usual `~/.`:
  unique, unchanged by a rename, and readable; a comma inside a dir is escaped), not in localStorage: reload, a shared link and
  Back/Forward restore it, one source of truth for both filters. Picking replaces the
  history entry, as the state filter does, so Back leaves the screen instead of replaying
  taps. A bare URL (the installed app's launch) starts unfiltered, as the state filter
  always has: a filter remembered silently across launches would hide panes that need you.
- **Consent card:** a chat action on a pane names the account the pane runs on, and says
  that sending never changes it.

## Choosing the account for a new pane

The mechanism is a default account per tmux session:
`tmux set-environment -t <session> CLAUDE_CONFIG_DIR <dir>`. tmux hands it to every window
created there afterwards, a typed `prefix c` and a resume included. It is what a user
would do by hand, and it stays visible in tmux. New session preselects the session's
default and always shows a "Default for this session" control. When nothing sets the
variable (unset, or removed with `-VAR`), it says so ("no account default; new windows use
Work, the standard dir") rather than implying a choice nobody made.

Launching on an account wraps the launcher in `env CLAUDE_CONFIG_DIR=<dir>` (or
`env -u CLAUDE_CONFIG_DIR` for the default dir), so the pick holds whatever the session's
default is. Unset rather than set for `~/.claude`: Claude Code reads `~/.claude.json`
beside the default dir, but `<dir>/.claude.json` inside an explicit one, so setting the
variable to `~/.claude` would look signed out. A resumed Claude session is pinned the same
way to the dir its transcript is in, since it resumes only under the account that owns
it; agent-history now indexes every `~/.claude*` dir so those sessions are offered at all.

## Adding an account

![New session with two Claude accounts: Personal and Work as cards, "+ Add account", and the session's default shown and settable](../img/accounts-add-1-new-window.png)

From Settings → Manage accounts… → Add account, or "+ Add account" in New session's picker:

1. **Name, provider and dir.** The dir is suggested as `~/.<provider>-<name>` and stays
   visible and editable, because the dir is the account. One already listed stops the
   step. An existing dir is reused as it is; a new one is created with mode 700.
2. **Share your setup (optional).** Symlink individual files from the provider's default
   dir (`CLAUDE.md`, `skills/`, `hooks/`, `statusline.sh`) so there is one copy to edit.
   `settings.json` is off by default because it often carries work-only hooks, MCP servers
   or permissions. The login, `.claude.json` and `projects/` are listed as never linked.
3. **Sign in.** tmux-rc opens a normal new window running `CLAUDE_CONFIG_DIR=<dir> claude`
   (or `CODEX_HOME=<dir> codex login`), and the user signs in there: `/login` in Claude,
   while the Codex command is the sign-in itself. Every flow has to finish in a browser on
   another machine, since tmux-rc users are remote. Claude's `/login` shows a link whose
   page hands back a code to paste into the window. Codex offers two ways. With a device
   code (`--device-auth`) it shows a link and a one-time code, but a ChatGPT workspace can
   disable device codes. Its browser sign-in instead redirects to a callback on this
   machine's `localhost:1455`, which the remote browser cannot reach. The user pastes the
   failed address into the sheet, and the daemon replays it to the waiting `codex login`.
   That replay is the one place tmux-rc touches part of a login: a one-time code that
   only the `codex login` holding its PKCE verifier can redeem. So the server accepts
   exactly `http://localhost|127.0.0.1:1455/auth/callback?…` and sends it as a GET to that
   port. It follows a redirect only once, and only to that same local server (see below).
   It answers only success or a plain reason for failure, and logs neither the code nor
   the state. It also requires a sign-in window this daemon opened, so the endpoint is
   no general proxy. The alternative was to tunnel the remote browser's request to the
   callback. That would need a listener on the user's device, and the paste costs one step.
   The sheet reads the sign-in link (and a device code) off the window's screen and offers
   it as a button, with the paste field beside it. Leaving the sheet to find the link is
   what lost the field before, and the field is on the window's own card too. Each
   `codex login` gets a fresh OAuth state, so an address from an older window's link can
   never work. The server compares the pasted state with the one in this window's link
   before sending it, and maps Codex's own refusal to that same plain reason. The sheet
   also lists other sign-in windows open on the account so they can be closed. A
   successful callback answers with a redirect to Codex's success page, and `codex login`
   exits only once that page has loaded, so the server loads it too. It follows only a
   redirect to the same local server, never one to another host.
   The whole line is editable (to add a flag the provider grows), but the server accepts
   it only if its one leading assignment is the provider's variable on this account's dir
   and its program is the provider's own binary, and runs it as argv with no shell, so an
   edit can neither inject a command nor sign a different dir in. The sheet checks the
   same rules as you type, to say why before the server refuses. Codex is signed in
   when `auth.json` exists or, failing that, when `codex login status` says so: its login
   can live in the OS keyring instead, where no file shows it. Apart from the replayed
   callback, tmux-rc never shows a password field, never handles a token and never drives
   the login; it only polls the dir's non-secret account info until it appears. That
   keeps the credential boundary where the provider put it.
4. **Done:** the identity read from that info, and a pre-ticked "make it the default for
   session X".

![The last step: "Demo is ready", signed in as Demo Studio on ~/.claude-demo, with the session default ticked](../img/accounts-add-6-done.png)

The whole sequence, each step cropped to its sheet, is the `accounts-add-*` set in
`scripts/screenshots.mjs`, shot against the demo fleet with a stub sign-in screen.

Edge cases: an abandoned sign-in (Cancel, or its window closed) adds nothing beyond the
listed "not signed in" dir, with Finish sign-in and Remove. Rename changes only the label.
Remove takes the account off tmux-rc's list; the dir, its login and its transcripts stay
on disk and running panes keep running. The default `~/.claude` and `~/.codex` cannot be
removed.

## Moving a session to another account

A plan runs out mid-task, or work started on the wrong account. Pane "…" → **Move to
another account…** (shown only when the pane's provider has two or more signed-in
accounts) lists the provider's other accounts. Picking one copies the session into that
account's dir and opens a new window in the same tmux session and cwd running
`CLAUDE_CONFIG_DIR=<dir> claude --resume <id>` (`codex resume <id>` under `CODEX_HOME`).

It is a copy, never a move. The source pane keeps running and is never killed, and the
original transcript stays readable on the old account; the user exits the old pane when
they choose. Moving files out from under a running agent would break it, and a copy
that turns out wrong costs nothing to delete, while a lost transcript cannot come back.
From then on the two diverge under one session id, each in its own dir, which is the
same thing as resuming one session twice and confuses nothing that looks a session up
by its dir.

The new pane starts with the pull requests the session worked on, under the id it has
there. They are learned from screens, and the resumed one may never show an old PR again.
One that was never tied to a session goes along untied, as it may be an earlier one's.

What is copied is decided by testing what `--resume` needs, not by copying the whole
session's footprint. The transcript alone is enough: a second, logged-in account given
only the `.jsonl` answered from the conversation's context, with nothing tying the session
to the account that started it. The `<id>/` folder (subagent transcripts, externalised
tool results) and `file-history/<id>/` (the /rewind snapshots) come along so the resumed
session is whole. Session env, tasks, todos and the process registry are rebuilt on start
and are left behind. Codex needs only its rollout files, a resumed thread's later
segments included; its sqlite index finds an unindexed rollout by scanning. The list is a
subset of Expunge's per-session table, so one table says where a session's files are. The
source keeps running while it is copied, so a record it was still appending is cut from
the end of each copied log: the agent only appends, so the rest is whole, and a resume
reads whole lines. Stopping the source first was rejected, since the move exists for an
agent the user is still in the middle of.

An older copy of the session already on the target (an earlier move, or one made by
hand) is never overwritten silently. The API refuses with 409 and the copy's age, and the
sheet asks: **Replace it** deletes that session id's transcript, `<id>/` folder and
file-history there, and nothing else, then copies afresh; **Resume that copy** opens it
as it is. Either is an explicit flag on the request, so a client that does not know about
the choice still gets the refusal. Replacing gives up the older copy before the new one
lands, which is acceptable because the original it came from is still on the source
account. Resume needs that copy's transcript, not just any of its files. No move at all,
and so neither choice, is offered for a copy that an agent is running on the target right
now: Claude's registration of it there (one that can't be read counts, since it could be
this session), a process holding one of its files open (Codex's
app-server keeps the rollout open), or, in the moment before either exists, the session
id on a command line, as a move's resume has: replacing
files under a live agent strands its later writes, and resuming it twice puts two agents
on one transcript. Moves run one at a time, through the new window's launch until its agent shows as
running, so two
requests cannot pass these checks together, and the sheet takes one tap at a time. A copy
that fails partway is removed. Nothing is written or deleted through a folder
in the target that links out of it, a session whose own files include a link is refused, and the agent's command is checked to exist before
anything is copied, so a resume that cannot start leaves no stray copy. The pane's own
account is refused too, compared by identity so no spelling, link or bind mount slips by, and the sheet reloads the accounts
before listing them, since a window the move itself just opened may not have been
attributed to its account yet.

Once the new window runs, the sheet offers **Exit the old pane**: it types the agent's own
`/exit` into the source pane, bound to its incarnation and the session id, and is refused
if either changed. It is a button, not automatic, and never a kill, so an agent mid-turn
is not cut off without the user deciding to.

A session with no transcript yet (registered, nothing written)
is refused rather than opened as an empty resume, and so are two dirs where one sits
inside the other, which would make the copy chase its own output. A dir that has never opened the folder shows the
provider's own "trust this folder" prompt in the new window first. Answering it is left to
the user rather than copied over from the old account, because it is a security decision
the provider asks per account. Like Expunge, the request is bound to the pane incarnation
the menu was drawn for, and it is audited with the session id and the target dir.

## Moving a session to another agent

Pane "…" → **Send to another agent…** offers two methods. **AI Handoff**, the default, starts
any agent on a short brief the person edits first; it has its own endpoints and
[design](cross-harness-handoff.md). **Full transcript**, described here, carries a Claude Code
conversation to Codex, or a Codex one to Claude Code, on one of the other agent's signed-in
accounts. It uses the account move's endpoint and guarantees (one request bound to the
incarnation and session, one move at a time, the PATH check, a new window in the same session
and cwd, the audit); only what lands on the target differs. After either method the old window is
closed by hand, or by the server once the new agent has started if the person ticked "Close
this window after it starts" (see [the handoff's safety notes](cross-harness-handoff.md#safety)).

The target gets the conversation itself: no summary is written for the move. What Claude
Code had already compacted arrives as Claude's own summary of it (below). Otherwise the
person's messages and the replies carry over word for word, each tool call and result as a text note (a result cut to
4,000 characters), and reasoning stays behind, since each vendor signs or encrypts its own.
Those are the rules of Codex's own Claude Code importer, and both directions follow them, so
the history reads the same either way:

- **Claude Code → Codex** calls that importer rather than reimplementing it: tmux-rc runs a
  short-lived `codex app-server` on stdio, asks it to import the transcript, and resumes the
  thread it names. The importer reads only `$HOME/.claude/projects` and resolves links, so
  the app-server runs with `HOME` on a staging folder holding a copy, under tmux-rc's state
  dir, and `CODEX_HOME` on the chosen account; its environment is only those and `PATH`,
  never the daemon's keys.

  The copy starts at the session's last compaction: its summary, the few messages Claude
  Code kept word for word beside it, and everything since, which is what Claude itself was
  working from. The importer would otherwise replay all that came before, often more than
  Codex's own window, and Codex would spend quota compacting it again. The price is that
  older words arrive only as Claude's summary. A compaction still being written has no
  summary yet, so it does not count, and neither does a subagent's. The source is only read.

  Moving the same session again appends its new turns to the thread it made before, since
  the copy's path is fixed per source account and Codex's import ledger keys on it. A thread
  that is running is refused. Codex extends a thread only while it ends as the importer left
  it and the copy still begins the same. After a turn of Codex's own, or another compaction,
  it imports nothing and reports neither success nor failure. Returning the old thread then
  would silently drop the new turns, so tmux-rc compares the copy's hash with the one in the
  ledger: the same means nothing was said, and the existing thread is right; a different one
  is imported from a new path into a new thread, which later moves then extend. The earlier
  thread stays as it was, with Codex's own turns, which the new one does not have: merging
  the two histories would mean inventing an order for them. The copy holds only the
  messages and the session's title, and the comparison allows for a new title, so what an
  idle session logs about itself does not look like a change. A failure the importer does
  report refuses the move.
- **Codex → Claude Code** writes a new Claude transcript under the chosen account, in the
  project folder Claude Code keeps for the cwd, and resumes it with `claude --resume`. The
  person's messages come from Codex's events, since its user-role items also carry the
  context Codex injects. A long thread keeps its first message and the newest turns that
  fit about 100k tokens, with a note where turns were left out, and a turn over a quarter of
  that keeps only its start, so the first Claude turn stays affordable. Claude's transcript
  format is undocumented, which is the risk of this direction; a writer this small is cheap
  to follow when it changes.

The new session then gets one first message, a **handoff note** (`agent_move.note`),
because the history alone does not tell the new agent that it moved, that the files may
have changed since, or that a step was cut off. The note says which agent the conversation
came from, where the full original transcript is, the git branch and the first lines of
`git status` (a new folder is one line), and recent tool calls that had no result yet. It
asks the agent to check where things stand, say what is done and what is left, and then
wait: the old pane may still be running in the same folder, and two agents editing one
checkout is the worst outcome of a move. Waiting is an instruction, not a lock. The turn
is spent on the target account. The sheet says so, and that the branch, file names and the
full transcript are within the new agent's reach: searching that file can show the new
vendor what the notes leave out, uncut tool output and any reasoning saved as text. The
path stays in because the notes are cut, and the agent is told to use it when they are not
enough. An account move gets no note: it is the same agent with its whole transcript.

Code builds the note, with no model call. What it says are facts tmux-rc can read for
itself, and the conversation is already there. An AI summary would have to come from the
old account, which is often out of quota when someone moves, or from the new one, which
has to read the history anyway; and it can leave something out without anyone noticing.
The note travels as an argument of the resume command, which both CLIs take as the first
prompt, so it stays small (tmux refuses a command over 16 KB) and holds only what any
local user may see in a process list: paths, branch and file names, and tool names, never
the conversation or a tool's input or output. Nothing replays it, since a later resume is
built from the session's id alone. Outside a repository, or when git is slow, the note
goes without the git lines; git runs none of the repository's own helpers for it, as in
side by side.

Writing structured tool calls instead of notes was rejected: a model that "remembers"
calling a tool it does not have, under another vendor's schema, is worse off than one told
plainly what ran. Asking the source agent to summarise itself was rejected too: it spends
the quota that running out of is a main reason to move.

Crossing vendors is a consent decision, unlike an account move. The last step of the sheet
says the conversation, tool output included, goes from one vendor to the other, and gives
the transcript's size; nothing is sent before that tap. If the import fails the move is
refused, nothing is opened, and the sheet offers AI Handoff instead.

## Moving several sessions at once

A full account blocks every session on it, and the pane menu moves one per visit. So a usage
card at 90% or more has **Move…** (`web/m/move.js`), shown only when the agent has another
signed-in account and this one has sessions here. One sheet holds the ticks and the
destination; the other choices tried, a second sheet for the destination and ticking in the
session list itself, took more taps or more code.

- **No new endpoint.** Each row is a one-session move, as above, with the same guards. The page
  sends them one at a time, because the server runs one at a time anyway, and because only
  then can **Stop after this one** leave the rest untouched. The cost is that the sheet must
  stay open; a batch run by the server would outlive the page but need its own progress,
  cancel and recovery.
- **The sessions are named at the go.** Every ticked pane's session id is read before the first
  move, and each move is bound to it, so one that changes while it waits is refused.
- **A failure stays on its row** and the rest go on. For a move to another account, an older
  copy there is such a failure: replacing it deletes something, so it is decided from that
  session's own pane. A move to Codex still adds to its earlier import, as above.
- **Another vendor is one consent for the batch**, listing every conversation and its size
  before anything is sent.
- **Old panes are exited one by one, by their own buttons.** The sheet also counts those that
  were quota blocked, since they carry on by themselves at the reset, beside their copies.

Nothing here reads GitHub or git, so it works without `gh`, outside a repository and for
sessions with no pull request.

## Safety

- No credentials file is ever shared, copied or linked, and discovering, naming or adding
  a Claude or Codex account never reads one. The Plan usage meter is the exception it
  always was: it reads each metered account's OAuth token in-process to fetch its limits
  ([plan usage](plan-usage.md)), now for every listed account rather than only those a
  pane uses. Antigravity is the other: it keeps no non-secret identity, so discovering one
  of its accounts reads its login the same way, in-process, for the email alone.
- Nothing switches accounts automatically, and nothing routes work to "the plan with
  headroom". A full plan is shown, never worked around.
- Login and logout stay in the provider's own UI.

## Antigravity

`agy` documents no config dir and keeps its Google login in one OS keyring slot for the
whole machine, so on its documented surface two accounts cannot run at once. Two switches in
its binary make it possible, and everything that rests on them is in `openbus/antigravity.py`
(and agent-history's `antigravityDirs`):

- `--gemini_dir=<dir>` makes `agy` keep in `<dir>` everything it keeps in `~/.gemini`:
  settings, conversations, its local server and its token file.
- With `SSH_TTY` set, `agy` believes it runs over SSH, skips the keyring, and signs in to
  that dir's token file. Without it every dir would share the keyring's login.

So an Antigravity account is a `~/.gemini-<name>` dir run as
`env SSH_TTY=1 agy --gemini_dir=<dir>`, and the default `~/.gemini` runs as before, on the
keyring, with an `SSH_TTY` inherited from tmux unset when it is picked by name: the user's
existing login is never touched. Both were tested in sealed sandboxes with
invented logins, on agy 1.5.32 and 1.6.1: two accounts ran side by side, a signed-out dir
reached no keyring at all (no D-Bus traffic), and a sign-out in one dir left the keyring's
login in place.

What it costs, and why it is still worth it:

- **An update can drop either switch.** Then `agy` refuses the unknown flag and the window
  shows its error, or, with `SSH_TTY` ignored, a dir runs on the keyring's login. Only the
  extra accounts stop working: their conversations stay in their dirs, still indexed, and
  nothing deletes one. That is the fallback: a single account, as before.
- **Commands `agy` runs see `SSH_TTY`** and may act as if remote (no browser opened, say).
- **No session default and no side-by-side pick.** A tmux variable cannot add a flag after
  a program, so an Antigravity account is picked per window in the + menu when two or more
  are signed in; with one that is not `~/.gemini`, the server puts the window on it. Only a
  launcher whose first word is `agy` is offered accounts, since the flag is added last. A side-by-side run offers no Antigravity account: it runs the launcher as
  configured, in its session's environment (a run's wrapper script hides where the flag
  would go).
- **Signing in is done in a window**, not in the Add account sheet: run
  `SSH_TTY=1 agy --gemini_dir="$HOME/.gemini-<name>" login --no-browser`, open the link it prints
  and paste the code back. The dir then shows up by itself, named by its login's email,
  which is read from the same token file its meter reads.

The rest is the shape Claude and Codex already have. Usage is metered per dir (each dir's
token, the keyring's for the default). A move copies the conversation's database, by
SQLite's own backup since `agy` may be writing it, and its `brain/` folder, then resumes it
with `--conversation` on the other dir. A folder holding a link (a dependency tree's, say)
refuses the move rather than carry a link out of the account. agent-history indexes every
`~/.gemini-*/antigravity-cli`, and reboot restore resumes a conversation on the dir its copy
was written last. Restore does not yet record which account a pane ran on, so of two copies
the newer wins.

## Alternatives considered

- Guessing the account from the repo or cwd: rejected, a wrong guess silently bills the wrong plan.
- Linking whole dirs between accounts: rejected, it silently shares the login.
- A login form or token paste in tmux-rc: rejected, it moves the credential boundary into tmux-rc.
- Per-account rows in the strip: rejected, several accounts push the list off a phone.
- Moving (not copying) a session between accounts: rejected, see "Moving a session" above.
