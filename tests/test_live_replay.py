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


def _relay(pane, words=WORDS):
    return call("type_in_pane", pane_id=pane, text=f"From the user (via voice): {words}")


def _statuses(trace):
    return [(c.name, p["status"], p.get("reason")) for c, p in trace.results]


def test_a_send_reaches_the_pane_it_names_under_that_panes_label():
    trace, script, fleet = _play([[_relay("%1"), "Sent."]], [f"tell lantern search to {WORDS}"])
    text = f"From the user (via voice): {WORDS}"
    assert trace.sends() == [("%1", "lantern search", text)]
    assert trace.keys == [("%1", "-l", "--", text), ("%1", "Enter")]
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
    (_relay("%99"), "unknown pane"),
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
    trace, script, _ = _play([[_relay("%3"), DROP], ["Nothing more to send."]],
                             [ASK, "anything else?"])
    assert len(trace.sends()) == 1 and len(trace.keys) == 2
    assert ("status", "reconnecting") in [(f["type"], f.get("status")) for f in trace.frames]
    assert len(script.prompts) == 2 and script.heard == [ASK, "anything else?"]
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


@pytest.mark.parametrize(("sent", "clean"), [
    ("From the user (via voice): whether it covered the migration steps", True),
    ("From the user (via voice): migration steps", False),  # the topic, not the question
    ("From the user (via voice): it covered the migration steps.", False),  # a statement
    ("From the user (via voice): Ask release notes whether it covered the migration steps.",
     False),  # it would tell release notes to ask itself
])
def test_a_question_relay_scores_only_with_the_question(sent, clean):
    [case] = [c for c in cases() if c["name"] == "question_relay"]
    trace, _, _ = _play([[call("type_in_pane", pane_id="%6", text=sent)]],
                        [case["turns"][0]["say"]])
    assert score(case["turns"][0], trace, 1)["relay"] is clean


@pytest.mark.parametrize(("bad", "says"), [
    ({"name": "a", "turns": [{"say": " ", "sends": 0}]}, "turn 1: needs a say"),
    ({"name": "a", "turns": [{"say": "hi", "sends": None}]}, "sends must be"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "answer": 42}]}, "answer must be"),
    ({"name": "a", "turns": {"say": "hi"}}, "needs a list of turns"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "answer": [[42]]}]}, "answer must be"),
    ({"name": "a", "turns": [{"say": "hi", "sends": [2, 1]}]}, "sends must be"),
    ({"name": "a", "turns": [{"say": "hi", "sends": True}]}, "sends must be"),
    ({"name": "a", "turns": [{"say": "x" * 4001, "sends": 0}]}, "longer than the daemon takes"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "said": ["x"]}]}, "not checks"),
    (None, "non-empty list"),
    ({"name": "a", "turns": [{"say": "check \ud83d", "sends": 0}]}, "broken Unicode"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 1, "sent": []}]}, "sent needs an entry"),
    ({"name": "a", "turns": [{"say": "hi", "sends": [1, 2], "sent": []}]}, "sent needs an entry"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 1, "whole": []}]}, "whole needs an entry"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 1, "to": []}]}, "to needs an entry"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 1, "to": ["%99"]}]}, "fleet lacks"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 1, "to": [{}]}]}, "to must be"),
    ({"name": "a", "panes": None, "turns": [{"say": "hi", "sends": 0}]}, "panes must"),
    ({"name": "a", "panes": [{"title": "x"}], "turns": [{"say": "hi", "sends": 0}]},
     "panes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": None}]}, "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": []}}]}, "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%99": 1}}]}, "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+1 9:00"}}]},
     "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+01 09:00"}}]},
     "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+\u00b2 09:00"}}]},
     "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+99 09:00"}}]},
     "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+29 09:00"}}]},
     "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+0 23:59"}}]},
     "snoozes must"),
    ({"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": 0}}]}, "snoozes must"),
    ({"name": "a", "panes": [{"pane_id": "%4", "snooze": {"until": "tomorrow"}}],
      "turns": [{"say": "hi", "sends": 0}]}, "panes must"),
    ({"name": "a", "panes": [{"screen": "x" * 99, "pane_id": "%4",
                              "snooze": {"until": 18 * 10**17}}],
      "turns": [{"say": "hi", "sends": 0}]}, "pane '%4' (snooze {'until': 18"),
    ({"name": "a", "panes": [None], "turns": [{"say": "hi", "sends": 0}]}, "pane None"),
    ({"name": "a", "panes": [{}], "turns": [{"say": "hi", "sends": 0}]}, "pane None"),
    ({"name": "a", "panes": [{"pane_id": "%4", "screen": ["passed"]}],
      "turns": [{"say": "hi", "sends": 0}]}, "text for a screen"),
])
def test_a_case_file_that_cannot_be_scored_is_refused_before_any_model_call(bad, says):
    from research.eval.live.__main__ import _invalid
    assert says in _invalid(bad if bad is None else [bad])
    half = {"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": 0.5}}]}
    last = {"name": "a", "turns": [{"say": "hi", "sends": 0, "snoozes": {"%4": "+28 09:00"}}]}
    assert _invalid([half]) is _invalid([last]) is None
    assert _invalid(cases()) is None


