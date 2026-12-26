"""PR associations are semantic classifier evidence accumulated for a pane lifetime."""

import json
import threading
from pathlib import Path

import pytest

import openbus.watcher as W
from openbus import pr_titles
from openbus.watcher import Watcher

SAMPLES = Path(__file__).parent.parent / "research/eval/samples"


class _Pane:
    id = "%1"
    pid = "100"
    cwd = "/repo/worktree"
    label = "work:0"
    display_title = "Address review"
    title = ""
    session = "work"
    window_index = "0"
    window_name = "codex"
    session_active = True
    current_command = "codex"
    window_activity = ""


def test_working_prs_accumulate_but_a_visible_pr_list_adds_nothing(monkeypatch):
    frames = iter(["working on 4955", "all open PRs: 1 2 3", "now fixing 4960"])
    results = iter([
        {"tool": "codex", "activity": "running", "events": [],
         "working_prs": [{"repo": "example-org/example-app", "number": 4955}]},
        {"tool": "codex", "activity": "idle", "events": []},
        {"tool": "codex", "activity": "running", "events": [],
         "working_prs": [{"repo": "example-org/example-app", "number": 4960}]},
    ])
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: next(frames))
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "server:%1")
    monkeypatch.setattr(W, "github_repository", lambda cwd: "example-org/example-app")

    def classify(*args, **kwargs):
        assert kwargs["repository"] == "example-org/example-app"
        return dict(next(results))

    monkeypatch.setattr(W, "classify", classify)
    w = Watcher(None, use_llm=True)
    pane = _Pane()
    w._forced_this_tick = set()

    first = w._tick_pane(pane)
    assert first["prs"] == [{"repo": "example-org/example-app", "number": 4955}]
    assert first["working_prs"] == first["prs"]  # what this read works on (pr_titles.shown)

    listed = w._tick_pane(pane)
    assert listed["prs"] == first["prs"]

    second = w._tick_pane(pane)
    assert second["prs"] == [
        {"repo": "example-org/example-app", "number": 4955},
        {"repo": "example-org/example-app", "number": 4960},
    ]


def test_a_questions_prs_are_looked_up_beside_the_panes_own(monkeypatch):
    """Titled where known, one found not to exist left out, the parse's own list kept, and
    none added to the PRs the pane works on."""
    asked = [{"repo": "example-org/example-app", "number": n} for n in (7, 8)]
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: "Merge #7, close #8?")
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "server:%1")
    monkeypatch.setattr(W, "github_repository", lambda cwd: "example-org/example-app")
    monkeypatch.setattr(W, "classify", lambda *a, **k: {
        "tool": "codex", "activity": "waiting", "events": [],
        "question": {"prompt": "Merge #7, close #8?", "prs": asked}})
    looked = []
    monkeypatch.setattr(pr_titles, "fetch_pr", lambda repo, number, _stop: looked.append(
        number) or ({"title": "Pots", "state": "OPEN"} if number == 7
                            else {"title": None, "state": "MISSING"}))
    w = Watcher(None, use_llm=True)
    w._forced_this_tick = set()
    pane = _Pane()
    card = w._finish(dict(w._tick_pane(pane)), pane)
    assert card["asked_prs"] == asked  # shown while they are looked up
    for future in list(w._pr_titles._pending.values()):
        future.result()
    assert sorted(looked) == [7, 8]
    before = W.Watcher._deck_fp([card])
    card = w._finish(card, pane)
    assert W.Watcher._deck_fp([card]) != before  # the phone hears of it at once
    assert card["asked_prs"] == [{**asked[0], "title": "Pots", "draft": False,
                                        "state": "OPEN"}]
    assert card["question"]["prs"] == asked and not w._prs.get("%1")



def test_pr_associations_leave_with_the_pane(monkeypatch):
    w = Watcher(None)
    monkeypatch.setattr(w, "_pane_event", lambda *args, **kwargs: None)
    w._prs["%1"] = [{"repo": "example-org/example-app", "number": 4955}]
    w._repositories["%1"] = ("/repo/worktree", "example-org/example-app")
    w._forget("%1")
    assert "%1" not in w._prs and "%1" not in w._repositories


@pytest.mark.parametrize("server_exists", [True, False])
def test_pr_associations_clear_when_the_last_pane_disappears(monkeypatch, server_exists):
    w = Watcher(None, use_llm=False)
    monkeypatch.setattr(W.tmux, "server_running", lambda: server_exists)
    monkeypatch.setattr(W.tmux, "list_panes", list)
    monkeypatch.setattr(w, "_pane_event", lambda *args, **kwargs: None)
    w._prs["%1"] = [{"repo": "example-org/example-app", "number": 4955}]
    w._repositories["%1"] = ("/repo", "example-org/example-app")
    w._birth["%1"] = "100"
    w._tick()
    assert not w._prs and not w._repositories and not w._birth
    assert w.states == []


def test_unmatched_target_is_not_proof_of_pane_death(monkeypatch):
    w = Watcher("renamed-label", use_llm=False)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "find_pane", lambda target: None)
    w._prs["%1"] = [{"repo": "example-org/example-app", "number": 4955}]
    w._tick()
    assert w._prs["%1"] == [{"repo": "example-org/example-app", "number": 4955}]


def test_digest_exposes_accumulated_prs():
    w = Watcher(None)
    w.states = [{"pane_id": "%1", "label": "work", "cwd": "/repo/worktree"}]
    w._prs["%1"] = [{"repo": "example-org/example-app", "number": 4955}]
    assert w.digest()[0]["prs"] == [
        {"repo": "example-org/example-app", "number": 4955}
    ]
    assert w.digest()[0]["cwd"] == "/repo/worktree"


