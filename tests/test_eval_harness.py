"""Offline guards for the prompt-eval harness (research/eval) — the SCORING logic and
CORPUS integrity, with NO Vertex calls (stub llm_fns), so `make test` / CI protect the
harness itself without needing credentials or network. The live model runs are the
harness's job; these tests keep its plumbing honest."""

import json
import multiprocessing
import os
import sys
import time
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from types import SimpleNamespace

import pytest

from openbus import classify as classifier
from openbus.agents import AGENTS
from research.eval import __main__ as cli
from research.eval.harness import (
    _JUDGE_SYSTEM,
    _SUMMARY_JUDGE_SYSTEM,
    Sample,
    evaluate,
    load_corpus,
    score_structured,
)

_VALID_ACTIVITY = {"running", "waiting", "idle", "compacting", "quota_blocked"}
_VALID_TOOL = {*AGENTS, "shell", "unknown"}


def _sample(**expected) -> Sample:
    return Sample(
        name="t", description="", current_command="node",
        capture="●\n❯", expected=expected,
    )


def _assert_misses(got, expected, field):
    """The score fails `got` and names `field` as the reason."""
    ok, diffs = score_structured(got, expected)
    assert not ok and any(field in d for d in diffs), (got, diffs)


def _recording_judge():
    """A judge that passes everything, and the system prompts it was given."""
    seen = []

    def judge(system, text):
        seen.append(system)
        return {"verdict": "PASS", "reason": "same situation"}
    return judge, seen


def test_new_samples_take_a_number_of_their_own():
    """Two branches taking the same next number leave "sample 129" naming two screens.
    The repeats up to 105 predate this check and keep their names."""
    numbers = [s.name.split("_")[0] for s in load_corpus()]
    assert not {n for n in numbers if n.isdigit() and int(n) > 105 and numbers.count(n) > 1}


def test_structured_exact_match_passes():
    ok, diffs = score_structured(
        {"tool": "claude", "activity": "idle"},
        {"tool": "claude", "activity": "idle"},
    )
    assert ok and diffs == []


def test_an_optional_working_pr_may_be_missed_but_nothing_unlisted_passes():
    pr = {"repo": "acme/app", "number": 7}
    expected = {"working_prs": [{**pr, "optional": True}, {"repo": "acme/app", "number": 8}]}
    assert score_structured({"working_prs": [{"repo": "acme/app", "number": 8}]}, expected)[0]
    assert score_structured({"working_prs": [pr, {"repo": "acme/app", "number": 8}]}, expected)[0]
    assert not score_structured({"working_prs": [pr]}, expected)[0]
    assert not score_structured({"working_prs": [{"repo": "acme/demo", "number": 8},
                                                 {"repo": "acme/app", "number": 8}]}, expected)[0]


def test_a_questions_prs_are_scored_in_the_order_it_names_them():
    a, b, c = ({"repo": "acme/app", "number": n} for n in (1, 2, 3))
    expected = {"question": {"answer_style": "text", "prs": [a, {**b, "optional": True}, c]}}
    def asked(*prs):
        return {"question": {"answer_style": "text", "prs": list(prs)}}
    assert score_structured(asked(a, b, c), expected)[0]
    assert score_structured(asked(a, c), expected)[0]  # the optional one left out
    ok, diffs = score_structured(asked(c, a), expected)
    want = [("acme/app", n) for n in (1, 2, 3)]
    assert not ok and diffs == [f"prs: got {want[::-2]!r} want {want!r}"]  # as returned
    assert not score_structured(asked(a), expected)[0]


def test_successful_parse_model_and_cost_expectations_are_opt_in():
    assert score_structured({"parse_ok": False}, {})[0]
    assert score_structured({}, {"parse_ok": True})[0]
    assert not score_structured({"parse_ok": False}, {"parse_ok": True})[0]
    assert score_structured({"model": "GPT-6.1-Sol"}, {"model": "GPT-6.1-Sol"})[0]
    assert not score_structured({"model": "old-model"}, {"model": "GPT-6.1-Sol"})[0]
    assert score_structured({"cost": "$0.09"}, {})[0]
    assert not score_structured({"cost": "$0.09"}, {"cost": "$0.09 (sub)"})[0]


