"""Structural pane history, independent of browser visits and daemon restarts.

Full inventories make removals and empty fleets explicit. Unchanged inventories get a
heartbeat each minute; an outage is never silently carried forward.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path

from .agents import AGENTS

logger = logging.getLogger(__name__)
HEARTBEAT = 60
COVERAGE = 120
VISITS = 200  # the drawer shows a handful; this many outlast the panes and folders now gone
STATES = ("Needs you", "Running", "Idle", "Unknown", "Compacting", "Waiting", "Quota blocked")
MAX_SPAN = 90 * 86400  # bounds a request; the database itself is never pruned
BAD_RANGE = 3  # chart()'s process exits with this for a window or lead it can't read
GOAL_KEY = "running_goal"
USAGE_KEEP = 8 * 86400  # plan_usage keeps raw samples this long, then one an hour: see record_usage
RUNS_SPAN = 26 * 3600  # pane_runs: a local day from its midnight, even across a DST fall-back
LEAD_BUCKETS = 2880  # 24h of 5-minute buckets plus a 7d lead fits; a 90d lead at 1h does not


def duration(text: str) -> int:
    """'36h' or '7d' in seconds. ValueError for anything else, or beyond MAX_SPAN."""
    match = re.fullmatch(r"(\d{1,4})([hd])", text)
    seconds = int(match[1]) * (3600 if match[2] == "h" else 86400) if match else 0
    if not 0 < seconds <= MAX_SPAN:
        raise ValueError(text)
    return seconds


def default_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
    return Path(os.environ.get("TMUXRC_HISTORY_DB", state / "tmux-rc/history.sqlite3"))


def snoozed(pane: dict, now: float) -> bool:
    """Whether the card's snooze still holds at `now`: it can outlast its deadline on a
    card until the next publish (web/m/pane-model.js isSnoozed)."""
    snooze = pane.get("snooze")
    return bool(snooze) and (snooze["until"] is None or snooze["until"] > now)


def state_index(pane: dict, now: float = 0) -> int:
    activity = pane.get("activity")
    if activity == "waiting" and pane.get("waiting_on") != "external":
        # Match Atlas (web/m/atlas.js stateOf): a snoozed Needs-you pane counts as Idle
        # until it wakes, so the live strip and recorded Fleet chart agree.
        return 2 if snoozed(pane, now) else 0
    if activity == "running": return 1
    if activity == "compacting": return 4
    if activity == "waiting": return 5
    if activity == "quota_blocked": return 6
    if activity == "idle": return 2
    return 3


def agent_counts(pane: dict, now: float = 0) -> dict:
    """Observed agents, not processes or CPU utilization; completed workers are gone."""
    foreground, background = [0] * len(STATES), [0] * len(STATES)
    if pane.get("tool") in AGENTS:
        foreground[state_index(pane, now)] = 1
        subs = pane.get("subagents", [])
        if not isinstance(subs, list):
            background = None
        else:
            for agent in subs:
                if not isinstance(agent, dict) or agent.get("state") == "done":
                    continue
                background[state_index({"activity": agent.get("state"),
                                        "waiting_on": agent.get("waiting_on", "external")})] += 1
            # `agents` may come from the agent's own chrome (omp's "👥 N") when the parsed
            # roster missed workers: count the shortfall as running so history matches the card.
            run, compact = STATES.index("Running"), STATES.index("Compacting")
            busy = background[run] + background[compact]
            background[run] += max(0, (pane.get("agents") or 0) - busy)
    return {"foreground": foreground, "background": background}


def sum_counts(rows: list[dict], key: str) -> list[int] | None:
    # Missing legacy fields mean unmeasured, not zero. Empty inventories ARE zero.
    if any(row.get(key) is None for row in rows):
        return None
    # A row recorded before a state was added has no count for it: zero.
    return [sum(row[key][i] for row in rows if i < len(row[key])) for i in range(len(STATES))]


def grouped(panes: list[dict]) -> tuple[list[int], list[dict]]:
    groups = {}
    counts = [0] * len(STATES)
    for p in panes:
        key = (p.get("session"), p.get("tool") or "other")
        group = groups.setdefault(key, {"session": key[0], "tool": key[1],
                                       "n": [0] * len(STATES), "members": []})
        group["n"][p["state"]] += 1
        group["members"].append(p)
        counts[p["state"]] += 1
    for group in groups.values():
        members = group.pop("members")
        for key in ("foreground", "background"):
            group[key] = sum_counts(members, key)
    return counts, list(groups.values())


def pane_key(server: str, pane_id: str, birth: str | None) -> str:
    """A pane identity that survives daemon restarts. The birth (pane pid) makes a
    recycled tmux pane id a different pane, so it never inherits the old one's rows."""
    return f"{server}:{pane_id}:{'unknown' if birth is None else birth}"


_SPACE_MARGIN = 64 * 1024 * 1024  # headroom above an estimated SQLite copy size