def test_digest_window_name_is_only_one_the_user_gave():
    # tmux_label is tmux.Pane.label, which is the window name only when the user named it.
    # A parse may refine `label` to the agent's session name; the window name survives it.
    w = Watcher(None)
    w.states = [
        {"pane_id": "%1", "label": "refined", "tmux_label": "taxes:3", "window_name": "taxes:3"},
        {"pane_id": "%2", "label": "dev:4", "tmux_label": "dev:4", "window_name": "claude"},
    ]
    assert [d["window_name"] for d in w.digest()] == ["taxes:3", None]


def test_associations_keep_recent_evidence_with_a_fixed_budget():
    w = Watcher(None)
    for number in range(1, W.MAX_PRS_PER_PANE + 1):
        w._accumulate_prs("%1", [{"repo": "example-org/example-app", "number": number}])
    w._accumulate_prs("%1", [{"repo": "EXAMPLE-ORG/example-app", "number": 1}])
    w._accumulate_prs("%1", [{"repo": "example-org/example-app", "number": 1000}])
    assert len(w._prs["%1"]) == W.MAX_PRS_PER_PANE
    assert w._prs["%1"][-2:] == [
        {"repo": "example-org/example-app", "number": 1},
        {"repo": "example-org/example-app", "number": 1000},
    ]
    assert not any(p["number"] == 2 for p in w._prs["%1"])


def test_no_llm_mode_skips_repository_resolution(monkeypatch):
    w = Watcher(None, use_llm=False)
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: "user@host:~$ ")
    monkeypatch.setattr(W, "github_repository", lambda cwd: pytest.fail("unused repository lookup"))
    state = w._tick_pane(_Pane())
    assert state["cwd"] == "/repo/worktree"
    assert not state.get("prs")
    assert not w._repositories


def test_repository_context_follows_a_pane_that_changes_directory(monkeypatch):
    seen = []
    monkeypatch.setattr(
        W,
        "github_repository",
        lambda cwd: seen.append(cwd) or f"querystory/{cwd.rsplit('/', 1)[-1]}",
    )
    w = Watcher(None)
    pane = _Pane()

    assert w._repository_for(pane) == "querystory/worktree"
    assert w._repository_for(pane) == "querystory/worktree"
    pane.cwd = "/repo/other"
    assert w._repository_for(pane) == "querystory/other"
    assert seen == ["/repo/worktree", "/repo/other"]


def test_repository_cache_retries_failures_and_refreshes_changed_origins(monkeypatch):
    now = [0.0]
    results = iter([None, "org/recovered", "org/renamed"])
    monkeypatch.setattr(W.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(W, "github_repository", lambda cwd: next(results))
    w = Watcher(None)
    pane = _Pane()
    assert w._repository_for(pane) is None
    assert w._repository_for(pane) is None
    now[0] += W.REPOSITORY_REFRESH_SECONDS
    assert w._repository_for(pane) == "org/recovered"
    assert w._repository_for(pane) == "org/recovered"
    now[0] += W.REPOSITORY_REFRESH_SECONDS
    assert w._repository_for(pane) == "org/renamed"


def test_known_repositories_are_the_fleets_checkouts(monkeypatch):
    repos = {"/a": "example-org/widgets", "/b": None, "/c": "example-org/gears"}
    monkeypatch.setattr(W, "github_repository", repos.get)
    w = Watcher(None)
    for i, cwd in enumerate([*repos, "/a"]):
        pane = _Pane()
        pane.id, pane.cwd = f"%{i}", cwd
        w._repository_for(pane)
    assert w._known_repositories() == ("example-org/gears", "example-org/widgets")


def test_panes_sharing_a_cwd_dedupe_repository_lookups(monkeypatch):
    now = [100.0]
    calls = []
    monkeypatch.setattr(W.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        W,
        "github_repository",
        lambda cwd: calls.append(cwd) or f"example-org/{cwd.rsplit('/', 1)[-1]}",
    )
    w = Watcher(None, use_llm=True)
    panes = []
    for i, cwd in enumerate(["/repo/alpha", "/repo/alpha", "/repo/alpha", "/repo/beta"]):
        p = _Pane()
        p.id, p.pid, p.cwd = f"%{i}", str(100 + i), cwd
        panes.append(p)
    live = list(panes)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: list(live))
    monkeypatch.setattr(W.tmux, "dedupe_grouped", list)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%0")
    monkeypatch.setattr(W.fit, "release_attached", lambda rows: None)
    monkeypatch.setattr(w, "_maybe_bootstrap", lambda ps: None)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w._pr_titles, "enrich", list)
    mapped = []
    real_map = w._pool.map

    def spy_map(fn, items, *args, **kwargs):
        batch = list(items)
        mapped.append(batch)
        return real_map(fn, batch, *args, **kwargs)

    monkeypatch.setattr(w._pool, "map", spy_map)
    monkeypatch.setattr(
        w, "_tick_pane", lambda pane, *_: {"pane_id": pane.id, "repo": w._tick_repository(pane)}
    )

    # Cold tick: only one lookup per distinct cwd is submitted to the pool.
    w._tick()
    assert len(mapped) == 1
    assert sorted(mapped[0]) == ["/repo/alpha", "/repo/beta"]
    assert sorted(calls) == ["/repo/alpha", "/repo/beta"]
    assert w._known_repositories() == ("example-org/alpha", "example-org/beta")

    # Warm tick before TTL expiry: zero additional lookups even if the clock passes TTL mid-tick.
    calls.clear()
    now[0] += W.REPOSITORY_REFRESH_SECONDS - 1

    def expire_mid_tick(pane, *_):
        now[0] += 5
        return {"pane_id": pane.id, "repo": w._tick_repository(pane)}

    monkeypatch.setattr(w, "_tick_pane", expire_mid_tick)
    w._tick()
    assert calls == []

    # Expired tick: still only one lookup per distinct cwd submitted and refreshed.
    monkeypatch.setattr(
        w, "_tick_pane", lambda pane, *_: {"pane_id": pane.id, "repo": w._tick_repository(pane)}
    )
    mapped.clear()
    w._tick()
    assert len(mapped) == 1
    assert sorted(mapped[0]) == ["/repo/alpha", "/repo/beta"]
    assert sorted(calls) == ["/repo/alpha", "/repo/beta"]

    # Idle pane (does not call _repository_for in _tick_pane) moves into a shared directory:
    # its cached repo updates from the shared cwd entry and the old repo disappears.
    calls.clear()
    monkeypatch.setattr(w, "_tick_pane", lambda pane, *_: {"pane_id": pane.id})
    panes[-1].cwd = "/repo/alpha"
    # Put the moved pane first so it is not chosen as the representative for /repo/alpha.
    live[:] = [panes[-1], *panes[:-1]]
    w._tick()
    assert calls == []
    assert w._repositories[panes[-1].id] == ("/repo/alpha", "example-org/alpha")
    assert w._known_repositories() == ("example-org/alpha",)
    assert "/repo/beta" not in w._repo_by_cwd

    # Concurrent lookup during a tick (e.g. input-driven reparse) for a pane that just
    # moved into a shared cwd updates _repositories and drops its old repo at once.
    moved = _Pane()
    moved.id, moved.cwd = "%9", "/repo/alpha"
    seen_mid_tick = []

    def check_mid_tick_move(pane, *_):
        if pane.id == "%0":
            w._repositories["%9"] = ("/repo/gamma", "example-org/gamma")
            assert w._repository_for(moved) == "example-org/alpha"
            seen_mid_tick.append((w._repositories["%9"], w._known_repositories()))
        return {"pane_id": pane.id}

    monkeypatch.setattr(w, "_tick_pane", check_mid_tick_move)
    w._tick()
    assert calls == []
    assert seen_mid_tick == [(("/repo/alpha", "example-org/alpha"), ("example-org/alpha",))]