def test_structured_scalar_mismatch_fails():
    _assert_misses({"activity": "waiting"}, {"activity": "idle"}, "activity")


def test_question_scored_by_shape_not_prose():
    # Same shape (menu) with wildly different prompt text still matches — prose is the
    # judge's job, not the structured check.
    assert score_structured({"question": {"prompt": "Run tests?", "answer_style": "menu"}},
                            {"question": {"answer_style": "menu"}})[0]
    # answer_style mismatch DOES fail (text vs menu is behavior).
    _assert_misses({"question": {"answer_style": "text"}},
                   {"question": {"answer_style": "menu"}}, "question")


def test_question_presence_mismatch_fails():
    # A spurious question (the #85 over-fire) must be caught: candidate has one, expected
    # has none.
    _assert_misses({"question": {"answer_style": "text"}}, {"activity": "idle"}, "question")


def test_an_optional_question_may_be_missed_but_not_misshapen():
    optional = {"question": {"answer_style": "text", "optional": True}}
    assert score_structured({}, optional)[0]
    assert score_structured({"question": None}, optional)[0]
    assert score_structured({"question": {"answer_style": "text"}}, optional)[0]
    assert not score_structured({"question": {"answer_style": "menu"}}, optional)[0]
    pinned = {"question": {"answer_style": "text", "options": ["go"], "optional": True}}
    assert not score_structured({"question": {"answer_style": "text", "options": []}}, pinned)[0]
    assert not score_structured({}, {"question": {"answer_style": "text"}})[0]


def test_prompt_is_pins_the_quoted_line():
    want = {"question": {"prompt_is": "Decisions for you:"}}
    assert score_structured({"question": {"prompt": " Decisions for you:\n"}}, want)[0]
    assert not score_structured({"question": {"prompt": "Run the trial?"}}, want)[0]
    assert not score_structured({}, want)[0]


def test_empty_question_dict_counts_as_present():
    # A bare {} question is truthy to the web UI (renders a broken question view), so it
    # must NOT score as absent: candidate {} vs expected-absent is a mismatch.
    _assert_misses({"question": {}}, {"activity": "idle"}, "question")


def test_rewind_and_tasks_scored_by_presence():
    assert score_structured({"rewind": {"entries": []}}, {"rewind": {"present": True}})[0]
    _assert_misses({}, {"tasks": [{"text": "x"}]}, "tasks")


def test_tables_is_scored_only_where_a_sample_names_it():
    """Opt-in presence: a sample that names `tables` asserts it either way, and one that
    doesn't stays unconstrained — otherwise adding the field would fail every existing
    sample on a claim it never made."""
    table = [{"headers": ["#", "edit"], "rows": [["1", "resolve the conflict"]]}]
    assert not score_structured({}, {"tables": True})[0]          # wanted, absent
    assert score_structured({"tables": table}, {"tables": True})[0]
    assert not score_structured({"tables": table}, {"tables": False})[0]  # unwanted
    # Silent sample: the model may emit tables or not, and neither is a regression.
    assert score_structured({"tables": table}, {})[0]
    assert score_structured({}, {})[0]


def test_links_require_each_expected_url_whole():
    want = {"links": ["https://auth.example.com/login?state=abc"]}
    whole = {"links": [{"href": "https://example.com/x"}, {"href": want["links"][0]}]}
    assert score_structured(whole, want)[0]
    assert score_structured({"links": [whole["links"][0]] * 3 + whole["links"][1:]}, want)[0]
    assert not score_structured({"links": [{"href": want["links"][0][:-3]}]}, want)[0]
    hidden = {"links": [{"href": f"https://example.com/{i}"} for i in range(3)] + whole["links"]}
    for malformed in ({"links": [{"href": []}]}, {"links": 3}, {"links": "x"}, hidden):
        assert not score_structured(malformed, want)[0]


