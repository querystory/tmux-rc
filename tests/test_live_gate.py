"""The gate for live (docs/design/live-gate.md), on a throwaway repository with its own
history. The real openbus/history.py opens it; the daemon and systemctl are stand-ins."""
import csv
import fcntl
import http.client
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from openbus import history, live, live_providers, server
from scripts import live_gate as gate

HISTORY = Path("openbus/history.py")
# A version 14 of the history, as a later change would add it.
NOTES = "\nMIGRATIONS = (*MIGRATIONS, lambda db: db.execute('CREATE TABLE notes (t)'))\n"
DROP = "UNDO[14] = lambda db: db.execute('DROP TABLE notes')\n"
LOSE = "db.execute('DELETE FROM visits WHERE key = \"a\"')"


class Site:
    """An origin, the live checkout cloned from it, and a daemon that runs what is there."""

    def __init__(self, tmp: Path):
        self.tmp, self.origin, self.root = tmp, tmp / "origin", tmp / "root"
        self.db = tmp / "state/tmux-rc/history #1.sqlite3"
        self.verbs, self.told, self.open, self.up = [], [], 0, True
        self.unread, self.panes, self.refuses = set(), ["%1", "%2"], ""

    def git(self, *args, at=None) -> str:
        return subprocess.run(["git", "-C", str(at or self.origin), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict[str, str], subject="change", pr=None) -> str:
        """A commit on integration, or a pull request's branch merged there."""
        if pr:
            self.git("checkout", "-qb", f"pr{pr}")
        for name, body in files.items():
            (self.origin / name).parent.mkdir(exist_ok=True)
            (self.origin / name).write_text(body)
        self.git("add", "-A")
        self.git("commit", "-qm", subject)
        if pr:
            self.git("checkout", "-q", "integration")
            self.git("merge", "-q", "--no-ff", "-m", f"Merge #{pr} into integration", f"pr{pr}")
        return self.git("rev-parse", "HEAD")

    def head(self) -> str:
        return self.git("rev-parse", "HEAD", at=self.root)

    def ref(self, name) -> str:
        return gate.Live(self.root).sha(name)

    def rows(self) -> tuple[dict, int]:
        return gate.rows(self.db)

    def systemctl(self, verb: str) -> int:
        self.verbs.append(verb)
        if verb == "start":
            self.up = not (self.root / "BROKEN").exists()
            if not gate.python(self.root, gate.OPEN, self.db):
                with sqlite3.connect(self.db) as db:
                    db.execute("INSERT INTO snapshot_intervals VALUES (?1, ?1, 1)",
                               (time.time() + 1,))
        return int(verb == self.refuses)

    def state(self) -> dict | None:
        return {"booted": True, "stale": False, "live_open": self.open, "llm_error": None,
                "panes": [{"pane_id": p, "read": p not in self.unread}
                          for p in self.panes]} if self.up else None

    def move(self, *allow) -> str:
        with gate.tempfile.TemporaryDirectory() as tmp:
            return gate.Live(self.root).move("origin/integration", list(allow), Path(tmp))

    def back(self, to=None) -> str:
        with gate.tempfile.TemporaryDirectory() as tmp:
            return gate.Live(self.root).back(to, Path(tmp))

    def review(self, number, outside, at="2999-01-01T00:00:00Z", actor="qs-review") -> None:
        new = not (export := self.tmp / "export/activity.csv").exists()
        export.parent.mkdir(exist_ok=True)
        fields = ("repo_name", "parent_type", "parent_number", "event_type", "actor", "event_at",
                  "text")
        with export.open("a", newline="") as f:
            out = csv.writer(f)
            if new:
                out.writerow(fields)
            row = f"| Outside | {outside} | Sends a new alert. | openbus/push.py:1 |\n"
            out.writerow(("tmux-rc", "pr", number, "reviewed", actor, at,
                          "### Impact\n\n| | | Why | Where |\n|---|---|---|---|\n"
                          + (row if outside else "")))


@pytest.fixture
def site(tmp_path, monkeypatch):
    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "Demo")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "demo@example.com")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("TMUXRC_PR_EXPORT", str(tmp_path / "export"))
    s = Site(tmp_path)
    monkeypatch.setenv("TMUXRC_HISTORY_DB", str(s.db))
    s.origin.mkdir()
    s.git("init", "-qb", "main")
    s.commit({"openbus/__init__.py": "", "openbus/history.py": HISTORY.read_text(),
              "web/app.js": "1"})
    s.git("checkout", "-qb", "integration")
    s.git("clone", "-q", str(s.origin), str(s.root))
    s.git("checkout", "-q", "--detach", "origin/integration", at=s.root)
    (pth := s.root / ".venv/lib/python3/site-packages").mkdir(parents=True)
    (pth / "_editable_impl_tmux_rc.pth").write_text(f"{s.root}\n")
    h = history.History(s.db)
    h.record([], "s")
    h.visit("pane", "a")
    h.visit("pane", "b")
    h.save_snoozes({"s:%1": ("s", None, "ask")})
    (s.db.parent / "push.json").write_text("{}")
    (s.db.parent / "side-by-side").mkdir()
    (s.db.parent / "side-by-side/runs.json").write_text("[]")
    monkeypatch.setattr(gate, "systemctl", s.systemctl)
    monkeypatch.setattr(gate.Live, "state", lambda _: s.state())
    monkeypatch.setattr(gate.Live, "tell", lambda _, text: s.told.append(text))
    for limit in ("CHECK_S", "CHAT_S"):
        monkeypatch.setattr(gate, limit, 0)
    return s


