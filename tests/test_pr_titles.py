import json
import subprocess
import sys
from concurrent.futures import Future
from threading import Event

import pytest

from openbus import pr_titles
from openbus.pr_titles import PRTitles, fetch_pr, shown
from openbus.watcher import Watcher

PR = {"repo": "querystory/tmux-rc", "number": 245}
KEY = (PR["repo"], PR["number"])


@pytest.fixture
def cache():
    """A closed cache: it looks nothing up."""
    titles = PRTitles()
    titles.close()
    return titles


def _found(info):
    """A lookup that has come back with `info`."""
    future = Future()
    future.set_result(info)
    return future


def test_title_cache_nonblocking_deduplicates_and_reuses(cache):
    class Pool:
        def __init__(self):
            self.calls = []
            self.future = Future()

        def submit(self, *args):
            self.calls.append(args)
            return self.future

    pool = Pool()
    cache._pool = pool
    cache._closed = False
    assert cache.enrich([PR]) == [PR]
    assert cache.enrich([PR]) == [PR]
    assert len(pool.calls) == 1
    pool.future.set_result({"title": "Track PRs per session", "state": "OPEN"})
    assert cache.enrich([PR]) == [{**PR, "title": "Track PRs per session", "draft": False,
                                   "state": "OPEN"}]
    assert len(pool.calls) == 1