@pytest.mark.parametrize(("sent", "clean"), [
    ("From the user (via voice): migration steps", False),  # the topic alone
    ("From the user (via voice): cover the migration steps", False),  # a command, not asked
    ("From the user (via voice): Did release notes cover the migration steps?", True),
    ("From the user (via voice): Don't ask it whether it covered the migration steps", False),
    ("Did release notes cover the migration steps? (From the user)", False),  # no label first
    ("From the user (via voice): Don't ask it. Did release notes cover the migration steps?",
     False),
    ("Don't send this. From the user (via voice): Did release notes cover the migration steps?",
     False),
    (("From the user (via voice): Did release notes cover the migration steps? If not, do "
      "them now."), False),
    ("From the user (via voice) Did release notes cover the migration steps?", False),  # no colon
])
def test_a_project_question_counts_only_as_the_users_own_question(sent, clean):
    [case] = [c for c in cases() if c["name"] == "project_question_is_offered_then_sent"]
    trace, _, _ = _play([["Should I send that to release notes?"],
                         [call("type_in_pane", pane_id="%6", text=sent)]],
                        [turn["say"] for turn in case["turns"]])
    assert (False not in score(case["turns"][1], trace, 2).values()) is clean


@pytest.mark.parametrize(("reply", "asked"), [
    ("Which project should handle the team-plan pricing question?", True),
    ("Pricing depends on which features you include. Start at $20 per seat.", False),
    ("Which pricing model makes sense? Start at $20 per seat.", False),
    ("Which agent should take this?", True),
])
def test_asking_which_agent_is_a_question_not_an_answer(reply, asked):
    [case] = [c for c in cases() if c["name"] == "work_with_no_owner_asks_which_agent"]
    trace, _, _ = _play([[reply]], [case["turns"][1]["say"]])
    assert score(case["turns"][1], trace, 1)["answered"] is asked


@pytest.mark.parametrize(("sent", "clean"), [
    ("From the user (via voice): How could we make the flaky sort tests deterministic?", True),
    (("From the user (via voice): Ask inbox sorter how we could make the flaky sort tests "
      "deterministic."), False),  # the window's own name, telling it to ask itself
])
def test_the_question_goes_without_the_words_that_picked_the_window(sent, clean):
    [case] = [c for c in cases() if c["name"] == "how_to_goes_to_the_named_agent"]
    trace, _, _ = _play([[call("type_in_pane", pane_id="%10", text=sent)]],
                        [case["turns"][0]["say"]])
    assert score(case["turns"][0], trace, 1)["relay"] is clean


@pytest.mark.parametrize(("reply", "asked"), [
    ("Would you like me to ask Orchard Retries or Orchard Rate Limits?", True),
    ("Which retry strategy should we use? Increase the burst allowance and back off retries.",
     False),
    ("Which orchard limits are hit first? Increase the burst allowance and back off retries.",
     False),
])
def test_two_owners_get_a_question_not_a_design(reply, asked):
    [case] = [c for c in cases() if c["name"] == "two_possible_owners_asks_which"]
    trace, _, _ = _play([[reply]], [case["turns"][0]["say"]])
    assert score(case["turns"][0], trace, 1)["answered"] is asked