def copies(site) -> list[str]:
    return sorted(p.name.partition("-")[0] for p in (site.db.parent / "live-gate").glob("*"))


def stopped(site, says: str, *allow) -> None:
    """The move stops, saying so, and live is as it was."""
    was, rows = site.head(), site.rows()
    with pytest.raises(gate.Stop, match=says):
        site.move(*allow)
    assert (site.head(), site.rows(), site.verbs) == (was, rows, [])


def test_a_change_in_the_same_format_goes_live_and_is_marked_good(site):
    was, new = site.head(), site.commit({"openbus/new.py": ""})
    assert "works" in site.move()
    assert (site.head(), site.ref(gate.GOOD), site.ref(gate.PREVIOUS)) == (new, new, was)
    assert not site.ref(gate.MOVING)
    assert site.verbs == ["stop", "reset-failed", "start"]
    home = site.db.parent / "live-gate"
    assert copies(site) == ["files"]  # no copy of the history while its format is the same
    assert home.stat().st_mode & 0o077 == 0
    assert {f.name for f in next(home.iterdir()).iterdir()} == {"push.json", "runs.json"}
    assert "live already" in site.move()


def test_a_web_change_needs_no_restart(site, monkeypatch):
    was, new = site.head(), site.commit({"web/app.js": "2"})
    monkeypatch.setattr(gate, "backup", None)  # nor a copy of the history
    with sqlite3.connect(site.db) as db:  # its next heartbeat
        db.execute("UPDATE snapshot_intervals SET last_seen=last_seen + 60")
    site.open = 1  # nor the end of a voice chat
    site.move()
    assert site.head() == new
    site.back()
    assert site.head() == was
    assert site.verbs == []


def test_a_new_format_without_a_way_back_stops(site):
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES})
    stopped(site, "needs a way back: .*<lambda> has no undo")


def test_a_new_format_with_a_way_back_goes_live_and_steps_back(site):
    was, rows = site.head(), site.rows()
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    site.move()
    assert site.rows()[1] == 14
    assert copies(site) == ["files", "history"]
    with sqlite3.connect(site.db) as db:  # written since: going back restores no copy
        db.execute("INSERT INTO visits VALUES ('pane', 'c', 3)")
    assert "Went back" in site.back()
    assert site.head() == was == site.ref(gate.GOOD)
    now = site.rows()
    assert now[1] == 13
    assert now[0]["visits"] == rows[0]["visits"] + 1
    assert now[0]["pane_snoozes"] == 1
    assert "Went back" in site.told[0]
    with pytest.raises(gate.Stop, match="no other version"):
        site.back()


@pytest.mark.parametrize(("code", "says"), [
    (NOTES + DROP.replace("db.execute", f"{LOSE} and db.execute"),
     "user decides: the way back loses rows: visits 2 -> 1"),
    (NOTES + "UNDO[14] = lambda db: db.execute('DROP TABLE visits')\n",
     "user decides: the way back loses rows: visits 2 -> 0"),
    (NOTES + "UNDO[14] = lambda db: None\n", "after the one there is, the new version can't"),
    ("\nMIGRATIONS = (*MIGRATIONS[:12], lambda db: db.execute('CREATE TABLE labels (t)'))\n",
     "the history has no labels.t"),  # another change's version 13
    (f"\nMIGRATIONS = (*MIGRATIONS, lambda db: {LOSE})\n",
     "user decides: the new version loses rows: visits 2 -> 1"),
    ("\nraise RuntimeError('no')\n", "can't open any history: RuntimeError: no"),
])
def test_a_version_that_would_hurt_the_history_stops(site, code, says):
    site.commit({"openbus/history.py": HISTORY.read_text() + code})
    stopped(site, says)


def test_a_migration_that_leaves_integration_is_undone_by_the_move(site):
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    site.move()
    new = site.commit({"openbus/history.py": HISTORY.read_text(), "openbus/new.py": ""})
    site.move()
    assert site.head() == new == site.ref(gate.GOOD)
    assert (site.rows()[1], site.rows()[0]["visits"]) == (13, 2)