def test_copyable_texts_pin_the_exact_payload():
    want = {"copyables": True, "copyable_texts": ["a\n  b"]}
    assert score_structured({"copyables": [{"text": "a\n  b"}]}, want)[0]
    assert not score_structured({"copyables": [{"text": "a; b"}]}, want)[0]  # re-typed
    assert not score_structured({}, want)[0]


def test_an_unrenderable_tables_value_does_not_count_as_the_list():
    """Nothing validates the model's `tables` (JSON mime type, no schema), and the phone
    draws only table objects carrying rows. A truthy-but-undrawable value would otherwise
    score as "the list travelled" while the screen still shows the question alone."""
    for junk in ("1. resolve the conflict", {}, [{}], [{"rows": []}], [{"title": "edits"}],
                 [{"rows": "1. resolve the conflict"}], [{"rows": ["not a row"]}],
                 [{"rows": [{"text": "edit 1"}]}], [{"rows": [[]]}], [{"rows": {"1": "resolve"}}]):
        _assert_misses({"tables": junk}, {"tables": True}, "tables")


def test_evaluate_pass_requires_both_struct_and_judge():
    s = _sample(tool="claude", activity="idle", headline="idle at prompt")
    good = lambda system, text: {"tool": "claude", "activity": "idle", "headline": "at the box"}  # noqa: E731
    judge_pass = lambda system, text: {"verdict": "PASS", "reason": "same"}  # noqa: E731
    judge_fail = lambda system, text: {"verdict": "FAIL", "reason": "different"}  # noqa: E731

    assert evaluate(s, good, judge_pass).passed
    r = evaluate(s, good, judge_fail)
    assert not r.passed and r.struct_ok and not r.judge_ok  # judge alone can fail it


def test_judge_no_verdict_is_a_fail_not_a_pass():
    s = _sample(tool="claude", activity="idle", headline="x")
    good = lambda system, text: {"tool": "claude", "activity": "idle", "headline": "x"}  # noqa: E731
    r = evaluate(s, good, lambda system, text: None)  # malformed judge reply
    assert not r.judge_ok


def test_corpus_loads_and_is_well_formed():
    corpus = load_corpus()
    assert len(corpus) >= 10  # ~10-15 curated samples
    for s in corpus:
        assert s.capture.strip(), f"{s.name}: empty capture"
        if s.bootstrap:  # a session-summary read: no badge fields, only the summary
            summary = s.expected.get("summary")
            assert isinstance(summary, str) and summary.strip(), f"{s.name}: no summary"
            continue
        assert s.expected.get("tool") in _VALID_TOOL, f"{s.name}: bad tool"
        # "unknown" only where the sample pins an unread parse, the one honest use of it.
        assert s.expected.get("activity") in _VALID_ACTIVITY or (
            s.expected.get("activity") == "unknown" and s.expected.get("parse_ok") is False
        ), f"{s.name}: bad activity"
        # waiting_on is meaningful only on a waiting pane.
        if s.expected.get("waiting_on"):
            assert s.expected["activity"] == "waiting", f"{s.name}: waiting_on off a non-wait"
            assert s.expected["waiting_on"] in ("user", "external")


def test_one_valid_table_cannot_hide_rows_that_crash_the_desktop():
    valid = {"rows": [["1", "an edit"]]}
    for invalid in ({"headers": "heading", "rows": [["x"]]},
                    {"rows": "row"}, {"rows": [["x"], "not a row"]}, "not a table"):
        for expected in (True, False):
            ok, diffs = score_structured({"tables": [valid, invalid]}, {"tables": expected})
            assert not ok
            assert "tables: malformed headers, rows, or cells" in diffs