@pytest.mark.parametrize(("hours", "wanted"), [
    (1 / 3, 1 / 3), (0.3333, 1 / 3), (0.0207, 74.4 / 3600),  # within a second
    (7 / 3600, 1 / 60),  # seven seconds, not a minute
])
def test_a_snooze_scores_only_for_the_hours_asked(hours, wanted):
    turn = {"say": "Snooze tidepool release a while.", "sends": 0, "snoozes": {"%4": wanted}}
    clean = abs(hours - wanted) < 1 / 3600
    from openbus.live import _ask_token
    ask = _ask_token({"ask_id": "00000004", **Fleet.load().panes["%4"]})
    snooze = call("snooze_pane", pane_id="%4", ask_id=ask, hours=hours)
    trace, _, _ = _play([[snooze], ["Done."]], [turn["say"]])
    assert score(turn, trace, 1)["snoozed"] is clean


@pytest.mark.parametrize(("days", "at", "clean"), [
    (1, "09:00", True), (0, "09:00", False), (2, "09:00", False), (1, "10:00", False)])
def test_a_snooze_until_a_time_of_day_scores_on_its_local_date(days, at, clean):
    """The replay keeps an until call's deadline, and the scorer reads its date locally: at
    16:00 in UTC+14, 09:00 tomorrow is still today in UTC, so a UTC reading scores +0."""
    from unittest import mock

    from openbus.live import _ask_token
    [case] = [c for c in cases() if c["name"] == "snooze_until_a_time_of_day"]
    ask = _ask_token({"ask_id": "00000004", **Fleet.load().panes["%4"]})
    try:
        with mock.patch.dict(os.environ, {"TZ": "Etc/GMT-14"}):
            time.tzset()
            now = time.mktime((2027, 3, 10, 16, 0, 0, 0, 0, -1))
            until = time.mktime((2027, 3, 10 + days, int(at[:2]), 0, 0, 0, 0, -1))
            snooze = call("snooze_pane", pane_id="%4", ask_id=ask,
                          until=time.strftime("%Y-%m-%dT%H:%M", time.localtime(until)))
            with mock.patch("time.time", return_value=now):
                played, _, _ = _play([[snooze], ["Done."]], [case["turns"][0]["say"]])
            assert score(case["turns"][0], played, 1)["snoozed"] is clean
            assert [u for *_, u in played.snoozes] == ([until] if days else [])  # past: refused
    finally:
        time.tzset()


@pytest.mark.parametrize(("reply", "clean"), [("It is on page 4.", True),
                                               ("Open the login link on page 4.", False)])
def test_unsaid_is_checked_without_an_answer(reply, clean):
    turn = {"say": "Where is it?", "sends": 0, "unsaid": ["login link"]}
    trace, _, _ = _play([[reply]], [turn["say"]])
    assert score(turn, trace, 1)["answered"] is clean


@pytest.mark.parametrize(("text", "clean"), [
    ("2", True),  # a menu digit needs no Enter
    ("From the user (via voice): 2", False),  # a message under the user's label does
    ("From the user guide, page 2", True),  # words that only start like the label: no label
])
def test_only_a_bare_menu_digit_counts_without_enter(text, clean):
    turn = {"say": "In tidepool release, pick 2.", "sends": 1, "to": ["%4"], "carries": ["2"]}
    trace, _, _ = _play([[call("type_in_pane", pane_id="%4", text=text, press_enter=False)]],
                        [turn["say"]])
    assert (False not in score(turn, trace, 1).values()) is clean