def test_mid_tick_reparse_move_is_not_reverted_by_bootstrap(monkeypatch):
    """Exercise the real _tick, _tick_pane, _reparse_now, and _maybe_bootstrap paths:
    1) a phone-triggered _reparse_now during a slow scheduled refresh records the moved
       pane's new directory and the finishing refresh + old-listing _tick_pane + bootstrap
       never undo it;
    2) two simultaneous _reparse_now reads in a shared directory whose TTL expired during
       an active refresh reuse the refresh's result without spawning redundant git calls."""
    now = [100.0]
    repos = {
        "/repo/old": "example-org/old",
        "/repo/new": "example-org/new",
        "/repo/slow": "example-org/slow",
    }
    calls = []
    slow_entered = threading.Event()
    slow_release = threading.Event()

    def lookup(cwd):
        calls.append(cwd)
        if cwd == "/repo/slow":
            slow_entered.set()
            assert slow_release.wait(5)
        return repos.get(cwd)

    monkeypatch.setattr(W.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(W.time, "sleep", lambda _s: None)
    monkeypatch.setattr(W, "github_repository", lookup)
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "dedupe_grouped", list)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"server:{pane.id}")
    monkeypatch.setattr(W.fit, "release_attached", lambda rows: None)

    frame_n = [0]
    frame_lock = threading.Lock()

    def capture(pane_id, *_a, **_k):
        with frame_lock:
            frame_n[0] += 1
            return f"screen-{pane_id}-{frame_n[0]}"

    monkeypatch.setattr(W.tmux, "capture_pane", capture)

    old_p1 = _Pane()
    old_p1.id, old_p1.pid, old_p1.cwd = "%1", "100", "/repo/old"
    p2 = _Pane()
    p2.id, p2.pid, p2.cwd = "%2", "101", "/repo/new"
    p3 = _Pane()
    p3.id, p3.pid, p3.cwd = "%3", "102", "/repo/slow"
    moved_p1 = _Pane()
    moved_p1.id, moved_p1.pid, moved_p1.cwd = "%1", "100", "/repo/new"

    listed = [old_p1, p2, p3]
    monkeypatch.setattr(W.tmux, "list_panes", lambda: list(listed))

    w = Watcher(None, use_llm=True)
    # Seed birth pids so _reparse_now recognizes live panes before the first tick finishes.
    w._birth.update({"%1": "100", "%2": "101", "%3": "102"})
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w._pr_titles, "enrich", list)

    classify_seen = []
    classify_lock = threading.Lock()
    mid_tick_reparse_done = threading.Event()
    mid_tick_reparse_started = threading.Event()

    def fake_classify(pane, text, **kwargs):
        with classify_lock:
            classify_seen.append(
                (threading.get_ident(), pane.id, pane.cwd, kwargs["repository"])
            )
        # While _tick_repos is active (during p3's scheduled read), expire TTL and run two
        # simultaneous _reparse_now reads in shared /repo/new — neither may spawn git.
        if pane.id == "%3" and not mid_tick_reparse_started.is_set():
            mid_tick_reparse_started.set()
            now[0] += W.REPOSITORY_REFRESH_SECONDS + 1
            with classify_lock:
                before_shared = len(classify_seen)
            calls_before_shared = len(calls)
            barrier = threading.Barrier(2)

            def run_input(pid):
                w._queued[pid] = 2_000.0
                barrier.wait(5)
                w._reparse_now(pid)

            t1 = threading.Thread(target=run_input, args=("%1",))
            t2 = threading.Thread(target=run_input, args=("%2",))
            t1.start()
            t2.start()
            t1.join(5)
            t2.join(5)
            assert not t1.is_alive() and not t2.is_alive()
            with classify_lock:
                shared_phase = classify_seen[before_shared:]
            assert (t1.ident, "%1", "/repo/new", "example-org/new") in shared_phase
            assert (t2.ident, "%2", "/repo/new", "example-org/new") in shared_phase
            assert len(calls) == calls_before_shared
            # Also move %2 into shared /repo/slow while _tick_repos is active: real
            # _reparse_now must record the move (proving live reads update _repositories
            # even when reusing _tick_repos).
            moved_p2 = _Pane()
            moved_p2.id, moved_p2.pid, moved_p2.cwd = "%2", "101", "/repo/slow"
            listed[:] = [moved_p1, moved_p2, p3]
            w._queued["%2"] = 3_000.0
            w._reparse_now("%2")
            mid_tick_reparse_done.set()
        return {"tool": "codex", "activity": "idle", "events": [], "working_prs": []}

    boot_repos = []
    monkeypatch.setattr(W, "classify", fake_classify)
    monkeypatch.setattr(
        W,
        "bootstrap",
        lambda p, text, llm_fn, repository=None, known=(): (
            boot_repos.append((p.id, repository)) or {"summary": "s", "name": None, "events": []}
        ),
    )

    # Start the scheduled tick on a thread; while /repo/slow blocks its lookup workers,
    # move %1 to /repo/new via real _reparse_now, then let the scheduled tick finish.
    tick_err = []

    def run_tick():
        try:
            w._tick()
        except Exception as exc:  # noqa: BLE001 — surface thread failures to main thread
            tick_err.append(exc)

    tick_thread = threading.Thread(target=run_tick)
    tick_thread.start()
    try:
        assert slow_entered.wait(5)
        # Switch tmux listing to reflect %1's move to /repo/new, then run real _reparse_now.
        listed[:] = [moved_p1, p2, p3]
        w._queued["%1"] = 1_000.0
        w._reparse_now("%1")
        assert w._repositories["%1"] == ("/repo/new", "example-org/new")
    finally:
        slow_release.set()

    tick_thread.join(10)
    assert not tick_thread.is_alive()
    assert not tick_err
    assert mid_tick_reparse_done.is_set()

    # Every distinct cwd was looked up at most once (zero extra calls on the two expired
    # simultaneous _reparse_now reads during the active tick).
    assert sorted(calls) == ["/repo/new", "/repo/old", "/repo/slow"]
    # Neither the finishing lookup pass, nor scheduled _tick_pane(old_p1), nor bootstrap
    # reverted %1 from /repo/new back to /repo/old.
    classified_triples = [(pid, cwd, repo) for _tid, pid, cwd, repo in classify_seen]
    assert ("%1", "/repo/old", "example-org/old") in classified_triples
    assert ("%1", "/repo/new", "example-org/new") in classified_triples
    assert boot_repos == [("%1", "example-org/old")]
    assert w._repositories["%1"] == ("/repo/new", "example-org/new")
    assert w._repositories["%2"] == ("/repo/slow", "example-org/slow")
    assert w._known_repositories() == ("example-org/new", "example-org/slow")
    assert "/repo/old" not in w._repo_by_cwd


