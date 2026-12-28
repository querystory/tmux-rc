"""Each metrics line names its feature, and scripts/llm_costs.py prices features from them."""
import json

import pytest

from openbus import llm
from scripts import llm_costs

NOW = 2_000_000_000.0
DAY = 86400


class Endpoint:
    api = "openai"
    model = "example-model"


@pytest.fixture
def lines(monkeypatch):
    out = []
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)  # it returns before the stubs
    monkeypatch.setattr(llm._metrics, "info", lambda line: out.append(json.loads(line)))
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: Endpoint())
    monkeypatch.setattr(llm, "_admit", lambda: (0, 0.0))
    monkeypatch.setattr(llm, "_success", lambda *_: None)
    return out


@pytest.mark.parametrize(("call", "kind"), [
    (lambda: llm.classify_text("system", "the tomato bed", kind="stale"), "stale"),
    (lambda: llm.one_sentence("the tomato bed"), "summary"),
    (lambda: llm.one_sentence("the tomato bed", kind="describe"), "describe"),
])
def test_a_call_logs_its_kind(lines, monkeypatch, call, kind):
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_k: ('{"ok": 1}', (10, 2, 3, 0.5)))
    call()
    assert lines[-1]["kind"] == kind
    assert lines[-1]["cost"] == 0.5


def test_a_failed_call_logs_its_kind(lines, monkeypatch):
    def fail(*_a, **_k):
        raise RuntimeError("down")
    monkeypatch.setattr(llm, "_complete", fail)
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    llm.classify_text("system", "the tomato bed", kind="replies")
    assert lines[-1]["kind"] == "replies"
    assert "error" in lines[-1]


def test_an_answer_that_will_not_parse_is_still_billed(lines, monkeypatch):
    monkeypatch.setattr(llm, "_complete", lambda *_a, **_k: ("not json", (10, 2, 3, 0.5)))
    monkeypatch.setattr(llm, "last_error", {"msg": None})
    assert llm.classify_text("system", "the tomato bed", kind="replies") is None
    assert [(r.get("cost"), "error" in r) for r in lines] == [(0.5, False), (None, True)]


def test_a_live_session_logs_as_live(lines):
    llm.record_live_usage(in_tokens=5, cached=4, out_tokens=7, cost=0.25, provider="vertex",
                          model="example-live")
    assert lines[-1] | {"ts": 0} == {"ts": 0, "kind": "live", "provider": "vertex",
                                     "model": "example-live", "in": 5, "cached": 4,
                                     "out": 7, "cost": 0.25}


def _line(age_days, kind=None, cost=0.01, **extra):
    r = {"ts": NOW - age_days * DAY, "cost": cost, **extra}
    if kind:
        r["kind"] = kind
    return json.dumps(r)


def _costs(log):
    return {k: tuple(round(x, 6) for x in v) for k, v in llm_costs.costs(log, 14, NOW)[1].items()}


def test_costs_per_kind_over_the_window():
    log = [
        _line(20, "parse"),  # outside a 14-day window
        _line(14, "parse"), _line(7, "parse"), _line(1, "digest", cost=0.5),
        _line(3),  # from before lines carried a kind
        json.dumps({"ts": NOW - DAY, "kind": "parse", "error": "down"}),  # no cost: skipped
        "not json", "[]",
    ]
    assert _costs(log) == {
        "parse": (2, 0.02, 14), "digest": (1, 0.5, 14), "unlabelled": (1, 0.01, 14)}


def test_a_young_log_covers_only_its_own_age():
    log = [_line(2, "parse"), _line(1, "parse")]
    assert _costs(log) == {"parse": (2, 0.02, 2)}


def test_an_old_log_quiet_lately_still_covers_the_window():
    log = [_line(30, "parse"), _line(1, "parse")]
    assert _costs(log) == {"parse": (1, 0.01, 14)}


def test_kinds_count_from_the_first_tagged_line_not_the_untagged_history():
    log = [_line(30), _line(10), _line(2, "parse"), _line(1, "parse")]
    assert _costs(log) == {"unlabelled": (1, 0.01, 14), "parse": (2, 0.02, 2)}


def test_kinds_that_began_to_log_later_count_from_when_that_began(tmp_path, capsys, monkeypatch):
    log = [_line(30, "parse"), _line(7, "parse", cost=1.4), _line(1, "live", cost=1),
           _line(2, "describe", cost=0.14)]
    # Live first used a day ago still counts the day before, when descriptions began.
    assert _costs(log) == {"parse": (1, 1.4, 14), "live": (1, 1, 2), "describe": (1, 0.14, 2)}
    assert _costs([_line(30, "live"), *log])["live"] == (1, 1, 14)
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    path = tmp_path / "metrics.jsonl"
    path.write_text("\n".join(log))
    llm_costs.main(["--log", str(path)])
    # Live's $15 at its own rate; descriptions were in the log before, as summaries.
    assert capsys.readouterr().out.split("\n")[-2].split() == ["total", "14.0", "18.30"]


def test_report_and_a_new_feature_priced_like_an_old_one(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join([_line(10, "summary", cost=0.002)] * 100))  # 10/day, $0.002
    llm_costs.main(["--log", str(log), "--like", "summary", "--calls-per-day", "300"])
    out = capsys.readouterr().out
    assert out.split("\n")[3].split() == ["summary", "10.0", "10", "2.000", "0.60"]
    assert "300 calls/day, priced like summary: $18.00/month" in out


def test_an_unpriced_kind_is_flagged_not_counted_as_free(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join([_line(1, "parse", cost=0, out=3), _line(1, "parse"),
                              _line(1, "digest"), _line(1, "digest", cost=0, out=0),
                              _line(1, "live", cost=0, out=0), _line(1, "live")]))
    llm_costs.main(["--log", str(log)])
    assert "some calls unpriced, so short of the total: digest, parse " in capsys.readouterr().out
    for kind in ("parse", "digest"):  # a reply with no token counts is no free call either
        with pytest.raises(SystemExit):
            llm_costs.main(["--log", str(log), "--like", kind, "--calls-per-day", "5"])
    llm_costs.main(["--log", str(log), "--like", "live", "--calls-per-day", "5"])


def test_like_needs_a_known_kind(tmp_path):
    log = tmp_path / "metrics.jsonl"
    log.write_text(_line(1, "summary"))
    with pytest.raises(SystemExit):
        llm_costs.main(["--log", str(log), "--like", "digest", "--calls-per-day", "5"])


def test_the_total_does_not_count_the_switch_over_twice(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join(_line(d, "parse" if d <= 2 else None) for d in range(1, 15)))
    llm_costs.main(["--log", str(log)])
    assert capsys.readouterr().out.split("\n")[-2].split() == ["total", "14.0", "0.30"]


def test_the_total_spans_the_whole_log_when_only_recent_calls_are_in_it(tmp_path, capsys,
                                                                         monkeypatch):
    monkeypatch.setattr(llm_costs.time, "time", lambda: NOW)
    log = tmp_path / "metrics.jsonl"
    log.write_text("\n".join([_line(30, cost=0), _line(1, "digest", cost=0.14)]))
    llm_costs.main(["--log", str(log)])
    assert capsys.readouterr().out.split("\n")[-2].split() == ["total", "14.0", "0.30"]