def _payload_hash(payload: str) -> bytes:
    return hashlib.sha256(payload.encode()).digest()


def _sqlite_temp_dir() -> Path:
    """First writable directory in SQLite's Unix temp-file search order."""
    for raw in (os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"),
                "/var/tmp", "/usr/tmp", "/tmp", os.getcwd()):
        if raw and os.path.isdir(raw) and os.access(raw, os.W_OK | os.X_OK):
            return Path(raw)
    return Path(tempfile.gettempdir())


def _is_disk_full(exc: sqlite3.Error) -> bool:
    return (getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
            or "database or disk is full" in str(exc).lower())


def _has_space(budgets: list[tuple[Path, int]], action: str) -> bool:
    """Whether each resolved filesystem can hold all copy budgets targeting it."""
    try:
        by_dev: dict[int, tuple[Path, int]] = {}
        for directory, extra in budgets:
            resolved = directory.resolve()
            dev = resolved.stat().st_dev
            prev_dir, prev_need = by_dev.get(dev, (resolved, 0))
            by_dev[dev] = (prev_dir, prev_need + extra)
        for directory, extra in by_dev.values():
            need = extra + _SPACE_MARGIN
            if shutil.disk_usage(directory).free < need:
                logger.warning("Skipping %s: less than %d MiB free in %s",
                               action, need // (1024 * 1024), directory)
                return False
    except OSError:
        logger.warning("Skipping %s: could not check free disk space", action, exc_info=True)
        return False
    return True


def _extend(db, now: float, payload_id: int) -> None:
    last = db.execute(
        "SELECT t, last_seen, payload_id FROM snapshot_intervals ORDER BY t DESC LIMIT 1",
    ).fetchone()
    if last and last[2] == payload_id and last[1] <= now <= last[1] + COVERAGE:
        db.execute("UPDATE snapshot_intervals SET last_seen=? WHERE t=?", (now, last[0]))
    else:
        db.execute("INSERT OR REPLACE INTO snapshot_intervals VALUES (?, ?, ?)",
                   (now, now, payload_id))


# Schema migrations, indexed by PRAGMA user_version. Databases from before versioning
# report 0 but may already have any of the first four applied, so those steps must stay
# idempotent. Append new steps; never edit or reorder a released one.
def _create_base(db) -> None:
    for sql in (
        "CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        ("CREATE TABLE IF NOT EXISTS inventory_payloads ("
         "id INTEGER PRIMARY KEY, panes TEXT NOT NULL UNIQUE)"),
        ("CREATE TABLE IF NOT EXISTS snapshot_intervals ("
         "t REAL PRIMARY KEY, last_seen REAL NOT NULL, "
         "payload_id INTEGER NOT NULL REFERENCES inventory_payloads(id))"),
        ("CREATE TABLE IF NOT EXISTS log_observations ("
         "t REAL NOT NULL, uid TEXT NOT NULL, tool TEXT NOT NULL, "
         "state INTEGER NOT NULL CHECK(state BETWEEN 0 AND 6), valid_until REAL, "
         "PRIMARY KEY(t, uid))"),
    ):
        db.execute(sql)


def _add_valid_until(db) -> None:
    # Only these migrations touch this table now: rows an old log import left stay on
    # disk, and no chart shows them.
    columns = {r[1] for r in db.execute("PRAGMA table_info(log_observations)")}
    if "valid_until" not in columns:
        db.execute("ALTER TABLE log_observations ADD COLUMN valid_until REAL")


def _widen_states(db, legacy="BETWEEN 0 AND 3") -> None:
    # Expand an older state constraint without rewriting or reinterpreting observations.
    schema = db.execute(
        "SELECT sql FROM sqlite_master WHERE name='log_observations'",
    ).fetchone()[0]
    if legacy in schema:
        db.execute("ALTER TABLE log_observations RENAME TO old_log_observations")
        _create_base(db)
        db.execute("INSERT INTO log_observations SELECT * FROM old_log_observations")
        db.execute("DROP TABLE old_log_observations")


def _compress_snapshots(db) -> None:
    # Losslessly compress old heartbeats, including outages.
    legacy = db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='snapshots' AND type='table'",
    ).fetchone()
    if legacy:
        db.execute("INSERT OR IGNORE INTO inventory_payloads(panes) "
                   "SELECT DISTINCT panes FROM snapshots")
        rows = db.execute(
            "SELECT s.t, p.id FROM snapshots s JOIN inventory_payloads p "
            "ON p.panes=s.panes ORDER BY s.t",
        )
        for now, payload_id in rows:
            _extend(db, now, payload_id)
        db.execute("DROP TABLE snapshots")
    db.execute("CREATE VIEW IF NOT EXISTS snapshots AS SELECT t, last_seen, panes "
               "FROM snapshot_intervals JOIN inventory_payloads ON payload_id=id")