def test_non_string_table_cells_fail_even_with_a_passing_judge():
    for cell in ({"text": "edit 1"}, ["edit 1"], None, True, 1):
        for table in ({"rows": [[cell]]}, {"headers": [cell], "rows": [["edit 1"]]}):
            sample = _sample(tables=[{"rows": [["edit 1"]]}])
            result = evaluate(
                sample, lambda system, text, table=table: {"tables": [table]},
                lambda system, text: {"verdict": "PASS", "reason": "same edit"},
            )
            assert not result.passed
            assert not result.struct_ok
            assert "tables: malformed headers, rows, or cells" in result.struct_diffs


def test_cursor_fields_scored_only_when_the_sample_pins_them():
    """`selected` and `keymap` steer the phone's cursor walk — a wrong anchor resumes the
    wrong session, an empty keymap leaves it unable to press anything — so a sample that
    states them must gate them. Most screens have nothing to say about either, and for
    those the check has to stay out of the way, exactly like _STRUCT_OPTIONAL."""
    cursor = {"answer_style": "cursor", "selected": 2,
              "keymap": {"next": "Down", "prev": "Up", "select": "Enter", "search": True}}
    # A sample that pins neither is unmoved by whatever the model reported.
    assert score_structured({"question": cursor}, {"question": {"answer_style": "cursor"}})[0]
    # A pinned anchor is compared exactly: off by one row is a different session.
    _assert_misses({"question": cursor}, {"question": {"answer_style": "cursor", "selected": 3}},
                   "question")
    assert score_structured(
        {"question": cursor}, {"question": {"answer_style": "cursor", "selected": 2}})[0]
    # A pinned keymap catches a model that stopped advertising a binding the walk needs.
    pinned = {"answer_style": "cursor",
              "keymap": {"next": "Down", "prev": "Up", "select": "Enter", "search": True}}
    _assert_misses(
        {"question": {"answer_style": "cursor", "keymap": {"next": "Down", "prev": "Up"}}},
        {"question": pinned}, "question")
    # ...and a missing keymap entirely, which is the silent "nothing to press" case.
    _assert_misses({"question": {"answer_style": "cursor"}}, {"question": pinned}, "question")
    # Both sides normalize through _keymap, so an omitted `search` and an explicit false
    # are the same answer — otherwise every sample would have to spell out the default.
    assert score_structured(
        {"question": {"answer_style": "cursor", "keymap": {"select": "Enter", "search": False}}},
        {"question": {"answer_style": "cursor", "keymap": {"select": "Enter"}}})[0]


def test_malformed_keymap_scores_as_a_mismatch_rather_than_exploding():
    """classify() pipes model JSON through unvalidated, so `keymap` can arrive as a
    string. Reading bindings off that with .get would raise and take down the whole eval
    run — 15 good samples lost to one bad parse — instead of recording one mismatch."""
    pinned = {"answer_style": "cursor", "keymap": {"select": "Enter"}}
    _assert_misses({"question": {"answer_style": "cursor", "keymap": "Up/Down to move"}},
                   {"question": pinned}, "question")


def test_a_non_boolean_search_flag_is_not_true():
    """`search` is declared boolean but the candidate is raw model output, and
    bool("false") is True — which would let a malformed keymap score as matching a pinned
    `search: true` and walk straight through the gate it exists to be."""
    pinned = {"answer_style": "cursor", "keymap": {"select": "Enter", "search": True}}
    _assert_misses({"question": {"answer_style": "cursor",
                                 "keymap": {"select": "Enter", "search": "false"}}},
                   {"question": pinned}, "question")


def test_production_prompt_composes_tool_fragments(tmp_path, monkeypatch):
    (tmp_path / "parser_prompt.txt").write_text("Shared\n{{codex}}\n{{claude}}\n{{gemini}}\n")
    for tool in ("codex", "claude", "gemini"):
        (tmp_path / f"parser_{tool}.txt").write_text(tool + " rules\n")
    monkeypatch.setattr(classifier, "__file__", str(tmp_path / "classify.py"))
    monkeypatch.setattr(classifier, "_prompts", {})
    assert classifier.parser_prompt() == "Shared\ncodex rules\nclaude rules\ngemini rules\n"