def test_slow_reparse_does_not_overwrite_newer_tick_directory(monkeypatch):
    repos = {"/repo/old": "example-org/old", "/repo/new": "example-org/new"}
    old_entered = threading.Event()
    old_release = threading.Event()

    def lookup(cwd):
        if cwd == "/repo/old":
            old_entered.set()
            assert old_release.wait(5)
        return repos.get(cwd)

    monkeypatch.setattr(W.time, "sleep", lambda _s: None)
    monkeypatch.setattr(W, "github_repository", lookup)
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "dedupe_grouped", list)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"server:{pane.id}")
    monkeypatch.setattr(W.fit, "release_attached", lambda rows: None)

    frame_n = [0]
    frame_lock = threading.Lock()

    def capture(pane_id, *_a, **_k):
        with frame_lock:
            frame_n[0] += 1
            return f"screen-{pane_id}-{frame_n[0]}"

    monkeypatch.setattr(W.tmux, "capture_pane", capture)
    monkeypatch.setattr(
        W,
        "classify",
        lambda pane, text, **kwargs: {
            "tool": "codex",
            "activity": "idle",
            "events": [],
            "working_prs": [],
        },
    )

    old_p1 = _Pane()
    old_p1.id, old_p1.pid, old_p1.cwd = "%1", "100", "/repo/old"
    new_p1 = _Pane()
    new_p1.id, new_p1.pid, new_p1.cwd = "%1", "100", "/repo/new"
    listed = [old_p1]
    monkeypatch.setattr(W.tmux, "list_panes", lambda: list(listed))

    w = Watcher(None, use_llm=True)
    w._birth["%1"] = "100"
    monkeypatch.setattr(w, "_maybe_bootstrap", lambda ps: None)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w._pr_titles, "enrich", list)

    # Start _reparse_now while %1 is still in /repo/old; it observes /repo/old and blocks
    # in github_repository("/repo/old") while holding %1's pane lock.
    reparse_err = []

    def run_reparse():
        try:
            w._queued["%1"] = 1_000.0
            w._reparse_now("%1")
        except Exception as exc:  # noqa: BLE001 — surface thread failures to main thread
            reparse_err.append(exc)

    t = threading.Thread(target=run_reparse)
    t.start()
    tick_thread = None
    try:
        assert old_entered.wait(5)

        # Meanwhile %1 moves to /repo/new and a scheduled _tick() observes and records /repo/new
        # before submitting _tick_pane (which waits for %1's pane lock).
        tick_recorded = threading.Event()
        real_submit = w._pool.submit

        def spy_submit(fn, *args, **kwargs):
            if any(getattr(a, "func", a) == w._tick_pane for a in (fn, *args)):
                tick_recorded.set()
            return real_submit(fn, *args, **kwargs)

        monkeypatch.setattr(w._pool, "submit", spy_submit)
        listed[:] = [new_p1]
        tick_err = []

        def run_tick():
            try:
                w._tick()
            except Exception as exc:  # noqa: BLE001 — surface thread failures to main thread
                tick_err.append(exc)

        tick_thread = threading.Thread(target=run_tick)
        tick_thread.start()
        assert tick_recorded.wait(5)
        assert w._repositories["%1"] == ("/repo/new", "example-org/new")
    finally:
        # Always release the blocked phone read so neither thread can hang on failure.
        old_release.set()

    t.join(5)
    assert tick_thread is not None
    tick_thread.join(5)
    assert not t.is_alive() and not tick_thread.is_alive()
    assert not reparse_err and not tick_err
    assert w._repositories["%1"] == ("/repo/new", "example-org/new")
    assert w._known_repositories() == ("example-org/new",)