def _add_checkpoints(db) -> None:
    # Current state, not history: one row per pane, replaced in place. See
    # docs/design/activity-clock-persistence.md.
    db.execute("CREATE TABLE pane_checkpoints ("
               "uid TEXT PRIMARY KEY, server TEXT NOT NULL, fp TEXT NOT NULL, "
               "last_activity_at REAL NOT NULL, idle_since REAL, card TEXT)")


def _add_plan_usage(db) -> None:
    # Plan-limit samples per account and window; see docs/design/plan-usage.md.
    db.execute("CREATE TABLE plan_usage (provider TEXT NOT NULL, account TEXT NOT NULL, "
               "window TEXT NOT NULL, seconds INTEGER NOT NULL, t REAL NOT NULL, "
               "pct REAL NOT NULL, resets_at REAL, PRIMARY KEY(provider, account, window, t))")


def _index_plan_usage(db) -> None:
    # The latest observation is looked up by time across windows; the key leads with window.
    db.execute("CREATE INDEX plan_usage_by_time ON plan_usage(provider, account, t)")


def _index_plan_usage_resets(db) -> None:
    # Once used to step a meter back through its past windows; dropped below since the
    # usage view reads a time range instead.
    db.execute("CREATE INDEX plan_usage_by_reset ON plan_usage(provider, account, window, "
               "CAST(resets_at / 3600 AS INT))")


def _drop_plan_usage_resets(db) -> None:
    db.execute("DROP INDEX plan_usage_by_reset")


def _add_layout_snapshots(db) -> None:
    # One workspace snapshot per tmux server, for reboot restore (openbus/restore.py).
    db.execute("CREATE TABLE layout_snapshots (server TEXT PRIMARY KEY, last_seen REAL NOT NULL, "
               "payload TEXT NOT NULL, consumed TEXT)")


def _add_visits(db) -> None:
    # What the user opened, a pane or a scratch folder: one row each, for the ☰ drawer's Recent.
    db.execute("CREATE TABLE visits (kind TEXT NOT NULL, key TEXT NOT NULL, at REAL NOT NULL, "
               "PRIMARY KEY(kind, key))")
    db.execute("CREATE INDEX visits_by_time ON visits(at)")


def _add_snoozes(db) -> None:
    # Snoozed Needs-you panes persisted across daemon restarts: one row per live pane uid.
    db.execute("CREATE TABLE pane_snoozes ("
               "uid TEXT PRIMARY KEY, server TEXT NOT NULL, "
               "until REAL, ask_key TEXT NOT NULL)")


def _hash_inventory_payloads(db) -> None:
    # Indexing full JSON strings stores a second copy of every payload in SQLite's
    # UNIQUE B-tree (~half the database). Key uniqueness on a 32-byte SHA-256 instead,
    # keeping panes as plain SQL-readable JSON text.
    columns = {r[1] for r in db.execute("PRAGMA table_info(inventory_payloads)")}
    if "sha256" in columns:
        return
    db.execute("CREATE TABLE inventory_payloads_new ("
               "id INTEGER PRIMARY KEY, sha256 BLOB NOT NULL UNIQUE, panes TEXT NOT NULL)")
    reader = db.execute("SELECT id, panes FROM inventory_payloads")
    writer = db.cursor()
    while rows := reader.fetchmany(500):
        writer.executemany(
            "INSERT INTO inventory_payloads_new(id, sha256, panes) VALUES (?, ?, ?)",
            [(row_id, _payload_hash(panes), panes) for row_id, panes in rows],
        )
    # SQLite validates views on ALTER TABLE RENAME, so recreate snapshots around the swap.
    db.execute("DROP VIEW IF EXISTS snapshots")
    db.execute("DROP TABLE inventory_payloads")
    db.execute("ALTER TABLE inventory_payloads_new RENAME TO inventory_payloads")
    db.execute("CREATE VIEW snapshots AS SELECT t, last_seen, panes "
               "FROM snapshot_intervals JOIN inventory_payloads ON payload_id=id")


def _add_asks(db) -> None:
    # One row per Needs-you ask: when it came and ended, and whether the answer went from
    # tmux-rc. Its words stay in the agent's transcript; see docs/design/ask-log.md. Not a
    # migration step: run by every read and write of the log, so a disk too full to create
    # it leaves out only the ask log, and an older tmux-rc still opens the database.
    db.execute("CREATE TABLE IF NOT EXISTS asks (uid TEXT NOT NULL, server TEXT NOT NULL, "
               "ask_id TEXT NOT NULL, session TEXT, cwd TEXT, prs TEXT, asked REAL NOT NULL, "
               "ended REAL, here INTEGER NOT NULL DEFAULT 0, option TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS asks_by_time ON asks(asked)")
    db.execute("CREATE INDEX IF NOT EXISTS asks_open ON asks(uid) WHERE ended IS NULL")


