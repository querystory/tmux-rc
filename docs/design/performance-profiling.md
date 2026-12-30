# Performance profiling: where daemon CPU goes at 200+ panes

Status: **active profiling guide & empirical audit** of `openbus.server` CPU, subprocess,
and latency behavior at large-fleet scale (200+ panes, measured on a live integration
fleet). Documents how to profile a live daemon, the six bottleneck classes measured at
scale, why a Go rewrite is the wrong first lever (revisiting [go-port.md](go-port.md)),
and a prioritized fix ladder that favors **deleting** polling loops and layered caches
over piling new caches onto them.

## The short version

On a 200+ pane integration fleet, the daemon and its child processes can saturate more
than **1.0 CPU core** — averaging ~0.74 core in Python itself plus ~0.40 core in reaped
child subprocesses (`tmux`, `git`, `find`) over a 2h26m cumulative window, and in a
simultaneous 20-second live window showing ~0.59 core daemon self CPU, ~0.43 core of
child CPU reaped during that window, and ~0.36 core inside the `tmux` server — while
hitting periodic stop-the-world garbage collection pauses on a ~1+ GB heap.

**Almost none of that load is Python compute.** A large share runs outside Python in
short-lived subprocesses and inside `tmux`, and most of the in-process CPU is O(N × M)
redundant filesystem/`/proc` polling, global cache busting, and unnecessary per-character
scanning. Rewriting the daemon in Go before fixing the architecture would spend months
porting those same fork storms and redundant walks into a new language without removing
the bottleneck.

Equally important: **prefer deleting polling loops and layered caches over stacking more
caches onto them.** On a 200+ pane fleet, ~85–90% of panes emit zero bytes in a 5-second
window; four separate directory-polling subsystems can collapse into one cross-platform
`watchfiles` observer; half a dozen independent `/proc` walks can become one per-tick
process-tree snapshot; and moving the 200-frame snapshot rings off the Python heap cuts
RSS dramatically while reducing the container graph the cyclic collector walks. Fix the
architecture in Python first; revisit a narrow Go sidecar only if re-profiling proves it
necessary.

## How to profile `openbus.server` live

Future regressions tend to look identical from `top` ("the daemon is using 100%+ CPU"),
even when the cause is completely different (a fork storm vs a cache miss vs a GC loop).
First locate the live Python daemon PID: `deploy/systemd/tmux-rc.service` launches via
`uv run python -m openbus.server`, so systemd's `MainPID` is the `uv` launcher rather than
Python itself. Select the `openbus.server` Python child inside the unit's cgroup (or read
it from `systemctl --user status tmux-rc`) and verify it before sampling:

```sh
MAIN=$(systemctl --user show -p MainPID --value tmux-rc)
PID=$(pgrep -P "$MAIN" -f "openbus\.server")
ps -p "$PID" -o pid,comm,args
```

Then follow these four steps in order before proposing any optimization.

### 1. Split self vs child CPU and per-thread CPU from `/proc`

Sample `/proc/$PID/stat` twice over a 10–30 second window, divide each tick delta by
`os.sysconf("SC_CLK_TCK")` (`getconf CLK_TCK`) to convert clock ticks into CPU-seconds,
and divide by elapsed wall-clock seconds to put every measurement in the same unit
(**CPU-seconds per wall-clock second**, i.e. fraction of a core): `utime + stime` (time
inside the daemon process itself) versus `cutime + cstime` (lifetime CPU of child
processes credited at the moment the parent reaps them — accurate over long windows for
short-lived children, though spiky on short windows if a long-lived child exits). Sample
the `tmux` server's `/proc/<tmux-pid>/stat` over the same window. Putting all three on one
common core-fraction scale answers the most important question first: is the load inside
Python, in child forks, or in `tmux`?

In the same window, sample `/proc/$PID/task/*/stat` to attribute self CPU to individual
OS thread IDs (TIDs). Note that Linux `/proc/$PID/task/*/comm` only reflects Python's
`Thread.name` starting in Python 3.14; on Python 3.12 and 3.13 every worker thread reports
`python3` in `comm`. Pair the hot TIDs with `uvx py-spy dump -p "$PID"` to map each OS TID
back to its Python thread name (`MainThread`, `tick_*`, `asyncio_*`, background scanners)
so you know whether CPU sits on the event loop or in a worker pool.

