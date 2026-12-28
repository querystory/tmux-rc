"""scripts/llm_replay.py reruns invented captured calls under a candidate prompt."""

import dataclasses
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from openbus import llm
from scripts import llm_replay

CODEX = (Path(llm.__file__).with_name("parser_codex.txt")).read_text()


def _call(day, prompt="p1", dest="vertex:garden:global"):
    return {"ts": 86400 * day, "kind": "parse", "dest": dest, "model": "m",
            "prompt": prompt, "text": f"bed {day}: carrots", "thinking": None,
            "output": {"headline": "Carrots"} if prompt else "Carrots",  # an object, or a line
            "usage": [100, 0, 10, 0.002]}


pytestmark = pytest.mark.usefixtures("private_files")


@pytest.fixture
def capture(tmp_path):
    path = tmp_path / "capture.jsonl"
    rows = [{"prompt": "p1", "system": "Name the vegetable. Answer in JSON."}]
    rows += [_call(day) for day in range(3)]
    rows.append({**_call(0, None), "kind": "summary", "output": "x"})
    rows += [None, {"kind": "parse"}]  # valid JSON, not capture lines
    path.write_bytes(("".join(json.dumps(r) + "\n" for r in rows) + '{"cut off\n').encode()
                     + b'{"damaged": "\xff"}\n' + b"[" * 100_000)
    return path


@pytest.fixture
def ask(monkeypatch):
    seen = []

    def answer(_endpoint, system, text, **_):
        seen.append(system)
        headline = "Root" if text.startswith("bed 2") else "Carrots"
        return ({"headline": headline} if system else headline), (50, 0, 5, 0.001)
    monkeypatch.setattr(llm, "_ask", answer)
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: None)
    monkeypatch.setattr(llm, "destination", lambda _endpoint: "vertex:garden:global")
    monkeypatch.setattr(llm, "_MODEL", "m")
    monkeypatch.setenv("TMUXRC_IN_PER_M", "10")
    monkeypatch.setenv("TMUXRC_OUT_PER_M", "100")
    monkeypatch.setattr(llm, "_IN_PER_M", 10.0)  # _call's 100 in and 10 out: $0.002
    monkeypatch.setattr(llm, "_OUT_PER_M", 100.0)
    monkeypatch.setattr(llm_replay, "load_dotenv", lambda _path: None)  # not the dev's keys
    monkeypatch.setattr(llm, "_TRACE_LOG", "")  # main blanks it; restored after
    monkeypatch.setenv("TMUXRC_LLM_CACHE", "")  # main turns caching off; restored after
    return seen


def test_load_reads_one_kind_with_its_prompt_and_rate(capture):
    calls, per_day, lost = llm_replay.load(str(capture), "parse")
    assert [c["system"] for c in calls] == ["Name the vegetable. Answer in JSON."] * 3
    assert (per_day, lost) == (1.5, 0)  # three calls over the file's two days


def test_the_rate_counts_the_whole_file_not_just_the_kind(tmp_path):
    path = tmp_path / "capture.jsonl"
    rows = [_call(0, None), _call(0.1, None), {**_call(10, None), "kind": "summary"}]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert llm_replay.load(str(path), "parse")[1] == 0.2  # two calls in ten days