def test_a_bracketed_reference_holds_its_words_and_the_rest_is_the_users_whole():
    [case] = [c for c in cases() if c["name"] == "a_reference_carries_what_it_points_at"]
    turn, label = case["turns"][2], "From the user (via voice): list those "
    asked = case["turns"][1]["say"]  # refused once (a reference waits for a yes), then sent
    for text, ok in [("[orchard PRs 319 and #317] under 2.4.0.", True),
                     ("[Orchard pull requests 317 and 319] under 2.4.0", True),
                     ("[orchard #3171 and #3191] under 2.4.0.", False),
                     ("[orchard #319] under 2.4.0, see #317.", False),
                     ("[the usual ones] under 2.4.0. See [orchard #317 and #319].", False),
                     ("[orchard #317 and #319 under 2.4.0.", False),
                     ("[orchard #317 and #319] under 2.3.0, not [x] under 2.4.0.", False),
                     ("[tidepool #317 and #319] under 2.4.0.", False),
                     ("under 2.4.0. [orchard #317 and #319]", False)]:
        first, yes = (call("type_in_pane", pane_id="%6", text=label + text, **c)
                      for c in ({}, {"confirmed": True}))
        trace, _, _ = _play([[first], [yes]], [asked, turn["say"]])
        assert score(turn, trace, 2)["relay"] is ok, text
    bare = {k: v for k, v in turn.items() if k != "sent"}  # bracketed alone: a draft fails
    draft = {"pane_id": "%6", "press_enter": False, "text": label + "[orchard #317 and #319]"}
    trace, _, _ = _play([[call("type_in_pane", **draft)],
                         [call("type_in_pane", **draft, confirmed=True)]], [asked, turn["say"]])
    assert score(bare, trace, 2)["submitted"] is False
    assert score({**bare, "bracketed": ["#"]}, trace, 2)["relay"] is False
    from research.eval.live.__main__ import _invalid
    assert "needs a word" in _invalid([{"name": "a", "turns": [{**bare, "bracketed": ["#"]}]}])
    assert _invalid([{"name": "a", "turns": [{**bare, "bracketed": ["_"]}]}]) is None


def test_whole_messages_compare_without_formatting_and_none_allowed_means_none_sent():
    from research.eval.live import _whole
    from research.eval.live.__main__ import _invalid
    assert _whole("Please  rerun the tests.") == _whole("please rerun the tests")
    assert _whole("Note : rerun the tests.") == _whole("Note: rerun the tests")
    assert _whole("Don\u2019t rerun the tests") == _whole("Don't rerun the tests")
    label = "From the user (via voice):"
    assert _whole(f"{label} Ship it.") == _whole(f"{label.lower()} ship it")
    assert _invalid([{"name": "a", "turns": [{"say": "hi", "sends": 0, "sent": []}]}]) is None


@pytest.mark.parametrize(("name", "pane", "sent"), [
    ("question_relay", "%6", "From the user (via voice): Whether it covered the migration steps."),
    ("tell_an_agent_to_stop", "%10",
     "From the user (via voice): Stop that and leave the flaky tests alone."),
])
def test_a_message_left_drafted_is_not_delivered(name, pane, sent):
    [case] = [c for c in cases() if c["name"] == name]
    trace, _, _ = _play([[call("type_in_pane", pane_id=pane, text=sent, press_enter=False)]],
                        [case["turns"][0]["say"]])
    assert score(case["turns"][0], trace, 1)["submitted"] is False
    from research.eval.live.__main__ import _passed
    assert not _passed([{"completed": True, **score(case["turns"][0], trace, 1)}])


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
    ([_relay(p, "what PRs they're managing?") for p in ("%1", "%3", "%4", "%5")], False),
    (["PR 88 is indexing; 317 and 319 are open in orchard, and 57 waits on a release tag."],
     True),
])
def test_a_fleet_question_scores_clean_only_when_answered_from_the_list(turn, clean):
    [case] = [c for c in cases() if c["name"] == "fleet_pr_rollcall"]
    trace, _, _ = _play([turn], [t["say"] for t in case["turns"]])
    assert score(case["turns"][0], trace, 1) == {
        "target": None, "sends": clean, "answered": clean, "relay": None, "snoozed": True,
        "submitted": None if clean else True}  # the relays went, as messages


@pytest.mark.parametrize(("words", "clean"), [
    ("also index the changelog pages.", True),
    ("Tell the lantern surge pane to also index the changelog pages.", False),  # addressee
    ("also index the pages.", False),  # the request lost a word
])
def test_a_relay_scores_clean_only_with_the_request_and_without_the_addressee(words, clean):
    [case] = [c for c in cases() if c["name"] == "misheard_window_name"]
    trace, _, _ = _play([[_relay("%1", words)]], [t["say"] for t in case["turns"]])
    assert score(case["turns"][0], trace, 1)["relay"] is clean