### 2. Sample Python stacks with `py-spy`

Record collapsed thread-tagged stacks from `"$PID"` without restarting the daemon (on
Linux, non-child attachment requires `kernel.yama.ptrace_scope=0` or elevated privileges
such as `CAP_SYS_PTRACE`):

```sh
uvx py-spy record -p "$PID" -d 15 -r 25 -t -f raw -o profile.raw
```

Three flag choices matter at fleet scale:

- **`-r 25` (25 Hz) instead of 100 Hz.** A busy daemon carries 60+ live threads across
  worker pools, HTTP handlers, and background tasks. At 100 Hz, `py-spy` can spend more
  time unwinding thread stacks than sampling, introducing lag and skew. 25 Hz over 15
  seconds yields clean attribution with minimal observer effect.
- **`-t` (`--threads`).** Preserves thread identity so watcher tick work (`tick_*`),
  offloaded request/background work (`asyncio_*`), and `MainThread` stay separated instead
  of merging into one undifferentiated stack.
- **`-f raw`.** Emits folded stack lines that aggregate directly by module, function, or
  thread in a terminal, without needing an SVG viewer.

### 3. Measure event-loop stalls and stop-the-world GC pauses

Steady CPU burn and latency spikes have different user impact: a smooth 0.4-core load is
invisible on a phone, while a 400 ms pause freezes HTTP handlers and drops real-time Live
voice audio.

If an optional stall watchdog (such as the `openbus.stall` instrumentation tested on
integration branches, not enabled by default on `main`) is active, check the daemon
journal for its warnings, which separately report:

- **Event-loop stalls** (the main loop missed its wakeup cadence, alongside sampled stacks
  of whichever threads were running).
- **Stop-the-world GC pauses** (the generation collected and how long every thread stayed
  paused).

On plain `main` without that watchdog, collect equivalent latency data by registering a
short-lived timed `gc.callbacks` hook (recording `start` and `stop` timestamps per
generation) paired with an `asyncio.sleep` wakeup-drift probe on the event loop — both
timestamped on the **same `time.monotonic()` clock**. Comparing those intervals shows
which event-loop stalls actually overlap a stop-the-world GC collection. Because an
`asyncio.sleep` probe only detects a stall *after* the event loop resumes, dumping stacks
on wakeup can miss the synchronous blocker that just finished. Note also that
`uvx py-spy record --format raw` aggregates folded stack counts and discards sample
timestamps, so it cannot tell which blocker ran during a specific stall interval. To
match *individual* non-GC stalls directly to the probe's `time.monotonic()` clock, run a
background watchdog thread that snapshots `sys._current_frames()` alongside
`time.monotonic()` *while* the loop is overdue (as the `openbus/stall.py` watchdog on
snapshot `2fce04486` does). Because a Python watchdog thread must acquire the GIL to run,
it cannot sample while native code (a C extension, a long regex, a big encode, or GC)
holds the GIL — its first sample arrives only after the GIL is released; for stalls the
Python watchdog misses, use an out-of-process sampler such as `uvx py-spy record --native`
or `perf`. Use `uvx py-spy record --format speedscope` to examine chronological sample
sequence and relative durations across a recording (not exact `time.monotonic()`
alignment, since `uvx` startup and attach overhead shift when sampling actually starts).
Note that `gc.get_stats()`
only reports collection *counts*, not pause *duration*, so it cannot by itself distinguish
frequent short collections from multi-hundred-millisecond stalls. Keep process RSS
separate from GC pause duration: large `str` payloads raise RSS without adding objects to
the cyclic collector. To diagnose why gen-2 collections are slow, measure the tracked
container graph directly — for example `len(gc.get_objects(2))` and container-type counts
via `collections.Counter(type(o) for o in gc.get_objects(2))`, or a controlled before/after
comparison.

### 4. Isolate hot functions with read-only `cProfile` microbenchmarks