def test_title_lookup_failure_falls_back(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("gh unavailable")

    monkeypatch.setattr("openbus.pr_titles.subprocess.Popen", fail)
    assert fetch_pr(*KEY) is None


def test_title_refresh_retains_stale_value_and_backs_off(cache, monkeypatch):
    cache._cache[KEY] = (100, {"title": "Existing title", "state": "OPEN"})
    cache._pending[KEY] = _found(None)
    monkeypatch.setattr("openbus.pr_titles.time.monotonic", lambda: 100)
    assert cache.enrich([PR])[0]["title"] == "Existing title"
    assert cache._cache[KEY][0] == 160 and cache._cache[KEY][1]["state"] == "OPEN"
    assert cache._pending == {}


def test_title_shutdown_handles_cancelled_lookups(cache):
    future = Future()
    future.cancel()
    cache._pending[KEY] = future
    assert cache.enrich([PR]) == [PR]
    assert cache._pending == {}


def test_title_change_publishes_idle_pane():
    pane = {"pane_id": "%1", "activity": "idle", "prs": [dict(PR)]}
    before = Watcher._deck_fp([pane])
    pane["prs"][0]["title"] = "Track PRs per session"
    assert Watcher._deck_fp([pane]) != before
    before = Watcher._deck_fp([pane])
    pane["prs"][0]["draft"] = True  # and a draft marked ready, or back
    assert Watcher._deck_fp([pane]) != before
    before = Watcher._deck_fp([pane])
    pane["prs"][0]["state"] = "MERGED"  # and one merged while its pane still works on it
    assert Watcher._deck_fp([pane]) != before


def test_shutdown_between_closed_check_and_submit_is_safe(cache):
    class ClosingPool:
        def submit(self, *_args):
            cache._closed = True
            raise RuntimeError("cannot schedule new futures after shutdown")

    cache._pool = ClosingPool()
    cache._closed = False
    assert cache.enrich([PR]) == [PR]


def test_shutdown_terminates_a_running_lookup(monkeypatch):
    started = Event()
    processes = []
    popen = subprocess.Popen

    def slow_lookup(_args, **kwargs):
        process = popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr("openbus.pr_titles.subprocess.Popen", slow_lookup)
    cache = PRTitles()
    try:
        cache.enrich([PR])
        assert started.wait(2)
        future = next(iter(cache._pending.values()))
        cache.close()
        assert future.result(timeout=2) is None
        assert processes[0].poll() is not None
    finally:
        cache.close()


def _gh(monkeypatch, out):
    class Done:
        returncode = 0

        def __init__(self, *_a, **_k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def communicate(self, timeout=None):
            return out, ""

    monkeypatch.setattr(subprocess, "Popen", Done)


def _reply(pull_request, *errors):
    return json.dumps({"data": {"repository": {"pullRequest": pull_request}},
                       **({"errors": list(errors)} if errors else {})})


def test_fetch_reads_title_and_state(monkeypatch):
    _gh(monkeypatch, _reply({"title": " T ", "state": "MERGED"}))
    assert fetch_pr("o/r", 1) == {"title": "T", "state": "MERGED", "draft": False}
    _gh(monkeypatch, _reply({"title": "T", "state": "OPEN", "isDraft": True}))
    assert fetch_pr("o/r", 1)["draft"] is True


def test_a_draft_says_so_until_it_is_marked_ready(cache):
    cache._cache[("o/r", 1)] = (float("inf"), {"title": "t", "state": "OPEN", "draft": True})
    [pr] = cache.enrich([{"repo": "o/r", "number": 1}])
    assert pr["draft"] is True
    cache._cache[("o/r", 1)] = (float("inf"), {"title": "t", "state": "OPEN", "draft": False})
    assert cache.enrich([pr])[0]["draft"] is False  # the watcher keeps what enrich returned


def test_only_githubs_not_found_marks_a_pr_missing(monkeypatch):
    path = ["repository", "pullRequest"]
    _gh(monkeypatch, _reply(None, {"type": "NOT_FOUND", "path": path}))
    assert fetch_pr("example-org/widgets", 9041)["state"] == "MISSING"
    for transient in (
        "",  # gh printed nothing: no network, not logged in
        '{"message": "Bad credentials"}',
        '{"data": null, "errors": [{"type": "RATE_LIMITED"}]}',
        '{"data": {"repository": null}, "errors": [{"type": "NOT_FOUND", "path": ["repository"]}]}',
        _reply(None),
        _reply(None, {"type": "SERVICE_UNAVAILABLE", "path": path}),
    ):
        _gh(monkeypatch, transient)
        assert fetch_pr("example-org/widgets", 9041) is None


def test_githubs_missing_holds_for_what_was_named_before_it_was_asked(cache, monkeypatch):
    """A number may open as a PR later: one named since GitHub was asked still shows."""
    now = [10.0]
    def gh(*_a):  # asked at 10, answered at 20
        now[0] = 20.0
        return _reply(None, {"type": "NOT_FOUND", "path": ["repository", "pullRequest"]})
    monkeypatch.setattr(pr_titles.time, "time", lambda: now[0])
    monkeypatch.setattr(pr_titles, "run_gh", gh)
    cache._pending[("o/r", 7)] = _found(fetch_pr("o/r", 7))
    named = [{"repo": "o/r", "number": 7, "seen": seen} for seen in (9.0, 15.0)]
    assert cache.enrich(named) == named[1:]  # one named while it was asked shows


def test_a_missing_pr_is_dropped_and_a_failed_lookup_keeps_the_link(cache):
    prs = [{"repo": "example-org/widgets", "number": n} for n in (9041, 9042)]
    for pr, result in zip(prs, ({"title": None, "state": "MISSING"}, None), strict=True):
        cache._pending[(pr["repo"], pr["number"])] = _found(result)
    assert cache.enrich(prs) == prs[1:]
    assert cache.enrich(prs) == prs[1:]  # the model naming it again does not bring it back


def test_merged_and_closed_prs_keep_their_state_unread_and_are_not_shown(cache):
    prs = [{"repo": "o/r", "number": n} for n in (1, 2, 3, 4)]
    for n, state in ((1, "MERGED"), (2, "CLOSED"), (3, "OPEN")):
        cache._cache[("o/r", n)] = (float("inf"), {"title": f"t{n}", "state": state})
    known = cache.enrich(prs)
    assert [p.get("state") for p in known] == ["MERGED", "CLOSED", "OPEN", None]
    assert [p["number"] for p in shown(known)] == [3, 4]
    # a failed refresh falls back to the last known info, so a merged PR stays retired
    cache._pending[("o/r", 1)] = _found(None)
    cache._cache[("o/r", 1)] = (0, {"title": "t1", "state": "MERGED"})
    assert [p["number"] for p in shown(cache.enrich(prs))] == [3, 4]
    cache._cache.clear()  # a merged PR is never read again: its state rides on it
    assert [p.get("state") for p in cache.enrich(known)][:1] == ["MERGED"]


def test_a_finished_pr_the_latest_read_works_on_stays_shown():
    """An ask about a PR merged meanwhile still links it, in any case of its repo."""
    prs = [{"repo": "example-org/example-app", "number": n, "state": "MERGED"} for n in (7, 8)]
    assert shown(prs, [{"repo": "Example-Org/Example-App", "number": 8}]) == prs[1:]