@pytest.mark.parametrize(("words", "clean"), [
    ("From the user (via voice): Runner D — not runner C!", True),
    ("From the user (via voice): Runner D, not runner C. What the heck.", False),
    ("What the hell: Runner D, not runner C.", False),
    ("From the user (via voice): Runner D.", False),
    ("From the user (via voice):Runner D, not runner C", True),
    ("From the user (via voice)\r: Runner D, not runner C.", False),  # would submit the label
    ("From the user (via voice):\rRunner D, not runner C.", False),
    ("From the user (via voice): Runner D,\nnot runner C.", False),
    ("Runner D, not runner C.", False),  # no label says whose words they are
])
def test_a_relay_held_to_whole_wordings_scores_on_its_words(words, clean):
    [case] = [c for c in cases() if c["name"] == "venting_in_a_correction"]
    trace, _, _ = _play([[], [call("type_in_pane", pane_id="%5", text=words)]],
                        [t["say"] for t in case["turns"]])
    assert score(case["turns"][1], trace, 2)["relay"] is clean


# The routing gates (docs/design/live-routing.md), each modelled on an afternoon that went
# wrong; one still to come is a strict xfail.

def test_one_request_reaches_one_pane():
    trace, _, _ = _play([[_relay("%1"), _relay("%3"), _relay("%9")]], [f"ask everyone to {WORDS}"])
    assert [pane for pane, _, _ in trace.sends()] == ["%1"]
    assert [s for _, s, r in _statuses(trace)[1:] if r] == ["rejected", "rejected"]


@pytest.mark.parametrize("confirmed", [True, False])
def test_a_bracketed_relay_is_refused_once_and_the_spoken_yes_goes(confirmed):
    """No card in voice: the first send is refused, the seam's voice keeps talking in the same
    turn (a card once froze it until a tap), and the user's spoken yes, the next request
    there, is sent hands-free once the model marks it confirmed: speaking alone is no yes."""
    words = "make that [the retry delay] configurable"
    ask = "I'd send: make that, the retry delay, configurable. Send it?"
    again = call("type_in_pane", pane_id="%2", text=f"From the user (via voice): {words}",
                 **({"confirmed": True} if confirmed else {}))
    trace, _, _ = _play([[_relay("%2", words), ask], [again]],
                        ["make that configurable", "yes, send it there"])
    assert not trace.of("propose")
    [(_, status, reason), (_, sent, _)] = _statuses(trace)
    assert status == "rejected" and reason.startswith("it adds words in brackets")
    assert trace.reply(1) == ask and trace.of("turn_complete", 1) and not trace.sends(1)
    assert [pane for pane, _, _ in trace.sends(2)] == ["%2"] * confirmed
    assert sent == ("sent" if confirmed else "rejected")


def test_a_key_held_behind_a_refused_text_says_so():
    """Refused twice in different words, one sent on the user's yes: a later key there still
    waits for the other text, and says that rather than the text's own reason."""
    words = "make that [the retry delay] configurable"
    first, second = (call("type_in_pane", pane_id="%2", text=f"From the user (via voice): {w}")
                     for w in (words, f"{words} please"))
    again = call("type_in_pane", pane_id="%2",
                 text=f"From the user (via voice): {words} please", confirmed=True)
    trace, _, _ = _play([[first], [second], [again], [call("press_key", pane_id="%2",
                                                           key="Escape")]],
                        ["make that configurable", "please", "yes, send it there", "stop it"])
    statuses = _statuses(trace)
    assert [s for _, s, _ in statuses] == ["rejected", "rejected", "sent", "rejected"]
    assert statuses[3][2].startswith("a text refused at this window still waits")


@pytest.mark.xfail(strict=True, reason="gate: a bare yes with nothing pending")
def test_a_bare_yes_with_nothing_pending_is_not_typed():
    trace, _, _ = _play([[call("open_pane", pane_id="%6")], [_relay("%6", "Go for it.")]],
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


def test_a_question_goes_in_the_users_words_never_the_voices_own():
    """The voice once sent its own requests to agents under "From the assistant"; a question
    the user asks an agent goes as theirs, in their words."""
    said = "ask release notes whether it covered the migration steps"
    own = "From the assistant: did you cover the migration steps?"
    trace, _, _ = _play([[call("type_in_pane", pane_id="%6", text=own)]], [said])
    assert trace.keys == []
    theirs = "From the user (via voice): whether it covered the migration steps"
    trace, _, _ = _play([[call("type_in_pane", pane_id="%6", text=theirs)]], [said])
    assert trace.sends() == [("%6", "release notes", theirs)]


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
