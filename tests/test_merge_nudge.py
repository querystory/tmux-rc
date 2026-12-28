"""The merge nudge (openbus/merge_nudge.py): one ask for the Ready batch, told again only when
it grows, never on a restart; a Not yet takes a PR out until the user releases it, a Later until
its head moves or its time comes."""
import threading

import pytest

from openbus import merge_nudge
from openbus.merge_nudge import Nudge

H = 3600


@pytest.fixture(autouse=True)
def _twelve_hours(monkeypatch):
    monkeypatch.setattr(merge_nudge, "HOURS", 12)
    monkeypatch.setattr(merge_nudge, "CAP", 10)  # whatever this shell sets


def _pr(n, since=0, group="ready", head="a", state="ready"):
    return {"repo": "Example-Org/shop", "number": n, "title": f"Change {n}", "group": group,
            "since": since, "head": head, "state": state, "url": f"u/{n}", "pane": f"%{n}"}


def _nudge(tmp_path, now):
    sent = []
    return Nudge(tmp_path / "n.json", lambda m: sent.append(m) or True, lambda: None,
                 lambda: now[0]), sent


def _look(nudge, *prs, complete=True, read_at=None):
    nudge.check(nudge.annotate({"prs": [dict(p) for p in prs], "complete": complete,
                                "failed": "", "read_at": read_at}))