MIGRATIONS = (_create_base, _add_valid_until, _widen_states, _compress_snapshots,
              _add_checkpoints, _add_plan_usage, _index_plan_usage, _index_plan_usage_resets,
              _drop_plan_usage_resets, _add_layout_snapshots, _add_visits,
              partial(_widen_states, legacy="BETWEEN 0 AND 5"),  # Quota blocked, state 6
              _add_snoozes, _hash_inventory_payloads)


class History:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # A private directory protects files throughout creation/recreation. Do not
        # chmod an arbitrary override parent (it might be /tmp or a shared directory).
        if path.parent.stat().st_mode & 0o077:
            raise ValueError("History requires a private directory (mode 0700)")
        # SQLite derives new WAL/SHM permissions from the main database. Set its
        # mode BEFORE the first connection, including an existing database upgrade.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        for suffix in ("-wal", "-shm"):
            try:
                Path(f"{path}{suffix}").chmod(0o600)
            except FileNotFoundError:
                pass
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")  # not allowed inside a transaction
            # PRAGMA foreign_keys only takes effect outside a transaction; disable around
            # table-rebuilding migrations so dropping inventory_payloads cannot fail if a
            # caller enabled foreign keys on this connection.
            fk_was_on = db.execute("PRAGMA foreign_keys").fetchone()[0]
            if fk_was_on:
                db.execute("PRAGMA foreign_keys=OFF")
            try:
                try:
                    with db:
                        ran_hash = self._migrate(db, fk_was_on=bool(fk_was_on))
                except sqlite3.OperationalError as exc:
                    if not _is_disk_full(exc):
                        raise
                    logger.warning(
                        "Deferring history payload hash migration after disk-full error: %s", exc,
                    )
                    with db:
                        ran_hash = self._migrate(db, fk_was_on=bool(fk_was_on), allow_hash=False)
            finally:
                if fk_was_on:
                    db.execute("PRAGMA foreign_keys=ON")
        if ran_hash:
            self._reclaim_space()
        path.chmod(0o600)
        self._last = None
        self._written = 0.0
        self._failed = 0.0
        self._thinned = 0  # the hour plan_usage was last thinned through: see record_usage

    def _migrate(self, db: sqlite3.Connection, *, fk_was_on: bool,
                 allow_hash: bool = True) -> bool:
        # IMMEDIATE takes the write lock before reading the version, so two daemons
        # starting together cannot both run the same step.
        db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise ValueError("History database was written by a newer tmux-rc")
        applied = version
        ran_hash = False
        for step in MIGRATIONS[version:]:
            if step is _hash_inventory_payloads:
                if not allow_hash:
                    break
                has_rows = (
                    db.execute("SELECT 1 FROM inventory_payloads LIMIT 1").fetchone() is not None
                )
                if has_rows and not _has_space(
                    [(self.path.resolve().parent, self.path.stat().st_size)],
                    "history payload hash migration",
                ):
                    break
                step(db)
                ran_hash = has_rows
            else:
                step(db)
            applied += 1
        db.execute(f"PRAGMA user_version={applied}")
        db.execute("INSERT OR IGNORE INTO metadata VALUES ('host', ?)", (socket.gethostname(),))
        host = db.execute("SELECT value FROM metadata WHERE key='host'").fetchone()[0]
        if host != socket.gethostname():
            raise ValueError("History database belongs to another host")
        if fk_was_on and ran_hash and db.execute("PRAGMA foreign_key_check").fetchone():
            raise sqlite3.IntegrityError("Foreign key check failed after payload hash migration")
        self._has_payload_hash = "sha256" in {
            r[1] for r in db.execute("PRAGMA table_info(inventory_payloads)")
        }
        return ran_hash

    def _reclaim_space(self) -> None:
        """Compact the database after a table-rebuilding migration, skipping rather than
        failing startup if free disk is tight or another connection holds a lock."""
        if str(self.path) == ":memory:" or not self.path.is_file():
            return
        try:
            db = sqlite3.connect(self.path, timeout=0.5, isolation_level=None)
            try:
                busy, _log, _ckpt = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if busy:
                    logger.warning("Skipping history database VACUUM: WAL checkpoint is busy")
                    return
                size = self.path.stat().st_size
                db_dir = self.path.resolve().parent
                if not _has_space(
                    [(db_dir, size), (_sqlite_temp_dir(), size)], "history database VACUUM",
                ):
                    return
                db.execute("VACUUM")
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                db.close()
        except (OSError, sqlite3.Error):
            logger.warning("Could not VACUUM history database after migration", exc_info=True)

    @contextmanager
    def connect(self, *, durable: bool = True):
        # Per-operation connections: watcher writes from its worker, FastAPI reads from
        # another thread. WAL readers cannot block the daemon's next observation.
        db = sqlite3.connect(self.path, timeout=0.5)
        try:
            if not durable:  # an observation, repeated each tick: a power cut may lose the
                db.execute("PRAGMA synchronous=NORMAL")  # last few, never corrupt the file
            with db:
                yield db
        finally:
            db.close()

    def record(self, states: list[dict], server: str, now: float | None = None,
               *, births: dict[str, str] | None = None) -> None:
        now = time.time() if now is None else now
        births = births or {}
        panes = sorted(({
            "uid": pane_key(server, p["pane_id"], births.get(p["pane_id"])),
            "session": p.get("session") or "",
            "tool": p.get("tool") or "other", "state": state_index(p, now),
            **agent_counts(p, now),
        } for p in states), key=lambda p: p["uid"])
        # Version the inventory itself so even an empty observation records capability.
        payload = json.dumps({"version": 2, "panes": panes},
                             separators=(",", ":"), sort_keys=True)
        if payload == self._last and now - self._written < HEARTBEAT: return
        if self._failed and now - self._failed < HEARTBEAT: return
        try:
            with self.connect(durable=False) as db:
                if not self._has_payload_hash:
                    # Take the write lock before inspecting the schema so another process
                    # cannot upgrade inventory_payloads between the check and insert.
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute(
                        "SELECT 1 FROM pragma_table_info('inventory_payloads') WHERE name='sha256'",
                    ).fetchone():
                        self._has_payload_hash = True
                if self._has_payload_hash:
                    digest = _payload_hash(payload)
                    db.execute(
                        "INSERT OR IGNORE INTO inventory_payloads(sha256, panes) VALUES (?, ?)",
                        (digest, payload),
                    )
                    payload_id = db.execute(
                        "SELECT id FROM inventory_payloads WHERE sha256=?", (digest,),
                    ).fetchone()[0]
                else:
                    db.execute("INSERT OR IGNORE INTO inventory_payloads(panes) VALUES (?)",
                               (payload,))
                    payload_id = db.execute(
                        "SELECT id FROM inventory_payloads WHERE panes=?", (payload,),
                    ).fetchone()[0]
                _extend(db, now, payload_id)
        except (OSError, sqlite3.Error):
            self._failed = now
            logger.warning("Could not persist pane history; retrying in one minute", exc_info=True)
            return
        self._last, self._written, self._failed = payload, now, 0.0

    def visit(self, kind: str, key: str, now: float | None = None) -> None:
        """Note that the user opened this pane or scratch folder. A revisit (a reload, a
        reconnect) only moves its time up, and just the newest VISITS are kept."""
        try:
            with self.connect() as db:
                db.execute("INSERT INTO visits VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET "
                           "at=excluded.at", (kind, key, time.time() if now is None else now))
                db.execute("DELETE FROM visits WHERE rowid NOT IN (SELECT rowid FROM visits "
                           "ORDER BY at DESC, rowid DESC LIMIT ?)", (VISITS,))
        except (OSError, sqlite3.Error):
            logger.warning("Could not record a visit", exc_info=True)

    def visits(self, kind: str) -> list[tuple[str, float]]:
        """Visits of this kind, (key, when), most recent first."""
        with self.connect() as db:
            return db.execute("SELECT key, at FROM visits WHERE kind=? "
                              "ORDER BY at DESC, rowid DESC", (kind,)).fetchall()

    def load_checkpoints(self) -> dict[str, dict]:
        """Every pane checkpoint, read once at startup; memory is authoritative after."""
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM pane_checkpoints").fetchall()
        return {r["uid"]: {**dict(r), "card": r["card"] and json.loads(r["card"])}
                for r in rows}

    def save_checkpoints(self, rows: list[dict], now: float | None = None) -> bool:
        """Upsert pane checkpoints. A fingerprint the row already holds keeps its
        earliest times, so a second daemon re-seeing the same screen cannot move them."""
        now = time.time() if now is None else now
        if self._failed and now - self._failed < HEARTBEAT: return False
        try:
            with self.connect(durable=False) as db:
                db.executemany(
                    "INSERT INTO pane_checkpoints VALUES (:uid, :server, :fp, "
                    ":last_activity_at, :idle_since, :card) "
                    "ON CONFLICT(uid) DO UPDATE SET last_activity_at=CASE WHEN fp=excluded.fp "
                    "THEN min(last_activity_at, excluded.last_activity_at) "
                    "ELSE excluded.last_activity_at END, fp=excluded.fp, "
                    "idle_since=CASE WHEN fp=excluded.fp AND idle_since IS NOT NULL "
                    "AND excluded.idle_since IS NOT NULL "
                    "THEN min(idle_since, excluded.idle_since) ELSE excluded.idle_since END, "
                    "card=excluded.card",
                    [{**r, "card": r["card"] and json.dumps(r["card"], default=str)}
                     for r in rows],
                )
        except (OSError, sqlite3.Error):
            self._failed = now
            logger.warning("Could not checkpoint panes; retrying in one minute", exc_info=True)
            return False
        self._failed = 0.0
        return True

    def delete_checkpoints(self, uids: list[str]) -> None:
        with self.connect() as db:
            db.executemany("DELETE FROM pane_checkpoints WHERE uid=?", [(u,) for u in uids])

    def load_snoozes(self) -> dict[str, dict]:
        """Every persisted pane snooze, read once at startup; watcher memory is authoritative."""
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM pane_snoozes").fetchall()
        return {r["uid"]: dict(r) for r in rows}

    def save_snoozes(self, rows: dict[str, tuple | None]) -> None:
        """Make each uid's row this (server, until, ask_key), or no row for None."""
        if not rows:
            return
        with self.connect() as db:
            db.executemany("DELETE FROM pane_snoozes WHERE uid=?", [(u,) for u in rows])
            db.executemany("INSERT INTO pane_snoozes VALUES (?, ?, ?, ?)",
                           [(u, *row) for u, row in rows.items() if row])

    def open_asks(self, server: str, alive_server, alive: set[str]
                  ) -> tuple[dict[str, tuple[str, float]], list[dict]]:
        """The open asks the last run left: ({uid: (ask_id, asked)} of this server's panes in
        `alive`, [{uid, asked, at}] of those whose pane or server (not `alive_server`) is
        gone), `at` when pane history last saw the pane, else when it was asked: as near to
        when it went as is known. Only reads, so a database too busy or full to write still
        answers."""
        seen = ("SELECT max(:asked, coalesce(max(i.last_seen), :asked)) FROM snapshot_intervals i "
                "JOIN inventory_payloads p ON p.id=i.payload_id WHERE i.last_seen >= :asked "
                "AND instr(p.panes, '\"' || :uid || '\"')")
        with self.connect() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='asks'").fetchone():
                return {}, []  # never created: nothing was left
            rows = db.execute("SELECT uid, server, ask_id, asked FROM asks "
                              "WHERE ended IS NULL").fetchall()
            gone = [{"uid": u, "asked": t,
                     "at": db.execute(seen, {"uid": u, "asked": t}).fetchone()[0]}
                    for u, srv, _, t in rows
                    if (srv == server and u not in alive)
                    or (srv != server and not alive_server(srv))]
        return {u: (a, t) for u, srv, a, t in rows if srv == server and u in alive}, gone

    def record_asks(self, events: list[tuple[str, dict]]) -> None:
        """The watcher's ask-log events, in order and in one transaction: a showing that
        opened, ended (`at`), or got a reply from tmux-rc (`option`, a menu answer's key).
        Each names its showing by pane and start."""
        sql = {"open": "INSERT INTO asks(uid, server, ask_id, session, cwd, prs, asked) VALUES "
                       "(:uid, :server, :ask_id, :session, :cwd, :prs, :asked)",
               "end": "UPDATE asks SET ended=:at WHERE uid=:uid AND asked=:asked "
                      "AND ended IS NULL",
               "reply": "UPDATE asks SET here=1, option=coalesce(option, :option) "
                        "WHERE uid=:uid AND asked=:asked"}
        with self.connect() as db:
            _add_asks(db)
            for kind, row in events:
                db.execute(sql[kind], row)

    def asks(self, since: float, until: float) -> list[dict]:
        """Asks open at any time in this span, oldest first; an open one has no `ended`."""
        with self.connect() as db:
            _add_asks(db)
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM asks WHERE asked <= ? AND coalesce(ended, ?) >= ? "
                              "ORDER BY asked", (until, until, since)).fetchall()
        return [{**dict(r), "prs": json.loads(r["prs"] or "[]")} for r in rows]

    def record_usage(self, rows: list[tuple]) -> None:
        """(provider, account, window, seconds, t, pct, resets_at) rows. A Codex sample is
        stamped with its log event's time, so re-reading the same event is a no-op."""
        with self.connect() as db:
            db.executemany("INSERT OR IGNORE INTO plan_usage VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            # Raw samples for the current windows (the longest, 7d, plus a day); past that, the
            # last sample of each hour, per window it belongs to, so a window's final reading
            # survives the hour it reset in, and the first at the limit, so does when it hit
            # it. A window not yet opened (no reset) has nothing to keep. Once an hour: the
            # scan grows with the history.
            cutoff = max(r[4] for r in rows) - USAGE_KEEP
            if cutoff // 3600 != self._thinned:
                db.execute("DELETE FROM plan_usage WHERE t < ?1 AND rowid NOT IN (SELECT rowid "
                           "FROM (SELECT rowid, max(CASE WHEN pct >= 100 THEN -t ELSE t END) "
                           "FROM plan_usage WHERE t < ?1 AND resets_at IS NOT NULL "
                           "GROUP BY provider, account, window, "
                           "CAST(t / 3600 AS INT), CAST(resets_at / 3600 AS INT), pct >= 100))",
                           (cutoff,))
                self._thinned = cutoff // 3600

    def copy_usage(self, provider: str, old: str, new: str, since: float) -> None:
        """Copy an account's samples from `since` on to another key (plan_usage._read_codex)."""
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO plan_usage SELECT provider, ?, window, seconds, "
                       "t, pct, resets_at FROM plan_usage WHERE provider=? AND account=? "
                       "AND t >= ?", (new, provider, old, since))

    def latest_usage(self, provider: str, account: str) -> list[tuple]:
        """(window, seconds, t, pct, resets_at) of the latest observation. One read stamps
        all its windows alike, so a window a plan change dropped is left behind with it."""
        with self.connect() as db:
            return db.execute("SELECT window, seconds, t, pct, resets_at FROM plan_usage "
                              "WHERE provider=?1 AND account=?2 AND t=(SELECT max(t) FROM "
                              "plan_usage WHERE provider=?1 AND account=?2) ORDER BY window",
                              (provider, account)).fetchall()

    def limit_reset(self, provider: str, account: str, since: float, until: float) -> float | None:
        """The latest reset in (since, until] of a window read at its limit, under any
        name: one limit can be read under two window lengths (google_quota.span). Readings
        are searched from a week (the longest window) before the notice, or before a week
        ago for a notice parked longer, so months of parking scan a bounded stretch. A
        reset read only before that (a meter down over a week) is missed: still blocked."""
        with self.connect() as db:
            return db.execute("SELECT max(resets_at) FROM plan_usage WHERE provider=?1 AND "
                              "account=?2 AND t > max(?3, ?4 - 7 * 86400) - 7 * 86400 AND "
                              "pct >= 100 AND resets_at > ?3 AND resets_at <= ?4",
                              (provider, account, since, until)).fetchone()[0]

    def usage_between(self, provider: str, account: str, window: str,
                      since: float, until: float) -> list[tuple]:
        """(t, pct, resets_at), oldest first."""
        with self.connect() as db:
            return db.execute("SELECT t, pct, resets_at FROM plan_usage WHERE provider=? "
                              "AND account=? AND window=? AND t BETWEEN ? AND ? ORDER BY t",
                              (provider, account, window, since, until)).fetchall()

    def used_since(self, provider: str, account: str, window: str, since: float) -> bool:
        """Whether this window read above 0% at any time since then."""
        with self.connect() as db:
            return db.execute("SELECT 1 FROM plan_usage WHERE provider=? AND account=? AND "
                              "window=? AND t >= ? AND pct > 0 LIMIT 1",
                              (provider, account, window, since)).fetchone() is not None

    def set_goal(self, goal: int | None) -> None:
        """The fleet's running goal: one shared number, so every device draws the same line."""
        with self.connect() as db:
            db.execute("DELETE FROM metadata WHERE key=?", (GOAL_KEY,))
            if goal is not None:
                db.execute("INSERT INTO metadata VALUES (?, ?)", (GOAL_KEY, str(goal)))

    def chart(self, window: str, *, lead: str | None = None, now: float | None = None) -> bytes:
        """query() as JSON, worked out in a process of its own. It decodes hundreds of whole
        inventories, and here each one would hold the interpreter, then set off a garbage
        collection that stops every thread for as long as the daemon's whole heap takes: a
        voice call, which sends audio ten times a second, hears that."""
        args = json.dumps({"window": window, "lead": lead, "now": now})
        done = subprocess.run([sys.executable, "-m", __name__, str(self.path), args],
                              capture_output=True, timeout=30, check=False)
        if done.returncode == BAD_RANGE:
            raise ValueError(args)
        if done.returncode or not done.stdout:  # empty: a checkout whose module answers nothing
            raise RuntimeError(f"the chart's process failed ({done.returncode}): "
                               + done.stderr.decode(errors="replace")[-2000:])
        return done.stdout

    def pane_runs(self, since: float, now: float | None = None, server: str = "") -> dict:
        """Each pane's states since `since` as runs [start, end, state], in whole seconds
        after it: what the inventories recorded, with no run across a stretch none covers
        (COVERAGE past a heartbeat, as query draws gaps), and those covered stretches, so
        an empty fleet reads apart from an outage. One row per pane identity (uid) in each
        session and tool it had: a pane that moved keeps its earlier runs where they were.
        `server`, the tmux server now live, is passed back so a client names a row by its whole
        uid: after a reboot a new pane can reuse an ended one's id and pid on another server.
        ValueError for a `since` in the future or more than RUNS_SPAN back: a day's
        inventories take a few hundred ms to read, and that bounds it."""
        now = time.time() if now is None else now
        if not now - RUNS_SPAN <= since <= now:  # NaN fails the comparison too
            raise ValueError(since)
        with self.connect() as db:
            # The interval open at `since`, then every one after: the primary key's index.
            rows = db.execute(
                "SELECT t, last_seen, payload_id, panes FROM snapshot_intervals "
                "JOIN inventory_payloads ON payload_id=id WHERE t >= (SELECT coalesce(max(t), 0) "
                "FROM snapshot_intervals WHERE t <= ?) AND t <= ? ORDER BY t", (since, now),
            ).fetchall()
        parsed, out, covered = {}, {}, []

        def extend(runs, a, b, value):
            if runs and runs[-1][1] == a and runs[-1][2:] == value: runs[-1][1] = b
            else: runs.append([a, b, *value])

        for i, (t, seen, payload_id, text) in enumerate(rows):
            a = max(t, since)
            b = min(rows[i + 1][0] if i + 1 < len(rows) else now, seen + COVERAGE, now)
            if b <= a: continue
            if payload_id not in parsed:
                payload = json.loads(text)  # a list before versioning, with the same fields
                parsed[payload_id] = payload["panes"] if isinstance(payload, dict) else payload
            extend(covered, a, b, [])
            for p in parsed[payload_id]:
                key = (p["uid"], p["session"], p["tool"])
                row = out.setdefault(key, {"uid": key[0], "session": key[1], "tool": key[2],
                                           "runs": []})
                extend(row["runs"], a, b, [p["state"]])
        def offset(spans):  # whole seconds; a span that rounds to none is dropped
            spans = ([round(a - since), round(b - since), *rest] for a, b, *rest in spans)
            return [span for span in spans if span[1] > span[0]]

        rows = [{**row, "runs": offset(row["runs"])} for row in out.values()]
        return {"since": since * 1000, "now": now * 1000, "server": server,
                "covered": offset(covered), "panes": [row for row in rows if row["runs"]]}

    def query(self, window: str = "24h", now: float | None = None, lead: str | None = None) -> dict:
        """`window` sets the bucket size; `lead` adds that much earlier history at the same
        bucket size, so a client can average over a window that starts before the chart."""
        now = time.time() if now is None else now
        with self.connect() as db:
            first = db.execute("SELECT coalesce(min(t), ?) FROM snapshots", (now,)).fetchone()[0]
            span = max(60, now - first) if window == "all" else duration(window)
            start = max(first, now - span)
            # Bound the response even for years of history. Five-minute bins at 24h,
            # with smaller bins while the database is young.
            # The lead shares the window's bucket size until the total passes LEAD_BUCKETS;
            # past that the buckets coarsen, so no window/lead pair can outgrow the bound.
            lead_span = duration(lead) if lead else 0
            desired = max(60, (now - start) / 360, (now - start + lead_span) / LEAD_BUCKETS)
            step = next((s for s in (60, 300, 900, 1800, 3600, 21600, 86400) if s >= desired),
                        math.ceil(desired / 86400) * 86400)
            start = math.floor(max(first, start - lead_span) / step) * step
            goal = db.execute("SELECT value FROM metadata WHERE key=?", (GOAL_KEY,)).fetchone()
            samples, decoded = [], {}
            for bucket in range(int(start), int(now) + 1, step):
                at = min(bucket + step - 0.001, now)
                live = db.execute(
                    "SELECT i.last_seen, i.payload_id FROM snapshot_intervals i "
                    "JOIN inventory_payloads p ON p.id = i.payload_id "
                    "WHERE i.t<=? ORDER BY i.t DESC LIMIT 1",
                    (at,),
                ).fetchone()
                if live and at - live[0] <= COVERAGE:
                    summary = decoded.get(live[1])
                    if summary is None:
                        raw = db.execute(
                            "SELECT panes FROM inventory_payloads WHERE id=?", (live[1],),
                        ).fetchone()[0]
                        payload = json.loads(raw)
                        versioned = isinstance(payload, dict) and payload.get("version") == 2
                        panes = payload["panes"] if versioned else payload
                        counts, groups = grouped(panes)
                        summary = {
                            "n": counts, "groups": groups, "source": "daemon",
                            **{key: sum_counts(groups, key) if panes or versioned else None
                               for key in ("foreground", "background")},
                        }
                        decoded[live[1]] = summary
                    samples.append({"t": bucket * 1000, **summary})
                    continue
                samples.append({"t": bucket * 1000, "n": None, "groups": [], "source": "gap",
                                "foreground": None, "background": None})
        return {"samples": samples, "step": step * 1000, "first": first * 1000, "now": now * 1000,
                "goal": int(goal[0]) if goal else None,
                "states": STATES}


if __name__ == "__main__":
    reader = History.__new__(History)  # only read: the daemon has made and checked the file
    reader.path = Path(sys.argv[1])
    try:
        answer = reader.query(**json.loads(sys.argv[2]))
    except ValueError:
        sys.exit(BAD_RANGE)
    sys.stdout.write(json.dumps(answer, separators=(",", ":")))
