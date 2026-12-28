# Persistent pane history

The atlas reads `/api/history?window=1h|24h|7d|all`. The daemon records structural
inventories in SQLite whenever identity, session, tool, or displayed state changes,
and at least once per minute while healthy. Removing a pane or closing the whole
fleet therefore has an explicit observation. Browser visits do not affect collection.
A pane whose screen the parser could not read is recorded as Unknown, with no
workers, never as its last card, so one unread screen cannot stop the heartbeat.

The database defaults to `$XDG_STATE_HOME/tmux-rc/history.sqlite3` (normally
`~/.local/state/tmux-rc/history.sqlite3`); `TMUXRC_HISTORY_DB` overrides it. Keep it
outside checkouts, in a private directory (mode `0700`); shared override directories
are rejected rather than chmodded. The database and WAL/SHM sidecars use `0600`. It is local to one host and uses WAL with short transactions.
The history tables hold no terminal text or summaries; the separate per-pane restart
checkpoint does hold each card as parsed, including text the parser lifted verbatim
from the screen (questions, copyable snippets, table cells), plus its activity-log tail, so a restart can
redraw cards without re-reading every pane (see
[activity-clock-persistence.md](activity-clock-persistence.md)). The schema is versioned
with `PRAGMA user_version`; a daemon refuses a database written by a newer one rather
than guessing at it. All history is retained; copy the database
using SQLite's backup API, or stop its writer before copying the database and WAL.
Identical inventories share one immutable JSON payload. Consecutive heartbeats extend
one observation interval rather than inserting a full inventory every minute. State
changes and outages start new intervals; migration preserves existing observations
and gaps. Storage therefore grows with unique inventories and changes, not minutes
of an unchanged fleet. All-time history is intentionally retained without a rolling
expiry; it is not a fixed-size database.

A second collector should use its own database if it observes a different fleet.

The query returns at most roughly 361 buckets. Each bucket represents the latest
inventory at its end, rather than counting parse events or adding every pane seen
throughout the bucket. Exact observations carry for at most 120 seconds; longer
collection outages are gaps, not idle time. The newest bucket is provisional.
Smaller time ranges use smaller buckets. State folding matches the mobile UI:
external waiting and compacting count as running, user waiting as needs-you.
