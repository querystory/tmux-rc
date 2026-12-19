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


def refs(prs):
    """The PRs without when each was first seen (watcher._accumulate_prs)."""
    return [{k: v for k, v in pr.items() if k != "seen"} for pr in prs]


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
    assert refs(first["prs"]) == [{"repo": "example-org/example-app", "number": 4955}]
    assert first["working_prs"] == refs(first["prs"])  # what this read works on (pr_titles.shown)

    listed = w._tick_pane(pane)
    assert listed["prs"] == first["prs"]

    second = w._tick_pane(pane)
    assert refs(second["prs"]) == [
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
    monkeypatch.setattr(pr_titles, "fetch_pr", lambda repo, number, _stop, seen: looked.append(
        (number, seen)) or ({"title": "Pots", "state": "OPEN"} if number == 7
                            else {"title": None, "state": "MISSING"}))
    w = Watcher(None, use_llm=True)
    w._forced_this_tick = set()
    pane = _Pane()
    card = w._finish(dict(w._tick_pane(pane)), pane)
    assert refs(card["asked_prs"]) == asked  # shown while they are looked up
    for future in list(w._pr_titles._pending.values()):
        future.result()
    assert sorted(looked) == [(7, card["parsed_at"]), (8, card["parsed_at"])]
    before = W.Watcher._deck_fp([card])
    card = w._finish(card, pane)
    assert W.Watcher._deck_fp([card]) != before  # the phone hears of it at once
    assert refs(card["asked_prs"]) == [{**asked[0], "title": "Pots", "draft": False,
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
    assert refs(w._prs["%1"]) == [{"repo": "example-org/example-app", "number": 4955}]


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
    assert refs(w._prs["%1"][-2:]) == [
        {"repo": "example-org/example-app", "number": 1},
        {"repo": "example-org/example-app", "number": 1000},
    ]
    assert not any(p["number"] == 2 for p in w._prs["%1"])
    first = w._prs["%1"][-2]["seen"]
    w._accumulate_prs("%1", [{"repo": "example-org/example-app", "number": 1}])
    assert w._prs["%1"][-1]["seen"] == first  # when it was first seen, not last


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

    assert refs(w._prs["%1"]) == [{"repo": "example-org/example-app", "number": 4955}]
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
    assert refs(w._tick_pane(pane)["prs"]) == [{"repo": "acme/shop", "number": 817}]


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
    claude("review PR 7")
    stored = [{**PR, "session": SID}, {**PR, "number": 7, "session": SID}, {**PR, "number": 8},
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
    w._prs["%1"] = [{**PR, "session": "old", "said": True}]
    if told == "moved first":
        w.carry_prs("%1", "old", "%7", SID)
    else:
        monkeypatch.setattr(W.transcript, "mentions",
                            lambda *_: w.carry_prs("%1", "old", "%7", SID) or told)
    w._accumulate_prs("%7", [PR], _Pane())
    assert _numbers(w._prs["%7"]) == [(418, SID)] and w._prs["%7"][0]["said"]


def test_a_move_confirms_no_link_its_source_could_not(claude):
    claude("which seeds need cold?")
    w = Watcher(None, use_llm=False)
    w._prs["%1"] = [{**PR, "session": "old", "said": False}]
    w.carry_prs("%1", "old", "%7", SID)
    assert _numbers(w._prs["%7"]) == [(418, SID)]
    w._accumulate_prs("%7", [PR], _Pane())
    assert not w._prs["%7"]
