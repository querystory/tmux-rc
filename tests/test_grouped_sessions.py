"""A pane shared by a tmux session GROUP must produce exactly one entry.

`tmux new-session -t <name>` makes a session that SHARES the group's windows, and
`list-panes -a` reports per session — so one pane arrives once per group member, every
copy carrying the same pane id. That id keys the watcher's buffers and every UI card, so
the copies collide rather than merely repeat (issue: a phone deck of identical cards).
"""

import pytest

from openbus import tmux
from openbus.tmux import Pane, dedupe_grouped, find_pane, list_panes

FIELDS = 20  # _PANE_FMT width; Pane(*parts) is positional


def _row(session, pane_id, attached="0", window="claude"):
    return (f"{session}\t0\t{window}\t0\t{pane_id}\tnode\tt\t"
            f"/home/x/proj\t111\t1\t1\t\t{attached}\t\t\t\t80\t24\t0\t0")


ATTACHED_LAST = [_row("gtm-1", "%0"), _row("gtm-0", "%0", attached="1")]


def _tmux(monkeypatch, rows):
    monkeypatch.setattr(tmux, "_run", lambda args: "\n".join(rows))


@pytest.mark.parametrize(("rows", "shown"), [
    # The regression: two sessions in one group turned every pane into two cards.
    ([_row("gtm-0", "%0", attached="1"), _row("gtm-1", "%0")], [("gtm-0", "%0")]),
    # The card names the session you would actually land in, whichever order tmux happens
    # to emit the group in.
    (ATTACHED_LAST, [("gtm-0", "%0")]),
    # #{session_attached} is tmux's client COUNT, not a flag — attach a second terminal and
    # it reads "2". Comparing it to "1" filed the pane under the UNATTACHED member.
    ([_row("gtm-1", "%0"), _row("gtm-0", "%0", attached="2")], [("gtm-0", "%0")]),
    # Two attached members: keep the first, don't thrash between them.
    ([_row("gtm-0", "%0", attached="1"), _row("gtm-1", "%0", attached="3")], [("gtm-0", "%0")]),
    # No member attached: pick deterministically rather than arbitrarily.
    ([_row("gtm-1", "%0"), _row("gtm-0", "%0")], [("gtm-1", "%0")]),
    # Replacing a row must not move the pane to the end, or the deck reshuffles whenever
    # you attach somewhere else.
    ([_row("gtm-1", "%0"), _row("misc", "%9"), _row("gtm-0", "%0", attached="1")],
     [("gtm-0", "%0"), ("misc", "%9")]),
    # The ordinary case: no groups, nothing collapsed.
    ([_row("a", "%1"), _row("b", "%2"), _row("c", "%3")], [("a", "%1"), ("b", "%2"), ("c", "%3")]),
], ids=["group-collapses-to-one-pane", "attached-member-names-it", "two-clients-is-attached",
        "first-attached-wins", "unattached-keeps-the-first", "position-survives", "no-groups"])
def test_a_group_shows_each_pane_once(monkeypatch, rows, shown):
    _tmux(monkeypatch, rows)
    assert [(p.session, p.id) for p in dedupe_grouped(list_panes())] == shown


def test_row_width_matches_the_format(monkeypatch):
    """_row must stay in step with _PANE_FMT, or these tests silently skip every line."""
    assert len(_row("s", "%1").split("\t")) == tmux._PANE_FMT.count("\t") + 1 == FIELDS
    assert isinstance(Pane(*_row("s", "%1").split("\t")), Pane)


def test_a_grouped_session_is_still_addressable_by_its_own_name(monkeypatch):
    """The regression in the FIRST cut of this fix: deduping inside list_panes() made
    every non-surviving member invisible to name resolution, so `TMUXRC_TARGET=gtm-1:0`
    silently watched nothing and /api/windows rejected a session that plainly exists.
    A grouped session is a real session with a real name — only the DECK dedupes."""
    _tmux(monkeypatch, [_row("gtm-0", "%0", attached="1"), _row("gtm-1", "%0")])
    assert find_pane("gtm-0:0") is not None
    assert find_pane("gtm-1:0") is not None
    # …and the raw rows keep both names, which is what /api/windows validates against.
    assert {p.session for p in list_panes()} == {"gtm-0", "gtm-1"}