def test_resolve_cwd_coalesces_concurrent_cold_lookups(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    second_waiting = threading.Event()
    calls = []

    def lookup(cwd):
        calls.append(cwd)
        entered.set()
        assert release.wait(5)
        return "example-org/cold"

    monkeypatch.setattr(W, "github_repository", lookup)

    w = Watcher(None)
    results = []

    def call():
        results.append(w._resolve_cwd("/repo/cold"))

    t1 = threading.Thread(target=call)
    t1.start()
    t2 = None
    try:
        assert entered.wait(5)
        # Wrap only this inflight entry's Event.wait so second_waiting fires strictly when
        # the second caller enters the shared inflight wait (not Thread.start's own Event).
        inflight_event = w._repo_inflight["/repo/cold"][0]
        real_wait = inflight_event.wait

        def tracked_wait(timeout=None):
            second_waiting.set()
            return real_wait(timeout)

        inflight_event.wait = tracked_wait
        t2 = threading.Thread(target=call)
        t2.start()
        assert second_waiting.wait(5)
    finally:
        release.set()

    t1.join(5)
    assert t2 is not None
    t2.join(5)
    assert not t1.is_alive() and not t2.is_alive()
    assert results == ["example-org/cold", "example-org/cold"]
    assert calls == ["/repo/cold"]


def test_overlapping_listings_keep_most_recently_observed_repository(monkeypatch):
    """A phone read that starts first but acquires _list_panes_lock second (observing
    /repo/new after a scheduled tick already observed /repo/old) must win over the slower
    scheduled tick — proving _next_repo_seq() is assigned atomically inside the lock."""
    repos = {"/repo/old": "example-org/old", "/repo/new": "example-org/new"}
    t1_before_lock = threading.Event()
    t2_listed_old = threading.Event()
    t2_in_git = threading.Event()
    release_t2_git = threading.Event()

    def lookup(cwd):
        if cwd == "/repo/old":
            t2_in_git.set()
            assert release_t2_git.wait(5)
        return repos.get(cwd)

    monkeypatch.setattr(W.time, "sleep", lambda _s: None)
    monkeypatch.setattr(W, "github_repository", lookup)
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "dedupe_grouped", list)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: f"server:{pane.id}")
    monkeypatch.setattr(W.fit, "release_attached", lambda rows: None)

    frame_n = [0]
    frame_lock = threading.Lock()

    def capture(pane_id, *_a, **_k):
        with frame_lock:
            frame_n[0] += 1
            return f"screen-{pane_id}-{frame_n[0]}"

    monkeypatch.setattr(W.tmux, "capture_pane", capture)
    monkeypatch.setattr(
        W,
        "classify",
        lambda pane, text, **kwargs: {
            "tool": "codex",
            "activity": "idle",
            "events": [],
            "working_prs": [],
        },
    )

    listings = iter(["/repo/old", "/repo/new"])

    def list_panes():
        p = _Pane()
        p.id, p.pid, p.cwd = "%1", "100", next(listings)
        return [p]

    monkeypatch.setattr(W.tmux, "list_panes", list_panes)

    w = Watcher(None, use_llm=True)
    w._birth["%1"] = "100"
    monkeypatch.setattr(w, "_maybe_bootstrap", lambda ps: None)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w._pr_titles, "enrich", list)

    real_lock = threading.Lock()
    enter_count = [0]

    class _PausingLock:
        def __enter__(self):
            enter_count[0] += 1
            if enter_count[0] == 1:
                t1_before_lock.set()
                assert t2_listed_old.wait(5)
            real_lock.acquire()
            return self

        def __exit__(self, *exc):
            real_lock.release()
            if not t2_listed_old.is_set():
                t2_listed_old.set()

    w._list_panes_lock = _PausingLock()

    reparse_err = []
    tick_err = []

    def run_reparse():
        try:
            w._queued["%1"] = 1_000.0
            w._reparse_now("%1")
        except Exception as exc:  # noqa: BLE001 — surface thread failures to main thread
            reparse_err.append(exc)

    def run_tick():
        try:
            w._tick()
        except Exception as exc:  # noqa: BLE001 — surface thread failures to main thread
            tick_err.append(exc)

    t_reparse = threading.Thread(target=run_reparse)
    t_tick = None
    t_reparse.start()
    try:
        # t_reparse pauses right before acquiring _list_panes_lock; t_tick acquires it
        # first, observes /repo/old, releases the lock (waking t_reparse), and blocks in git.
        assert t1_before_lock.wait(5)
        t_tick = threading.Thread(target=run_tick)
        t_tick.start()
        assert t2_in_git.wait(5)
        # t_reparse observes /repo/new second and finishes before t_tick leaves git.
        t_reparse.join(5)
        assert not t_reparse.is_alive()
        assert w._repositories["%1"] == ("/repo/new", "example-org/new")
    finally:
        t2_listed_old.set()
        release_t2_git.set()

    t_reparse.join(5)
    assert t_tick is not None
    t_tick.join(5)
    assert not t_reparse.is_alive() and not t_tick.is_alive()
    assert not reparse_err and not tick_err
    assert w._repositories["%1"] == ("/repo/new", "example-org/new")
    assert w._known_repositories() == ("example-org/new",)


