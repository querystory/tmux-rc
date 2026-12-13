"""scripts/llm_replay.py reruns invented captured calls under a candidate prompt."""

import json

import pytest

from openbus import llm
from scripts import llm_replay


@pytest.fixture
def capture(tmp_path):
    path = tmp_path / "capture.jsonl"
    rows = [{"prompt": "p1", "system": "Name the vegetable. Answer in JSON."}]
    rows += [{"ts": 86400 * day, "kind": "parse", "model": "m", "prompt": "p1",
              "text": f"bed {day}: carrots", "thinking": None,
              "output": {"headline": "Carrots"}, "usage": [100, 0, 10, 0.002]}
             for day in range(3)]
    rows.append({"ts": 0, "kind": "summary", "model": "m", "prompt": None, "text": "x",
                 "thinking": None, "output": "x", "usage": [1, 0, 1, 0.0]})
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + '{"cut off')
    return path


def test_load_reads_one_kind_with_its_prompt_and_rate(capture):
    calls, per_day = llm_replay.load(str(capture), "parse")
    assert [c["system"] for c in calls] == ["Name the vegetable. Answer in JSON."] * 3
    assert per_day == 1.5  # three calls over two days


def test_replay_swaps_the_prompt_and_reports_changes(capture, tmp_path, monkeypatch, capsys):
    base, cand = tmp_path / "base.txt", tmp_path / "cand.txt"
    base.write_text("Name the vegetable.")
    cand.write_text("Name the root vegetable.")
    seen = []

    def ask(_endpoint, system, text, **_):
        seen.append(system)
        return {"headline": "Root" if text.startswith("bed 2") else "Carrots"}, (50, 0, 5, 0.001)
    monkeypatch.setattr(llm, "_ask", ask)
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: None)
    monkeypatch.setattr(llm_replay, "load_dotenv", lambda _path: None)  # not the dev's keys
    monkeypatch.setattr(llm, "_TRACE_LOG", "")  # main blanks it; restored after
    llm_replay.main(["--capture", str(capture), "-n", "2", "--prompt", str(cand),
                     "--base", str(base)])
    out = capsys.readouterr().out
    assert seen == ["Name the root vegetable. Answer in JSON."] * 2
    assert '- "headline": "Carrots"' in out
    assert '+ "headline": "Root"' in out
    assert "2 replayed, 1 changed, 0 skipped" in out
    assert "total $0.0040 -> $0.0020" in out
    assert "a month at 1.5 parse calls/day: $0.09 -> $0.04" in out  # 1.5 calls/day for 30 days