def test_production_prompt_preserves_candidate_bytes(tmp_path, monkeypatch):
    prompt = "\nParser instructions.\n\n"
    (tmp_path / "parser_prompt.txt").write_text(prompt)
    monkeypatch.setattr(classifier, "__file__", str(tmp_path / "classify.py"))
    monkeypatch.setattr(classifier, "_prompts", {})
    assert classifier.parser_prompt() == prompt


def test_reply_buttons_expectation_wants_accept_then_decline():
    want = {"question": {"answer_style": "text", "reply_buttons": True}}
    good = {"question": {"answer_style": "text", "options": ["Yes, go", "No"]}}
    assert score_structured(good, want)[0]
    for opts in (["No", "Yes"], ["Yes"], None, ["Yesterday", "No"], ["Yes", "Nothing"]):
        _assert_misses({"question": {"answer_style": "text", "options": opts}}, want, "options")
    assert not score_structured({"question": "free text"}, want)[0]  # malformed: no crash
    # A sample that pins `options` scores them exactly: no buttons, or a dropped first
    # choice (a picker's highlighted row), must fail.
    pick = lambda opts: {"question": {"answer_style": "menu", "options": opts}}  # noqa: E731
    menu = pick(["Close it", "Rewrite", "Chat"])
    assert score_structured(pick(["Close it", "Rewrite", "Chat"]), menu)[0]
    for opts in ([], ["Rewrite", "Chat"], None):
        assert not score_structured(pick(opts), menu)[0]
    none = {"question": {"answer_style": "text", "reply_buttons": False}}
    assert score_structured({"question": {"answer_style": "text", "options": []}}, none)[0]
    assert not score_structured(good, none)[0]
    few = {"question": {"answer_style": "text"}, "buttons_at_most": 2}  # as answerOptions draws
    assert score_structured({"question": good["question"], "offers": ["no", "! ls"]}, few)[0]
    assert not score_structured({"question": good["question"], "offers": ["Later"]}, few)[0]
    free = {"answer_style": "text", "options": ["Yes", "No", "Type something"], "free_text": 2}
    assert score_structured({"question": free}, few)[0]
    for flag in (None, False, True):  # a bool is no index, as answerOptions reads it
        assert not score_structured({"question": {**free, "free_text": flag}}, few)[0]
    assert score_structured({"question": {**free, "options": 7}, "offers": "x"}, few)[0]
    chips = {"status_entries_exclude": ["16% ctx"]}
    assert score_structured({"status_entries": ["4h49m"]}, chips)[0]
    assert not score_structured({"status_entries": ["16% ctx", "4h49m"]}, chips)[0]


_ASK = "Should I open the pull request now?"


def _sample_340() -> Sample:
    return next(s for s in load_corpus() if s.name == "340_claude_chinese_summary_language")


def _parsed(headline, prompt=_ASK):
    """A classifier stub whose question is the sentence on sample 340's screen."""
    def classify(system, text):
        return {
            "tool": "claude",
            "activity": "waiting",
            "waiting_on": "user",
            "headline": headline,
            "question": {
                "answer_style": "text",
                "prompt": prompt,
                "options": ["Yes", "No"],
            },
        }
    return classify


def test_english_prose_does_not_pass_sample_340():
    """The judge may agree the meaning matches. An English headline still fails a
    sample whose expected headline is Chinese."""
    sample = _sample_340()
    judge, seen = _recording_judge()
    result = evaluate(
        sample,
        _parsed("Asking whether to open the pull request for the overdue invoice filter"),
        judge,
    )
    assert result.struct_ok, result.struct_diffs
    assert not result.judge_ok
    assert not result.passed
    assert "language" in result.judge_reason
    assert seen and "and in the same language as the expected headline" in seen[0]


