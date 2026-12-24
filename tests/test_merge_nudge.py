"""The merge nudge (openbus/merge_nudge.py): one ask for the Ready batch, told again only when
it grows, never on a restart; a hold takes a PR out until its head moves or its time comes."""
from openbus.merge_nudge import Nudge

H = 3600


def _pr(n, since=0, group="ready", head="a"):
    return {"repo": "Example-Org/shop", "number": n, "title": f"Change {n}", "group": group,
            "since": since, "head": head}


def _nudge(tmp_path, now):
    sent = []
    return Nudge(tmp_path / "n.json", lambda m: sent.append(m) or True, lambda: None,
                 lambda: now[0]), sent


def _look(nudge, *prs, complete=True):
    nudge.check(nudge.annotate({"prs": [dict(p) for p in prs], "complete": complete}))


def test_tells_once_per_batch_and_not_after_a_restart(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    _look(nudge, _pr(1), _pr(2, since=19 * H), _pr(3, group="more"), complete=False)
    assert sent == []  # half read: nothing
    _look(nudge, _pr(1), _pr(2, since=19 * H), _pr(3, group="more"))
    assert [m["title"] for m in sent] == ["1 PR is ready: merge or say why not"]
    assert sent[0]["url"] == "/m#view=prs" and nudge.shown["titles"] == ["#1 Change 1"]
    _look(nudge, _pr(1), _pr(2, since=19 * H))
    again, sent2 = _nudge(tmp_path, now)  # a restart
    _look(again, _pr(1), _pr(2, since=19 * H))
    assert len(sent) == 1 and sent2 == [] and again.shown == nudge.shown
    now[0] = 40 * H  # the batch grew
    _look(again, _pr(1), _pr(2, since=19 * H))
    assert [m["title"] for m in sent2] == ["2 PRs are ready: merge or say why not"]
    _look(again, _pr(1))  # one merged: smaller, no news
    assert len(sent2) == 1


def test_a_hold_stands_while_its_head_does_and_a_later_until_its_time(tmp_path):
    now = [20 * H]
    nudge, sent = _nudge(tmp_path, now)
    nudge.hold("example-org/shop", 1, "a", "Split it first", None)
    nudge.hold("example-org/shop", 2, "a", "", 25 * H)
    _look(nudge, _pr(1), _pr(2))
    assert sent == [] and nudge.shown is None
    report = nudge.annotate({"prs": [_pr(1)], "complete": True})
    assert report["prs"][0]["held"]["reason"] == "Split it first"
    _look(nudge, _pr(1, head="b"), _pr(2))  # pushed since: the hold is gone
    assert sent[-1]["body"] == "#1 Change 1"
    now[0] = 26 * H  # the Later's time came: it rejoins, and that is news
    _look(nudge, _pr(1, head="b"), _pr(2))
    assert sent[-1]["body"] == "#1 Change 1\n#2 Change 2"
