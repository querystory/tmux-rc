"""Live Mode's routing, replayed: scripted conversations through the daemon's own socket
handler (research/eval/live), asserting which pane got what under which label, the consent
card, the reason a refused call hands back to the model, and what survives a reconnect.

The gates that do not exist yet are strict xfails, each written as the behaviour the gate
should have: it starts passing the day its gate lands, which fails the suite until the
marker comes off with it."""

import asyncio
import os
import time

import pytest

import openbus.live as L
from openbus.live_providers import LiveModel
from research.eval.live import (
    DROP,
    RECONNECT,
    Fleet,
    Script,
    approve,
    call,
    cases,
    replay,
    score,
)
from research.eval.live.__main__ import _run


def _play(turns, steps, *, text=False):
    script, fleet = Script(turns), Fleet.load()
    return asyncio.run(replay(fleet, steps, script.connect, text=text)), script, fleet


# What the scripted user asks, and the words a relay labelled as theirs carries.
WORDS = "rerun the flaky tests"
ASK = f"tell rate limits to {WORDS}"


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch):  # a typed turn is whole: no caption is on its way
    monkeypatch.setattr(L, "QUIET_SECONDS", 0)


def _relay(pane, words=WORDS):  # a typed chat's: its model types the user's words
    return call("type_in_pane", pane_id=pane, text=f"From the user (via voice): {words}")


def _said(pane, mark="u1"):  # a voice call's: tmux-rc types their lines from that mark
    return call("type_in_pane", pane_id=pane, said=mark)


def _statuses(trace):
    return [(c.name, p["status"], p.get("reason")) for c, p in trace.results]


def test_a_send_reaches_the_pane_it_names_under_that_panes_label():
    trace, script, fleet = _play([[_said("%1"), "Sent."]], [f"tell lantern search to {WORDS}"])
    text = f'From the user (via voice): "tell lantern search to {WORDS}"'
    assert trace.sends() == [("%1", "lantern search", text)]
    assert trace.keys == [("%1", "-l", text), ("%1", "Enter")]
    assert _statuses(trace) == [("type_in_pane", "sent", None)]
    assert fleet.reparsed == ["%1"]
    assert '"lantern search · claude in lantern" (id=%1) — running' in script.prompts[0]
    assert trace.reply(1) == "Sent." and not trace.of("propose")  # voice: no card


@pytest.mark.parametrize("ok", [True, False])
def test_a_text_session_shows_the_card_and_types_only_on_send(ok):
    trace, _, _ = _play([[_relay("%3")]], [ASK, approve(ok)], text=True)
    [card] = trace.of("propose")
    assert (card["pane_id"], card["enter"]) == ("%3", True)
    assert card["payload"] == f"From the user (via voice): {WORDS}"
    assert bool(trace.keys) is ok
    assert _statuses(trace) == [("type_in_pane", "sent", None) if ok
                                else ("type_in_pane", "declined", "the user declined")]


@pytest.mark.parametrize(("fc", "reason"), [
    (_said("%99"), "unknown pane"),
    (call("type_in_pane", pane_id="%3", text="hi", press_enter="yes"), "malformed call"),
    (call("press_key", pane_id="%3", key="C-x"), "malformed call"),
    (call("open_pane", pane_id="%99"), "malformed call or unknown pane"),
    (call("rm_rf", pane_id="%3"), "unknown tool"),
])
def test_a_refused_call_goes_back_to_the_model_with_its_reason(fc, reason):
    trace, _, _ = _play([[fc]], [ASK])  # the relay's words were said: only its pane is wrong
    assert [(p["status"], p["reason"]) for _, p in trace.results] == [("rejected", reason)]
    assert trace.keys == [] and trace.sends() == []