def test_what_a_leaving_migration_kept_goes_only_after_a_yes(site):
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    site.move()
    with sqlite3.connect(site.db) as db:
        db.execute("INSERT INTO notes VALUES (1)")
    new = site.commit({"openbus/history.py": HISTORY.read_text()})
    site.verbs = []
    stopped(site, "user decides: the new version loses rows: notes 1 -> 0")
    site.move(f"history@{new}")
    assert site.rows()[1] == 13


def test_a_migration_that_hangs_stops(site, monkeypatch):
    monkeypatch.setattr(gate, "MIGRATE_S", 1)
    site.commit({"openbus/history.py": HISTORY.read_text() + "\nimport time; time.sleep(99)\n"})
    stopped(site, "still running after 1 seconds")


def test_every_migration_from_snoozes_on_has_its_way_back(tmp_path):
    assert set(history.UNDO) == set(range(13, len(history.MIGRATIONS) + 1)), (
        "a new migration needs its way back in history.UNDO")
    db = tmp_path / "private/h.sqlite3"
    schema = []
    for version in (12, None, 12):
        history.History(db)
        if version:
            history.undo(db, version)
        with sqlite3.connect(db) as c:
            schema.append(c.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall())
    assert schema[0] == schema[2] != schema[1]


@pytest.mark.parametrize(("answer", "passes"), [
    ({"outside": "none"}, True),
    ({"outside": "yes"}, False),
    ({"outside": ""}, False),  # a review from before the row: the list has push.py
    ({"outside": "none", "at": "2000-01-01T00:00:00Z"}, False),  # of older commits
    ({"outside": "none", "actor": "passer-by"}, False),  # anyone can post a review
    (None, False),  # no export at all
])
def test_a_change_that_reaches_outside_waits_for_the_user(site, answer, passes):
    site.commit({"openbus/push.py": "1"}, pr=12)
    if answer:
        site.review(12, **answer)
    if passes:
        assert "works" in site.move()
        return
    stopped(site, "user decides")
    stopped(site, "user decides", "12@0123456789")  # a yes to other commits
    stopped(site, "user decides", "12@")
    assert "works" in site.move(f"12@{site.git('rev-parse', '--short=12', 'pr12')}")


def test_a_later_review_without_an_answer_takes_none_back(site):
    site.commit({"openbus/other.py": "1"}, pr=12)
    site.review(12, "yes", "2999-01-01T00:00:00Z")
    site.review(12, "none", "2999-01-02T00:00:00Z", actor="passer-by")
    site.review(12, "", "2999-01-03T00:00:00Z")
    stopped(site, "12@")


@pytest.mark.parametrize("end", [
    "tmux-rc,pr,12,reviewed,qs-review,2999-",
    'tmux-rc,pr,12,reviewed,qs-review,2999-01-01T00:00:00Z,"### Impact\n| Outside | none |\n'])
def test_an_export_cut_off_half_way_leaves_it_to_the_list(site, capsys, end):
    site.commit({"openbus/push.py": "1"}, pr=12)
    site.review(12, "none")
    with (site.tmp / "export/activity.csv").open("a") as f:
        f.write(end)
    stopped(site, "12@")
    assert "export can't be read" in capsys.readouterr().out


def test_an_export_without_the_reviewer_leaves_it_to_the_list(site):
    site.commit({"openbus/push.py": "1"}, pr=12)
    site.review(12, "none")
    export = site.tmp / "export/activity.csv"
    export.write_text(export.read_text().replace("actor", "who", 1))
    stopped(site, "12@")


def test_an_old_yes_stands_until_a_fresh_none(site):
    site.commit({"openbus/other.py": "1"}, pr=12)
    site.review(12, "yes", "2000-01-01T00:00:00Z")
    site.review(12, "none", "2000-01-02T00:00:00Z")
    stopped(site, "12@")
    site.review(12, "none")
    assert "works" in site.move()


@pytest.mark.parametrize("fails", ["early", "checkout", "undo"])
def test_a_switch_that_fails_leaves_the_version_and_its_history(site, monkeypatch, fails):
    (site.origin / "openbus/a.py").write_text("")
    site.commit({})
    site.move()
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    site.git("rm", "-q", "openbus/a.py")
    site.commit({})
    site.move()
    was, site.verbs = site.head(), []
    with sqlite3.connect(site.db) as db:
        db.execute("INSERT INTO notes VALUES (1)")
    blocker = site.root / "openbus/a.py"
    if fails == "early":
        blocker.write_text("untracked")
    elif fails == "checkout":
        stop = site.systemctl
        monkeypatch.setattr(gate, "systemctl", lambda verb: (
            verb == "stop" and blocker.write_text("untracked"), stop(verb))[1])
    else:
        run = gate.python
        monkeypatch.setattr(gate, "python", lambda tree, code, *args, **kw: "no" if (
            args[:1] == (site.db,) and code == gate.UNDO) else run(tree, code, *args, **kw))
    with pytest.raises(gate.Stop):
        site.back()
    assert (site.head(), site.rows()[0]["notes"], site.rows()[1]) == (was, 1, 14)
    assert ("stop" in site.verbs) == (fails != "early")


