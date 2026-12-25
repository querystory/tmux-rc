"""History must distinguish no panes, no evidence, and reconstructed evidence."""
import json
import socket
import time
from datetime import datetime

import pytest

from openbus.history import (
    _SPACE_MARGIN,
    BACKFILL_TTL,
    MIGRATIONS,
    History,
    _extend,
    _hash_inventory_payloads,
    _payload_hash,
    agent_counts,
    state_index,
    sum_counts,
)
from scripts.backfill_history import reconstruct


def pane(pid="%1", activity="running", **extra):
    return {"pane_id": pid, "activity": activity, "tool": "claude", "session": "work", **extra}


def test_history_survives_restart_and_records_empty_inventory(tmp_path):
    path = tmp_path / "history.db"
    h = History(path)
    h.record([pane()], "server", 600)
    h.record([pane(activity="waiting", waiting_on="external")], "server", 610)
    with h.connect() as db:
        assert db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 2
    h.record([pane(activity="idle")], "server", 620)
    h.record([], "server", 660)
    data = History(path).query("all", now=660)
    assert data["samples"][0]["n"] == [0, 0, 1, 0, 0, 0, 0]
    assert data["samples"][-1]["n"] == [0, 0, 0, 0, 0, 0, 0]
    assert all(s["source"] == "daemon" for s in data["samples"])


def test_heartbeat_and_outage(tmp_path):
    h = History(tmp_path / "h.db")
    h.record([pane()], "s", 600)
    h.record([pane()], "s", 660)
    data = h.query("all", now=1000)
    assert data["samples"][2]["n"] == [0, 1, 0, 0, 0, 0, 0]
    assert data["samples"][-1]["n"] is None
    assert data["samples"][-1]["source"] == "gap"


def test_backfill_is_idempotent_expires_and_never_masks_live_outage(tmp_path):
    h = History(tmp_path / "h.db")
    rows = [(600, "s:%1:10", "claude", 1, 999999), (660, "s:%2:20", "codex", 0, 999999)]
    assert h.import_logs(rows) == 2
    assert h.import_logs(rows) == 0
    sample = h.query("all", now=700)["samples"][-1]
    assert sample["n"] == [1, 1, 0, 0, 0, 0, 0]
    assert sample["source"] == "logs"
    assert sample["groups"][0]["session"] is None
    assert h.query("all", now=700 + BACKFILL_TTL)["samples"][-1]["n"] is None
    h.record([], "s", 720)
    assert h.query("all", now=730)["samples"][-1]["n"] == [0, 0, 0, 0, 0, 0, 0]
    assert h.query("all", now=1000)["samples"][-1]["source"] == "gap"


def test_identity_and_dimensions_are_structural_only(tmp_path):
    h = History(tmp_path / "h.db")
    h.record([pane(session="new", tool="codex", headline="SECRET")], "boot:pid", 600)
    with h.connect() as db:
        payload = db.execute("SELECT panes FROM snapshots").fetchone()[0]
    assert "SECRET" not in payload
    assert json.loads(payload)["panes"][0]["uid"] == "boot:pid:%1:unknown"
    assert h.query(now=600)["samples"][-1]["groups"] == [
        {"session": "new", "tool": "codex", "n": [0, 1, 0, 0, 0, 0, 0],
         "foreground": [0, 1, 0, 0, 0, 0, 0], "background": [0, 0, 0, 0, 0, 0, 0]},
    ]


@pytest.mark.parametrize(("activity", "waiting_on", "expected"), [
    ("running", None, 1), ("waiting", "user", 0), ("waiting", "external", 5),
    ("compacting", None, 4), ("idle", None, 2), ("nonsense", None, 3), ("quota_blocked", None, 6),
])
def test_state_semantics(activity, waiting_on, expected):
    assert state_index({"activity": activity, "waiting_on": waiting_on}) == expected


def test_rows_from_before_a_state_count_zero_for_it():
    old, new = {"foreground": [0, 1, 0, 0, 0, 0]}, {"foreground": [0, 0, 0, 0, 0, 0, 1]}
    assert sum_counts([old, new], "foreground") == [0, 1, 0, 0, 0, 0, 1]


def test_chrome_agent_count_tops_up_a_short_roster():
    pane = {"tool": "omp", "activity": "running", "agents": 2,
            "subagents": [{"label": "a", "state": "running"}, {"label": "b", "state": "done"}]}
    assert agent_counts(pane)["background"] == [0, 2, 0, 0, 0, 0, 0]


@pytest.mark.parametrize("tool", ["opencode", "omp", "freehand"])
def test_newer_agents_count_as_foreground(tool):
    assert agent_counts({"tool": tool, "activity": "idle"}) == {
        "foreground": [0, 0, 1, 0, 0, 0, 0],
        "background": [0, 0, 0, 0, 0, 0, 0],
    }


def test_backfill_rejects_ambiguity_wrong_host_old_server_and_missing_states(tmp_path):
    trace, journal = tmp_path / "trace", tmp_path / "journal"
    stamp = "2026-09-21 12:00:00,000"
    t = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S,%f").timestamp()  # noqa: DTZ007
    out = {"tool": "claude", "activity": "running", "events": [{"text": "finished test"}]}
    trace.write_text(f"{stamp} OUT: {json.dumps(out)}\n")
    row = {"MESSAGE": "%1: dropped 1 re-emitted event(s), e.g. 'finished test'",
           "__REALTIME_TIMESTAMP": str(int((t + .1) * 1e6)), "_BOOT_ID": "boot",
           "_HOSTNAME": socket.gethostname(), "_SYSTEMD_USER_UNIT": "tmux-rc.service"}
    journal.write_text(json.dumps(row) + "\n")
    lifetimes = [{"server": "boot:pid", "pane_id": pid, "birth": "123",
                  "start": t - 1, "end": t + 10} for pid in ("%1", "%2")]
    rows, stats = reconstruct(trace, journal, "boot:pid", t - 1, lifetimes)
    assert rows == [(t, "boot:pid:%1:123", "claude", 1, t + 10)]
    assert stats["matched"] == 1
    assert reconstruct(trace, journal, "boot:pid", t - 1, [])[0] == []
    wrong_generation = [dict(lifetimes[0], start=t + .01)]
    assert reconstruct(trace, journal, "boot:pid", t - 1, wrong_generation)[0] == []
    overlapping = [lifetimes[0], dict(lifetimes[0], birth="456")]
    with pytest.raises(ValueError, match="Overlapping"):
        reconstruct(trace, journal, "boot:pid", t - 1, overlapping)
    assert reconstruct(trace, journal, "boot:pid", t + 10, lifetimes)[0] == []
    assert reconstruct(trace, journal, "otherboot:pid", t - 1, [])[0] == []
    second = dict(row, MESSAGE=row["MESSAGE"].replace("%1:", "%2:"))
    journal.write_text(json.dumps(row) + "\n" + json.dumps(second) + "\n")
    assert reconstruct(trace, journal, "boot:pid", t - 1, lifetimes)[1]["ambiguous_identity"] == 2
    # A second identity is ambiguous even when only the first has lifetime proof.
    assert reconstruct(trace, journal, "boot:pid", t - 1, lifetimes[:1])[0] == []
    journal.write_text(json.dumps(row) + "\n")
    trace.write_text(trace.read_text() * 2)
    assert reconstruct(trace, journal, "boot:pid", t - 1, lifetimes)[1]["ambiguous"] == 1
    row["_HOSTNAME"] = "another-machine"
    journal.write_text(json.dumps(row) + "\n")
    assert reconstruct(trace, journal, "boot:pid", t - 1, lifetimes)[0] == []