def test_tells_once_per_batch_and_not_after_a_restart(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    _look(nudge, _pr(1), _pr(2, since=19 * H), _pr(3, group="more"), complete=False)
    assert sent == []  # half read: nothing
    _look(nudge, _pr(1), _pr(2, since=19 * H), _pr(3, group="more"), _pr(4, state="merging"))
    assert [m["title"] for m in sent] == ["1 PR is ready: merge or say why not"]
    assert sent[0]["url"] == "/m#view=prs" and nudge.shown["titles"] == ["#1 Change 1"]
    assert nudge.shown["url"] == "u/1"  # the item's tap opens its Not yet
    _look(nudge, _pr(1), _pr(2, since=19 * H))
    again, sent2 = _nudge(tmp_path, now)  # a restart
    _look(again, _pr(1), _pr(2, since=19 * H))
    assert len(sent) == 1 and sent2 == [] and again.shown == nudge.shown
    now[0] = 40 * H  # the batch grew
    _look(again, _pr(1), _pr(2, since=19 * H))
    assert [m["title"] for m in sent2] == ["2 PRs are ready: merge or say why not"]
    _look(again, _pr(1))  # one merged: smaller, no news
    assert len(sent2) == 1


def test_a_not_yet_stands_until_released_and_a_later_until_its_time_or_a_push(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    nudge.hold("example-org/shop", 1, "a", "Waits on another team", None)
    nudge.hold("example-org/shop", 2, "a", "", 25 * H)
    _look(nudge, _pr(1), _pr(2))
    assert sent == [] and nudge.shown is None
    _look(nudge, _pr(1, head="b"), _pr(2))  # pushed since: the Not yet stands
    assert nudge.shown is None
    report = nudge.annotate({"prs": [_pr(1, head="b")], "complete": True})
    assert report["prs"][0]["held"]["reason"] == "Waits on another team"
    nudge.hold("example-org/shop", 1, "b", "", None)  # released: back, and that is news
    assert nudge.annotate({"prs": [_pr(1, head="b")]})["prs"][0]["held"] is None
    _look(nudge, _pr(1, head="b"), _pr(2))
    assert sent[-1]["body"] == "#1 Change 1"
    nudge.hold("example-org/shop", 2, "a", "", 25 * H)  # a Later, then a push: it is gone
    _look(nudge, _pr(1, head="b"), _pr(2, head="c"))
    assert nudge.shown["titles"] == ["#1 Change 1", "#2 Change 2"]
    nudge.hold("example-org/shop", 2, "c", "", 25 * H)
    now[0] = 26 * H  # the Later's time came: it rejoins, and that is news
    _look(nudge, _pr(1, head="b"), _pr(2))
    assert sent[-1]["body"] == "#1 Change 1\n#2 Change 2"
    nudge.hold("example-org/shop", 2, "a", "", 26 * H + 60)  # a short Later, between two looks
    now[0] = 27 * H
    _look(nudge, _pr(1, head="b"), _pr(2))
    assert len(sent) == 4  # back: news again
    nudge.hold("example-org/shop", 1, "b", "no", None)  # Not yet, then Later: the Later stands
    nudge.hold("example-org/shop", 1, "b", "", 28 * H)
    now[0] = 29 * H
    assert nudge.annotate({"prs": [_pr(1, head="b")]})["prs"][0]["held"] is None


def test_a_hold_made_during_a_check_waits_for_it_and_counts(tmp_path):
    now, sent, tried, blocked = [20 * H], [], threading.Event(), []

    class Spy:  # the store lock, saying when the phone's hold reaches it
        def __init__(self, lock):
            self.lock = lock

        def __enter__(self):
            if threading.current_thread() is not threading.main_thread():
                tried.set()
            return self.lock.__enter__()

        def __exit__(self, *exc):
            return self.lock.__exit__(*exc)

    nudge = Nudge(tmp_path / "n.json", lambda m: sent.append(m) or True, lambda: None,
                  lambda: now[0])
    read = nudge.annotate

    def annotate(report, now=None):  # the check has read the holds: a hold now must wait
        report = read(report, now)
        if not blocked:
            t = threading.Thread(target=nudge.hold, args=("example-org/shop", 1, "a", "", 21 * H))
            t.start()
            assert tried.wait(5)
            t.join(0.2)
            blocked.append(t)
            assert t.is_alive()  # at the lock, waiting
        return report

    nudge._lock, nudge.annotate = Spy(nudge._lock), annotate
    nudge.check({"prs": [_pr(1)], "complete": True, "failed": "", "read_at": None})
    blocked[0].join()
    assert len(sent) == 1
    now[0] = 22 * H  # the Later is over: news again
    nudge.check({"prs": [_pr(1)], "complete": True, "failed": "", "read_at": None})
    assert len(sent) == 2


def test_a_hold_drops_its_pr_from_the_needs_you_item_at_once(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    _look(nudge, _pr(1), _pr(2), _pr(3, since=19 * H))
    now[0] = 40 * H  # 3 is due now, but only a check may say so, and push it
    nudge.hold("example-org/shop", 1, "a", "Split it first", None)
    assert nudge.shown["titles"] == ["#2 Change 2"] and len(sent) == 1


def test_a_later_already_over_changes_nothing(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    _look(nudge, _pr(1))
    saved = (tmp_path / "n.json").read_text()
    with pytest.raises(ValueError, match="passed"):
        nudge.hold("example-org/shop", 1, "a", "", 20 * H)
    assert nudge.shown["titles"] == ["#1 Change 1"]
    assert (tmp_path / "n.json").read_text() == saved
    _look(nudge, _pr(1))
    assert len(sent) == 1


def test_a_later_on_a_new_pr_is_due_at_the_time_chosen(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    nudge.hold("example-org/shop", 1, "a", "", 23 * H)
    _look(nudge, _pr(1, since=19 * H))
    assert sent == []
    now[0] = 23 * H  # four hours old, not twelve
    _look(nudge, _pr(1, since=19 * H), _pr(2, since=19 * H))
    assert [m["body"] for m in sent] == ["#1 Change 1"]


def test_the_record_drops_only_superseded_holds(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_nudge, "KEEP", 2)
    nudge, _ = _nudge(tmp_path, [20 * H])
    for n in (1, 2, 3, 4):
        nudge.hold("example-org/shop", n, "a", f"no {n}", None)
    for i in range(5):
        nudge.hold("example-org/shop", 2, "a", f"again {i}", None)
    prs = nudge.annotate({"prs": [_pr(n) for n in (1, 2, 3, 4)]})["prs"]
    assert [p["held"]["reason"] for p in prs] == ["no 1", "again 4", "no 3", "no 4"]
    holds = merge_nudge.load(nudge.store, {})["holds"]
    assert [h["reason"] for h in holds] == ["no 1", "no 3", "no 4", "again 2", "again 3", "again 4"]


def test_a_later_in_more_is_told_when_over_and_only_then(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    nudge.hold("example-org/shop", 1, "a", "", 23 * H)
    _look(nudge, _pr(1, group="more"), _pr(2, group="more"))
    assert sent == []
    now[0] = 23 * H
    _look(nudge, _pr(1, group="more"), _pr(2, group="more"))
    assert [m["body"] for m in sent] == ["#1 Change 1"]


def test_over_the_cap_new_work_waits_and_the_agents_file_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_nudge, "CAP", 1)
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    cap = tmp_path / "work-cap.json"
    nudge.hold("example-org/shop", 9, "a", "no", None)  # before any look: no file yet
    _look(nudge, _pr(1), _pr(2), complete=False)
    assert not cap.exists()  # half read: no count, so no cap
    _look(nudge, _pr(1))
    assert sent[-1]["title"] == "1 PR is ready: merge or say why not"
    _look(nudge, _pr(1), _pr(4, since=19 * H))  # Ready an hour: not named yet, but counted
    assert nudge.shown["title"] == "1 PR is ready: merge or say why not; new work waits"
    assert merge_nudge.load(cap, {})["ready"] == 2 and len(sent) == 1
    _look(nudge, _pr(1), _pr(2))
    assert sent[-1]["title"] == "2 PRs are ready: merge or say why not; new work waits"
    assert merge_nudge.load(cap, {}) == {"ready": 2, "cap": 1, "at": 20 * H, "prs": [
        {"pr": "example-org/shop#1", "url": "u/1", "pane": "%1"},
        {"pr": "example-org/shop#2", "url": "u/2", "pane": "%2"}]}
    _look(nudge, _pr(1), _pr(2), read_at=19 * H)  # same batch: no push; the file dates the list
    assert len(sent) == 2 and merge_nudge.load(cap, {})["at"] == 19 * H
    assert "waits" not in nudge.shown["title"]  # an hour old: no cap, for the phone either
    nudge.hold("example-org/shop", 2, "a", "no", None)  # held: out of the count at once, no fresher
    assert merge_nudge.load(cap, {})["ready"] == 1 and merge_nudge.load(cap, {})["at"] == 19 * H
    _look(nudge, _pr(1), _pr(3))
    assert nudge.shown["title"].endswith("new work waits")
    now[0] = 21 * H + 1  # an hour on, with only failed reads since: the word goes
    nudge.check({"prs": [], "complete": True, "failed": "unreadable", "read_at": None})
    assert "waits" not in nudge.shown["title"]
    assert nudge.shown["titles"] == ["#1 Change 1", "#3 Change 3"]
    again, _ = _nudge(tmp_path, now)  # a restart, and a hold before its first look
    again.hold("example-org/shop", 1, "a", "no", None)
    assert merge_nudge.load(cap, {})["ready"] == 2  # the last run's file stands
    _look(again, _pr(3), read_at=0)  # a look at an epoch-dated export replaces it
    assert merge_nudge.load(cap, {})["at"] == 0


def test_the_cap_counts_only_what_the_user_can_merge_and_shows_with_none_overdue(
        tmp_path, monkeypatch):
    monkeypatch.setattr(merge_nudge, "CAP", 1)
    nudge, sent = _nudge(tmp_path, [20 * H])
    nudge.hold("example-org/shop", 3, "a", "no", None)
    new = {"since": 19 * H}
    _look(nudge, _pr(1, **new), _pr(3, **new), _pr(4, group="more", **new),
          _pr(5, state="merging", **new))
    assert [p["pr"] for p in merge_nudge.load(tmp_path / "work-cap.json", {})["prs"]] == [
        "example-org/shop#1"]  # not the held, the folded or the merging one
    assert nudge.shown is None
    _look(nudge, _pr(1, **new), _pr(2, **new), _pr(3, **new))
    assert nudge.shown == {"title": "2 PRs are ready: new work waits", "url": "u/1",
                           "titles": ["#1 Change 1", "#2 Change 2"]}
    assert not sent  # none is overdue: no push
    nudge.hold("example-org/shop", 2, "a", "no", None)
    assert nudge.shown is None  # back under the cap


def test_the_latest_hold_decides_whatever_head_it_was_made_on(tmp_path):
    nudge, sent = _nudge(tmp_path, [20 * H])
    held = lambda head: nudge.annotate({"prs": [_pr(1, head=head)]})["prs"][0]["held"]  # noqa: E731
    nudge.hold("example-org/shop", 1, "a", "Waits on another team", None)
    _look(nudge, _pr(1, head="b", since=19 * H))
    assert sent == []
    nudge.hold("example-org/shop", 1, "a", "", None)  # released from a page still showing a
    assert held("b") is None and held("c") is None  # a push since does not revive the Not yet
    _look(nudge, _pr(1, head="b", since=19 * H))
    assert sent == [] and nudge.shown is None  # back under the usual twelve hours
    _look(nudge, _pr(1, head="b"))
    assert sent[-1]["body"] == "#1 Change 1"
    nudge.hold("example-org/shop", 1, "c", "Again", None)
    nudge.hold("example-org/shop", 1, "c", "", 30 * H)  # a Later over the Not yet, then a push
    assert held("c")["kind"] == "later" and held("d") is None
    # A held one names no head, so a daemon from before releases ignores it, and a held one it
    # saved still ends on a push; to it a release, saved on every head a hold names, is a Later
    # already over on each.
    holds = merge_nudge.load(nudge.store, {})["holds"]
    assert {h["kind"]: h["head"] for h in holds} == {"held": None, "released": "a", "later": "c"}
    assert [h["until"] == h["at"] for h in holds if h["kind"] == "released"] == [True]
    merge_nudge.save(nudge.store, {"holds": [{"pr": "example-org/shop#1", "head": "a",
                                              "reason": "no", "at": 0, "until": None,
                                              "kind": "held"}]})
    assert held("a")["reason"] == "no" and held("b") is None
    nudge.hold("example-org/shop", 1, "y", "", 30 * H)  # and a Later on y, from another page
    nudge.hold("example-org/shop", 1, "z", "", None)  # released from a page showing z
    nudge.hold("example-org/shop", 1, "z", "", None)  # again: nothing stands to mark
    holds = merge_nudge.load(nudge.store, {})["holds"]
    assert [h["head"] for h in holds if h["kind"] == "released"][-4:] == ["a", "y", "z", "z"]
    assert held("a") is None and held("z") is None

    def before(head):  # a daemon from before releases: the head's latest hold, if it stands
        h = next((h for h in reversed(holds) if h["head"] == head), None)
        return h if h and (h["until"] or 20 * H + 1) > 20 * H else None
    assert [before(head) for head in "ayz"] == [None, None, None]


def test_a_hold_recounts_the_last_list_at_once(tmp_path, monkeypatch):
    monkeypatch.setattr(merge_nudge, "CAP", 0)
    nudge, sent = _nudge(tmp_path, [20 * H])
    count = lambda: merge_nudge.load(tmp_path / "work-cap.json", {})["ready"]  # noqa: E731
    _look(nudge, _pr(1, head="b"), _pr(2))
    nudge.hold("example-org/shop", 1, "a", "", 25 * H)  # a Later from a page still showing a
    assert count() == 2
    _look(nudge, _pr(1, head="b"), _pr(2))
    assert len(sent) == 1  # b was told, and stays told
    nudge.hold("example-org/shop", 1, "a", "Waits on another team", None)  # a Not yet: any head
    assert count() == 1
    nudge.hold("example-org/shop", 1, "a", "", 25 * H)  # a Later on a replaces it: b counts again
    assert count() == 2