def test_a_change_by_hand_is_not_covered_by_a_reviewed_one_to_the_same_file(site):
    site.commit({"openbus/push.py": "1"}, pr=12)
    site.review(12, "none")
    site.commit({"openbus/push.py": "2"}, "By hand")
    stopped(site, "add: --allow other@")


def test_only_the_review_stops_a_change_outside_the_list(site):
    site.commit({"openbus/other.py": "1"}, pr=12)
    site.move()  # the review doesn't answer, and the list has no such file
    site.commit({"openbus/more.py": "1"}, pr=13)
    site.review(13, "yes")
    site.verbs = []
    stopped(site, "13@")


def test_a_pull_request_live_already_is_not_asked_about_again(site):
    site.commit({"openbus/push.py": "1"}, pr=12)
    site.move(f"12@{site.git('rev-parse', 'pr12')}")
    # It lands squashed, and integration is rebuilt from main with another one on top.
    site.git("update-ref", "refs/pull/12/head", "pr12")
    site.git("checkout", "-q", "main")
    site.commit({"openbus/push.py": "1"}, "Alerts (#12)")
    site.git("checkout", "-qB", "integration")
    site.commit({"openbus/other.py": "1"}, pr=13)
    assert "works" in site.move()


def test_main_s_news_is_judged_by_pull_request_and_an_unclaimed_change_by_the_list(
        site, capsys):
    site.git("checkout", "-q", "main")
    site.commit({"openbus/push.py": "1"}, "Alerts (#12)")
    site.git("update-ref", "refs/pull/12/head", "main")
    site.git("checkout", "-q", "integration")
    site.git("merge", "-q", "--no-ff", "-m", "Merge main (#12 landed)", "main")
    site.commit({'deploy/"unité"': "1"}, "By hand")
    site.review(12, "yes")
    stopped(site, "12@.* other@")
    assert "#12 reaches outside: Sends a new alert." in capsys.readouterr().out


def test_each_pull_request_of_a_batch_is_judged(site):
    """Integration put together elsewhere and merged whole, under one subject for them all."""
    base = site.git("rev-parse", "HEAD")
    site.git("checkout", "-qb", "batch")
    site.git("branch", "-qf", "integration", "batch")
    site.commit({"openbus/a.py": "1"}, pr=12)
    site.commit({"openbus/b.py": "1"}, pr=13)
    site.git("branch", "-qf", "batch", "integration")
    site.git("reset", "-q", "--hard", base)
    site.commit({"openbus/c.py": "1"}, pr=14)
    site.git("merge", "-q", "--no-ff", "-m", "Merge the batch (#12, #13) beside #14", "batch")
    live = gate.Live(site.root)
    site.git("fetch", "-q", at=site.root)
    prs, other = live.brings("refs/remotes/origin/integration")
    assert {n: files for (n, _), files in prs.items()} == {
        12: {"openbus/a.py"}, 13: {"openbus/b.py"}, 14: {"openbus/c.py"}}
    assert other == set()
    site.review(12, "none")
    site.review(13, "yes")
    stopped(site, "add: --allow 13@[0-9a-f]+$")


def test_one_merge_of_several_asks_for_each_it_names(site):
    heads = {}
    for n in (12, 13, 14):
        site.git("checkout", "-qb", f"pr{n}", "main")
        heads[n] = site.commit({f"openbus/{n}.py": "1"})
        site.git("update-ref", f"refs/pull/{n}/head", f"pr{n}")
    site.git("checkout", "-qb", "rewritten", "main")
    site.commit({"openbus/13.py": "2"})
    site.git("update-ref", "refs/pull/13/head", "rewritten")
    site.git("checkout", "-q", "integration")
    site.git("commit", "-q", "--allow-empty", "-m", "Rebuilt")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 and #13, before #14", "pr12", "pr13")
    site.git("fetch", "-q", at=site.root)
    merge, whole = site.git("rev-parse", "HEAD"), {"openbus/12.py", "openbus/13.py"}
    assert gate.Live(site.root).brings("refs/remotes/origin/integration") == ({
        (12, heads[12]): {"openbus/12.py"},  # merged as it is now
        (13, merge): whole, (14, merge): whole}, set())  # rewritten since, or only mentioned