def test_matching_language_headline_can_pass_sample_340():
    sample = _sample_340()
    judge, seen = _recording_judge()
    result = evaluate(sample, _parsed(sample.expected["headline"]), judge)
    assert result.passed, (result.struct_diffs, result.judge_reason)
    assert "and in the same language as the expected headline" in seen[0]
    assert "not in the same language as the expected headline" in seen[0]


@pytest.mark.parametrize(("verdicts", "shown", "code"), [
    (["FAIL", "PASS", "PASS"], " (2/3) ", 0), (["PASS", "FAIL", "FAIL"], " (1/3) ", 1),
    (["PASS", "FAIL"], " (1/2) ", 1),  # a tie is no majority
    (["PASS"], "  ", 0)])  # one run reads as it always did, no count
def test_repeat_scores_each_sample_by_majority_of_fresh_runs(
        monkeypatch, capsys, verdicts, shown, code):
    """--repeat N runs the sample N times, the reply-button call included (no run
    reuses another's buttons), and the majority of the judge's verdicts decides."""
    sample, replies = _sample_340(), []
    asked = _parsed(sample.expected["headline"])

    def model(system, text):
        if system == classifier._REPLIES_SYSTEM:
            replies.append(text)
            return {"options": ["Yes, open it", "No, wait"]}
        out = asked(system, text)
        del out["question"]["options"]  # so its buttons come from the reply call
        return out

    judge = iter({"verdict": v, "reason": "r"} for v in verdicts)
    callers = iter([model, lambda system, text: next(judge)])
    monkeypatch.setattr(cli, "_vertex_caller", lambda _model: next(callers))
    monkeypatch.setattr(cli, "load_corpus", lambda _only: [sample])
    repeat = ["--repeat", str(len(verdicts))] if len(verdicts) > 1 else []  # 1: the default
    monkeypatch.setattr(sys, "argv", ["eval", *repeat])
    assert cli.main() == code
    assert len(replies) == len(verdicts)
    assert f"{sample.name}{shown}" in capsys.readouterr().out


@pytest.mark.parametrize("count", ["0", "-1"])
def test_repeat_needs_a_positive_count(monkeypatch, capsys, count):
    monkeypatch.setattr(cli, "load_corpus", lambda _only: pytest.fail("ran with no count"))
    monkeypatch.setattr(sys, "argv", ["eval", "--repeat", count])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 2 and "--repeat must be at least 1" in capsys.readouterr().err


def test_a_corpus_runs_several_at_once_and_keeps_its_order():
    started = multiprocessing.get_context("fork").Barrier(3)  # passed only by three at once

    def run(sample):
        started.wait(timeout=10)
        time.sleep({"a": 0.4, "b": 0.2, "c": 0}[sample])  # finish in reverse
        return sample, os.getpid()

    results = cli.run_corpus(run, ["a", "b", "c"], jobs=3)
    assert [name for name, _ in results] == ["a", "b", "c"]
    assert os.getpid() not in {pid for _, pid in results}


def test_an_error_behind_a_slow_sample_starts_no_more(tmp_path):
    fork = multiprocessing.get_context("fork")
    slow, failing = fork.Event(), fork.Event()

    def run(sample):
        (tmp_path / str(sample)).touch()
        if sample == 1:
            assert slow.wait(timeout=10)
            failing.set()
            raise RuntimeError("rate limited")
        slow.set()
        failing.wait(timeout=10)
        time.sleep(0.5)  # for the error to reach the parent first

    with pytest.raises(RuntimeError, match="rate limited"):
        cli.run_corpus(run, list(range(40)), jobs=2)
    assert len(list(tmp_path.iterdir())) < 10  # two, or a few more if the error arrives late


def test_a_killed_worker_ends_the_run():
    with pytest.raises(BrokenProcessPool):
        cli.run_corpus(lambda sample: os._exit(9), ["a", "b", "c"], jobs=2)