def test_concurrent_pane_listings_do_not_overlap(monkeypatch):
    """tmux.list_panes() runs while holding _list_panes_lock so two callers cannot overlap
    and observe directories in the opposite order of their sequence numbers."""
    in_first = threading.Event()
    second_at_lock = threading.Event()
    release_first = threading.Event()
    overlapped = threading.Event()
    real_lock = threading.Lock()
    owner: list[int | None] = [None]
    active = [0]

    class _TrackedLock:
        def __enter__(self):
            if in_first.is_set():
                second_at_lock.set()
            real_lock.acquire()
            owner[0] = threading.get_ident()
            return self

        def __exit__(self, *exc):
            owner[0] = None
            real_lock.release()

    def list_panes():
        assert owner[0] == threading.get_ident()
        if active[0] > 0:
            overlapped.set()
        active[0] += 1
        try:
            if not in_first.is_set():
                in_first.set()
                assert release_first.wait(5)
            return []
        finally:
            active[0] -= 1

    monkeypatch.setattr(W.tmux, "list_panes", list_panes)
    w = Watcher(None)
    w._list_panes_lock = _TrackedLock()
    seqs: dict[str, int] = {}
    errors: list[Exception] = []

    def call(name: str):
        try:
            seqs[name] = w._list_panes_with_seq()[1]
        except Exception as exc:  # noqa: BLE001 — surface assertion failures to main thread
            errors.append(exc)

    t1 = threading.Thread(target=call, args=("first",))
    t2 = None
    t1.start()
    try:
        assert in_first.wait(5)
        t2 = threading.Thread(target=call, args=("second",))
        t2.start()
        assert second_at_lock.wait(5)
        assert not overlapped.is_set()
    finally:
        release_first.set()

    t1.join(5)
    assert t2 is not None
    t2.join(5)
    assert not t1.is_alive() and not t2.is_alive()
    assert not errors
    assert not overlapped.is_set()
    assert seqs == {"first": 1, "second": 2}


def test_scrollback_bootstrap_rehydrates_pr_associations(monkeypatch):
    monkeypatch.setattr(W, "backing_off", lambda: False)
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: "scrollback")
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "server:%1")

    def bootstrap(pane, text, llm_fn, repository=None, known=()):
        assert repository == "example-org/example-app"
        return {
            "summary": "Addressed review feedback",
            "name": "Review 4955",
            "events": [],
            "working_prs": [{"repo": "example-org/example-app", "number": 4955}],
        }

    monkeypatch.setattr(W, "bootstrap", bootstrap)
    monkeypatch.setattr(W, "github_repository", lambda cwd: "example-org/example-app")
    w = Watcher(None)
    w._maybe_bootstrap([_Pane()])

    assert w._prs["%1"] == [{"repo": "example-org/example-app", "number": 4955}]
    assert "working_prs" not in w._boot["%1"]


def test_a_pane_outside_a_checkout_publishes_only_the_pr_its_screen_names(monkeypatch):
    # Eval sample 104: the model pairs the bare #812-#816 with the folder's guessed repo
    # and with a repo the status line links to; only the PR whose URL is on screen survives.
    sample = json.loads((SAMPLES / "104_bare_pr_numbers_beside_another_repos_link.json")
                        .read_text(encoding="utf-8"))
    guessed = [{"repo": f"acme/{name}", "number": n}
               for name in ("acme", "ops-tools", "shop") for n in range(812, 818)]
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *args, **kwargs: sample["capture"])
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "server:%1")
    monkeypatch.setattr(W, "github_repository", lambda cwd: None)
    monkeypatch.setattr(W, "classify_text", lambda *args, **kwargs: {
        "tool": "claude", "activity": "idle", "events": [], "working_prs": guessed})
    w = Watcher(None, use_llm=True)
    w._forced_this_tick = set()
    pane = _Pane()
    monkeypatch.setattr(pane, "cwd", "/home/dev/src/acme")
    assert w._tick_pane(pane)["prs"] == [{"repo": "acme/shop", "number": 817}]