def test_all_time_query_is_bounded(tmp_path):
    h = History(tmp_path / "h.db")
    h.record([], "s", 600)
    assert len(h.query("all", now=600 + 86400 * 365)["samples"]) <= 361


def test_endpoint_validates_range(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from openbus.server import app

    monkeypatch.setitem(app.state._state, "history", History(tmp_path / "h.db"))
    client = TestClient(app)
    assert client.get("/api/history?window=bogus").status_code == 400
    assert client.get("/api/history?window=all").json()["samples"][0]["n"] is None


def test_endpoint_pages_back_with_before(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from openbus.server import app

    h = History(tmp_path / "h.db")
    h.record([], "s", 600)
    monkeypatch.setitem(app.state._state, "history", h)
    samples = TestClient(app).get("/api/history?window=1h&before=4200000").json()["samples"]
    assert samples[0]["t"] == 600_000
    assert samples[-1]["t"] == 4_200_000  # the range ends at `before`, not now
    assert TestClient(app).get("/api/history?window=1h&before=4200000").json()["now"] == 4_200_000
    assert TestClient(app).get("/api/history?before=inf").status_code == 400
    assert TestClient(app).get("/api/history?before=-1").status_code == 400
    assert TestClient(app).get("/api/history?before=1e308").status_code == 200  # held to now


def test_watcher_publishes_full_inventory_to_history(tmp_path, monkeypatch):
    from openbus import tmux
    from openbus.watcher import Watcher

    monkeypatch.setattr(tmux, "server_uid", lambda **_kwargs: "server")
    history = History(tmp_path / "h.db")
    watcher = Watcher(None, history=history)
    watcher._publish_states([pane()])
    assert history.query()["samples"][-1]["n"] == [0, 1, 0, 0, 0, 0, 0]
    watcher._publish_states([])
    assert history.query()["samples"][-1]["n"] == [0, 0, 0, 0, 0, 0, 0]


def test_history_unavailable_is_explicit(monkeypatch):
    from fastapi.testclient import TestClient

    from openbus.server import app

    monkeypatch.setitem(app.state._state, "history", None)
    assert TestClient(app).get("/api/history").status_code == 503


@pytest.mark.parametrize(("code", "message"), [(124, "timeout"), (1, "permission denied")])
def test_collection_failure_does_not_record_empty_inventory(tmp_path, monkeypatch, code, message):
    import subprocess

    from openbus import tmux
    from openbus.watcher import Watcher

    history = History(tmp_path / "h.db")
    history.record([pane()], "server", 600)
    watcher = Watcher(None, history=history)

    def fail(_args):
        raise subprocess.CalledProcessError(code, "tmux", stderr=message)

    monkeypatch.setattr(tmux, "_run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        watcher._tick()
    with history.connect() as db:
        assert db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1
    assert history.query("all", now=1000)["samples"][-1]["n"] is None


def test_confirmed_absent_server_records_empty_inventory(tmp_path, monkeypatch):
    import subprocess

    from openbus import tmux
    from openbus.watcher import Watcher

    history = History(tmp_path / "h.db")

    def absent(_args):
        raise subprocess.CalledProcessError(
            1, "tmux", stderr="no server running on /tmp/tmux/default",
        )

    monkeypatch.setattr(tmux, "_run", absent)
    monkeypatch.setattr(tmux, "server_uid", lambda **_kwargs: "server")
    Watcher(None, history=history)._tick()
    assert history.query()["samples"][-1]["n"] == [0, 0, 0, 0, 0, 0, 0]


def test_foreign_history_database_does_not_prevent_startup(monkeypatch):
    import asyncio

    from openbus import server

    def foreign(_path):
        raise ValueError("host mismatch")

    async def stop(_self):
        pass

    monkeypatch.setattr(server, "History", foreign)
    monkeypatch.setattr(server.Watcher, "start", lambda _self: None)
    monkeypatch.setattr(server.Watcher, "stop", stop)
    monkeypatch.setattr(server, "_advertise_scratch", lambda: None)  # never the live tmux

    async def check():
        async with server.lifespan(server.app):
            assert server.app.state.history is None

    asyncio.run(check())


def test_recycled_pane_records_identity_change_before_heartbeat(tmp_path):
    h = History(tmp_path / "h.db")
    h.record([pane()], "server", 600, births={"%1": "100"})
    h.record([pane()], "server", 601, births={"%1": "101"})
    with h.connect() as db:
        rows = db.execute("SELECT panes FROM snapshots ORDER BY t").fetchall()
    assert [json.loads(row[0])["panes"][0]["uid"] for row in rows] == [
        "server:%1:100", "server:%1:101",
    ]


def test_log_state_never_crosses_verified_lifetime_end(tmp_path):
    h = History(tmp_path / "h.db")
    h.import_logs([(600, "s:%1:100", "claude", 1, 660),
                   (720, "s:%1:101", "codex", 0, 900)])
    samples = h.query("all", now=800)["samples"]
    assert samples[0]["n"] == [0, 1, 0, 0, 0, 0, 0]
    assert samples[1]["n"] is None
    assert samples[-1]["n"] == [1, 0, 0, 0, 0, 0, 0]


def test_legacy_imports_retained_but_not_used_without_lifetime_proof(tmp_path):
    import sqlite3

    path = tmp_path / "h.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE log_observations (t REAL, uid TEXT, tool TEXT, state INTEGER, "
                   "PRIMARY KEY(t, uid))")
        db.execute("INSERT INTO log_observations VALUES (600, 's:%1', 'claude', 1)")
    h = History(path)
    assert h.query("all", now=700)["samples"][-1]["n"] is None
    with h.connect() as db:
        assert db.execute("SELECT count(*) FROM log_observations").fetchone()[0] == 1


def test_database_and_recreated_sidecars_are_private(tmp_path):
    import stat

    path = tmp_path / "h.db"
    path.touch(mode=0o644)
    h = History(path)
    for value in (1, 2):
        with h.connect() as db:
            db.execute("INSERT INTO metadata VALUES (?, 'sidecar-test')", (str(value),))
            for file in (path, tmp_path / "h.db-wal", tmp_path / "h.db-shm"):
                assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700


def test_shared_parent_is_rejected_without_changing_its_permissions(tmp_path):
    import stat

    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="private directory"):
        History(shared / "h.db")
    assert stat.S_IMODE(shared.stat().st_mode) == 0o755


def test_heartbeats_coalesce_without_losing_outages_or_state_changes(tmp_path):
    h = History(tmp_path / "h.db")
    for now in range(600, 87000, 60):
        h.record([pane()], "s", now)
    with h.connect() as db:
        assert db.execute("SELECT count(*) FROM inventory_payloads").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 1
    h.record([pane(activity="idle")], "s", 87000)
    h.record([pane()], "s", 87060)
    h.record([pane()], "s", 88000)
    with h.connect() as db:
        assert db.execute("SELECT count(*) FROM inventory_payloads").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 4
    samples = h.query("1h", now=88000)["samples"]
    assert any(s["source"] == "gap" for s in samples)
    assert samples[-1]["n"] == [0, 1, 0, 0, 0, 0, 0]


def test_legacy_snapshot_migration_preserves_history_and_gaps(tmp_path):
    import sqlite3

    path = tmp_path / "h.db"
    payload = json.dumps([{"uid": "s:%1", "session": "work", "tool": "claude", "state": 1}])
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE snapshots (t REAL PRIMARY KEY, panes TEXT NOT NULL)")
        db.executemany("INSERT INTO snapshots VALUES (?, ?)", [(600, payload), (660, payload),
                                                             (1000, payload), (1060, "[]")])
    for _ in range(2):
        h = History(path)
        with h.connect() as db:
            assert db.execute("SELECT t, last_seen FROM snapshots ORDER BY t").fetchall() == [
                (600, 660), (1000, 1000), (1060, 1060),
            ]
            assert db.execute("SELECT count(*) FROM inventory_payloads").fetchone()[0] == 2
        samples = h.query("all", now=1060)["samples"]
        assert samples[0]["n"] == [0, 1, 0, 0, 0, 0, 0]
        assert any(s["source"] == "gap" for s in samples)
        assert samples[-1]["n"] == [0, 0, 0, 0, 0, 0, 0]
        assert samples[-1]["foreground"] is None
        assert samples[-1]["background"] is None
        assert h.pane_runs(600, now=1060)["panes"] == [{"uid": "s:%1", "session": "work",
                                                        "tool": "claude",
                                                        "runs": [[0, 180, 1], [400, 460, 1]]}]
    # A newly measured empty fleet must not extend the legacy empty interval.
    h.record([], "s", 1120)
    samples = History(path).query("all", now=1120)["samples"]
    assert samples[-2]["background"] is None
    assert samples[-1]["foreground"] == samples[-1]["background"] == [0] * 7


def test_verified_reimport_restores_legacy_row_without_overwriting_verified_data(tmp_path):
    h = History(tmp_path / "h.db")
    with h.connect() as db:
        db.execute("INSERT INTO log_observations VALUES (600, 's:%1:10', 'claude', 2, NULL)")
    rows = [(600, "s:%1:10", "claude", 1, 900)]
    assert h.import_logs(rows) == 1
    assert h.import_logs(rows) == 0
    assert h.query("all", now=600)["samples"][-1]["n"] == [0, 1, 0, 0, 0, 0, 0]
    assert h.import_logs([(600, "s:%1:10", "codex", 0, 999)]) == 0
    assert h.query("all", now=600)["samples"][-1]["n"] == [0, 1, 0, 0, 0, 0, 0]


def test_progressive_ui_inventory_is_not_persisted(tmp_path, monkeypatch):
    from openbus import tmux
    from openbus.watcher import Watcher

    monkeypatch.setattr(tmux, "server_uid", lambda **_kwargs: "s")
    history = History(tmp_path / "h.db")
    watcher = Watcher(None, history=history)
    watcher._publish_states([pane(activity="unknown")], record_history=False)
    assert watcher.states[0]["activity"] == "unknown"
    with history.connect() as db:
        assert db.execute("SELECT count(*) FROM snapshots").fetchone()[0] == 0
    watcher._publish_states([pane()])
    assert history.query()["samples"][-1]["n"] == [0, 1, 0, 0, 0, 0, 0]


def test_historical_unknown_session_is_not_a_real_session_name(tmp_path):
    h = History(tmp_path / "h.db")
    h.import_logs([(600, "s:%1:10", "claude", 1, 900)])
    h.record([pane(session="(historical session unknown)")], "s", 720)
    samples = h.query("all", now=720)["samples"]
    assert samples[0]["groups"][0]["session"] is None
    assert samples[-1]["groups"][0]["session"] == "(historical session unknown)"


@pytest.mark.parametrize("override", [{"birth": None}, {"birth": " "}, {"start": "600"},
                                      {"start": True}, {"end": None}, {"end": float("nan")},
                                      {"end": 599}, {"pane_id": 1}])
def test_backfill_rejects_invalid_interval_fields(tmp_path, override):
    life = {"server": "s", "pane_id": "%1", "birth": "10", "start": 600, "end": 900}
    with pytest.raises(ValueError, match="Invalid pane lifetime"):
        reconstruct(tmp_path / "trace", tmp_path / "journal", "s", 500, [dict(life, **override)])


def test_backfill_rejects_overlap_after_an_earlier_observation(tmp_path):
    lives = [{"server": "s", "pane_id": "%1", "birth": "10", "start": 600, "end": 900},
             {"server": "s", "pane_id": "%1", "birth": "20", "start": 800, "end": 1000}]
    # Reject the interval set before reading observations, even one at 700 which
    # initially matches only the first life but could carry into the second birth.
    with pytest.raises(ValueError, match="Overlapping"):
        reconstruct(tmp_path / "trace", tmp_path / "journal", "s", 500, lives)


def test_worker_states_exclude_shells_finished_workers_and_waiting_parents(tmp_path):
    h = History(tmp_path / "h.db")
    subs = [{"state": state} for state in ("running", "waiting", "idle", "compacting", "done")]
    h.record([pane(activity="waiting", waiting_on="external", subagents=subs),
              pane("%2", tool="shell", subagents=subs),
              pane("%3", activity="compacting")], "s", 600)
    sample = History(h.path).query(now=600)["samples"][-1]
    assert sample["n"] == [0, 1, 0, 0, 1, 1, 0]
    assert sample["foreground"] == [0, 0, 0, 0, 1, 1, 0]
    assert sample["background"] == [0, 1, 1, 0, 1, 1, 0]
    shell = next(g for g in sample["groups"] if g["tool"] == "shell")
    assert shell["foreground"] == shell["background"] == [0] * 7
    h.record([pane(subagents=[{"state": "running"}])], "s", 660)
    h.record([pane(subagents=[{"state": "waiting"}])], "s", 661)
    assert h.query(now=661)["samples"][-1]["background"] == [0, 0, 0, 0, 0, 1, 0]
    assert h.query(now=1000)["samples"][-1]["background"] is None


def test_old_history_does_not_invent_worker_counts(tmp_path):
    h = History(tmp_path / "h.db")
    h.import_logs([(600, "s:%1", "claude", 1, 900)])
    assert h.query(now=600)["samples"][-1]["foreground"] is None
    with h.connect() as db:
        payload = json.dumps([{"uid": "s:%1", "session": "work", "tool": "claude", "state": 1}])
        db.execute(
            "INSERT INTO inventory_payloads(sha256, panes) VALUES (?, ?)",
            (_payload_hash(payload), payload),
        )
        _extend(db, 660, db.execute("SELECT id FROM inventory_payloads").fetchone()[0])
    sample = h.query(now=660)["samples"][-1]
    assert sample["background"] is None
    assert sample["groups"][0]["foreground"] is None
    h.record([], "s", 720)
    assert h.query(now=720)["samples"][-1]["background"] == [0] * 7


@pytest.mark.parametrize("legacy", ["BETWEEN 0 AND 3", "BETWEEN 0 AND 5"])
def test_log_constraint_upgrade_keeps_old_observations(tmp_path, legacy):
    import sqlite3

    path = tmp_path / "h.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE log_observations (t REAL, uid TEXT, tool TEXT, "
                   f"state INTEGER CHECK(state {legacy}), "
                   "valid_until REAL, PRIMARY KEY(t,uid))")
        db.execute("INSERT INTO log_observations VALUES (600, 'old', 'claude', 1, 900)")
    h = History(path)
    h.import_logs([(660, "new", "codex", 4, 900), (660, "waiting", "claude", 5, 900),
                   (660, "quota", "claude", 6, 900)])
    assert h.query(now=660)["samples"][-1]["n"] == [0, 1, 0, 0, 1, 1, 1]