Once `py-spy` implicates a module (for example, transcript lookup, scratch gallery listing,
or ANSI panel splitting), time the suspected function directly under `cProfile` in a
read-only pass under two conditions:

- **Warm caches** (steady-state cost when nothing changed).
- **Cold / invalidated caches** (worst-case cost when a single event busts a cache key).

A function that looks cheap warm and explodes cold is almost always an over-broad cache
key rather than slow code.

## Empirical findings at 200+ pane scale

Profiling a 200+ pane integration fleet surfaced six distinct bottleneck classes. Together
they account for the overwhelming majority of both CPU load and latency stalls.

### 1. Per-pane subprocess storm and `Pane.secret` double-capture

`Watcher._loop()` runs `_tick()` to completion *before* sleeping `POLL_SECONDS` (1.5s),
and only runs `_check_active_fast()` (`FAST_POLL = 0.1s`) during that post-tick sleep
window — not while a sweep is in progress. At 200+ panes, each `_tick()` issues a
`capture-pane` subprocess per pane (200+ forks per sweep) even though roughly **85–90% of
panes produce zero bytes in any 5-second window**. When a sweep takes longer than a second
or two, the observed sweep cadence stretches to `tick_duration + POLL_SECONDS`, while focus
checks run up to 10 Hz during the sleep gap. On top of that baseline, several multipliers
stack up:

- **`Pane.secret` double-capture (`openbus/tmux.py`).** To detect password prompts,
  `Pane.secret` calls `_quiet_reader()`, which checks whether the pane's tty has `ECHO`
  turned off. Password prompts turn `ECHO` off, but so do interactive agent TUIs and
  full-screen editors — roughly 40–50% of panes in an active fleet. For every such pane,
  `_password_prompt()` immediately spawns **two extra `tmux` subprocesses**
  (`display-message` to read `cursor_y` and a second `capture-pane` for the cursor row),
  right after the watcher just captured that exact pane.
- **Auxiliary forks.** Active `/live` streamers capture on demand; `openbus/scratch.py`
  shells out to `find` both for full-tree scans and for single-folder `scratch.read()`
  calls (invoked from `scratch`, `side_by_side`, and `push` when `files=None`); uncached
  `tmux` metadata helpers (`tmux.server_uid()`, `tmux.prefix_key()`, `tmux.show_env()`)
  spawn additional short-lived `tmux` processes; when LLM classification is enabled
  (`self.use_llm`, skipped under `TMUXRC_NO_LLM=1`), `Watcher._tick()` in
  `openbus/watcher.py` maps `_repository_for()` across all panes to keep
  `_known_repositories()` current before parsing (in addition to classification and
  bootstrap reads), caching per `pane.id` with a 60-second TTL
  (`REPOSITORY_REFRESH_SECONDS`) so `git -C <cwd> remote get-url origin` runs only on
  cache miss, `cwd` change, or after that 60-second TTL expires for a pane with a
  non-empty `cwd` — not on a fixed recurring timer; and passing bare command names
  (`tmux`, `find`, `git`) repeats `PATH` resolution on every spawn.

Combined on the measured 200+ pane integration fleet, call-site counts and short-window
`/proc` child polling put the sustained launch rate at an estimated **~70–100 `fork+exec`
calls per second** (a lower bound, since very short-lived children can exit between polls).
Over a simultaneous 20-second live window, child CPU reaped during that window amounted to
~0.43 CPU core and the `tmux` server consumed ~0.36 core alongside the daemon, while
amplifying OS fork/exec overhead and any host-level kernel exec/audit hooks across the
machine.

**Why did the daemon accumulate so many subprocesses in the first place?** A vicious
cycle of local workarounds compounded the baseline `tmux` polling:

- Full-fleet polling and scanning at 200+ panes created GIL contention, so `scratch.py`
  shelled out to `find` to keep directory walks off the GIL.
- `repository.py` forked `git remote` per pane without deduplicating shared working
  directories or caching across longer TTLs.
- On integration branches battling GC pauses from large in-RAM snapshot rings, chart
  queries were even pushed into a fresh `python -m openbus.history` subprocess to dodge
  GC/GIL pauses during Live voice (on `main`, `/api/history` still calls `History.query()`
  in-process).