@pytest.mark.parametrize("jobs", [1, 3])
def test_jobs_reaches_the_runner(monkeypatch, jobs):
    seen = []
    monkeypatch.setattr(cli, "run_corpus", lambda run, samples, jobs: seen.append(jobs) or [])
    monkeypatch.setattr(sys, "argv", ["eval", "--jobs", str(jobs)])
    assert cli.main() == 0 and seen == [jobs]


def test_a_sample_without_summary_language_keeps_the_judge_prompt():
    judge, seen = _recording_judge()
    evaluate(
        _sample(tool="claude", activity="idle", headline="idle at the prompt"),
        lambda system, text: {"tool": "claude", "activity": "idle", "headline": "at the box"},
        judge,
    )
    assert seen == [_JUDGE_SYSTEM]


@pytest.mark.parametrize(("reply", "verdict", "rejects", "passes"), [
    ({"summary": "the build broke"}, "PASS", "FAIL", True),
    ({"summary": "the build broke"}, "FAIL", "FAIL", False),  # the judge alone can fail it
    ({"summary": "the build broke"}, "PASS", "PASS", False),  # a lenient judge fails the sample
    ({"summary": "the build broke"}, "PASS", None, False),  # so does a blocked calibration
    ({"summary": " "}, "PASS", "FAIL", False),  # no usable summary fails even past the judge
    ({"summary": "the build broke", "events": 1}, "PASS", "FAIL", False),  # malformed: no raise
])
def test_a_bootstrap_sample_runs_the_summary_read_and_its_own_judge(reply, verdict, rejects,
                                                                   passes):
    sample = load_corpus("447_bootstrap_summary_not_mood")[0]
    bad = sample.expected["judge_rejects"]
    systems, judged = [], []
    model = lambda system, text: systems.append(system) or reply  # noqa: E731

    def judge(system, text):
        judged.append((system, json.loads(text)))
        got = rejects if judged[-1][1]["candidate_summary"] == bad else verdict
        return got and {"verdict": got}

    result = evaluate(sample, model, judge)
    assert result.passed is passes
    assert rejects is not None or "no verdict" in result.judge_reason  # blocked, not lenient
    assert systems[0].startswith(classifier.bootstrap_prompt())
    got = None if reply["summary"].isspace() or "events" in reply else reply["summary"]
    assert [(sys_, j["candidate_summary"]) for sys_, j in judged] == [
        (_SUMMARY_JUDGE_SYSTEM, got), (_SUMMARY_JUDGE_SYSTEM, bad)]
    assert judged[0][1]["expected_summary"] == sample.expected["summary"]


def test_a_summary_in_another_writing_system_fails():
    sample = Sample(name="t", description="", current_command="codex", capture="x",
                    expected={"summary": "构建失败"}, bootstrap=True, summary_language="zh-CN")
    systems = []
    model = lambda system, text: systems.append(system) or {"summary": "the build broke"}  # noqa: E731
    judge = lambda system, text: systems.append(system) or {"verdict": "PASS"}  # noqa: E731
    assert not evaluate(sample, model, judge).passed
    assert "Simplified Chinese" in systems[0]  # the summary read is asked for the language
    assert "same language" in systems[1]  # and the judge checks it where the alphabet is shared


def test_a_blocked_reply_is_no_verdict(monkeypatch):
    blocked = SimpleNamespace(text=None, usage_metadata=None)
    client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_: blocked))
    monkeypatch.setattr(cli.llm, "_client", lambda: client)
    assert cli._vertex_caller("m")("system", "text") is None