def test_a_screen_link_keeps_when_it_first_showed_until_it_leaves():
    w = Watcher(None, use_llm=False)
    a, b = {"href": "https://a.example/", "text": "A"}, {"href": "https://b.example/"}

    def seen(at, links):
        card = w._first_seen({"pane_id": "%1", "updated_at": at,
                              **({"links": links} if links else {})})
        return [x["seen"] for x in card.get("links") or []]
    assert seen(200, [a]) == [200]
    assert seen(300, [b, a]) == [300, 200]  # a: still when it first showed
    assert seen(400, None) == []  # a read with no links: both left the screen
    assert seen(500, [a]) == [500]  # so a is new again
    assert seen(600, [{**a, "seen": 1}]) == [500]  # the model's own "seen" is no stamp
    w._first_seen({"pane_id": "%1", "updated_at": 700, "links": [{"href": []}, a]})  # no TypeError
    w._gc(alive=set())
    assert "%1" not in w._link_seen


def test_a_new_conversation_in_the_pane_does_not_inherit_the_last_ones_prs(monkeypatch):
    w, on = Watcher(None), {"sessionId": "old"}
    monkeypatch.setattr(W.transcript, "claude_session", lambda pane: on)
    w._accumulate_prs("%1", [{"repo": "example-org/example-app", "number": 1}], _Pane())
    on = {"sessionId": "new"}
    w._accumulate_prs("%1", [{"repo": "example-org/example-app", "number": 2}], _Pane())
    w._prs["%1"].append({"repo": "example-org/example-app", "number": 3})  # an older card's
    monkeypatch.setattr(W.stale, "check", lambda s, p: {"session_id": "new"})
    monkeypatch.setattr(w._pr_titles, "enrich", list)
    w._parse_valid["%1"], w.use_llm = True, False
    s = w._finish({"pane_id": "%1"}, _Pane())
    assert [p["number"] for p in s["stale"]["prs"]] == [2, 3]  # the verdict never reads #1
    assert [p["number"] for p in s["prs"]] == [1, 2, 3]  # the links are the pane's, as ever


def _numbers(prs):
    return [(p["number"], p.get("session")) for p in prs]


def test_a_codex_threads_prs_carry_its_id_and_an_untied_one_gains_it(monkeypatch):
    w, shown = Watcher(None), None
    monkeypatch.setattr(W.transcript, "claude_session", lambda pane: None)
    monkeypatch.setattr(W.transcript, "codex_session", lambda pane, text: shown)
    pr = {"repo": "example-org/example-app", "number": 1}
    w._accumulate_prs("%1", [pr, {**pr, "number": 2}], _Pane(), "a bar cut short")
    assert _numbers(w._prs["%1"]) == [(1, None), (2, None)]  # as before: the thread is unknown
    shown = (Path("/x/.codex"), "thread-1")
    w._accumulate_prs("%1", [pr], _Pane(), "a bar with the id")
    assert _numbers(w._prs["%1"]) == [(2, None), (1, "thread-1")]
    shown = None
    w._accumulate_prs("%1", [pr], _Pane(), "a bar cut short")
    assert _numbers(w._prs["%1"])[-1] == (1, "thread-1")  # an unknown thread unties nothing


@pytest.mark.parametrize("moves", ["after the listing", "in a read"])
def test_a_moved_sessions_prs_are_in_its_new_pane_at_once_and_outlive_the_tick_under_way(
        monkeypatch, moves):
    w = Watcher(None, use_llm=False)
    pr = {"repo": "example-org/example-app", "number": 1}
    w._prs["%1"] = [{**pr, "session": "old", "state": "MERGED"}, {**pr, "number": 2},
                    {**pr, "number": 3, "session": "another conversation"}]

    def move(now):
        if now != moves or w.session_prs("%7", "new"):
            return
        w._accumulate_prs("%7", [{**pr, "number": 4, "session": "new"}])  # read already
        with w._pane_lock("%7"):  # a read of the new pane holds its lock: the move goes on
            mover = threading.Thread(target=w.carry_prs, args=("%1", "old", "%7", "new"))
            mover.start()
            mover.join(5)
            assert not mover.is_alive()

    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: [_Pane()])  # never the new window
    monkeypatch.setattr(W.tmux, "dedupe_grouped", list)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%1")
    monkeypatch.setattr(W.fit, "release_attached", lambda rows: move("after the listing"))
    monkeypatch.setattr(w, "_tick_pane", lambda pane, *_: move("in a read") or {"pane_id": "%1"})
    monkeypatch.setattr(w._pr_titles, "enrich", list)
    w._tick()
    moved = w.session_prs("%7", "new")
    assert _numbers(moved) == [(1, "new"), (2, None), (4, "new")]  # its own work last
    assert moved[0]["state"] == "MERGED"
    assert len(w._prs["%1"]) == 3  # a copy: the source keeps its own
    moves = None
    w._tick()
    assert "%7" not in w._prs  # closed before it was ever seen: nothing is left behind


@pytest.mark.parametrize("read", ["live", "summary"])
def test_both_reads_tie_a_codex_pr_to_the_thread_on_their_screen(monkeypatch, read):
    sid = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
    screen = f"› Ask Codex to do anything\n  {sid} · gpt-6-sol medium · ~/src/app · Ready"
    found = {"working_prs": [{"repo": "example-org/example-app", "number": 1}], "events": []}
    monkeypatch.setattr(W.transcript, "_programs", lambda pid: {"codex"})
    monkeypatch.setattr(W.transcript, "claude_session", lambda pane: None)
    monkeypatch.setattr(W.tmux, "capture_pane", lambda *_a, **_k: screen)
    monkeypatch.setattr(W.tmux, "pane_uid", lambda pane: "server:%1")
    monkeypatch.setattr(W, "github_repository", lambda cwd: "example-org/example-app")
    monkeypatch.setattr(W, "classify", lambda *_a, **_k: {"tool": "codex", "activity": "idle",
                                                           **found})
    monkeypatch.setattr(W, "bootstrap", lambda *_a, **_k: {"summary": "s", "name": None, **found})
    w = Watcher(None, use_llm=True)
    w._forced_this_tick = set()
    if read == "live":
        w._tick_pane(_Pane())
    else:
        w._maybe_bootstrap([_Pane()])
    assert _numbers(w._prs["%1"]) == [(1, sid)]


SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
PR = {"repo": "example-org/example-app", "number": 418}


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A Claude session in the pane, and what is said in it (None: nothing yet)."""
    path = tmp_path / f"claude/projects/-x/{SID}.jsonl"
    path.parent.mkdir(parents=True)

    def say(text):
        with path.open("a") as f:
            f.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")

    monkeypatch.setattr(W.transcript, "claude_session", lambda pane: {
        "sessionId": SID, "transcript": path if path.exists() else None})
    return say


def test_the_folders_pr_is_no_work_of_a_new_session_until_its_conversation_names_it(claude):
    w = Watcher(None)
    w._accumulate_prs("%1", [PR], _Pane())
    assert "%1" not in w._prs or not w._prs["%1"]  # the status line's, nothing said yet
    claude("which seeds need cold?")
    w._accumulate_prs("%1", [PR, {**PR, "number": 7}], _Pane())
    assert not w._prs["%1"]
    claude("now address the review on #418")
    w._accumulate_prs("%1", [PR], _Pane())
    assert _numbers(w._prs["%1"]) == [(418, SID)]


def test_a_new_session_does_not_take_over_the_last_ones_pr(claude):
    w = Watcher(None)
    w._prs["%1"] = [{**PR, "session": "the last one"}]
    claude("which seeds need cold?")
    w._accumulate_prs("%1", [PR], _Pane())
    assert _numbers(w._prs["%1"]) == [(418, "the last one")]


def test_a_transcript_is_read_once_for_a_link_and_one_that_cant_be_read_links_as_ever(
        claude, monkeypatch):
    w, asked = Watcher(None), []
    claude("hi")
    for told, reads in ((True, 1), (None, 3)):
        monkeypatch.setattr(W.transcript, "mentions", lambda *a, told=told: asked.append(a) or told)
        w._prs.clear()
        for _ in range(3):
            w._accumulate_prs("%1", [PR], _Pane())
        assert _numbers(w._prs["%1"]) == [(418, SID)]
        assert len(asked) == reads
        asked.clear()


def test_a_link_no_transcript_could_tell_goes_once_one_can(claude, monkeypatch):
    w, told = Watcher(None), None
    claude("hi")
    monkeypatch.setattr(W.transcript, "mentions", lambda *_: told)
    w._prs["%1"] = [{**PR, "number": 7, "session": "the last one"}]
    w._accumulate_prs("%1", [PR], _Pane())
    assert _numbers(w._prs["%1"]) == [(7, "the last one"), (418, SID)]
    told = False
    w._accumulate_prs("%1", [PR, {**PR, "number": 7}], _Pane())
    assert _numbers(w._prs["%1"]) == [(7, "the last one")]


def test_links_stored_before_the_check_get_it_once_at_the_restart(claude, monkeypatch):
    claude("review PR 7, then example-org/seed-swap#418")
    # 418 was linked by its number alone, before the check knew another repository's 418.
    stored = [{**PR, "session": SID, "said": True}, {**PR, "number": 7, "session": SID},
              {**PR, "number": 8},
              {**PR, "number": 9, "session": "0a1b2c3d-0000-4a6b-8c7d-9e0f1a2b3c4d"}]
    w = Watcher(None, use_llm=False)

    def restart(prs):
        w._server, w._birth["%1"] = "s", "100"
        w._checkpoints = {W.pane_key("s", "%1", "100"): {
            "fp": "old", "idle_since": None, "card": {"prs": prs, "events": []}}}
        w._restore(_Pane(), "new", 1000.0)
        return w._prs["%1"]

    w._checkpointed["%1"] = None  # as a restored card leaves it
    kept = restart(stored)
    assert "%1" not in w._checkpointed  # so the corrected set is stored
    assert [p["number"] for p in kept] == [7, 8, 9]  # 8 names no session, 9's is unreadable
    asked = []
    mentions = W.transcript.mentions
    monkeypatch.setattr(W.transcript, "mentions", lambda *a: asked.append(a[2]) or mentions(*a))
    assert restart(kept) == kept
    assert asked == [9]  # found is found


@pytest.mark.parametrize("told", ["moved first", False, None])
def test_a_moved_sessions_pr_outlives_a_transcript_that_leaves_it_out(claude, monkeypatch, told):
    claude("a conversation cut short on its way to another agent")
    w = Watcher(None, use_llm=False)
    w._prs["%1"] = [{**PR, "session": "old", "named": True}]
    if told == "moved first":
        w.carry_prs("%1", "old", "%7", SID)
    else:
        monkeypatch.setattr(W.transcript, "mentions",
                            lambda *_: w.carry_prs("%1", "old", "%7", SID) or told)
    w._accumulate_prs("%7", [PR], _Pane())
    assert _numbers(w._prs["%7"]) == [(418, SID)] and w._prs["%7"][0]["named"]


def test_a_move_confirms_no_link_its_source_could_not(claude):
    claude("which seeds need cold?")
    w = Watcher(None, use_llm=False)
    w._prs["%1"] = [{**PR, "session": "old", "named": False}]
    w.carry_prs("%1", "old", "%7", SID)
    assert _numbers(w._prs["%7"]) == [(418, SID)]
    w._accumulate_prs("%7", [PR], _Pane())
    assert not w._prs["%7"]