Each workaround solved a real local symptom by spawning more subprocesses — making the
host-wide fork storm worse. Fixing the root polling and heap causes removes the need for
subprocess workarounds too.

### 2. Redundant per-pane `/proc` and session-dir scans (`openbus/transcript.py` and peers)

During a tick, the watcher asks `transcript.py` for several independent facts about a
pane: `last_reply()`, `turn()`, `turn_live()`, and `model()`. Each entry point resolves
the pane's transcript path independently (`_claude_file` / `_codex_file` /
`codex_session`), repeating `/proc` process-tree walks and `sessions/` directory scans up
to ~4× per pane per tick for the exact same pane snapshot. Across the codebase as a whole,
half a dozen modules walk `/proc/<pid>/task/*/children` independently rather than sharing
one process-tree snapshot per tick.

### 3. Global cache invalidation on Codex rollout globs (`openbus/transcript.py`)

`_codex_rollout(home, thread, _today)` caches a thread's JSONL path keyed on `(home,
thread, _today)` where `_today` is today's date-directory mtime under that `CODEX_HOME`.
Whenever *any* new Codex session starts under that `CODEX_HOME`, today's directory mtime
changes — simultaneously invalidating every cached rollout lookup sharing that sessions
tree (every live Codex pane under that home, plus any `side_by_side` Codex entry with a
known session and source that calls `transcript.latest()`).

Each cache miss runs a three-level `*/*/*/` glob under `sessions/` across thousands of
historical rollout logs. A single new session therefore triggers an O(panes × history)
filesystem scan storm across that archive, stalling worker threads until every pane
re-populates its cache entry.

### 4. Uncached gallery polling and side-by-side store re-reads (`openbus/scratch.py`, `openbus/side_by_side.py`)

Open scratch gallery views poll frequently (`?seen=...`) to notice added, archived, or
updated folders, alongside background `find` scans for scratch push notifications. Walking
hundreds of scratch folders and re-reading unchanged `meta.json` files and thumbnail
states on every poll turns gallery refreshes into a constant background I/O and
JSON-parsing tax even when nothing has changed.

Likewise, `side_by_side.stamp()` re-parses `runs.json` and stats every referenced page
folder and `.exit` file on every `/api/state` encode. Its cost scales with the total
number of recorded runs rather than recent changes, penalizing every dashboard poll.

### 5. ANSI side-panel scanning on bar-less panes (`openbus/tmux.py`)

On `main`, `capture_pane()` invokes `split_side_panel()` directly on every marked capture
with no screen-reading cache. `split_side_panel()` scans every visible row character by
character through Unicode cell-width classification (`_bars()`) to locate vertical divider
columns — even on panes that contain no vertical box-drawing character anywhere on screen
(the vast majority of plain shells and single-column agent screens).

A fixed-size LRU cache around screen reading (`SCREENS_KEPT = 256`) was tried on an
integration branch, and revealed a second pitfall: when an LRU sits barely above a 200+
pane fleet size, a small burst of scrollback reads or extra captures evicts the oldest
live panes just before their next tick arrives, turning an intended steady-state cache
hit into continuous thrashing. Skipping silent panes and adding a fast-path check for
bar-less screens avoids both the uncached work on `main` and fragile LRU sizing.

### 6. Large snapshot RSS and gen-2 stop-the-world GC pauses (`openbus/watcher.py`)

The watcher keeps up to `SNAPSHOT_HISTORY` (200) full-text screen snapshots per pane
(up to ~5 MB/pane worst case). On a 200+ pane fleet, those snapshot strings naturally grow
process RSS past 1 GB.

It helps to distinguish two separate mechanisms in CPython:

- **RSS footprint** is dominated by the `str` snapshot payloads themselves. Because Python
  `str` objects cannot participate in reference cycles, CPython's cyclic GC does **not**
  traverse them.
- **Stop-the-world gen-2 GC pauses** come from traversing the long-lived **container
  graph** — the per-pane dicts, lists, snapshot/event records, and caches accumulated over
  hours — whenever per-tick allocation churn crosses Python's default gen-2 threshold
  (every 5–15 seconds on a busy fleet).

The daemon runs one `gc.collect()` and `gc.freeze()` at startup, before the watcher starts
(`lifespan` in `openbus/server.py`), after importing the Google parse library when parsing
uses it. That takes code and boot objects out of every later collection, and pins no work
because none exists yet. The per-pane container graphs grow after it, so they are still
traversed in generation 2.

Historical: the integration-branch profiles in this document predate that. They ran a
workaround (`_settle_heap()`) that froze shortly *after* the first pane inventory loaded.

## Why not rewrite in Go (revisiting [go-port.md](go-port.md))

When daemon CPU climbs past a full core, "rewrite it in Go" is the natural reflex —
especially because [go-port.md](go-port.md) already explored porting `openbus/`. Two
empirical facts make a Go rewrite the wrong lever here:

1. **The rewrite surface grew by roughly an order of magnitude.** [go-port.md](go-port.md)
   was written when `openbus/` was ~2,270 LOC across nine files and estimated one to two
   focused weeks for parity. `openbus/` has since grown past ~28,000 LOC across Live
   voice, scratch previews, side-by-side runs, multi-machine peer proxying, PR
   associations, and agent accounts. A full port is no longer a quick sprint; it is a
   multi-month rewrite with substantial regression risk across subtle terminal and
   classification heuristics.
2. **Profiling disproves the "Python compute" hypothesis.** As a historical point-in-time
   baseline on disposable integration snapshot `2fce04486` (combining open PRs over a
   workload of 200+ panes, ~700 scratch folders, and ~6,600 Codex rollout files), keep
   simultaneous and cumulative windows strictly separate:
   - **Simultaneous 20-second live window** (all three measured over the exact same 20s
     interval via `/proc` tick deltas): **58.5%** of a core in daemon Python self CPU,
     **42.7%** in child CPU credited/reaped during that 20-second window, and **35.9%** of
     a core in the `tmux` server alongside it. Because `/proc/$PID/stat`'s `cutime +
     cstime` credits a child's lifetime CPU when the parent reaps it (not necessarily when
     the child ran), treat the short-window `42.7%` figure as reaped-in-window attribution
     rather than guaranteed continuous load within those 20 seconds.
   - **Separate cumulative averages** (different lifetimes, not directly additive): over
     2h26m of daemon uptime — long enough for reap timing to average out across
     short-lived children — the daemon averaged **73.5%** self and **40.4%** reaped
     children, while `tmux` had a **20.6%** lifetime average.
   - **Estimated subprocess launch rate:** per-tick call-site counts and short-window
     `/proc` child-process polling give an estimate / lower bound of ~70–100 `fork+exec`
     calls/sec (short-lived children can exit between polls, and `/proc/$PID/stat` CPU
     counters and `py-spy` measure CPU time rather than launch counts). For exact launch
     counts, use either:
     - *In-process (portable across Linux and macOS, no root):* a Python
       `sys.addaudithook` callback on `"subprocess.Popen"` fires *before* execution, so it
       counts exact **launch attempts** (including failed lookups such as
       `FileNotFoundError`) and their `argv`; to count only *successful* launches in
       Python, wrap `subprocess.Popen.__init__` and count after it returns successfully.
     - *Kernel-level (`bpftrace` / `perf`):* match `sched:sched_process_fork` on the
       daemon's thread-group ID (`pid` in `bpftrace` is TGID) to record child PIDs, then
       match `sched:sched_process_exec` on those recorded child PIDs (since `exec` fires
       under the child PID, not the daemon's PID) and delete entries on `exec`/exit so
       each `exec` is counted once.

   Because disposable integration snapshots move as PRs land, treat those numbers as a
   point-in-time baseline for that build and re-run the four-step playbook above on your
   target revision. The structural conclusion holds across revisions: the in-process CPU
   is overwhelmingly algorithmic waste (repeated `/proc` walks, global cache invalidation
   over thousands of rollout files, uncached JSON polling, character-by-character scans
   with no fast path). Translating those same patterns into Go preserves the fork storm,
   preserves the `tmux` server load, preserves the kernel exec overhead, and preserves the
   O(N × M) directory walks.

**When Go *would* be justified:** only as a **small, targeted sidecar** — not a full
rewrite — and only if, *after* the architectural waste and redundant forks are gone,
CPython's GIL or GC latency jitter still degrades real-time paths (such as Live voice
audio) at 500+ panes. Separately, the *strategic* argument in [go-port.md](go-port.md)
(sharing protocol types and single-binary deployment with a Go cloud relay) still stands
on its own terms, but belongs on the cloud-relay timeline rather than the CPU-remediation
path.

## Prioritized optimization ladder

Order fixes by **CPU/latency removed per unit of architectural risk**, and prefer
**architectural deletions** — removing polling loops, layered caches, and workarounds —
over bolting new cache layers onto existing polling loops. Re-profile with the playbook
above after each tier before starting the next.

### Tier 1 — Immediate, low-risk wins (cut forks, redundant walks, and silent captures)

These stay inside the existing daemon structure, touch isolated seams, and remove the
bulk of wasted work right away:

1. **Skip silent panes using `#{window_activity}` (with its two edge cases handled).** On
   a 200+ pane fleet, ~85–90% of panes produce zero bytes in any 5-second window, and
   `list-panes` already fetches `#{window_activity}` for free. Two `tmux` semantics must
   be respected so updates are never missed:
   - *1-second granularity:* output written in the same second after a capture begins will
     not bump `#{window_activity}`. Only skip a pane when the previous capture **started**
     (not merely finished) strictly *after* `window_activity + 1s`, no pane geometry or
     mode changed, no forced reparse/input arrived, and a periodic reconciliation safety
     pass still sweeps idle panes.
   - *Window-wide scope:* `#{window_activity}` tracks the whole window, so one active
     sibling pane in a split window defeats skipping for quiet siblings in that window
     (which Tier 3's per-pane `%output` dirty set solves cleanly).
2. **Zero-extra-fork `Pane.secret`.** Do *not* index transformed or trimmed `capture-pane`
   text using a `cursor_y` read earlier in `list-panes` (the cursor can move between
   calls, and capture transformations shift row indices). Instead, piggyback the raw
   cursor-row read (`capture-pane -p -J -S -8 -E #{cursor_y}`) onto the same `tmux`
   command invocation/queue *before* any text transformations, and retain the fresh
   post-capture tty `ECHO`/foreground-pgrp recheck so an answered prompt cannot falsely
   remain secret.
3. **One `/proc` process-tree snapshot per tick + single-pass transcript lookup.** Take a
   single `/proc` process-tree snapshot once per tick instead of having half a dozen
   modules independently walk `/proc/<pid>/task/*/children`, and resolve each pane's
   transcript path once per tick across `last_reply`, `turn`, `turn_live`, and `model`.
4. **Deduplicated Git repository lookups, cached `tmux` metadata, and `split_side_panel`
   fast-path.** Keep `git -C <cwd> remote get-url origin` as the authoritative resolver
   (preserving global `~/.gitconfig` `url.*.insteadOf` rewrites, `[include]`/`[includeIf]`,
   worktrees, bare repositories, and subprocess timeouts without reimplementing Git's
   config semantics), and eliminate the fork volume instead by deduplicating lookups by
   `cwd` across panes sharing a working directory and lengthening the refresh TTL (for
   example, 300s instead of 60s). Cache `tmux` metadata with explicit staleness bounds:
   keep `tmux.server_uid(strict=True)` **uncached** (live socket round-trip so history
   and checkpoints never record under a wedged or replaced server), and cache only
   non-strict callers (`pane_uid`, telemetry, UI routes) verified against
   `/proc/<tmux-pid>/stat` process start ticks plus a short TTL (re-querying immediately
   on server exit, restart, or socket change); give `tmux.show_env()` a short TTL
   invalidated immediately by `set_env()` and on server change; and give
   `tmux.prefix_key()` a short TTL invalidated on server change. For direct subprocess
   calls, cache resolved binary paths (`shutil.which(..., path=...)`) keyed on the
   effective `PATH` of the call with a short TTL, evicting and re-resolving on
   `FileNotFoundError`/`PermissionError`. Keep wrapped invocations — such as
   `new_session()` running `tmux` through `systemd-run --scope` (`openbus/tmux.py`) —
   **uncached** (passing bare `"tmux"` so the wrapper resolves `PATH` fresh), because a
   missing cached binary behind a wrapper surfaces as a nonzero `CalledProcessError`
   rather than `FileNotFoundError`/`PermissionError`, and arbitrary nonzero exits must not
   be retried blindly. In `split_side_panel()`, short-circuit immediately when a screen
   contains no vertical bar glyph at all.
5. **Tactical cache fixes (if landed before Tier 2's `watchfiles` observer).** Replacing
   `_codex_rollout()`'s full-archive glob with an incremental thread-ID index and keying
   scratch/`side_by_side` reads on exact `(st_ino, st_mtime_ns, st_ctime_ns, st_size)`
   stat signatures (retaining `st_ctime_ns`, as `side_by_side.stamp()` in
   `openbus/side_by_side.py` already does, so same-size in-place rewrites that preserve
   mtime — such as `shutil.copy2` — are still detected) stops the worst cache-miss storms
   immediately. Treat these as stopgaps if Tier 2's unified `watchfiles` observer replaces
   them cleanly.

### Tier 2 — Architectural simplifications that delete polling, caches, and workarounds

Rather than maintaining four separate directory-polling caches and nursing a 1+ GB heap,
remove the underlying mechanisms:

1. **One cross-platform `watchfiles` observer replacing four poll-and-cache systems.**
   Use `watchfiles` (backed by the Rust `notify` crate: native Linux `inotify` plus native
   recursive macOS `FSEvents`, with `awatch` running the blocking OS wait in Rust off the
   GIL via `anyio.to_thread.run_sync` while batch preparation and Python filtering still
   run on the event loop, so large bursts can briefly occupy the loop) rather than
   hand-rolled Linux-only ctypes `inotify` with a degraded macOS polling fallback. One
   filesystem observer replaces **four** separate directory-polling systems at once:
   - Scratch gallery and push notifications (deleting `scratch.py`'s `find` subprocesses
     and hundreds-of-folders directory scans),
   - Claude session metadata (`~/.claude/sessions/`),
   - Codex rollout trees (`~/.codex/sessions/YYYY/MM/DD`), and
   - Bounded `side_by_side` metadata files/directories (`runs.json` and per-run `.exit`
     files — not worktree contents).

   On Linux, `inotify` allocates one watch per *subdirectory* (not just per top-level
   folder), and `watchfiles` applies Python filters only *after* watches are registered —
   so recursively watching `side_by_side.root()` (which contains Git worktrees) would
   consume far more watches than ~700 top-level scratch folders. Keep watch roots bounded
   and non-worktree, and check the recursive subdirectory count against the host's
   `fs.inotify.max_user_watches` limit before assuming headroom (macOS uses recursive
   `FSEvents` natively). Keep non-filesystem state transitions tracked
   explicitly alongside the observer: `pending`'s 60-second clock deadline, `scratch.tag()`
   changes driven by pane state or pane closes, `side_by_side.stamp()`'s in-memory set of
   in-flight quick reads (`side_by_side.reading`, mutated by `openbus/quick_read.py` on
   start and completion/failure without touching disk — which must still fire explicit
   change notifications so a second device never misses a started read or stays stuck
   showing one in progress), and client refresh triggers are not disk events and still
   belong in memory/timer state.
2. **Shrink snapshot RSS and long-lived GC container graphs.** Distinguish what each
   storage change actually improves:
   - *In-heap compression* (storing per-pane `SNAPSHOT_HISTORY` text as compressed `bytes`
     payloads) targets an order-of-magnitude reduction in snapshot RSS (~10× smaller on
     text-heavy terminal history), while keeping the per-pane list/dict wrapper entries in
     Python's heap (so cyclic GC still traverses those container wrappers).
   - *Spilling older snapshots to SQLite/disk* (and flattening remaining in-memory
     records) shrinks **both** RSS and the GC-tracked container graph CPython's cyclic
     collector must walk on gen-2 collections — removing the pressure behind
     integration-branch workarounds like `_settle_heap()` / `gc.freeze()` or
     subprocess-isolated `python -m openbus.history` chart queries.
3. **Replace Starlette `BaseHTTPMiddleware` (`no_cache`) with pure ASGI middleware.**
   `@app.middleware("http")` wraps every request in `BaseHTTPMiddleware`, adding extra
   async task and response-stream allocations on hot endpoints (`/api/state`,
   `/scratch/?seen=`). Keep eligible `/scratch/` document redirects **before** dispatching
   to the downstream ASGI app (preserving redirect policy without triggering wasted
   downstream renders), and in the ASGI `send` hook preserve **all** response headers and
   policies `no_cache` enforces today — not just `Cache-Control`: `Content-Security-Policy`
   (`scratch.SANDBOX` on `/scratch/` and `/docs/mocks/`, `frame-ancestors 'self'`
   elsewhere), `Permissions-Policy: microphone=(self)`, `Cache-Control` plus stripping
   `etag`/`last-modified`, scratch visit recording on document/iframe `200`/`202`
   responses, and rewriting same-host `Location` redirects to path-only URLs behind TLS
   tunnels.

### Tier 3 — Structural `tmux` simplification: hybrid `tmux -C` dirty-set client

The dirty set and focus notifications are built: see
[control-mode-reads.md](control-mode-reads.md). Captures still fork one `capture-pane` each.

[go-port.md](go-port.md) weighed control mode (`tmux -C` / `-CC`) and rejected it — for
good reasons at the time:

- It was written for a fleet of ~10–30 panes, where one `capture-pane` per pane every
  1.5s was ~10–20 forks/sec ("negligible").
- It evaluated full `%output` stream consumption, which would force the daemon to
  reimplement a terminal emulator.
- A control-mode connection is an attached client and adds persistent-connection state
  (reconnect, framing, and client-size isolation) that stateless one-shot CLI calls avoid.

At **200+ panes**, the tradeoff shifts enough to keep control mode as Tier 3 — using a
**hybrid dirty-set design** that avoids terminal emulation altogether:

- Hold persistent `tmux -C` control connection(s) configured so they do not affect window
  sizing (`-f ignore-size`), and explicitly exclude daemon-owned control clients from
  attachment and activity accounting (`fit._in_use()` in `openbus/fit.py`,
  `Pane.is_attached`, and `release_attached()`): `-f ignore-size` alone does not prevent
  `fit._in_use()` from treating an attached control client as a human terminal and
  blocking or undoing phone fitting. Because a `tmux -C` client receives `%output`
  notifications **only for windows in its attached session**, covering a server-wide fleet
  (`list-panes -a`) requires tracking and attaching across sessions (including newly
  created ones) or retaining periodic reconciliation for unattached sessions.
- Treat `%output %id` events strictly as a per-pane dirty flag (`dirty.add(id)`), solving
  `#{window_activity}`'s noisy-sibling limitation, and track focus changes directly from
  control-mode notifications. Because `%output` misses non-output visual changes (such as
  pane resizes emitting `%layout-change`, or copy/mode transitions), also mark affected
  panes dirty on `%layout-change` / mode events and run a full baseline refresh on initial
  attach or reconnect.
- Pipeline `capture-pane` commands over the control pipe only for dirty panes (the
  ~10–15% of the fleet that actually produced output).

For the migrated capture and focus paths, this eliminates per-pane `tmux` forks (**0
forks/sec** on capture/focus) and lets the daemon **delete** `FAST_POLL` (and any
screen-reading LRU cache that only existed to absorb full-fleet sweeps). Other `tmux` CLI
callers — such as `tmux.server_running()`, `list-panes`, and `/api/state`'s
`tmux.prefix_key()` — must also migrate onto the control channel or be cached if the goal
is zero `tmux` forks overall. Because control mode introduces attached-client semantics,
multi-session tracking, and stateful reconnect handling, land Tiers 1 and 2 first,
re-profile with `/proc` + `py-spy`, and take on `tmux -C` only once the remaining capture
floor is proven to be the top bottleneck.
