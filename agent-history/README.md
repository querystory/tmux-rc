# agent-history

A small, greppable index of coding-agent sessions, so a person or a router such as
Live Mode can find past work across projects and resume it. It is independent of the
tmux-rc daemon: it indexes sessions that never ran in a pane (subagents, IDE sessions,
headless runs), and runs whether or not the daemon is up.

Status: Claude Code, Codex, omp, opencode, Freehand and Antigravity CLI. Summaries follow.
Claude and Codex sessions are read from every account in HOME (`~/.claude` and each
`~/.claude-<name>`, `~/.codex` and each `~/.codex-<name>`), or from `CLAUDE_CONFIG_DIR`
or `CODEX_HOME` alone when it is set: a thread on a second Codex account is found and
resumed like one on the first.

## Why an index and not a copy

Harness transcripts are mostly tool output: in a measured sample, what the human typed
was about 1% of the bytes and assistant prose under 3%. Search over the raw files is
already fast (`rg` over every transcript here takes tens of milliseconds); what it lacks
is identity, ranking and a record that survives the harness. So the index keeps the
small part that matters — where the work happened, what the human asked and decided,
PR links, how to resume — and points at the transcript for everything else. Nothing is
copied, and harness directories are only ever read.

The index is plain files rather than a database so the same `rg` searches it and the
transcripts, and a person or agent can read an entry without tooling.

## Memory is pulled, never pushed

Nothing here injects context into a session. The hook writes only to the index and
prints nothing. The index is read deliberately — by you, or by tmux-rc when routing a
request — because stale or wrong history silently fed to an agent is worse than none.

## Index format (the contract with consumers)

`~/agent-history/index/<harness>/<session>.md`, with subagents at
`<harness>/<parent-session>/<agent>.md` (`$AGENT_HISTORY_DIR` overrides the root).