def test_a_candidate_parser_prompt_leaves_summary_samples_out(monkeypatch):
    seen = []
    monkeypatch.setattr(classifier, "parser_prompt", classifier.parser_prompt)  # restored after
    monkeypatch.setattr(cli, "run_corpus", lambda run, samples, jobs: seen.extend(samples) or [])
    monkeypatch.setattr(sys, "argv", ["eval"])
    cli.main()
    assert {s.bootstrap for s in seen} == {True, False}  # a plain run grades both kinds
    seen.clear()
    prompt = Path(classifier.__file__).with_name("parser_prompt.txt")
    monkeypatch.setattr(sys, "argv", ["eval", "--prompt", str(prompt)])
    cli.main()
    assert seen and not any(s.bootstrap for s in seen)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--sample", "447_bootstrap_summary_not_mood"])
    with pytest.raises(SystemExit) as refused:  # a picked summary sample is refused, not dropped
        cli.main()
    assert refused.value.code == 2


def test_a_translated_question_fails_the_pinned_prompt():
    sample = _sample_340()
    assert sample.expected["question"]["prompt"] == _ASK
    translated = _parsed(sample.expected["headline"], "我现在应该打开拉取请求吗？")("", "")
    ok, diffs = score_structured(translated, sample.expected)
    assert not ok
    assert any(d.startswith("question.prompt:") for d in diffs)

    ok, diffs = score_structured(_parsed(sample.expected["headline"])("", ""), sample.expected)
    assert ok, diffs

    # Opt-in: the same translation is prose until the sample names `prompt`.
    unpinned = {**sample.expected, "question": {"answer_style": "text", "reply_buttons": True}}
    assert score_structured(translated, unpinned)[0]


def test_shown_excludes_reads_reply_offers_as_buttons_too():
    """A reply offer is a button on the card like an option (app.js answerOptions)."""
    want = {"tool": "claude", "activity": "waiting", "waiting_on": "user",
            "question": {"answer_style": "text", "shown_includes": ["fence"],
                         "shown_excludes": ["2"]}}
    got = {**want, "question": {"prompt": "Do 2?", "ask": "Repaint the fence?",
                                "answer_style": "text", "options": ["Yes", "No"]}}
    assert score_structured(got, want)[0]
    assert not score_structured({**got, "offers": ["do 2"]}, want)[0]
    assert score_structured({**got, "offers": ["! do 2"]}, want)[0]  # a command is no reply pill
    assert not score_structured({**got, "question": {**got["question"], "ask": None}}, want)[0]
    unstyled = {**want, "question": {"shown_includes": ["fence"]}}
    assert not score_structured({**want, "question": {}}, unstyled)[0]  # empty is not carrying it


def test_keys_expectation_pins_each_action_to_its_key():
    want = {"question": {"answer_style": "key", "keys": {"retry": "r", "fork": "f"}}}
    got = lambda opts, keys: {"question": {"answer_style": "key", "options": opts, "keys": keys}}  # noqa: E731
    assert score_structured(got(["Retry", "Fork"], ["r", "f"]), want)[0]
    assert score_structured(got(["retry"], ["r"]), want)[0]  # an action left out sends nothing
    for opts, keys in ((["Retry", "Fork"], ["f", "r"]), (["Exit"], ["q"]), (None, None),
                       (["Retry", "retry"], ["f", "r"]), (["Retry", "Fork"], ["r"])):
        _assert_misses(got(opts, keys), want, "keys")


def test_a_pinned_free_text_rejects_a_hidden_button():
    """The phone hides the free_text row's button, so a sample pinning none (Qwen Code's
    decline) must fail a model that marks one, and the phone's !== keeps false apart from 0."""
    want = {"question": {"answer_style": "menu", "free_text": None}}
    assert score_structured({"question": {"answer_style": "menu"}}, want)[0]
    assert not score_structured({"question": {"answer_style": "menu", "free_text": 3}}, want)[0]
    first = {"question": {"answer_style": "menu", "free_text": 0}}
    assert not score_structured({"question": {"answer_style": "menu", "free_text": False}},
                                first)[0]
    assert score_structured({"question": {"answer_style": "menu", "free_text": 0.0}}, first)[0]