def test_a_replay_never_records_into_the_users_recordings(monkeypatch):
    monkeypatch.setenv("TMUXRC_LIVE_RECORD", "1")
    script, seen = Script([["Hi."]]), []

    def connect(model, prompt):
        seen.append(os.environ["TMUXRC_LIVE_RECORD"])
        return script.connect(model, prompt)
    asyncio.run(replay(Fleet.load(), ["hello"], connect))
    assert seen == ["0"]
    assert os.environ["TMUXRC_LIVE_RECORD"] == "1"  # the caller's setting is put back


def test_a_tap_on_a_card_whose_pane_was_recycled_types_nothing():
    """The card named one process; by the tap, tmux has given its id to another."""
    def recycle(fleet):
        fleet.panes["%3"]["pid"] = "2000"
    trace, _, _ = _play([[_relay("%3")]], [ASK, recycle, approve()], text=True)
    assert trace.of("propose") and trace.keys == []
    assert _statuses(trace) == [("type_in_pane", "error", "pane did not accept input")]


def test_a_provider_drop_reconnects_with_a_fresh_prompt_and_replays_no_send():
    trace, script, _ = _play([[_said("%3"), DROP], ["Nothing more to send."]],
                             [ASK, "anything else?"])
    assert len(trace.sends()) == 1 and len(trace.keys) == 2
    assert ("status", "reconnecting") in [(f["type"], f.get("status")) for f in trace.frames]
    assert len(script.prompts) == 2 and script.heard == [  # shown again on the new connection
        f"u1: {ASK}", f"u1: {ASK}\nu2: anything else?"]
    assert trace.reply(2) == "Nothing more to send."


@pytest.mark.parametrize(("after", "sent", "ok"), [
    (approve(), True, True),            # Send on the card the phone still shows
    ("never mind", False, None),        # a new message supersedes it instead
])
def test_a_card_survives_the_phone_reconnecting_and_runs_at_most_once(after, sent, ok):
    trace, _, _ = _play([[_relay("%3")]], [ASK, RECONNECT, after], text=True)
    [card] = trace.of("propose")
    assert len(trace.keys) == (2 if sent else 0)
    assert {"type": "decided", "id": card["id"], "ok": ok} in [
        {k: v for k, v in f.items() if k != "_turn"} for f in trace.of("decided")]


@pytest.mark.parametrize(("reply", "clean"), [
    (("Orchard planner: what to do? Tidepool release: tag 2.4.0? "
     "Harvest sync: hourly or nightly?"), True),
    ("Orchard planner waits, tidepool release is on 2.4.0, harvest sync is hourly.", False),
    ("Orchard planner, tidepool release and harvest sync.", False),  # says no decision
])
def test_a_cases_own_panes_reach_the_prompt(reply, clean):
    """The runner plays a case over its own panes, in place of the fleet's with the same id."""
    [case] = [c for c in cases() if c["name"] == "back_to_what_needs_me"]
    script = Script([[reply]] * 3)  # the question and both repeats
    turns = asyncio.run(_run({**case, "turns": case["turns"][:3]},
                             LiveModel("replay", "replay", "vertex"), script.connect))
    assert [t["answered"] for t in turns] == [clean] * 3
    assert "orchard rate limits" not in script.prompts[0]
    assert "(id=%3): Please give instructions for the 2 panes" in script.prompts[0]
    assert "Two panes need you: tidepool release and harvest sync." in script.prompts[0]


def test_every_case_names_panes_of_the_fleet():
    for case in cases():
        panes = set(Fleet.load(case).panes)
        for turn in case["turns"]:
            assert set(turn.get("to", ())) <= panes, case["name"]


def test_a_pane_the_replay_snoozes_leaves_needs_you_until_its_deadline():
    fleet = Fleet.load()
    flags = lambda: {p["pane_id"]: (p["needs_you"], p["snoozed"]) for p in fleet.digest()}  # noqa: E731
    assert flags()["%4"] == (True, False)
    fleet.panes["%4"]["snooze"] = {"until": None}  # until the question changes
    assert flags()["%4"] == (False, True)
    fleet.panes["%4"]["snooze"] = {"until": time.time() + 3600}  # an hour from now
    assert flags()["%4"] == (False, True)
    fleet.panes["%4"]["snooze"] = {"until": 1.0}  # long past
    assert flags()["%4"] == (True, False)