Each entry is front matter of `key: value` lines whose values are JSON, which keeps it
valid YAML and one greppable line per field: `harness`, `session_id`, `parent_session`,
`source`, `source_missing`, `cwd`, `branches`, `entrypoint` (the harness's own word:
Claude's `sdk-cli` and Codex's `exec` are headless), `title` (the user's name for the session over the generated one),
`started`, `last_active`, `prs`, `subagents` (Antigravity's, whose `prs` it counts), `resume_argv` (the command to run in `cwd`, for programs,
which must never go through a shell), `resume` (the same as a quoted line to paste), `messages`. Empty fields are omitted. The body
is the human's messages, one `## <timestamp> · <how it was sent>` section each; a
subagent's body is the task its parent gave it.

Entries are derived: deleting the index and running `reconcile` rebuilds it from any
transcripts that still exist. When a harness deletes a transcript, its entry is kept and
marked `source_missing: true` — it can no longer be grepped for detail or resumed, but
what the human said is not lost. Retention is otherwise the harness's setting.

## Running it

`go build -o ~/.local/bin/agent-history .` then register `agent-history hook` for Claude
Code's `Stop`, `SessionEnd` and `SubagentStop` hooks. The hook hands the transcript to a
detached child and returns in milliseconds. `SubagentStop` indexes only the subagent's own
transcript; its parent is indexed by its own `Stop`. Claude only appends to a
transcript, so a large one (over a megabyte) is resumed where the last read stopped, from progress kept
in `state/claude/`, rather than decoded again: a long session's transcript reaches
hundreds of megabytes, and every turn's hook would otherwise read all of it. A
transcript that shrank, was replaced or no longer holds the bytes it ended with is read
again from the start. `agent-history reconcile` repairs whatever
hooks missed (hard reboot, killed session, hooks not yet installed); hooks run one
themselves when the last is more than six hours old, so no timer is needed.

Codex, omp and Antigravity have no such hook here, so their sessions (each Codex account's `sessions/`; `~/.omp/agent/sessions` or `$PI_CODING_AGENT_DIR/sessions`; `~/.gemini/antigravity-cli` and each `~/.gemini-*/antigravity-cli`) arrive with reconcile, which `resolve` also starts in the background when one is due.
`agent-history session <transcript|codex-thread-id>` indexes one session and its subagents now
(a Codex thread from `$CODEX_HOME`) and nothing else, for tmux-rc's session report. No search waits for a reconcile, so a search after a long idle period answers from the index as
it was and starts the refresh; a later search sees the result.

An entry is one Codex thread, not one file: resuming a thread continues it in a new
rollout file under the same ID, so its files are read together and the entry is fresh
while none is newer. Its `prs` are read off the `gh pr create` commands that opened them,
since Codex records none itself; PRs it only viewed or commented on are not its. Its title is the thread name Codex keeps in `session_index.jsonl`;
renaming an idle thread touches no rollout, so the rename's time dates the entry as
well. The source is the thread's latest file, the one Codex's retention deletes last.
Work a thread delegates (`thread_spawn`) is indexed under it like a Claude subagent,
named by its task's path, since Codex stores the task itself encrypted. Approval
reviews (`guardian`) are left out: their task is a copy of the parent's transcript.

An omp session is one file. Its first line is a title slot omp rewrites in place, so it
holds the current name. omp also records the notifications it injects as `role: user`,
marking them synthetic or agent-attributed, so only unmarked ones count as typed. A
subagent's transcript sits in a folder named after its parent's file, and is named for
the agent; its body is the task (`session_init`) the parent gave it. omp's custom
session directories and profiles are not followed: sessions there are not indexed.

opencode keeps every session in one SQLite database. It is read through opencode's own
`opencode db` command rather than a SQLite driver, which would be this tool's first
dependency and several megabytes of binary for one reader; the cost is one opencode
start (well under a second) per refresh, so all sessions are read in a single query.
An entry is fresh while its row's `time_updated` is, and its source is the database,
so a session deleted inside it is not marked missing. Its subagents (task sessions)
are indexed under their parent, with the task as their body. Freehand keeps each
session in a folder (`~/.freehand/sessions/<id>`, or `$FREEHAND_HOME`), with what the
person typed already separated out in `messages.json`.

Neither opencode nor Freehand says which of its sessions are running: opencode holds the database, not a
session, open, and Freehand locks a session only during a turn. So their sessions are
always `running_unknown`, and resolve offers no command to resume one.

An Antigravity conversation is a folder under `~/.gemini/antigravity-cli/brain`. Its
transcript gives the prompts and their times but names no directory or title, so those
come from the JSON files the CLI keeps beside it. The directory is the last one its prompt history records
(a prompt may record none), else the workspace the CLI's listing gives it, else the one directory whose
latest conversation it is; with none of these, or where the one that decides names
several, it has no `cwd`. `agy` can resume it from any
directory, so reboot restore does, in its pane's own; Live Mode, with no pane to go by,
declines rather than open an agent in a guessed one. Its SQLite files hold
more and are not read, for opencode's reason, so a `-p` run is not told from a person's
conversation: nothing on disk marks one. Subagents get no entry of their own (nobody typed
in them), but the PRs they open go on the conversation that set them going, the first one
to message them, so a restarted `agy` keeps its subagents' PRs. Its `prs` are read off
`gh pr create` as Codex's are, but per step: a step's tool calls run at once and their
results come back in any order, naming none, so its creates are weighed against all the
URLs its commands printed. They are nobody's when something else in the step could have
printed one: gh run for more than its creates (a lookup), a fallback (`||`) on a create, or a
command the transcript cut off, since what was cut may be anything. gh counts wherever the
word appears, quotes and heredocs included, since something may run it there; a PR body that
only mentions gh costs its link. For creates and fallbacks, text a command passes (quoted or
in a heredoc) is not read as commands, and a heredoc that never closes makes the step unsure. This is a reading of shell text, not a
parse, so some constructs are misread. It errs toward linking nothing, and a misread link
is bounded where it is used: tmux-rc takes a PR's opener to be the earliest-started
session that lists it, and, when it knows when the PR was opened, only one that began
before. Subagents are matched to their conversation across accounts, as moving a
conversation leaves theirs behind. So when an account's folder or notes can't be read, or
a subagent's transcript can't (its conversation unknown), no Antigravity entry is rebuilt
until they can (an entry whose transcript is gone is still marked so); an account with no
conversations is skipped whatever its notes. Each `~/.gemini-<name>/antigravity-cli` is another account's (the folder
its undocumented `--gemini_dir` flag gives one; docs/design/agent-accounts.md), indexed the
same way from its own files, and a conversation copied to two is indexed from the copy
written last, as a Claude session in two accounts is. Other folders are not followed.

Both opencode and Freehand can refresh their own sessions after each turn, so a search needn't wait for a
reconcile. `agent-history hook opencode` and `agent-history hook freehand` read nothing
and return at once, refreshing that harness in the background (or reconciling every
harness, when one is due). For opencode, a plugin file such as
`~/.config/opencode/plugins/agent-history.js`:

    export const AgentHistory = async ({ $ }) => ({
      event: async ({ event }) => {
        if (event.type === "session.idle")
          await $`${process.env.HOME}/.local/bin/agent-history hook opencode`.quiet().nothrow()
      },
    })

For Freehand, in `~/.freehand/config.json`:
`"hooks": {"post_turn": ["$HOME/.local/bin/agent-history hook freehand"]}`.
`make doctor` reports either missing where that harness is installed.

## Resolving a request

`agent-history resolve [-json] [-harness claude|codex|omp|opencode|freehand|antigravity] [-all] <query>` answers "where does
this belong?" for a request like "fix live mode": the likeliest repos and, in each, the
sessions to resume. It reads only the index, takes milliseconds, and calls no model.

Scoring is deliberately simple. Each query word and adjacent word pair is weighted by
how rare it is across sessions, so "fix" barely counts and "live mode" decides; the
session's title, branches and PR links count more than passing mentions; hits saturate
so one long session can't bury the rest; and weight halves every two weeks of
inactivity. A repo ranks by its best three sessions, not its volume, and git worktrees
fold into their main repo. Headless runs and subagents are left out unless `-all`.
Paraphrase ("the voice thing" for Live Mode) is out of reach by design until real misses
justify aliases or embeddings.

Each session lists the query terms that hit it (`matched`). A title is the agent's one-line
summary and often never names a topic the session spent an hour on; without the terms, a
caller (Live's chat model, in practice) reads a correct hit as a miss and keeps searching.

Each session also says whether it is `running` now, and in which tmux pane, so a caller
can send to the live agent instead of resuming a second copy onto the same transcript.
This comes from the registry Claude Code keeps of its live processes
(`~/.claude/sessions/<pid>.json`); an entry only counts while its pid is alive with the
start time it registered, since the files outlive crashes and pids get reused.

Codex keeps no registry, but a running thread has its rollout held open, so the open
files of the user's `codex` processes say which threads are live — proof that needs no
start time check. Only codex processes count: an editor or `tail -f` on a rollout is
not the session. The process's `TMUX_PANE` says where it runs. omp is read the same
way: a running `omp` holds its session's file open, and its idle worker processes
(also named `omp`) hold none. Antigravity holds a lock file named for the conversation it
shows, `presence/<id>.lock`, but a second `agy` on a conversation that is already open
(opened with `--conversation`, or reached with `/resume`) never takes the lock. Its pane is left with no
conversation, though it shows one and its command line may name one: after `/resume` that
name is stale, and a wrong conversation is worse than none, since Live Mode and reboot
restore would then act on it. Once the holder exits, the conversation reads as stopped.

Which codex process holds the rollout has changed. Codex now runs its threads in a
shared app-server daemon (`codex app-server`, one per user) that holds the rollout of
every thread its clients show, while the terminal clients hold none; the daemon has
left every terminal, and it is nobody's session, so it is never reported as the
thread's process. Nor is the sandbox helper that runs tool commands under the name
`codex` with its client's files. The client is found from its command line instead:
`codex resume <id>` names the thread it started on, and while the daemon holds that
thread open, that process, in its pane, is the thread's — which is what every pane a
reboot restore brings back runs. The name is evidence, not a verdict: a client can
switch threads in-app (`/new`) and its command line still says where it began, so a
named thread nothing holds open is not running, and a thread two clients name is left
with no process rather than given to either. Nor does the daemon's hold say a client
is showing the thread: the daemon keeps a thread loaded, rollout and writer lock, after
its client has quit, so a pid-less thread may be one nobody is looking at. A thread started
fresh (`codex` with no ID) has no such name anywhere the client leaves it: not in its
environment, its open files, or the rollout; and the daemon doesn't say which
connection owns which thread. So it is reported live with no `pid` and no pane until
the daemon lets it go. tmux-rc fills that gap from the screen when it can: a Codex
status bar configured to show `session-id` (see docs/agent-setup.md) shows the thread
ID, so Live treats the one watched Codex pane whose status bar shows it as the thread's
pane. Thread names aren't used for this, since two live threads can share one.
Reboot restore reads the same status bar ahead of the command line, so a pane that ran
`/new` is recorded on the thread it shows.
Otherwise the thread counts as running out of reach, and Live still refuses to start a
second copy.

If a harness can't tell what is running, only its own sessions are marked
`running_unknown`; the other harnesses' answers stand.

`agent-history get <session-id>` prints one session in the same JSON shape, for a caller
that already chose it; the ID must be a plain name, so it can't reach outside the index.