def test_another_tools_internal_sessions_are_not_listed(monkeypatch):
    """tmux-ide keeps its own sessions (chrome, app host, a grouped view per viewer) on
    the same server: no cards, no reads, while a session merely starting with "_" stays."""
    _tmux(monkeypatch, [_row("_tmux-ide-chrome", "%1", window="sleep"),
                        _row("_tmux-ide-view-v1-0a1b-2c", "%2"), _row("work", "%2"),
                        _row("_notes", "%3")])
    assert [(p.session, p.id) for p in list_panes()] == [("work", "%2"), ("_notes", "%3")]


def test_the_watcher_publishes_one_card_per_pane(monkeypatch):
    """The deck is what this whole fix is for, so assert it end-to-end: two grouped
    sessions sharing a pane must reach _publish_states as ONE entry. Without this, the
    watcher could quietly stop deduping and only the helper's own tests would notice."""
    from openbus import watcher as W

    shared = [Pane("gtm-0", "0", "claude", "0", "%0", "node", "t", "/x", "1",
                   "1", "1", "", "1"),
              Pane("gtm-1", "0", "claude", "0", "%0", "node", "t", "/x", "1",
                   "1", "1", "", "0")]
    monkeypatch.setattr(W.tmux, "server_running", lambda: True)
    monkeypatch.setattr(W.tmux, "list_panes", lambda: shared)
    monkeypatch.setattr(W.tmux, "active_pane_id", lambda: "%0")

    w = W.Watcher(None, use_llm=False)
    monkeypatch.setattr(w, "_pane_event", lambda *a, **k: None)
    monkeypatch.setattr(w, "_maybe_bootstrap", lambda panes: None)
    published = []
    monkeypatch.setattr(w, "_publish_states", lambda states, **_kwargs: published.append(states))

    w._tick()
    assert [s["pane_id"] for s in published[-1]] == ["%0"]
    assert published[-1][0]["session"] == "gtm-0"  # the attached member names it


def test_a_pane_id_target_resolves_to_the_attached_member(monkeypatch):
    """A pane ID names a PANE, so it must land on the same row the deck shows, even when
    tmux emits the unattached member first — otherwise TMUXRC_TARGET=%0 stamps its single
    card with a session nobody is looking at."""
    _tmux(monkeypatch, ATTACHED_LAST)
    assert find_pane("%0").session == "gtm-0"


def test_a_session_qualified_target_still_names_its_own_session(monkeypatch):
    """The other half: an address names a SESSION, so it must keep resolving to that
    session's row — that is what makes a grouped session addressable at all."""
    _tmux(monkeypatch, ATTACHED_LAST)
    assert find_pane("gtm-1:0").session == "gtm-1"
    assert find_pane("gtm-0:0").session == "gtm-0"


def test_no_target_picks_the_attached_member(monkeypatch):
    """Defaulting to the first pane should default to the row the deck would show."""
    _tmux(monkeypatch, ATTACHED_LAST)
    assert find_pane(None).session == "gtm-0"


def test_a_label_target_also_follows_the_deck(monkeypatch):
    """A window LABEL names a window, not a session, and a group shares windows — so a
    label must resolve to the attached member exactly as a pane id does. Only a
    session-qualified address spells out which session it means."""
    _tmux(monkeypatch, [_row("gtm-1", "%0", window="Resolve PR 38"),
                        _row("gtm-0", "%0", attached="1", window="Resolve PR 38")])
    assert find_pane("Resolve PR 38").session == "gtm-0"
    assert find_pane("Resolve PR 38.0").session == "gtm-0"
    # …while the spelled-out address still names its own session.
    assert find_pane("gtm-1:0").session == "gtm-1"


def test_the_live_model_check_samples_a_shared_pane_once(monkeypatch):
    """`verify_model --live` prints panes to a human and pays per classification, so a
    shared pane must be sampled once. Guarded here because the cost of the regression —
    duplicate output, duplicate Vertex calls — is invisible until the bill arrives."""
    import scripts.verify_model as V

    _tmux(monkeypatch, ATTACHED_LAST)
    monkeypatch.setattr(V.tmux, "capture_pane", lambda pane_id, mark_dim=False: "")
    seen = []
    monkeypatch.setattr(V, "classify", lambda pane, cap, llm: seen.append(pane) or {})
    monkeypatch.setattr(V, "CASES", [])
    monkeypatch.setattr("sys.argv", ["verify_model", "--live"])

    V.main()
    assert [p.session for p in seen] == ["gtm-0"]
