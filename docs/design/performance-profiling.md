# Performance profiling: where daemon CPU goes at 200+ panes

Status: **active profiling guide & empirical audit** of `openbus.server` CPU, subprocess,
and latency behavior at large-fleet scale (200+ panes). Documents how to profile a live
daemon, the six bottleneck classes measured at scale, why a Go rewrite is the wrong first
lever (revisiting [go-port.md](go-port.md)), and a prioritized fix ladder that favors
**deleting** polling loops and layered caches over piling new caches onto them.

## The short version

At 200+ panes, the daemon can saturate more than one full CPU core continuously — while
driving ~20% of a core inside `tmux` itself — and trigger periodic stop-the-world garbage
collection pauses across a ~1+ GB heap.

**Almost none of that load is Python compute.** Roughly 40% of the daemon's CPU time is
spent outside Python in child subprocesses (`tmux`, `git`, `find`), and most of the
in-process CPU is O(N × M) redundant filesystem/`/proc` polling, global cache busting, and
unnecessary per-character scanning. Rewriting the daemon in Go before fixing the
architecture would spend months porting those same fork storms and redundant walks into a
new language without removing the bottleneck.

Equally important: **prefer deleting polling loops and layered caches over stacking more
caches onto them.** On a 200+ pane fleet, ~85–90% of panes emit zero bytes in a 5-second
window; four separate directory-polling subsystems can collapse into one cross-platform
`watchfiles` observer; half a dozen independent `/proc` walks can become one per-tick
process-tree snapshot; and moving the 200-frame snapshot rings off the Python heap cuts
RSS ~10× while deleting GC-pause and subprocess workarounds outright. Fix the
architecture in Python first; revisit a narrow Go sidecar only if re-profiling proves it
necessary.

## How to profile `openbus.server` live

Future regressions tend to look identical from `top` ("the daemon is using 100%+ CPU"),
even when the cause is completely different (a fork storm vs a cache miss vs a GC loop).
Follow these four steps in order before proposing any optimization.

### 1. Split self vs child CPU and per-thread CPU from `/proc`

Sample `/proc/<pid>/stat` twice over a 10–30 second window and compare the deltas of
`utime + stime` (time inside the daemon process itself) against `cutime + cstime` (time
spent in reaped child processes). That single ratio answers the most important question
first: is the load inside Python, or is the daemon mostly a fork loop driving `tmux` and
`git`?

In the same window, sample `/proc/<pid>/task/*/stat` alongside each thread's `comm` name.
That attributes self CPU across the main event loop (`MainThread`), watcher tick threads
(`tick_*`), `asyncio` thread-pool workers (`asyncio_*`), and any background scanners — so
you immediately know whether a stall comes from the event loop itself or a worker pool.

### 2. Sample Python stacks with `py-spy`

Capture collapsed thread-tagged stacks from the live process without restarting it:

```sh
uvx py-spy record -p <pid> -d 15 -r 25 -t -f raw -o profile.raw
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

### 3. Check `openbus.stall` warnings in daemon logs

Steady CPU burn and latency spikes have different user impact: a smooth 40% core load is
invisible on a phone, while a 400 ms pause freezes HTTP handlers and drops real-time Live
voice audio. Check the daemon journal for `openbus.stall` warnings, which separately
report:

- **Event-loop stalls** (the main loop missed its wakeup cadence, alongside sampled stacks
  of whichever threads were running).
- **Stop-the-world GC pauses** (the generation collected and how long every thread stayed
  paused).

Correlating GC stall intervals with process RSS tells you whether the problem is
allocation churn, heap size, or a blocking call on the event loop.

### 4. Isolate hot functions with read-only `cProfile` microbenchmarks

Once `py-spy` implicates a module (for example, transcript lookup, scratch gallery listing,
or ANSI panel splitting), time the suspected function directly under `cProfile` in a
read-only pass under two conditions:

- **Warm caches** (steady-state cost when nothing changed).
- **Cold / invalidated caches** (worst-case cost when a single event busts a cache key).

A function that looks cheap warm and explodes cold is almost always an over-broad cache
key rather than slow code.

## Empirical findings at 200+ pane scale

Profiling a 200+ pane fleet surfaced six distinct bottleneck classes. Together they account
for the overwhelming majority of both CPU load and latency stalls.

### 1. Per-pane subprocess storm and `Pane.secret` double-capture

The watcher polls every pane every `POLL_SECONDS` (1.5s), issuing a `capture-pane`
subprocess per pane — 200+ forks per tick at fleet scale — even though roughly **85–90% of
panes produce zero bytes in any 5-second window**. On top of that baseline, several
multipliers stack up:

- **`Pane.secret` double-capture (`openbus/tmux.py`).** To detect password prompts,
  `Pane.secret` calls `_quiet_reader()`, which checks whether the pane's tty has `ECHO`
  turned off. Password prompts turn `ECHO` off, but so do interactive agent TUIs and
  full-screen editors — roughly 40–50% of panes in an active fleet. For every such pane,
  `_password_prompt()` immediately spawns **two extra `tmux` subprocesses**
  (`display-message` to read `cursor_y` and a second `capture-pane` for the cursor row),
  right after the watcher just captured that exact pane.
- **High-frequency focus polling and auxiliary forks.** `FAST_POLL` (0.1s in
  `openbus/watcher.py`) adds 10 `display-message` forks/sec continuously, live `/live`
  streamers capture on demand, and `openbus/repository.py` shells out to
  `git -C <cwd> remote get-url origin` per pane on every `REPOSITORY_REFRESH_SECONDS`
  cycle.

Combined, the daemon sustains roughly **70–100 `fork+exec` calls per second** continuously.
Beyond burning ~40% of the daemon's own accounted CPU in child processes and ~20% of a
core inside the `tmux` server, a continuous fork storm amplifies OS fork/exec overhead and
any host-level kernel exec/audit hooks across the machine.

**Why did the daemon accumulate so many subprocesses in the first place?** A vicious
cycle of local workarounds compounded the baseline `tmux` polling:

- Full-fleet polling and scanning at 200+ panes created GIL contention, so `scratch.py`
  shelled out to `find` to keep directory walks off the GIL.
- Large in-RAM snapshot rings grew the heap past 1 GB and caused gen-2 GC pauses, so
  `history.py` shelled out to a fresh `python -m openbus.history` process for chart
  queries to dodge GC/GIL pauses during Live voice.
- `repository.py` forked `git remote` per pane instead of reading `.git/config` directly.

Each workaround solved a real local symptom by spawning yet another subprocess — making
the host-wide fork storm worse. Fixing the root polling and heap causes removes the need
for those subprocess workarounds too.

### 2. Redundant per-pane `/proc` and session-dir scans (`openbus/transcript.py` and peers)

During a tick, the watcher asks `transcript.py` for several independent facts about a
pane: `last_reply()`, `turn()`, `turn_live()`, and `model()`. Each entry point resolves
the pane's transcript path independently (`_claude_file` / `_codex_file` /
`codex_session`), repeating `/proc` process-tree walks and `sessions/` directory scans up
to ~4× per pane per tick for the exact same pane snapshot. Across the codebase as a whole,
half a dozen modules walk `/proc/<pid>/task/*/children` independently rather than sharing
one process-tree snapshot per tick.

### 3. Global cache invalidation on Codex rollout globs (`openbus/transcript.py`)

`_codex_rollout()` caches a thread's JSONL path keyed on today's date directory mtime.
Whenever *any* new Codex session starts anywhere on the host, today's directory mtime
changes — simultaneously invalidating the cached entry for **every** Codex pane and every
side-by-side entry.

Each cache miss runs a three-level `*/*/*/` glob under `sessions/` across thousands of
historical rollout logs. A single new session therefore triggers an O(panes × history)
filesystem scan storm across the whole archive, stalling worker threads until every pane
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

### 5. ANSI side-panel scanning on bar-less panes and tight LRU sizing (`openbus/tmux.py`)

`split_side_panel()` scans every visible row of a pane character-by-character through
Unicode cell-width classification (`_bars()`) to find vertical divider columns — even on
panes that contain no vertical box-drawing character anywhere on screen (the vast majority
of plain shells and single-column agent screens).

Where screen-reading results are cached in an LRU (such as `SCREENS_KEPT`), sizing the
cache barely above the fleet's pane count (for example, 256 entries on a 200+ pane fleet)
leaves almost no headroom. A small burst of scrollback reads or extra captures evicts the
oldest live panes just before their next tick arrives, turning an intended steady-state
cache hit into continuous thrashing.

### 6. Gen-2 stop-the-world GC pauses on a 1+ GB heap (`openbus/watcher.py`, `openbus/server.py`)

The watcher keeps up to `SNAPSHOT_HISTORY` (200) full-text screen snapshots per pane
(up to ~5 MB/pane worst case). On a 200+ pane fleet, those snapshot rings naturally grow
the live Python heap past 1 GB.

Calling `gc.freeze()` shortly after startup (for example, in `_settle_heap()` right after
the initial pane inventory loads) freezes imported modules and boot objects, *before* the
per-pane snapshot rings fill up. Every long-lived snapshot buffer allocated over the next
hours lands in generation 2 and remains subject to cyclic collection. Whenever per-tick
allocation churn trips Python's gen-2 threshold (every 5–15 seconds on a busy fleet),
CPython pauses every thread to traverse the entire un-frozen gen-2 graph — producing
multi-hundred-millisecond stop-the-world stalls visible in `openbus.stall`. Workarounds
like `_settle_heap()` and subprocess-isolated chart rendering treat the symptom while the
1+ GB snapshot graph stays on the Python heap.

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
2. **Profiling disproves the "Python compute" hypothesis.** Roughly 40% of CPU sits
   outside Python in child subprocesses, and another ~20% is inside `tmux`. The rest is
   algorithmic waste (repeated `/proc` walks, global cache invalidation over thousands of
   rollout files, uncached JSON polling, character-by-character scans with no fast path).
   Translating those same patterns into Go preserves the fork storm, preserves the `tmux`
   server load, preserves the kernel exec overhead, and preserves the O(N × M) directory
   walks.

**When Go *would* be justified:** only as a **small, targeted sidecar** — not a full
rewrite — and only if, *after* the architectural waste and redundant forks are gone,
CPython's GIL or GC latency jitter still degrades real-time paths (such as Live voice
audio) at 500+ panes. Separately, the *strategic* argument in [go-port.md](go-port.md)
(sharing protocol types and single-binary deployment with a Go cloud relay) still stands
on its own terms, but belongs on the cloud-relay timeline rather than the CPU-remediation
path.

## Prioritized optimization ladder

Order fixes by **CPU/latency removed per unit of architectural risk**, and prefer
**architectural deletions** — removing polling loops, layered caches, and GC workarounds
— over bolting new cache layers onto existing polling loops. Re-profile with the playbook
above after each tier before starting the next.

### Tier 1 — Immediate, low-risk wins (cut forks, redundant walks, and silent captures)

These stay inside the existing daemon structure, touch isolated seams, and remove the
bulk of wasted work right away:

1. **Skip silent panes using `#{window_activity}`.** On a 200+ pane fleet, ~85–90% of
   panes produce zero bytes in any 5-second window. `list-panes` already fetches
   `#{window_activity}` for free: gating `capture-pane` on a changed activity timestamp
   (plus forced reparses after user input) immediately cuts the vast majority of
   per-tick captures without adding any new tmux protocol or cache layer.
2. **Zero-extra-fork `Pane.secret`.** Carry `cursor_y` in the `list-panes` format string
   and inspect the cursor row from the screen capture the watcher already fetched,
   eliminating the two extra `tmux` subprocesses on every TUI pane with `ECHO` off.
3. **One `/proc` process-tree snapshot per tick + single-pass transcript lookup.** Take a
   single `/proc` process-tree snapshot once per tick instead of having half a dozen
   modules independently walk `/proc/<pid>/task/*/children`, and resolve each pane's
   transcript path once per tick across `last_reply`, `turn`, `turn_live`, and `model`.
4. **Direct `.git/config` read, cwd deduplication, and `split_side_panel` fast-path.**
   Read `origin` directly from local `.git/config` (resolving worktree `.git` pointer
   files) instead of forking `git remote get-url`, deduplicate lookups across panes
   sharing a working directory, and short-circuit `split_side_panel()` when a screen
   contains no vertical bar glyph at all.
5. **Tactical cache fixes (if landed before Tier 2's `watchfiles` observer).** Replacing
   `_codex_rollout()`'s full-archive glob with an incremental thread-ID index and keying
   scratch/`side_by_side` reads on exact `(mtime_ns, ino, size)` stat signatures stops the
   worst cache-miss storms immediately. Treat these as stopgaps if Tier 2's unified
   `watchfiles` observer replaces them cleanly.

### Tier 2 — Architectural simplifications that delete polling, caches, and workarounds

Rather than maintaining four separate directory-polling caches and nursing a 1+ GB heap
with GC and subprocess workarounds, remove the underlying mechanisms:

1. **One cross-platform `watchfiles` observer replacing four poll-and-cache systems.**
   Use `watchfiles` (backed by the Rust `notify` crate: native Linux `inotify` plus native
   recursive macOS `FSEvents`, running completely GIL-free with a native `awatch` async
   iterator) rather than hand-rolled Linux-only ctypes `inotify` with a degraded macOS
   polling fallback. One watcher replaces **four** separate poll-and-cache systems at
   once:
   - Scratch gallery and push notifications (deleting `scratch.py`'s `find` subprocesses
     and hundreds-of-folders directory scans),
   - Claude session metadata (`~/.claude/sessions/`),
   - Codex rollout trees (`~/.codex/sessions/YYYY/MM/DD`), and
   - The `side_by_side` state directory (`runs.json` and `.exit` files).

   Even with hundreds of scratch folders, total Linux watch count is only on the order of
   ~700 watches — well under 0.1% of typical kernel watch limits (>800k) — while macOS
   uses recursive `FSEvents` natively. Deleting four independent poll-and-cache layers is
   both faster and simpler than tuning their invalidation keys.
2. **Move 200-snapshot history rings out of the Python heap.** Store per-pane
   `SNAPSHOT_HISTORY` frames outside live Python container graphs — as compressed `bytes`
   or spilled into SQLite. That cuts daemon RSS by roughly **10×**, removes hundreds of
   megabytes from gen-2 cyclic GC traversal, and lets the daemon **delete** both GC-pause
   workarounds (`_settle_heap()` / `gc.freeze()`) and subprocess-isolated chart rendering
   (`python -m openbus.history`) instead of working around a bloated heap.
3. **Replace Starlette `BaseHTTPMiddleware` (`no_cache`) with pure ASGI middleware.**
   `@app.middleware("http")` wraps every request in `BaseHTTPMiddleware`, adding extra
   async task and response-stream allocations on hot endpoints (`/api/state`,
   `/scratch/?seen=`). A pure ASGI middleware injects `Cache-Control` and handles the
   `/scratch/` document redirect directly on the ASGI send hook with minimal overhead.

### Tier 3 — Structural `tmux` simplification: hybrid `tmux -C` dirty-set client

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

- Hold one persistent `tmux -C` connection (configured so it does not affect window
  sizing).
- Treat `%output %id` events strictly as a dirty flag (`dirty.add(id)`), and track focus
  changes directly from control-mode notifications.
- Pipeline `capture-pane` commands over that **same pipe** only for dirty panes (the
  ~10–15% of the fleet that actually produced output).

That eliminates the remaining fork floor completely (**0 `tmux` forks/sec**) and lets the
daemon **delete** both `FAST_POLL` (the 10 Hz focus-poll subprocess loop) and
`SCREENS_KEPT` (the screen-reading LRU cache that only existed because full-fleet sweeps
re-parsed unchanged panes). Because control mode still introduces attached-client
semantics and stateful reconnect handling, land Tiers 1 and 2 first, re-profile with
`/proc` + `py-spy`, and take on `tmux -C` once the remaining capture floor justifies it.