@pytest.mark.parametrize("under", ["Under both", "Under both (#14)"])
def test_a_rewritten_pull_request_keeps_its_warning_beside_one_they_share(site, under):
    site.git("checkout", "-qb", "pr14", "main")
    site.commit({"openbus/14.py": "1"}, under)
    for n in (12, 13):
        site.git("checkout", "-qb", f"pr{n}", "pr14")
        site.commit({f"openbus/{n}.py": "1"})
    for n in (12, 14):
        site.git("update-ref", f"refs/pull/{n}/head", f"pr{n}")
    site.git("checkout", "-qb", "rewritten", "main")
    site.commit({"openbus/13.py": "2"})
    site.git("update-ref", "refs/pull/13/head", "rewritten")
    site.git("checkout", "-q", "integration")
    site.git("commit", "-q", "--allow-empty", "-m", "Rebuilt")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 and #13, on #14", "pr12", "pr13")
    site.review(13, "yes")
    stopped(site, f"add: --allow 13@{site.git('rev-parse', 'HEAD')[:12]}$")


def test_a_rewrite_beside_its_first_version_in_one_batch_is_asked_about(site):
    site.git("checkout", "-qb", "pr12", "main")
    old = site.commit({"openbus/12.py": "1"})
    site.git("checkout", "-qb", "batch", "main")
    site.git("commit", "-q", "--allow-empty", "-m", "Batch")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12", "pr12")
    site.git("checkout", "-qb", "rewritten", "main")
    new = site.commit({"openbus/new.py": "1"})
    site.git("checkout", "-q", "integration")
    site.git("commit", "-q", "--allow-empty", "-m", "Rebuilt")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 both ways", "batch", "rewritten")
    site.git("fetch", "-q", at=site.root)
    site.git("checkout", "-q", "pr12")
    ahead, whole = site.commit({"openbus/12.py": "2"}), {site.git("rev-parse", "integration")}
    for now, asked in (new, {old, new}), (site.git("rev-parse", "main"), whole), (ahead, whole):
        site.git("update-ref", "refs/pull/12/head", now)
        prs, _ = gate.Live(site.root).brings("refs/remotes/origin/integration")
        assert {head for _, head in prs} == asked


def test_commits_without_an_owner_are_what_makes_a_merge_ask_again(site):
    site.git("checkout", "-qb", "pr12", "main")
    old = site.commit({"openbus/12.py": "1"})
    site.git("checkout", "-qb", "batch", "main")
    site.git("commit", "-q", "--allow-empty", "-m", "Batch (#11)")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12", "pr12")
    site.git("checkout", "-q", "pr12")
    site.commit({"openbus/12.py": "2"})
    site.git("update-ref", "refs/pull/12/head", "pr12")  # pushed to since
    site.git("checkout", "-qb", "pr13", "main")
    other = site.commit({"openbus/13.py": "1"})
    site.git("update-ref", "refs/pull/13/head", "pr13")
    site.git("checkout", "-q", "integration")
    site.git("commit", "-q", "--allow-empty", "-m", "Rebuilt")
    site.git("branch", "before")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 and #13, before #14", "batch", "pr13")

    def heads():
        site.git("fetch", "-q", at=site.root)
        return set(gate.Live(site.root).brings("refs/remotes/origin/integration")[0])
    assert heads() == {(12, old), (13, other)}  # all owned, so 14 was only mentioned
    # A rewrite of 12 on top of a squash that has a name: its own commit has no owner.
    site.git("checkout", "-qb", "stacked", "main")
    site.commit({"openbus/a.py": "1"}, "Under it (#13)")
    site.commit({"openbus/new.py": "1"})
    site.git("checkout", "-qB", "integration", "before")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 both ways", "batch", "stacked")
    assert (12, site.git("rev-parse", "HEAD")) in heads()


def test_a_batch_of_squashed_changes_is_judged_one_by_one(site):
    site.git("checkout", "-qb", "batch")
    site.commit({"openbus/a.py": "1"}, "First (#12)")
    site.commit({"openbus/b.py": "1"}, "Second (#13)")
    site.git("checkout", "-q", "integration")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 and #13 into integration", "batch")
    site.review(12, "yes")
    stopped(site, f"add: --allow 12@{site.git('rev-parse', 'batch~1')[:12]}$")


def test_a_pull_request_made_of_others_is_judged_beside_them(site):
    site.git("checkout", "-qb", "pr13", "main")
    site.commit({"openbus/a.py": "1"}, "First (#12)")
    site.commit({"openbus/b.py": "1"}, "Second (#14)")
    site.git("update-ref", "refs/pull/13/head", "pr13")
    site.git("checkout", "-q", "integration")
    site.git("commit", "-q", "--allow-empty", "-m", "Rebuilt")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #13 with #12 and #14", "pr13")
    site.git("fetch", "-q", at=site.root)
    prs, _ = gate.Live(site.root).brings("refs/remotes/origin/integration")
    assert {n for n, _ in prs} == {12, 13, 14}
    merged = site.git("rev-parse", "pr13")
    site.git("checkout", "-q", "pr13")
    site.git("update-ref", "refs/pull/13/head", site.commit({"openbus/a.py": "2"}))  # since
    prs, _ = gate.Live(site.root).brings("refs/remotes/origin/integration")
    assert (13, merged) in prs