def test_lead_extends_the_start_at_the_windows_bucket_size(tmp_path):
    h = History(tmp_path / "h.db")
    h.record([], "s", 0)
    now = 10 * 86400
    plain, led = h.query("24h", now=now), h.query("24h", now=now, lead="3d")
    assert led["step"] == plain["step"]
    assert led["samples"][-1]["t"] == plain["samples"][-1]["t"]
    assert plain["samples"][0]["t"] - led["samples"][0]["t"] == 3 * 86400 * 1000
    # History cannot reach before its first observation, however much lead is asked for.
    assert h.query("24h", now=86400, lead="7d")["samples"][0]["t"] == 0


def test_goal_round_trips_and_is_audited(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from fastapi.testclient import TestClient

    from openbus import server

    monkeypatch.setitem(server.app.state._state, "history", History(tmp_path / "h.db"))
    audit = Mock()
    monkeypatch.setattr(server, "_audit", audit)
    client = TestClient(server.app)
    assert client.get("/api/history").json()["goal"] is None
    assert client.put("/api/history/goal", json={"goal": 12}).json() == {"goal": 12}
    assert client.get("/api/history?window=3d&lead=7d").json()["goal"] == 12
    assert audit.call_args.args[1:] == ("set_goal", "-", "goal=12")
    assert client.put("/api/history/goal", json={"goal": 0}).status_code == 422
    assert client.put("/api/history/goal", json={}).status_code == 422
    assert client.put("/api/history/goal", json={"goal": None}).json() == {"goal": None}
    assert client.get("/api/history").json()["goal"] is None
    assert audit.call_count == 2


def test_endpoint_rejects_unbounded_windows(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from openbus.server import app

    monkeypatch.setitem(app.state._state, "history", History(tmp_path / "h.db"))
    client = TestClient(app)
    for query in ("window=91d", "window=0h", "window=1w", "window=24h&lead=all", "lead=-1d"):
        assert client.get(f"/api/history?{query}").status_code == 400, query
    assert client.get("/api/history?window=90d&lead=1d").status_code == 200
    assert client.get("/api/history?window=2160h").status_code == 200


def test_lead_cannot_outgrow_the_bucket_budget(tmp_path):
    from openbus.history import LEAD_BUCKETS

    h = History(tmp_path / "h.db")
    h.record([], "s", 0)
    now = 100 * 86400
    assert len(h.query("1h", now=now, lead="90d")["samples"]) <= LEAD_BUCKETS + 1
    assert h.query("24h", now=now, lead="7d")["step"] == h.query("24h", now=now)["step"]


def test_query_eliminates_n_plus_1_and_matches_reference(tmp_path):
    import sqlite3

    from openbus.history import COVERAGE, _payload_hash, grouped

    h = History(tmp_path / "h.db")
    # Pre-live log observations (some expiring mid-range, some outliving live_start).
    h.import_logs([
        (1000, "s:%1:1", "claude", 1, 2200),
        (1300, "s:%2:2", "codex", 0, 5000),
    ])
    # Legacy v1 snapshots (non-empty and empty) + gap + v2 snapshots with repeated payloads.
    v1_panes = json.dumps([{"uid": "s:%1:1", "session": "legacy", "tool": "claude", "state": 1}])
    with h.connect() as db:
        for raw, start_t, end_t in ((v1_panes, 3000, 3300), ("[]", 3600, 3660)):
            pid = db.execute("INSERT INTO inventory_payloads(sha256, panes) VALUES (?, ?)",
                             (_payload_hash(raw), raw)).lastrowid
            db.execute("INSERT INTO snapshot_intervals VALUES (?, ?, ?)", (start_t, end_t, pid))
    # Version 2 snapshots spanning 8 days so 24h+7d hits ~2,300+ buckets with anchor interval.
    base = 10_000
    p_run = [pane("%1", activity="running", subagents=[{"state": "running"}])]
    p_idle = [pane("%1", activity="idle"), pane("%2", tool="codex", activity="waiting")]
    for day in range(8):
        t0 = base + day * 86400
        # Anchor & continuous coverage for 4 hours, then an outage gap, then empty fleet.
        for offset in range(0, 4 * 3600, 60):
            h.record(p_run if (offset // 1800) % 2 == 0 else p_idle, "s", t0 + offset)
        h.record([], "s", t0 + 6 * 3600)
        h.record([], "s", t0 + 6 * 3600 + 60)

    def reference_query(window, now, lead=None):
        """Exact per-bucket SQL reference matching pre-optimization semantics."""
        import math

        from openbus.history import GOAL_KEY, LEAD_BUCKETS, STATES, duration
        with h.connect() as db:
            live_start = db.execute("SELECT min(t) FROM snapshots").fetchone()[0]
            log_start = db.execute(
                "SELECT min(t) FROM log_observations WHERE valid_until IS NOT NULL",
            ).fetchone()[0]
            first = min((t for t in (live_start, log_start) if t is not None), default=now)
            span = max(60, now - first) if window == "all" else duration(window)
            start = max(first, now - span)
            lead_span = duration(lead) if lead else 0
            desired = max(60, (now - start) / 360, (now - start + lead_span) / LEAD_BUCKETS)
            step = next((s for s in (60, 300, 900, 1800, 3600, 21600, 86400) if s >= desired),
                        math.ceil(desired / 86400) * 86400)
            start = math.floor(max(first, start - lead_span) / step) * step
            goal = db.execute("SELECT value FROM metadata WHERE key=?", (GOAL_KEY,)).fetchone()
            records = db.execute(
                "SELECT t, uid, tool, state, valid_until FROM log_observations "
                "WHERE t>=? AND t<=? AND valid_until IS NOT NULL ORDER BY t, uid",
                (start - BACKFILL_TTL, min(now, live_start) if live_start else now),
            ).fetchall()
            samples, known, cursor = [], {}, 0
            for bucket in range(int(start), int(now) + 1, step):
                at = min(bucket + step - 0.001, now)
                live = db.execute(
                    "SELECT last_seen, panes FROM snapshots WHERE t<=? ORDER BY t DESC LIMIT 1",
                    (at,),
                ).fetchone()
                source, panes, versioned = "gap", None, False
                if live and at - live[0] <= COVERAGE:
                    source, payload = "daemon", json.loads(live[1])
                    versioned = isinstance(payload, dict) and payload.get("version") == 2
                    panes = payload["panes"] if versioned else payload
                elif live_start is None or at < live_start:
                    while cursor < len(records) and records[cursor][0] <= at:
                        t, uid, tool, state, valid_until = records[cursor]
                        known[uid] = {"t": t, "uid": uid, "tool": tool, "state": state,
                                      "session": None, "valid_until": valid_until}
                        cursor += 1
                    panes = [p for p in known.values()
                             if at - p["t"] <= BACKFILL_TTL and at < p["valid_until"]]
                    if panes: source = "logs"
                    else: panes = None
                counts, groups = grouped(panes) if panes is not None else (None, [])
                samples.append({"t": bucket * 1000, "n": counts, "groups": groups, "source": source,
                                **{key: sum_counts(groups, key) if panes or versioned else None
                                   for key in ("foreground", "background")}})
        return {"samples": samples, "step": step * 1000, "first": first * 1000, "now": now * 1000,
                "goal": int(goal[0]) if goal else None, "states": STATES,
                "backfill_ttl": BACKFILL_TTL,
                "backfill_note": ("Log reconstruction (lighter bars) is partial; "
                                  "matched states carried "
                                  "forward up to 4 hours within verified pane lifetimes. "
                                  "Historical tmux sessions are unknown.")}

    now = base + 7 * 86400 + 2 * 3600
    for window, lead, at in (
        ("all", None, now),
        ("24h", None, now),
        ("24h", "7d", now),
        ("1h", None, 4000),
    ):
        assert h.query(window, now=at, lead=lead) == reference_query(window, at, lead=lead)

    # Verify SQL statement count stays O(1) even with >2,000 buckets.
    statements = []
    orig_connect = h.connect

    from contextlib import contextmanager

    @contextmanager
    def traced_connect():
        db = sqlite3.connect(h.path, timeout=0.5)
        db.set_trace_callback(statements.append)
        try:
            with db:
                yield db
        finally:
            db.close()

    h.connect = traced_connect
    try:
        res = h.query("24h", now=now, lead="7d")
    finally:
        h.connect = orig_connect
    assert len(res["samples"]) > 2000
    assert len(statements) <= 8, f"expected O(1) SQL queries, got {len(statements)}"


    # Verify "all" over a dense multi-month database stays indexed (bounded SQLite VM steps
    # via progress handler so a regression to a full-span interval scan fails deterministically).
    dense = History(tmp_path / "dense.db")
    p1 = json.dumps({"version": 2, "panes": [{"uid": "s:%1:1", "session": "w", "tool": "claude",
                                              "state": 1, "foreground": [0, 1, 0, 0, 0, 0, 0],
                                              "background": [0] * 7}]})
    with dense.connect() as db:
        pid = db.execute("INSERT INTO inventory_payloads(sha256, panes) VALUES (?, ?)",
                         (_payload_hash(p1), p1)).lastrowid
        # 20,000 distinct intervals spanning 200 days (one every ~14 minutes, full coverage).
        db.executemany(
            "INSERT INTO snapshot_intervals VALUES (?, ?, ?)",
            [(1_700_000_000 + i * 864, 1_700_000_000 + i * 864 + 800, pid) for i in range(20_000)],
        )
    vm_ticks = [0]
    orig_dense_connect = dense.connect

    @contextmanager
    def metered_connect():
        db = sqlite3.connect(dense.path, timeout=0.5)
        db.set_progress_handler(lambda: (vm_ticks.__setitem__(0, vm_ticks[0] + 1), 0)[1], 1000)
        try:
            with db:
                yield db
        finally:
            db.set_progress_handler(None, 0)
            db.close()

    dense.connect = metered_connect
    try:
        all_res = dense.query("all", now=1_700_000_000 + 20_000 * 864)
    finally:
        dense.connect = orig_dense_connect
    assert 190 <= len(all_res["samples"]) <= 250
    assert sum(1 for s in all_res["samples"] if s["source"] == "daemon") >= 190
    # Indexed CTE takes ~10k SQLite VM instructions (~10 ticks); full-span scan takes ~280k.
    assert vm_ticks[0] < 80, f"expected indexed lookup (<80k VM steps), got {vm_ticks[0] * 1000}"


def test_query_payload_cache_is_scoped_per_call(tmp_path):
    h = History(tmp_path / "h.db")
    for t in range(600, 1200, 60):
        h.record([pane("%1", activity="running", subagents=[{"state": "running"}])], "s", t)
    first = [s for s in h.query("1h", now=1140)["samples"] if s["source"] == "daemon"]
    assert len(first) >= 2
    assert first[0] is not first[1]  # each sample is a fresh dict
    first[0]["n"][0] = 99
    first[0]["groups"][0]["n"][0] = 99
    # A subsequent query call starts with a fresh per-call cache and is unaffected.
    second = [s for s in h.query("1h", now=1140)["samples"] if s["source"] == "daemon"]
    assert second[0]["n"] == [0, 1, 0, 0, 0, 0, 0]
    assert second[0]["groups"][0]["n"] == [0, 1, 0, 0, 0, 0, 0]


def test_the_chart_is_worked_out_in_a_process_of_its_own(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from openbus import server

    h = History(tmp_path / "h.db")
    h.record([pane()], "server", 600)
    monkeypatch.setattr(server.app.state, "history", h, raising=False)
    client = TestClient(server.app, base_url="http://127.0.0.1")
    expected = h.query("24h", now=700, lead="1d")
    monkeypatch.setattr(h, "query", lambda *a, **k: pytest.fail("read in the daemon"))
    assert client.get("/api/history?window=24h&lead=1d&before=700000").json() == \
        json.loads(json.dumps(expected))
    assert client.get("/api/history?window=soon").status_code == 400


def test_a_chart_whose_process_fails_says_why_and_is_never_empty(tmp_path, monkeypatch):
    h = History(tmp_path / "h.db")
    h.path = tmp_path / "gone" / "h.db"
    with pytest.raises(RuntimeError, match="unable to open database file"):
        h.chart("24h")
    monkeypatch.setattr("openbus.history.sys.executable", "true")  # answers nothing
    with pytest.raises(RuntimeError, match="failed"):
        h.chart("24h")


def test_pane_runs_collapse_ticks_and_leave_outages_blank(tmp_path, monkeypatch):
    h = History(tmp_path / "h.db")
    for t in (1000, 1060, 1120):
        h.record([pane(), pane("%2", "idle")], "s", t)
    h.record([pane(activity="idle"), pane("%2", "idle")], "s", 1150)
    h.record([pane("%2", "idle")], "s", 1500)  # the daemon was down from 1270; %1 ended
    h.record([pane("%2", "idle", session="moved")], "s", 1520)
    data = h.pane_runs(900, now=1530)
    runs = {(p["uid"], p["session"]): p["runs"] for p in data["panes"]}
    assert runs == {("s:%1:unknown", "work"): [[100, 250, 1], [250, 370, 2]],
                    ("s:%2:unknown", "work"): [[100, 370, 2], [600, 620, 2]],
                    ("s:%2:unknown", "moved"): [[620, 630, 2]]}  # a pane that moved splits
    assert data["covered"] == [[100, 370], [600, 630]]
    h2 = History(tmp_path / "h2.db")  # a state held under a second rounds to nothing: dropped
    h2.record([pane()], "s", 1000.2)
    h2.record([pane(activity="idle")], "s", 1000.4)
    assert [p["runs"] for p in h2.pane_runs(900, now=1060)["panes"]] == [[[100, 160, 2]]]
    # The run open at `since` starts there.
    assert h.pane_runs(1100, now=1530)["panes"][0]["runs"][0] == [0, 50, 1]
    with pytest.raises(ValueError):
        h.pane_runs(1530 - 27 * 3600, now=1530)
    from fastapi.testclient import TestClient

    from openbus.server import app

    monkeypatch.setitem(app.state._state, "history", h)
    monkeypatch.setattr("openbus.server.tmux.server_uid", lambda: "boot:7")
    since = (time.time() - 60) * 1000
    got = TestClient(app).get(f"/api/history/panes?since={since}").json()
    assert (got["panes"], got["server"]) == ([], "boot:7")  # a client names rows by whole uid
    assert TestClient(app).get("/api/history/panes?since=1e18").status_code == 400
    assert TestClient(app).get("/api/history/panes?since=nan").status_code == 400
def _seed_pre_hash_db(path, payloads: list[str]) -> None:
    import sqlite3

    pre_version = MIGRATIONS.index(_hash_inventory_payloads)
    assert pre_version == 13
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA auto_vacuum=NONE")
        db.execute("PRAGMA page_size=4096")
        db.execute("PRAGMA journal_mode=WAL")
        for step in MIGRATIONS[:pre_version]:
            step(db)
        db.execute(f"PRAGMA user_version={pre_version}")
        for i, payload in enumerate(payloads):
            cur = db.execute("INSERT INTO inventory_payloads(panes) VALUES (?)", (payload,))
            _extend(db, 600 + i * 60, cur.lastrowid)
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _autoindex_pages(db) -> int | None:
    import sqlite3

    try:
        return db.execute(
            "SELECT count(*) FROM dbstat WHERE name='sqlite_autoindex_inventory_payloads_1'",
        ).fetchone()[0]
    except sqlite3.OperationalError:
        return None


def test_payload_hash_migration_preserves_json_shrinks_index_and_dedups(tmp_path, monkeypatch):
    import sqlite3

    from openbus import history as history_mod

    monkeypatch.setattr(history_mod, "_has_space", lambda *_a, **_kw: True)
    path = tmp_path / "h.db"
    # Invented 8 KB payloads so the legacy full-TEXT autoindex spans dozens of pages.
    base_panes = [{"pane_id": f"%{i}", "activity": "idle", "tool": "claude",
                   "session": f"demo-project-{i % 4}"} for i in range(40)]
    payloads = []
    for k in range(12):
        items = sorted(({
            "uid": f"srv:%{i}:10", "session": f"demo-project-{i % 4}",
            "tool": "claude", "state": 1 if i == k else 2,
            "foreground": [0, 1, 0, 0, 0, 0, 0] if i == k else [0, 0, 1, 0, 0, 0, 0],
            "background": [0] * 7,
        } for i in range(40)), key=lambda p: p["uid"])
        payloads.append(json.dumps({"version": 2, "panes": items},
                                   separators=(",", ":"), sort_keys=True))
    _seed_pre_hash_db(path, payloads)
    before_size = path.stat().st_size
    with sqlite3.connect(path) as db:
        before_idx = _autoindex_pages(db)
        orig_id = db.execute("SELECT payload_id FROM snapshot_intervals WHERE t=600").fetchone()[0]

    h = History(path)
    with h.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA freelist_count").fetchone()[0] == 0
        after_idx = _autoindex_pages(db)
        rows = db.execute("SELECT panes FROM snapshots ORDER BY t").fetchall()
    assert path.stat().st_size < before_size * 0.75
    if before_idx is not None and after_idx is not None:
        assert after_idx < before_idx // 4
    assert [r[0] for r in rows] == payloads
    assert all(isinstance(r[0], str) and json.loads(r[0])["version"] == 2 for r in rows)

    # Revisiting an already-migrated inventory reuses its payload row AND writes a new interval.
    revisit = [{**p, "activity": "running" if idx == 0 else "idle"}
               for idx, p in enumerate(base_panes)]
    births = {f"%{i}": "10" for i in range(40)}
    h.record(revisit, "srv", 2000, births=births)
    with h.connect() as db:
        assert db.execute("SELECT count(*) FROM inventory_payloads").fetchone()[0] == len(payloads)
        revisit_row = db.execute(
            "SELECT payload_id FROM snapshot_intervals WHERE t=2000",
        ).fetchone()
    assert revisit_row == (orig_id,)
    h.record([{**p, "activity": "running"} for p in base_panes], "srv", 2060, births=births)
    with h.connect() as db:
        count = db.execute("SELECT count(*) FROM inventory_payloads").fetchone()[0]
    assert count == len(payloads) + 1

    # Subsequent restarts must not VACUUM again.
    called = []
    monkeypatch.setattr(History, "_reclaim_space", lambda self: called.append(self.path))
    History(path)
    assert called == []


def test_query_memoizes_repeated_payload_ids(tmp_path, monkeypatch):
    from openbus import history as history_mod

    h = History(tmp_path / "h.db")
    for t in range(600, 1200, 60):
        h.record([pane(activity="running")], "s", t)
    for t in range(1200, 1500, 60):
        h.record([pane(activity="idle")], "s", t)
    for t in range(1500, 1860, 60):
        h.record([pane(activity="running")], "s", t)

    calls = 0
    real_grouped = history_mod.grouped

    def spy(panes):
        nonlocal calls
        calls += 1
        return real_grouped(panes)

    monkeypatch.setattr(history_mod, "grouped", spy)
    samples = h.query("1h", now=2200)["samples"]
    assert calls == 2  # only 2 distinct payloads across all live buckets
    running = [s for s in samples if s["n"] == [0, 1, 0, 0, 0, 0, 0]]
    idle = [s for s in samples if s["n"] == [0, 0, 1, 0, 0, 0, 0]]
    gaps = [s for s in samples if s["source"] == "gap"]
    assert len(running) >= 10
    assert len(idle) >= 4
    assert gaps


def test_payload_hash_migration_defers_on_low_disk_and_vac_budgets_shared_fs(tmp_path, monkeypatch):
    import shutil
    from pathlib import Path
    from types import SimpleNamespace

    path = tmp_path / "h.db"
    payload = json.dumps({"version": 2, "panes": [{"uid": "s:%1:1", "session": "demo",
                                                   "tool": "claude", "state": 1,
                                                   "foreground": [0, 1, 0, 0, 0, 0, 0],
                                                   "background": [0] * 7}]},
                         separators=(",", ":"), sort_keys=True)
    _seed_pre_hash_db(path, [payload])

    # Zero headroom: defer hash migration (stay at v13), keep record/query 100% live.
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(free=0))
    h = History(path)
    with h.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
    h.record([pane(activity="idle")], "s", 700)
    assert h.query("all", now=700)["samples"][-1]["n"] == [0, 0, 1, 0, 0, 0, 0]

    # Dynamically size free space to 1.5x current DB (+ margin): strictly above 1x for the
    # copy and strictly below 2x for VACUUM on the same filesystem.
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmp_path))
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda _p: SimpleNamespace(free=int(path.stat().st_size * 1.5) + _SPACE_MARGIN),
    )
    h2 = History(path)
    with h2.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert h2.query("all", now=700)["samples"][-1]["n"] == [0, 0, 1, 0, 0, 0, 0]

    # ":memory:" path must be a safe no-op without calling disk_usage.
    mem = History.__new__(History)
    mem.path = Path(":memory:")
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: (_ for _ in ()).throw(AssertionError))
    mem._reclaim_space()


