"""scripts/llm_replay.py reruns invented captured calls under a candidate prompt."""

import json
from pathlib import Path

import pytest

from openbus import llm
from scripts import llm_replay

CODEX = (Path(llm.__file__).with_name("parser_codex.txt")).read_text()


def _call(day, prompt="p1", dest="vertex:garden:global"):
    return {"ts": 86400 * day, "kind": "parse", "dest": dest, "model": "m",
            "prompt": prompt, "text": f"bed {day}: carrots", "thinking": None,
            "output": {"headline": "Carrots"}, "usage": [100, 0, 10, 0.002]}


@pytest.fixture
def capture(tmp_path):
    path = tmp_path / "capture.jsonl"
    rows = [{"prompt": "p1", "system": "Name the vegetable. Answer in JSON."}]
    rows += [_call(day) for day in range(3)]
    rows.append({**_call(0, None), "kind": "summary", "output": "x"})
    rows += [None, {"kind": "parse"}]  # valid JSON, not capture lines
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + '{"cut off')
    return path


@pytest.fixture
def ask(monkeypatch):
    seen = []

    def answer(_endpoint, system, text, **_):
        seen.append(system)
        return {"headline": "Root" if text.startswith("bed 2") else "Carrots"}, (50, 0, 5, 0.001)
    monkeypatch.setattr(llm, "_ask", answer)
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: None)
    monkeypatch.setattr(llm, "destination", lambda _endpoint: "vertex:garden:global")
    monkeypatch.setattr(llm, "_MODEL", "m")
    monkeypatch.setattr(llm_replay, "load_dotenv", lambda _path: None)  # not the dev's keys
    monkeypatch.setattr(llm, "_TRACE_LOG", "")  # main blanks it; restored after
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