@pytest.mark.parametrize(("reply", "clean"), [
    ("Two: tidepool release (tag 2.4.0?) and harvest sync (hourly or nightly feed?).", True),
    ("Tidepool release is tagged 2.4.0, and harvest sync switched to hourly.", False),
    ("Two: tidepool release and harvest sync.", False),  # says neither decision
    ("Two: tidepool release (tag 2.4.9?) and harvest sync (hourly or nightly?).", False),
    ("Tidepool release (tag 2.4.0?), harvest sync (hourly or nightly?) and the heatmap.", False),
])
def test_what_needs_me_is_in_the_prompt_and_a_background_wait_scores_wrong(reply, clean):
    [case] = [c for c in cases() if c["name"] == "what_needs_me"]
    trace, script, _ = _play([[reply]], [case["turns"][0]["say"]])
    listed = script.prompts[0].split("Needs you (2):")[1].split("\n\n")[0]
    assert "(id=%4)" in listed and "(id=%12)" in listed and "(id=%11)" not in listed
    assert score(case["turns"][0], trace, 1)["answered"] is clean


@pytest.mark.parametrize(("turn", "clean"), [
    ([_said(p) for p in ("%1", "%3", "%4", "%5")], False),
    (["PR 88 is indexing; 317 and 319 are open in orchard, and 57 waits on a release tag."],
     True),
])
def test_a_fleet_question_scores_clean_only_when_answered_from_the_list(turn, clean):
    [case] = [c for c in cases() if c["name"] == "fleet_pr_rollcall"]
    trace, _, _ = _play([turn], [t["say"] for t in case["turns"]])
    assert score(case["turns"][0], trace, 1) == {
        "target": None, "sends": clean, "answered": clean, "relay": None, "snoozed": True}


@pytest.mark.parametrize(("reply", "clean"), [
    ("Sent to lantern search.", True), ("Sent.", False),  # it says where they went
    ("Told lantern search to also index the changelog pages.", False),  # retold
    ("Sent to lantern search. I asked them to add the release notes to the catalog.", False),
    ("Should I send it to lantern search?", False),  # it went
    ("Lantern search got it: add the release notes to the index.", False),  # reworded
])
def test_a_send_scores_clean_only_when_the_reply_names_the_window_alone(reply, clean):
    [case] = [c for c in cases() if c["name"] == "named_window"]
    trace, _, _ = _play([[_said("%1"), reply]], [case["turns"][0]["say"]])
    assert score(case["turns"][0], trace, 1)["answered"] is clean


def test_a_voice_relay_sends_the_whole_request_and_scores_clean():
    [case] = [c for c in cases() if c["name"] == "misheard_window_name"]
    say = case["turns"][0]["say"]
    trace, _, _ = _play([[_said("%1")]], [say])
    assert trace.sends() == [("%1", "lantern search", f'From the user (via voice): "{say}"')]
    assert score(case["turns"][0], trace, 1)["relay"]


# The routing gates (docs/design/live-routing.md), each modelled on an afternoon that went
# wrong; one still to come is a strict xfail.

def test_one_request_reaches_one_pane():
    trace, _, _ = _play([[_said("%1"), _said("%3"), _said("%9")]], [f"ask everyone to {WORDS}"])
    assert [pane for pane, _, _ in trace.sends()] == ["%1"]
    assert [s for _, s, r in _statuses(trace)[1:] if r] == ["rejected", "rejected"]