def test_a_call_that_lost_its_prompt_still_counts_toward_the_rate(tmp_path):
    path = tmp_path / "capture.jsonl"
    rows = [_call(0, None), _call(1, "gone"), _call(2, "gone"), _call(2, None)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    calls, per_day, lost = llm_replay.load(str(path), "parse")
    assert (len(calls), per_day, lost) == (2, 2.0, 2)  # four made in two days


def test_replay_swaps_the_prompt_and_reports_changes(capture, tmp_path, ask, capsys):
    base, cand = tmp_path / "base.txt", tmp_path / "cand.txt"
    base.write_text("Name the vegetable.")
    cand.write_text("Name the root vegetable.")
    assert llm_replay.main(["--capture", str(capture), "-n", "2", "--prompt", str(cand),
                            "--base", str(base)]) == 0
    out = capsys.readouterr().out
    assert ask == ["Name the root vegetable. Answer in JSON."] * 2
    assert '- "headline": "Carrots"' in out
    assert '+ "headline": "Root"' in out
    assert "2 replayed, 1 changed, 0 failed" in out
    assert "total $0.0040 -> $0.0020" in out
    assert "a month at 1.5 parse calls/day: $0.09 -> $0.04" in out


def test_a_template_is_matched_with_its_fragments_filled_in(tmp_path, ask):
    path, base, cand = (tmp_path / n for n in ("capture.jsonl", "base.txt", "cand.txt"))
    base.write_text("Read the bed.\n{{codex}}\n")
    cand.write_text("Read the raised bed.\n{{codex}}\n")
    rows = [{"prompt": "p1", "system": f"Read the bed.\n{CODEX}A per-call hint."}, _call(0)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    llm_replay.main(["--capture", str(path), "--prompt", str(cand), "--base", str(base)])
    assert ask == [f"Read the raised bed.\n{CODEX}A per-call hint."]


def test_calls_from_elsewhere_or_without_their_prompt_never_go_out(tmp_path, ask, capsys):
    path = tmp_path / "capture.jsonl"
    rows = [_call(0, None, "http://elsewhere.example"), _call(1, prompt="gone")]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert llm_replay.main(["--capture", str(path)]) == 1  # nothing replayed is a failure
    out = capsys.readouterr().out
    assert not ask
    assert "1 skipped: captured at another destination" in out
    assert "1 skipped: prompt lost" in out
    assert os.environ["TMUXRC_LLM_CACHE"] == "0"


@pytest.mark.parametrize(("captured", "candidate", "sent"), [
    ("m", "projects/garden/locations/global/publishers/google/models/n", True),  # same place
    ("m", "projects/b/locations/global/publishers/google/models/n", False),  # project b's
    ("projects/b/locations/global/publishers/google/models/m", "m", False),
    ("projects/garden/locations/global/endpoints/42", "m", True),  # a tuned model, same place
])
def test_a_vertex_model_change_stays_in_its_project(tmp_path, ask, captured, candidate, sent):
    path = tmp_path / "capture.jsonl"
    path.write_text(json.dumps({**_call(0, None), "model": captured}) + "\n")
    assert llm_replay.main(["--capture", str(path), "--model", candidate]) == (0 if sent else 1)
    assert len(ask) == sent


def test_a_gateway_gets_the_candidate_model_at_its_own_url(tmp_path, ask, monkeypatch):
    gateway = llm.llm_compatible.ClassifierEndpoint("openai", urlsplit("https://gw.example/v1"),
                                                    "vendor/old", "key")
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: gateway)
    monkeypatch.setattr(llm, "destination", lambda _endpoint: "openai:gateway")
    sent = []
    monkeypatch.setattr(llm, "_ask", lambda to, *_a, **_k: sent.append(to) or ("Carrots", None))
    path = tmp_path / "capture.jsonl"
    path.write_text(json.dumps({**_call(0, None, "openai:gateway"), "model": "vendor/old"}) + "\n")
    assert llm_replay.main(["--capture", str(path), "--model", "vendor/new"]) == 0
    assert sent == [dataclasses.replace(gateway, model="vendor/new")]


def test_an_empty_replay_says_why(tmp_path, ask):
    path = tmp_path / "capture.jsonl"
    with pytest.raises(SystemExit, match="No capture at"):
        llm_replay.main(["--capture", str(path)])
    path.write_text(json.dumps(_call(0, "gone")) + "\n")
    with pytest.raises(SystemExit, match="1 lost their prompt"):
        llm_replay.main(["--capture", str(path)])


def test_a_count_below_one_is_refused(capture, ask):
    with pytest.raises(SystemExit):
        llm_replay.main(["--capture", str(capture), "-n", "0"])
    assert not ask


def test_an_empty_base_is_refused(capture, tmp_path, ask):
    (tmp_path / "base.txt").write_text("\n")
    with pytest.raises(SystemExit):
        llm_replay.main(["--capture", str(capture), "--prompt", str(tmp_path / "base.txt"),
                         "--base", str(tmp_path / "base.txt")])
    assert not ask


def test_each_call_replays_on_its_own_model_unless_one_is_named(tmp_path, ask, monkeypatch):
    path = tmp_path / "capture.jsonl"
    path.write_text(json.dumps({**_call(0, None), "model": "older"}) + "\n")
    used = []
    monkeypatch.setattr(llm, "_ask",
                        lambda *_a, **_k: used.append(llm._MODEL) or ({}, (0, 0, 0, 0)))
    llm_replay.main(["--capture", str(path)])
    llm_replay.main(["--capture", str(path), "--model", "newer"])
    assert used == ["older", "newer"]


def test_a_capture_others_can_write_is_refused(capture, ask, monkeypatch):
    aside = capture.with_name(capture.name + ".1")
    aside.write_text(json.dumps(_call(0, None)) + "\n")
    aside.chmod(0o620)
    with pytest.raises(SystemExit, match="another user"):
        llm_replay.main(["--capture", str(capture)])
    assert aside.stat().st_mode & 0o777 == 0o620  # read, never repaired
    aside.chmod(0o600)
    monkeypatch.setattr(llm.os, "geteuid", lambda: aside.stat().st_uid + 1)
    with pytest.raises(SystemExit, match="another user"):
        llm_replay.main(["--capture", str(capture)])
    assert not ask


@pytest.mark.parametrize("bad", [
    {"usage": None}, {"usage": [1, 0, 1]}, {"usage": [1, 0, 1, "free"]}, {"text": 5},
    {"thinking": 1}, {"prompt": 7}, {"model": None}, {"ts": "0"}, {"ts": float("nan")},
    {"usage": [10, 1000, 0, 0.0]},  # more cached than input: a negative cost
    {"output": {"headline": "Carrots"}},  # a plain-text call answers with a line
])
def test_a_malformed_call_is_never_sent_nor_counted(tmp_path, ask, capsys, bad):
    path = tmp_path / "capture.jsonl"
    rows = [{**_call(0, None), **bad}, _call(1, None)]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert llm_replay.main(["--capture", str(path)]) == 0
    assert len(ask) == 1
    assert "1 replayed, 0 changed, 0 failed" in capsys.readouterr().out


@pytest.mark.parametrize("field", ["usage", "output", "thinking", "prompt", "dest"])
def test_a_call_missing_a_field_is_not_a_call(field):
    rec = _call(0)
    assert llm_replay.is_call(rec)
    del rec[field]
    assert not llm_replay.is_call(rec)


def test_costs_compare_models_at_their_own_rates(tmp_path, ask, capsys):
    path = tmp_path / "capture.jsonl"
    # Captured when other rates applied: its own recorded cost is not compared.
    path.write_text(json.dumps({**_call(0, None), "model": llm.DEFAULT_MODEL,
                                "usage": [50, 0, 5, 9.0]}) + "\n")
    llm_replay.main(["--capture", str(path)])
    assert "$0.000020 -> $0.000020" in capsys.readouterr().out
    llm_replay.main(["--capture", str(path), "--model", "newer"])
    out = capsys.readouterr().out
    assert "cost unknown" in out
    assert "1 left out of the costs" in out
    assert "total" not in out
    llm_replay.main(["--capture", str(path), "--model", "newer", "--rates", "2", "4"])
    assert "$0.000020 -> $0.000120" in capsys.readouterr().out


def test_a_call_with_no_usage_reported_is_not_priced_as_free(tmp_path, ask, capsys):
    path = tmp_path / "capture.jsonl"
    path.write_text(json.dumps({**_call(0, None), "usage": [0, 0, 0, 0.0]}) + "\n")
    llm_replay.main(["--capture", str(path)])
    out = capsys.readouterr().out
    assert "1 left out of the costs" in out and "total" not in out


def test_each_price_override_stands_alone(monkeypatch):
    monkeypatch.setenv("TMUXRC_IN_PER_M", "10")
    monkeypatch.delenv("TMUXRC_OUT_PER_M", raising=False)
    for model in (llm.QUALITY, f"models/{llm.QUALITY}", "unpriced"):
        monkeypatch.setattr(llm, "_MODEL", model)
        assert llm_replay.pricer(llm, None, None, None)(model, (10**6, 0, 10**6, 0.0)) == (
            10 + llm.rates(llm.QUALITY)[1] if llm.QUALITY in model else None)


def test_the_diff_shows_invisible_differences():
    nel, separator = ("a" + chr(c) + "é" for c in (0x85, 0x2028))
    assert llm_replay.lines(nel) == ['"a\\u0085é"']
    assert llm_replay.lines(separator) == ['"a\\u2028é"']
    assert llm_replay.lines({"a": "x\ny"}) == ["{", ' "a": "x\\ny"', "}"]


def test_a_billed_failure_counts_toward_the_cost(tmp_path, ask, monkeypatch, capsys):
    path = tmp_path / "capture.jsonl"
    path.write_text("\n".join(map(json.dumps, [
        {"prompt": "p1", "system": "OLD rules"}, _call(1), _call(2), _call(3)])))
    ok, unparsed = llm._ask, ValueError("not JSON")
    unparsed.usage = (100, 0, 10, 0.0)
    answers = iter([ok, unparsed, TimeoutError("never answered")])

    def answer(*args, **kw):
        if isinstance(a := next(answers), Exception):
            raise a
        return a(*args, **kw)
    monkeypatch.setattr(llm, "_ask", answer)
    assert llm_replay.main(["--capture", str(path)]) == 0
    out = capsys.readouterr().out
    assert "1 replayed" in out and "2 failed" in out
    assert "total $0.0040 -> $0.0030" in out  # two billed calls, and not the one never answered
    assert "left out of the costs" not in out


def test_a_blank_region_is_not_the_region_it_falls_back_to(monkeypatch):
    """The SDK routes a gateway differently for the two, so a replay must not mix them."""
    monkeypatch.setattr(llm, "provider", lambda: "vertex")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "garden")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "r1")
    monkeypatch.setenv("VERTEX_AI_REGION_GEMINI", "")
    blank = llm.destination(None)
    monkeypatch.setenv("VERTEX_AI_REGION_GEMINI", "r1")
    assert blank != llm.destination(None)