def test_payload_hash_migration_succeeds_with_foreign_keys_enabled(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from openbus import history as history_mod

    monkeypatch.setattr(history_mod, "_has_space", lambda *_a, **_kw: True)
    path = tmp_path / "h.db"
    payload = json.dumps({"version": 2, "panes": [{"uid": "s:%1:1", "session": "demo",
                                                   "tool": "claude", "state": 1,
                                                   "foreground": [0, 1, 0, 0, 0, 0, 0],
                                                   "background": [0] * 7}]},
                         separators=(",", ":"), sort_keys=True)
    _seed_pre_hash_db(path, [payload])

    real_connect = History.connect
    fk_after = []

    @contextmanager
    def connect_with_fk(self):
        with real_connect(self) as db:
            db.execute("PRAGMA foreign_keys=ON")
            try:
                yield db
            finally:
                fk_after.append(db.execute("PRAGMA foreign_keys").fetchone()[0])

    monkeypatch.setattr(History, "connect", connect_with_fk)
    h = History(path)
    assert fk_after == [1]
    assert h.query("all", now=600)["samples"][-1]["n"] == [0, 1, 0, 0, 0, 0, 0]


def test_reclaim_space_skips_when_wal_checkpoint_busy(tmp_path, monkeypatch):
    import sqlite3

    from openbus import history as history_mod

    monkeypatch.setattr(history_mod, "_has_space", lambda *_a, **_kw: True)
    path = tmp_path / "h.db"
    payload = json.dumps({"version": 2, "panes": [{"uid": "s:%1:1", "session": "demo",
                                                   "tool": "claude", "state": 1,
                                                   "foreground": [0, 1, 0, 0, 0, 0, 0],
                                                   "background": [0] * 7}]},
                         separators=(",", ":"), sort_keys=True)
    _seed_pre_hash_db(path, [payload])

    # Hold an open read transaction so wal_checkpoint(TRUNCATE) reports busy=1.
    reader = sqlite3.connect(path, isolation_level=None)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM inventory_payloads").fetchone()
        h = History(path)
    finally:
        reader.execute("ROLLBACK")
        reader.close()

    with h.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("PRAGMA freelist_count").fetchone()[0] > 0
    assert h.query("all", now=600)["samples"][-1]["n"] == [0, 1, 0, 0, 0, 0, 0]


@pytest.mark.parametrize("empty", [False, True])
def test_payload_hash_migration_recovers_from_disk_full_mid_copy(tmp_path, monkeypatch, empty):
    import sqlite3
    from contextlib import contextmanager

    from openbus import history as history_mod

    path = tmp_path / "h.db"
    payloads = [] if empty else [
        json.dumps({"version": 2, "panes": [
            {"uid": f"srv:%{i}:10", "session": f"demo-{k}", "tool": "claude", "state": 1,
             "foreground": [0, 1, 0, 0, 0, 0, 0], "background": [0] * 7}
            for i in range(40)
        ]}, separators=(",", ":"), sort_keys=True)
        for k in range(6)
    ]
    _seed_pre_hash_db(path, payloads)
    with sqlite3.connect(path) as db:
        pages = db.execute("PRAGMA page_count").fetchone()[0]

    monkeypatch.setattr(history_mod, "_has_space", lambda *_a, **_kw: True)
    real_connect = History.connect
    capped = False

    @contextmanager
    def capped_connect(self):
        nonlocal capped
        with real_connect(self) as db:
            if not capped:
                capped = True
                # Leave room for metadata/user_version on retry, not for table creation/copy.
                cap = pages if empty else pages + 2
                db.execute(f"PRAGMA max_page_count={cap}")
            yield db

    monkeypatch.setattr(History, "connect", capped_connect)
    seen_full = []
    real_is_disk_full = history_mod._is_disk_full

    def spy_disk_full(exc):
        hit = real_is_disk_full(exc)
        seen_full.append((hit, getattr(exc, "sqlite_errorcode", None)))
        return hit

    monkeypatch.setattr(history_mod, "_is_disk_full", spy_disk_full)

    h = History(path)
    assert seen_full == [(True, sqlite3.SQLITE_FULL)]
    with h.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        temp_tables = db.execute(
            "SELECT name FROM sqlite_master WHERE name='inventory_payloads_new'",
        ).fetchall()
    assert temp_tables == []
    h.record([pane(activity="idle")], "s", 1200)
    assert h.query("all", now=1200)["samples"][-1]["n"] == [0, 0, 1, 0, 0, 0, 0]


def test_deferred_history_adopts_concurrent_hash_upgrade(tmp_path, monkeypatch):
    import shutil
    from contextlib import contextmanager
    from types import SimpleNamespace

    from openbus import history as history_mod

    path = tmp_path / "h.db"
    payload = json.dumps({"version": 2, "panes": [{"uid": "s:%1:1", "session": "demo",
                                                   "tool": "claude", "state": 1,
                                                   "foreground": [0, 1, 0, 0, 0, 0, 0],
                                                   "background": [0] * 7}]},
                         separators=(",", ":"), sort_keys=True)
    _seed_pre_hash_db(path, [payload])

    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(free=0))
    deferred = History(path)
    assert not deferred._has_payload_hash

    # Another process upgrades the DB through History() once disk space returns.
    monkeypatch.setattr(history_mod, "_has_space", lambda *_a, **_kw: True)
    History(path)

    # Verify deferred.record() takes BEGIN IMMEDIATE before checking pragma_table_info,
    # then adopts sha256 and records cleanly.
    real_connect = History.connect
    traced = []

    @contextmanager
    def tracing_connect(self):
        with real_connect(self) as db:
            db.set_trace_callback(traced.append)
            yield db

    monkeypatch.setattr(History, "connect", tracing_connect)
    deferred.record([pane(activity="idle")], "s", 700)
    begin_i = next(i for i, sql in enumerate(traced) if "BEGIN IMMEDIATE" in sql)
    check_i = next(i for i, sql in enumerate(traced) if "pragma_table_info" in sql)
    assert begin_i < check_i
    assert deferred._has_payload_hash
    assert deferred.query("all", now=700)["samples"][-1]["n"] == [0, 0, 1, 0, 0, 0, 0]


def test_query_ignores_dangling_payload_interval(tmp_path):
    h = History(tmp_path / "h.db")
    h.record([pane(activity="running")], "s", 600)
    with h.connect() as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO snapshot_intervals VALUES (660, 660, 999999)")
    samples = h.query("all", now=660)["samples"]
    assert samples[-1]["n"] == [0, 1, 0, 0, 0, 0, 0]