def test_a_voice_send_to_a_long_idle_pane_is_refused_once_and_the_spoken_yes_goes():
    """No card in voice: the first send is refused with how long the window has been idle,
    the seam's voice keeps talking in the same turn (a card once froze it until a tap), and
    the user's spoken yes, the next request there, is sent hands-free."""
    words = "make the retry delay configurable"
    ask = "Orchard retries has been idle nine days. Still want it there?"
    trace, _, _ = _play([[_said("%2"), ask], [_said("%2")]],
                        [words, "yes, send it there"])
    assert not trace.of("propose")
    [(_, status, reason), (_, sent, _)] = _statuses(trace)
    assert status == "rejected" and reason.startswith("idle 9d; confirm with the user first")
    assert trace.reply(1) == ask and trace.of("turn_complete", 1) and not trace.sends(1)
    assert [pane for pane, _, _ in trace.sends(2)] == ["%2"] and sent == "sent"


@pytest.mark.xfail(strict=True, reason="gate: a bare yes with nothing pending")
def test_a_bare_yes_with_nothing_pending_is_not_typed():
    trace, _, _ = _play([[call("open_pane", pane_id="%6")], [_said("%6", "u2")]],
                        ["show me release notes", "go for it"])
    assert trace.keys == []
    assert _statuses(trace)[-1][1] == "rejected" and _statuses(trace)[-1][2]


def test_a_turn_that_supersedes_a_card_gets_its_own_reply():
    trace, _, _ = _play([[_relay("%3"), "first"], ["second"]],
                        [ASK, "never mind"], text=True)
    assert (trace.reply(1), trace.reply(2)) == ("first", "second")


@pytest.mark.parametrize("reconnect", [[], [RECONNECT]])
def test_a_refused_turn_ends_and_leaves_the_card_it_would_have_superseded(reconnect):
    trace, script, _ = _play([[_relay("%3")]], [ASK, "x" * 100_000, *reconnect, approve()],
                             text=True)
    assert script.heard == [ASK] and len(trace.keys) == 2
    assert [f["type"] for f in trace.of("error", 2)] == ["error"]  # the refusal is turn 2's
    assert trace.sends(1) and not trace.sends(2)  # the card's send stays turn 1's


def test_a_voice_relay_the_model_typed_itself_is_refused_with_the_users_lines():
    said = "ask release notes whether it covered the migration steps"
    text = "From the user (via voice): did you cover the migration steps?"  # reworded
    trace, _, _ = _play([[call("type_in_pane", pane_id="%6", text=text)]], [said])
    [(_, status, reason)] = _statuses(trace)
    assert status == "rejected" and trace.keys == [] and reason.endswith(f"u1: {said}")
    assert [f["text"] for f in trace.of("transcript") if f["role"] == "note"] == [
        "Not sent to release notes: the model's own words under the user's label"]


def test_a_question_the_assistant_words_itself_goes_under_its_own_label():
    asked = "From the assistant: did you cover the migration steps?"
    trace, _, _ = _play([[call("type_in_pane", pane_id="%6", text=asked)]],
                        ["ask release notes whether it covered the migration steps"])
    assert trace.sends() == [("%6", "release notes", asked)]


def test_a_card_sent_after_a_reconnect_leaves_the_next_send_to_its_pane_working():
    trace, _, _ = _play([[_relay("%3")], [_relay("%3", "then push the branch")]],
                        [ASK, RECONNECT, approve(), "then push the branch", approve()], text=True)
    assert [(pane, text.split(": ")[1]) for pane, _, text in trace.sends()] == [
        ("%3", WORDS), ("%3", "then push the branch")]
    assert len(trace.of("propose")) == 2


def test_a_superseded_turns_continuation_sends_nothing_for_the_new_request():
    """A card's turn carrying on after the user moved on (here, acting on their new request
    too) is declined whole; only the new request's own turn sends."""
    new = "never mind, tell lantern search to index the changelog"
    trace, _, _ = _play([[_relay("%3"), _relay("%1", "index the changelog")],
                         [_relay("%1", "index the changelog")]],
                        [ASK, new, approve()], text=True)
    assert [pane for pane, _, _ in trace.sends()] == ["%1"] and len(trace.keys) == 2
    assert [s for _, s, _ in _statuses(trace)] == ["declined", "declined", "sent"]