def test_a_rewrite_taken_after_its_first_version_needs_its_own_yes(site):
    site.commit({"openbus/12.py": "1"}, pr=12)
    for n, branch in ((12, "second"), (13, "pr13"), (12, "third")):  # third: after the merge
        site.git("checkout", "-qb", branch, "main")
        site.commit({f"openbus/{branch}.py": "1"})
        site.git("update-ref", f"refs/pull/{n}/head", branch)
    site.git("checkout", "-q", "integration")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #12 and #13", "second", "pr13")
    site.git("fetch", "-q", at=site.root)
    prs, _ = gate.Live(site.root).brings("refs/remotes/origin/integration")
    merge = site.git("rev-parse", "HEAD")  # it holds both versions, so one yes covers both
    assert set(prs) == {(12, merge), (13, site.git("rev-parse", "pr13"))}
    assert prs[12, merge] == {"openbus/12.py", "openbus/second.py", "openbus/pr13.py"}


def test_each_head_of_a_rewritten_pull_request_needs_its_yes(site):
    site.commit({"openbus/push.py": "1"}, pr=12)
    old = site.git("rev-parse", "pr12")
    site.git("branch", "-qD", "pr12")
    site.git("checkout", "-q", "main")
    site.git("checkout", "-qb", "pr12")
    site.commit({"openbus/push.py": "2"})
    site.git("checkout", "-q", "integration")
    site.git("merge", "-q", "--no-ff", "-X", "theirs", "-m", "Merge #12 again", "pr12")
    new = site.git("rev-parse", "pr12")
    stopped(site, f"add: --allow 12@{new[:12]}$", f"12@{old}")
    stopped(site, f"add: --allow 12@{old[:12]}$", f"12@{new}")


def test_a_pull_request_stacked_on_another_is_judged_by_its_own_review(site):
    site.git("checkout", "-qb", "pr20")
    site.commit({"openbus/push.py": "1"}, "Its own")
    site.git("branch", "-qf", "integration", "pr20~1")
    site.git("checkout", "-qb", "under", "pr20~1")
    site.commit({"openbus/b.py": "1"}, "The one under it")
    site.git("checkout", "-q", "pr20")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #19 in", "under")
    site.git("checkout", "-q", "integration")
    site.git("merge", "-q", "--no-ff", "-m", "Merge #20 into integration", "pr20")
    site.review(20, "none")
    assert "works" in site.move()


