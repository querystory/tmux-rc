"""Pane cards survive a daemon restart (docs/design/activity-clock-persistence.md).

Each "daemon" is a fresh Watcher over the same SQLite file. tmux, the clock, the
parser and the bootstrap are stubbed; a parse or bootstrap call stands for an LLM call."""

import copy
import json
import os
import sqlite3

import pytest

import openbus.watcher as W
from openbus.history import MIGRATIONS, History

SCREEN = f"old scrollback\n{W.tmux.VISIBLE_SCREEN}\n› done, tests pass"


def daemon(monkeypatch, db, *, screen=SCREEN, pid="101", now=10_000.0, activity="9000",
           history=None, listed=True, server=lambda **_kwargs: "boot:1", parsed=None):
    pane = W.tmux.Pane("work", "0", "agent", "0", "%1", "node", "Task", pid=pid,
                       window_activity=activity)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [pane] if listed else [])
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(W.tmux, "server_uid", server)
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: screen)
    monkeypatch.setattr(W.time, "time", lambda: now)
    monkeypatch.setattr(W, "backing_off", lambda: False)
    # The idle summarizer too: a real call's failure armed the LLM brake for later tests.
    monkeypatch.setattr(W, "summarize_events", lambda texts: None)
    calls = []

    def parse(pane, text, llm_fn=None, **_kwargs):
        calls.append("parse")
        return {"pane_id": pane.id, "activity": "idle", "tool": "codex",
                "headline": "Fixed the flaky test", "working_prs": [],
                "events": [{"text": "ran the suite"}],
                "parse_ok": "unreadable" not in text, **copy.deepcopy(parsed or {})}

    def boot(*_args, **_kwargs):
        calls.append("bootstrap")
        return {"summary": "Hunting a flaky test", "name": "Flaky test",
                "events": [{"text": "found the race", "historical": True}]}

    monkeypatch.setattr(W, "classify", parse)
    monkeypatch.setattr(W, "bootstrap", boot)
    w = W.Watcher(None, use_llm=True, history=history or History(db))
    monkeypatch.setattr(w, "_pane_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(w, "_repository_for", lambda pane: None)
    # The workspace recorder would list the real tmux server's panes and scan every process.
    monkeypatch.setattr(w, "_recorder", None)
    w._tick()
    return w, calls


def test_a_server_left_with_only_another_tools_sessions_records_it_empty(monkeypatch,
                                                                         tmp_path):
    w, _ = daemon(monkeypatch, tmp_path / "h.db")
    ticks = []
    monkeypatch.setattr(w, "_recorder", type("Recorder", (), {"tick": ticks.append})())
    monkeypatch.setattr(W.tmux, "list_panes", list)  # tmux-ide's, filtered out
    w._tick()
    assert ticks == [[]]  # the closed workspace is replaced, not left to be offered


def card(w):
    (s,) = w.states
    return {k: s.get(k) for k in ("headline", "activity", "last_activity_at", "state_since",
                                  "session_summary", "title", "events_seq")}


def test_unchanged_screen_restores_clocks_and_card_without_llm(monkeypatch, tmp_path):
    db = tmp_path / "h.db"
    first, calls = daemon(monkeypatch, db)
    assert calls == ["parse", "bootstrap"]
    before = card(first)
    assert before["last_activity_at"] == before["state_since"] == 9000.0
    assert before["session_summary"] == "Hunting a flaky test"
    # Restart later: tmux saw a footer redraw, and scrollback slid above the screen.
    screen = SCREEN.replace("old scrollback", "newer scrollback")
    history, saves = History(db), []
    monkeypatch.setattr(history, "save_checkpoints", lambda rows, now=None: saves.append(rows))
    w, calls = daemon(monkeypatch, db, screen=screen, now=20_000.0, activity="19000",
                      history=history)
    assert calls == [], "an unchanged screen must not cost an LLM call"
    assert card(w) == before
    assert w.snapshot_text("%1", w.states[0]["snapshot_id"]) is not None
    assert [e["text"] for e in w.events_log["%1"]] == ["found the race", "ran the suite"]
    # Neither the restore nor later unchanged ticks rewrite the row.
    w._tick()
    assert saves == [] and calls == []


def test_a_restart_keeps_when_each_screen_link_first_showed(monkeypatch, tmp_path):
    db, a, b = tmp_path / "h.db", {"href": "https://a.example/"}, {"href": "https://b.example/"}
    daemon(monkeypatch, db, parsed={"links": [a]})
    w, calls = daemon(monkeypatch, db, now=20_000.0, activity="19000", parsed={"links": [a, b]})
    assert calls == [] and [x["seen"] for x in w.states[0]["links"]] == [10_000.0]
    w._force_parse.add("%1")  # read again at once: a is still the one from before the restart
    w._tick()
    assert [x["seen"] for x in w.states[0]["links"]] == [10_000.0, 20_000.0]


@pytest.mark.parametrize("change", [{"screen": "› something new"}, {"pid": "202"}])
def test_changed_screen_or_recycled_pid_falls_back(monkeypatch, tmp_path, change):
    db = tmp_path / "h.db"
    daemon(monkeypatch, db)
    w, calls = daemon(monkeypatch, db, now=20_000.0, activity="19000", **change)
    # A new screen is the same session: only a new process is deep-read again.
    assert calls == (["parse", "bootstrap"] if "pid" in change else ["parse"])
    assert card(w)["last_activity_at"] == card(w)["state_since"] == 19000.0
    with w.history.connect() as db_:
        uids = {r[0] for r in db_.execute("SELECT uid FROM pane_checkpoints")}
    # A recycled pid is a new pane; the old occupant's row is pruned as gone.
    assert uids == {f"boot:1:%1:{change.get('pid', '101')}"}


@pytest.mark.parametrize("state", ["idle", "waiting"])
@pytest.mark.parametrize("bump", [0, 1])
def test_a_card_version_bump_keeps_the_clocks_and_prs(monkeypatch, tmp_path, bump, state):
    """A new parser reads the card again; the screen is the same, so the pane has not
    moved since: tmux's activity (a resize or footer redraw at 19000) is not its age, nor
    is the new parser's own wording of the same ask. The PRs a pane worked on are its own
    record, not the parser's reading, so they stand. A later new ask restarts the clock.
    The ask was first read at 10000, off a screen unchanged since 9000: it began by 9000,
    which also gives back the age of a card an older daemon stamped at its re-read."""
    db = tmp_path / "h.db"
    pr = {"repo": "acme/demo", "number": 212}  # a guessed repo
    first, _ = daemon(monkeypatch, db, parsed={"activity": state, "working_prs": [pr],
                                                "question": {"prompt": "Run the suite?"}})
    assert card(first)["state_since"] == (9000.0 if state == "idle" else 10_000.0)
    monkeypatch.setattr(W, "CARD_VERSION", W.CARD_VERSION + bump)
    read = {"activity": state, "question": {"prompt": "Shall I run the whole suite?"}}
    w, calls = daemon(monkeypatch, db, now=20_000.0, activity="19000", parsed=read)
    assert calls == (["parse"] if bump else [])  # the session's name stands too (#739)
    assert w._prs["%1"] == [{**pr, "seen": 10000.0}]  # when the first daemon saw it
    assert (card(w)["last_activity_at"], card(w)["state_since"]) == (9000.0, 9000.0)
    read["question"] = {"prompt": "Push the fix?"}
    w.request_reparse("%1")
    w._tick()
    assert card(w)["state_since"] == 20_000.0


def test_a_card_version_bump_that_reads_another_activity_restarts_the_clock(monkeypatch,
                                                                              tmp_path):
    db = tmp_path / "h.db"
    daemon(monkeypatch, db)
    monkeypatch.setattr(W, "CARD_VERSION", W.CARD_VERSION + 1)
    w, _ = daemon(monkeypatch, db, now=20_000.0, activity="19000",
                  parsed={"activity": "waiting", "question": {"prompt": "Run the suite?"}})
    assert card(w)["state_since"] == 20_000.0


@pytest.mark.parametrize("state", ["idle", "waiting"])
def test_a_failed_first_read_leaves_the_restored_clock(monkeypatch, tmp_path, state):
    """The new parser's first reads fail (a timeout): they are no reading, so the retry
    that agrees with the stored card still keeps its clock."""
    db = tmp_path / "h.db"
    daemon(monkeypatch, db, parsed={"activity": state})
    since = 9000.0  # the screen's last change, as above
    monkeypatch.setattr(W, "CARD_VERSION", W.CARD_VERSION + 1)
    read = {"activity": "unknown", "parse_ok": False}
    w, _ = daemon(monkeypatch, db, now=20_000.0, activity="19000", parsed=read)
    for _ in range(W.PARSE_RETRIES):  # fails again over its own unread card, then is
        w._tick()                      # retired, and an unchanged tick reuses that card
        assert card(w)["state_since"] == since
    read.clear()
    read["activity"] = state
    w.request_reparse("%1")
    w._tick()
    assert (card(w)["activity"], card(w)["state_since"]) == (state, since)


def test_a_restart_keeps_the_sessions_name_over_a_failed_parse(monkeypatch, tmp_path):
    """The bootstrap names the session, not the screen: a pane whose last parse failed,
    or whose screen moved on, keeps its title and log across a restart instead of
    waiting its turn in the deep-read queue behind every other pane. Its PRs likewise."""
    db = tmp_path / "h.db"
    daemon(monkeypatch, db, parsed={"working_prs": [{"repo": "acme/demo", "number": 212}]})
    seen = card(daemon(monkeypatch, db, screen="› unreadable", now=15_000.0)[0])["events_seq"]
    published, publish = [], W.Watcher._publish_states
    monkeypatch.setattr(W.Watcher, "_publish_states", lambda self, states, **kwargs: (
        published.append([s and s.get("bootstrap_title") for s in states]),
        publish(self, states, **kwargs)))
    w, calls = daemon(monkeypatch, db, screen="› readable again", now=20_000.0)
    assert calls == ["parse"]
    assert published[1] == ["Flaky test"], "named once read, not at the tick's end"
    assert w.states[0]["bootstrap_title"] == "Flaky test"
    assert card(w)["session_summary"] == "Hunting a flaky test"
    assert w.events_log["%1"][0]["text"] == "found the race"
    assert w._prs["%1"] == [{"repo": "acme/demo", "number": 212, "seen": 10000.0}]
    assert card(w)["events_seq"] > seen, "a counter the phone already saw hides new events"


def test_a_restart_keeps_a_summary_refresh_that_is_still_owed(monkeypatch, tmp_path):
    db = tmp_path / "h.db"
    daemon(monkeypatch, db)
    daemon(monkeypatch, db, screen="› new work", now=10_100.0,
           parsed={"events": [{"text": "opened the pull request"}]})  # since the deep read
    w, calls = daemon(monkeypatch, db, screen="› new work", now=10_200.0)
    assert calls == []
    for later in (W.SUMMARY_REFRESH_SECONDS, 2 * W.SUMMARY_REFRESH_SECONDS):
        monkeypatch.setattr(W.time, "time", lambda later=later: 10_200.0 + later)
        w._tick()
        assert calls == ["bootstrap"], "owed once, and not again once read"
    w, calls = daemon(monkeypatch, db, screen="› new work", now=11_000.0)
    monkeypatch.setattr(W.time, "time", lambda: 11_000.0 + W.SUMMARY_REFRESH_SECONDS)
    w._tick()
    assert calls == [], "a reread that changed no words still counts after a restart"


def test_database_failure_falls_back(monkeypatch, tmp_path):
    db = tmp_path / "h.db"
    daemon(monkeypatch, db)
    history = History(db)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(history, "load_checkpoints", broken)
    w, calls = daemon(monkeypatch, db, now=20_000.0, activity="19000", history=history)
    assert calls == ["parse", "bootstrap"]
    assert card(w)["last_activity_at"] == 19000.0


def test_prunes_gone_panes_and_expired_dead_servers(monkeypatch, tmp_path):
    db = tmp_path / "h.db"
    history = History(db)
    now = W.DEAD_SERVER_RETENTION + 10_000.0
    live = f"boot:{os.getpid()}"
    history.save_checkpoints([{
        "uid": f"{server}:{pane}:5", "server": server, "fp": "x", "idle_since": None,
        "card": None, "last_activity_at": at,
    } for server, pane, at in (
        ("boot:1", "%1", now),             # this server: its %1:5 pane is gone
        ("oldboot:77", "%1", 1.0),         # previous boot, idle past retention
        ("boot:999999999", "%1", 1.0),     # this boot, pid not running, idle past retention
        ("oldboot:78", "%1", now - 3600),  # previous boot, recent: kept for a restore
        ("oldboot:78", "%2", 1.0),         # ...with its long-idle sibling
        (live, "%1", 1.0),                 # this boot, still running: kept however long
    )])
    w, _ = daemon(monkeypatch, db, history=history, now=now, activity=str(int(now)))
    assert set(History(db).load_checkpoints()) == {
        f"{live}:%1:5", "oldboot:78:%1:5", "oldboot:78:%2:5", "boot:1:%1:101"}
    assert all(r["server"] == "boot:1" for r in w._checkpoints.values())


def test_migrates_old_schema_and_refuses_newer(tmp_path):
    path = tmp_path / "h.db"
    with sqlite3.connect(path) as db:  # pre-versioning database: user_version 0
        db.execute("CREATE TABLE log_observations (t REAL NOT NULL, uid TEXT NOT NULL, "
                   "tool TEXT NOT NULL, state INTEGER NOT NULL CHECK(state BETWEEN 0 AND 3), "
                   "PRIMARY KEY(t, uid))")
        db.execute("INSERT INTO log_observations VALUES (600, 's:%1', 'claude', 1)")
    h = History(path)
    with h.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert db.execute("SELECT * FROM log_observations").fetchall() == [
            (600, "s:%1", "claude", 1, None)]
        db.execute("INSERT INTO log_observations VALUES (601, 's:%1', 'claude', 5, NULL)")
        db.execute(f"PRAGMA user_version={len(MIGRATIONS) + 1}")
    assert h.load_checkpoints() == {}
    with pytest.raises(ValueError, match="newer"):
        History(path)


def test_empty_listing_prunes_this_servers_rows(monkeypatch, tmp_path):
    db = tmp_path / "h.db"
    daemon(monkeypatch, db)
    daemon(monkeypatch, db, listed=False)
    assert History(db).load_checkpoints() == {}


def test_same_screen_keeps_earliest_clocks_across_daemons(tmp_path):
    h = History(tmp_path / "h.db")
    row = {"uid": "s:%1:5", "server": "s", "fp": "x", "card": None}
    h.save_checkpoints([{**row, "last_activity_at": 100.0, "idle_since": 150.0}])
    h.save_checkpoints([{**row, "last_activity_at": 200.0, "idle_since": 250.0}])
    stored = h.load_checkpoints()["s:%1:5"]
    assert (stored["last_activity_at"], stored["idle_since"]) == (100.0, 150.0)
    h.save_checkpoints([{**row, "fp": "y", "last_activity_at": 300.0, "idle_since": None}])
    stored = h.load_checkpoints()["s:%1:5"]
    assert (stored["last_activity_at"], stored["idle_since"]) == (300.0, None)


def test_tmux_restart_mid_tick_writes_no_checkpoint(monkeypatch, tmp_path):
    seen = []

    def server(**_kwargs):
        seen.append(1)
        return "boot:1" if len(seen) == 1 else "boot:2"

    w, _ = daemon(monkeypatch, tmp_path / "h.db", server=server)
    assert w.history.load_checkpoints() == {}


@pytest.mark.parametrize(("was", "now"), [
    pytest.param({"state": "OPEN"}, {"state": "MERGED"}, id="merged"),
    # A restart reads it ready, as the verdict's key does.
    pytest.param({"state": "OPEN", "draft": True}, {"state": "OPEN", "draft": False},
                 id="marked ready"),
])
def test_a_pr_changing_rewrites_the_checkpoint(monkeypatch, tmp_path, was, now):
    w, _ = daemon(monkeypatch, tmp_path / "h.db")
    w._prs["%1"] = [{"repo": "o/r", "number": 1}]
    w._pr_titles._cache[("o/r", 1)] = (float("inf"), {"title": "t", **was})
    w._tick()  # the PR joins the card
    saves = []
    monkeypatch.setattr(w.history, "save_checkpoints", lambda rows, now=None: saves.append(rows))
    w._pr_titles._cache[("o/r", 1)] = (float("inf"), {"title": "t", **now})
    w._tick()
    assert len(saves) == 1
    if now["state"] == "MERGED":
        assert w._prs["%1"][0]["state"] == "MERGED"  # kept, for stale.verdict
        assert w.states[0]["prs"] == []  # but no longer a link


def _checkpointed_without(monkeypatch, db, field):
    """The daemon restarted over a card saved before `field` was kept."""
    daemon(monkeypatch, db)
    with sqlite3.connect(db) as conn:
        (raw,) = conn.execute("SELECT card FROM pane_checkpoints").fetchone()
        old = json.loads(raw)
        old["state"].pop(field)
        conn.execute("UPDATE pane_checkpoints SET card = ?", (json.dumps(old),))
    return daemon(monkeypatch, db, now=20_000.0, activity="19000")


def test_a_card_checkpointed_without_a_frame_is_parsed_again(monkeypatch, tmp_path):
    """The checkpoint key strips durations, so "sleep 10s" can restore over "sleep 20s":
    a frame taken off today's screen would let the old question's digit approve it."""
    w, calls = _checkpointed_without(monkeypatch, tmp_path / "h.db", "frame")
    assert "parse" in calls
    assert w.states[0]["frame"]


def test_a_card_checkpointed_without_its_screen_gets_it_back_unparsed(monkeypatch, tmp_path):
    """Push judges a misread by the screen hash (push._held): a card restored from before
    it was kept carries today's."""
    w, calls = _checkpointed_without(monkeypatch, tmp_path / "h.db", "screen")
    assert calls == []
    assert w.states[0]["screen"] == w.frame_fp(SCREEN)


def test_an_expunged_pane_is_never_checkpointed_again(monkeypatch, tmp_path):
    w, _ = daemon(monkeypatch, tmp_path / "h.db")
    assert w.history.load_checkpoints()
    delete = w.history.delete_checkpoints
    monkeypatch.setattr(w.history, "delete_checkpoints", lambda uids: (_ for _ in ()).throw(
        sqlite3.OperationalError("database is locked")))
    # The database is busy: the deletion is reported as not done, and waits for a tick.
    assert not w.forget_checkpoint(w.checkpoint_key("%1", "101"))
    assert w.history.load_checkpoints()
    monkeypatch.setattr(w.history, "delete_checkpoints", delete)
    w._checkpointed.clear()  # stands for a tick that captured the pane before it closed
    w._tick()
    assert w.history.load_checkpoints() == {}


def test_a_restart_keeps_the_fast_retries_spent_after_a_program_switch(monkeypatch, tmp_path):
    db = tmp_path / "h.db"
    first, _ = daemon(monkeypatch, db)
    first._boot["%1"].update(summary=None, seq=-1, tries=1)
    first._tick()  # the switch checkpointed, one fast read spent
    first._boot["%1"]["tries"] = 2  # another failed: nothing else on the card moves
    first._tick()
    w, _ = daemon(monkeypatch, db, now=10_100.0)
    assert w._boot["%1"]["tries"] == 2


def test_a_program_switch_is_summarized_once_on_the_tick_it_is_seen(monkeypatch, tmp_path):
    """The switch clears the summary before the tick's deep read, so that read, which
    already sees the new program, is kept rather than thrown away for another."""
    w, calls = daemon(monkeypatch, tmp_path / "h.db")
    monkeypatch.setattr(W, "classify", lambda pane, text, **_kwargs: {
        "pane_id": pane.id, "activity": "waiting", "tool": "qwen",
        "events": [{"text": "opened the provider menu"}]})
    w._boot["%1"]["ts"] = 0  # a refresh is due anyway: new events, cadence passed
    w.request_reparse("%1")
    w._tick()
    w._tick()
    assert calls.count("bootstrap") == 2
    assert card(w)["session_summary"] == "Hunting a flaky test"


def test_a_read_under_way_at_a_switch_lands_in_the_old_record(monkeypatch, tmp_path):
    w, _ = daemon(monkeypatch, tmp_path / "h.db")
    w._boot["%1"]["ts"] = 0  # a refresh is due
    w._events_seq["%1"] += 1

    def late_read(*_args, **_kwargs):  # an input-driven read sees the switch meanwhile
        w._boot_for({"pane_id": "%1", "tool": "qwen"})
        return {"summary": "the old program's story", "name": None, "events": []}

    monkeypatch.setattr(W, "bootstrap", late_read)
    w._maybe_bootstrap(W.tmux.list_panes())
    assert (w._boot["%1"]["summary"], w._boot["%1"]["seq"]) == (None, -1)
