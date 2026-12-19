"""PR associations are semantic classifier evidence accumulated for a pane lifetime."""

import json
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