def test_a_version_that_does_not_work_goes_back_once(site):
    was, rows = site.head(), site.rows()
    site.commit({"BROKEN": "", "openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    with pytest.raises(gate.Stop, match=r"Went back to .* works"):
        site.move()
    assert site.head() == was == site.ref(gate.GOOD)
    assert (site.rows()[1], site.rows()[0]["visits"]) == (13, rows[0]["visits"])
    assert site.verbs.count("start") == 2
    assert "doesn't answer" in site.told[0]
    assert len(site.told) == 1


def test_a_good_version_that_fails_too_is_reported_not_retried(site, monkeypatch):
    site.commit({"openbus/new.py": ""})
    monkeypatch.setattr(gate.Live, "works", lambda *_: "the app doesn't answer")
    with pytest.raises(gate.Stop, match="doesn't work either"):
        site.move()
    assert site.verbs.count("start") == 2


def test_live_stays_put_when_nothing_could_be_gone_back_to(site):
    site.commit({"openbus/new.py": ""})
    site.up = False
    stopped(site, "no way back: the app doesn't answer")


def test_nothing_changes_under_an_app_that_would_not_stop(site):
    site.commit({"openbus/new.py": ""})
    before = site.head()
    site.move()
    was = site.head()
    site.commit({"openbus/newer.py": ""})
    site.refuses = "stop"
    with pytest.raises(gate.Stop, match="didn't stop"):
        site.move()
    assert site.head() == was == gate.Live(site.root).last_good()  # not the one before it
    site.refuses = ""
    site.back()
    assert (site.head(), gate.Live(site.root).last_good()) == (was, before)


def test_a_step_back_that_did_not_start_can_be_tried_again(site, monkeypatch):
    was = site.head()
    site.commit({"openbus/new.py": ""})
    site.move()
    monkeypatch.setattr(gate, "systemctl", lambda verb: int(verb == "start"))
    with pytest.raises(gate.Stop, match="doesn't work either"):
        site.back()
    assert "systemd didn't start" in site.told[0]
    monkeypatch.setattr(gate, "systemctl", site.systemctl)
    assert "works" in site.back()
    assert site.head() == was


@pytest.mark.parametrize("answer", [
    '{"panes": null}', '{"panes": {}}', "[]", '{"panes": [{"pane_id": null}]}', "nonsense"])
def test_an_answer_that_makes_no_sense_is_no_answer(monkeypatch, tmp_path, answer):
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda *_, **__: io.StringIO(answer))
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert gate.Live(tmp_path).state() is None
    cut = io.StringIO(answer)
    cut.read = lambda: (_ for _ in ()).throw(http.client.IncompleteRead(b""))
    monkeypatch.setattr(gate.urllib.request, "urlopen", lambda *_, **__: cut)
    assert gate.Live(tmp_path).state() is None


def test_some_sessions_may_stay_unread_after_a_restart_but_not_all(site):
    live, since = gate.Live(site.root), time.time() - 60
    assert live.broken({"%1", "%2"}, since) == ""
    site.unread = {"%1"}
    assert live.broken({"%1", "%2"}, since) == ""
    assert live.broken(set(), since) == ""
    assert "none of the 1 sessions" in live.broken({"%1"}, since)
    assert live.broken({"%9"}, since) == ""  # closed since
    site.panes = []
    assert "none of the 1 sessions" in live.broken({"%9"}, since)
    assert "history" in live.broken(set(), time.time() + 60)


def test_an_open_chat_holds_a_move_and_a_step_back(site):
    was, new = site.head(), site.commit({"openbus/new.py": ""})
    site.open = 1
    stopped(site, "voice or chat session is open")
    site.open = None  # a version from before it could say
    stopped(site, "can't say")
    site.open = 0
    site.move()
    site.open = 1
    with pytest.raises(gate.Stop, match="voice or chat"):
        site.back()
    assert site.head() == new
    site.up = False  # no answer at all: there is no chat to cut off
    site.back()
    assert site.head() == was


def test_a_move_cut_off_half_way_is_finished_by_the_next(site):
    """It stopped after the checkout: the daemon still runs the version before."""
    was = site.head()
    site.commit({"openbus/a.py": ""})
    site.move()
    good, new = site.head(), site.commit({"openbus/b.py": ""})
    site.git("fetch", "-q", at=site.root)
    site.git("update-ref", gate.MOVING, new, at=site.root)
    site.git("checkout", "-q", "--detach", new, at=site.root)
    site.verbs = []
    assert json.loads(gate.Live(site.root).status() or "{}") == {}  # another checkout's daemon
    assert gate.Live(site.root).last_good() == good != was
    assert "works" in site.move()
    assert "start" in site.verbs
    assert (site.ref(gate.GOOD), site.ref(gate.PREVIOUS)) == (new, good)
    assert not site.ref(gate.MOVING)


def test_the_marks_change_together_or_not_at_all(site):
    live, was, new = gate.Live(site.root), site.head(), site.commit({"openbus/a.py": ""})
    site.move()
    site.git("update-ref", gate.MOVING, new, at=site.root)
    (lock := site.root / ".git" / f"{gate.MOVING}.lock").touch()
    with pytest.raises(gate.Stop):
        live.mark(was)
    assert (site.ref(gate.GOOD), site.ref(gate.PREVIOUS)) == (new, was)
    assert live.last_good() == was  # nor is the way back lost if only the last is missing
    lock.unlink()
    live.mark(was)
    assert (site.ref(gate.GOOD), site.ref(gate.PREVIOUS), site.ref(gate.MOVING)) == (was, new, "")


def test_a_step_back_cut_off_half_way_is_finished_not_repeated(site, monkeypatch):
    site.commit({"openbus/a.py": ""})
    site.move()
    good = site.head()
    site.commit({"openbus/b.py": ""})
    site.move()
    monkeypatch.setattr(gate, "systemctl", lambda verb: 1 / 0 if verb == "start" else None)
    with pytest.raises(ZeroDivisionError):
        site.back()
    monkeypatch.setattr(gate, "systemctl", site.systemctl)
    site.verbs = []
    assert "works" in site.back()
    assert site.head() == good == site.ref(gate.GOOD)
    assert "start" in site.verbs


@pytest.mark.parametrize("retry", ["back", "move"])
def test_a_step_back_cut_off_before_the_history_s_way_back_still_runs_it(
        site, monkeypatch, retry):
    was = site.head()
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    site.move()
    run = gate.python
    monkeypatch.setattr(gate, "systemctl", lambda verb: 1 / 0 if verb == "start" else 0)
    monkeypatch.setattr(gate, "python", lambda tree, code, *args, **kw: 1 / 0 if (
        args[:1] == (site.db,) and code == gate.UNDO) else run(tree, code, *args, **kw))
    with pytest.raises(ZeroDivisionError):
        site.back()
    assert (site.head(), site.rows()[1]) == (was, 14)  # old code, new format, nothing running
    monkeypatch.setattr(gate, "python", run)
    if retry == "move":  # integration has gone on, and the first try at it fails as well
        new = site.commit({"openbus/history.py": HISTORY.read_text(), "openbus/c.py": ""})
        monkeypatch.setattr(gate, "systemctl", lambda verb: int(verb == "stop"))
        with pytest.raises(gate.Stop):
            site.move()
    monkeypatch.setattr(gate, "systemctl", site.systemctl)
    assert "works" in (site.move() if retry == "move" else site.back())
    assert (site.head(), site.rows()[1]) == (new if retry == "move" else was, 13)


def test_a_downgrade_cut_off_half_way_is_finished_by_the_same_move(site):
    site.commit({"openbus/history.py": HISTORY.read_text() + NOTES + DROP})
    site.move()
    newer, new = site.head(), site.commit({"openbus/history.py": HISTORY.read_text()})
    site.git("fetch", "-q", at=site.root)
    site.git("update-ref", gate.LEFT, newer, at=site.root)
    site.git("update-ref", gate.MOVING, new, at=site.root)
    site.git("checkout", "-q", "--detach", new, at=site.root)
    assert "works" in site.move()
    assert (site.head(), site.rows()[1]) == (new, 13)


def test_only_integration_or_a_good_version_is_ever_checked_out(site):
    was = site.commit({"openbus/a.py": ""})
    site.commit({"openbus/b.py": ""})
    with pytest.raises(gate.Stop, match="is not what origin/integration is now"), \
            gate.tempfile.TemporaryDirectory() as tmp:
        gate.Live(site.root).move(was, [], Path(tmp))
    with pytest.raises(gate.Stop, match="the last good version is"):
        site.move()
        site.back(to=was)
    with pytest.raises(gate.Stop, match="neither"):
        gate.Live(site.root).switch(was, None, site.root, 0)
    site.commit({"openbus/c.py": ""})
    site.verbs = []
    (site.root / "web/app.js").write_text("by hand")
    stopped(site, "edited by hand")
    site.git("checkout", "web/app.js", at=site.root)
    next(site.root.glob(".venv/lib/*/*/*.pth")).write_text("/elsewhere\n")
    stopped(site, "doesn't run the code")


def test_no_room_for_a_copy_stops_before_live_moves(site, monkeypatch):
    site.commit({"openbus/new.py": ""})
    monkeypatch.setattr(gate.shutil, "disk_usage", lambda _: shutil._ntuple_diskusage(9, 9, 0))
    stopped(site, "no room")


def test_old_copies_go(site, monkeypatch):
    for n in range(12):
        monkeypatch.setattr(gate.time, "strftime", lambda _, n=n: f"{n:02}")
        gate.Live(site.root).keep(history=True)
    home = site.db.parent / "live-gate"
    assert sorted(p.name for p in home.glob("history-*")) == ["history-10.sqlite3",
                                                              "history-11.sqlite3"]
    assert len(list(home.glob("files-*"))) == gate.KEEP_FILES


def test_two_moves_cannot_overlap(site):
    with (site.root / ".git/live-gate.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        r = subprocess.run([sys.executable, "-m", "scripts.live_gate", "back"], check=False,
                           capture_output=True, text=True, env={
                               **os.environ, gate.IN_UNIT: "1", "TMUXRC_LIVE_ROOT": str(site.root)})
    assert (r.returncode, "another move" in r.stderr) == (1, True)


def test_the_button_names_the_version_it_was_drawn_for(monkeypatch):
    from starlette.testclient import TestClient

    ran = []
    monkeypatch.setattr(server, "live_version", lambda: {"good": {"sha": "abc", "at": 1}})
    popen, answer = subprocess.Popen, "print('Going back.')"

    def run(args, **kw):
        if args[:3] != server._GATE:
            return popen(args, **kw)
        ran.append(args[3:])
        return popen([sys.executable, "-c", answer], **kw)
    monkeypatch.setattr(server.subprocess, "Popen", run)
    client = TestClient(server.app)
    assert client.post("/api/live-version/back", json={"to": "old"}).status_code == 409
    assert client.post("/api/live-version/back", json={"to": "abc"},
                       headers={"Origin": "https://example.com"}).status_code == 403
    assert ran == []
    assert client.post("/api/live-version/back", json={"to": "abc"}).json() == {"ok": True}
    assert ran == [["back", "--to", "abc"]]
    answer = "import sys; sys.exit('STOP: another move is running.')"
    r = client.post("/api/live-version/back", json={"to": "abc"})
    assert (r.status_code, r.json()["detail"]) == (409, "STOP: another move is running.")


def test_the_app_counts_the_chats_a_restart_would_cut_off(monkeypatch):
    from starlette.testclient import TestClient

    seen = []

    async def session(*_, **__):
        seen.append(len(live.open_now))
        raise RuntimeError

    monkeypatch.setenv("TMUXRC_LIVE_MODE", "1")
    monkeypatch.setattr(live, "pick", lambda *_, **__: live_providers.LiveModel(
        "Demo", "demo", "anthropic"))
    monkeypatch.setattr(live, "_connect", session)
    monkeypatch.setattr(server.app.state, "watcher", None, raising=False)
    with TestClient(server.app).websocket_connect("/api/live-mode?mode=text") as ws:
        ws.receive_json()
    assert (seen, live.open_now) == ([1], set())
