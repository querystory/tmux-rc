"""Plan usage by session: whose calls they are, when, and reading only what is new."""
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import claude_spend
from openbus import server as S
from openbus.claude_spend import Spend
from scripts import digest

MINUTE = 60_000
START = int(datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp()) * 1000
END = START + 300 * MINUTE


def call(key, minute, usd=1.0):
    """An Opus call `minute` minutes into the window: $20 per 1M output tokens."""
    stamp = datetime.fromtimestamp((START + minute * MINUTE) / 1000, UTC).isoformat()
    return {"type": "assistant", "timestamp": stamp, "message": {
        "id": key, "model": "claude-opus", "usage": {"output_tokens": usd * 50_000}}}


def write(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.utime(path, (END / 1000, END / 1000))
    return path


def totals(home, spend=None):
    return {s["id"]: s["total"] for s in
            (spend or Spend()).report([str(home)], START, END)["sessions"]}


def test_a_session_is_its_calls_and_its_helpers_each_once(tmp_path):
    p = tmp_path / "projects/-w-garden"
    write(p / "beds.jsonl", {"type": "custom-title", "customTitle": "Plan the beds"},
          {"type": "ai-title", "aiTitle": "Garden beds"}, call("a", 1), call("a", 1, 2.0),
          call("early", -1), call("late", 300), {**call("x", 1), "timestamp": "noon"},
          {**call("a", 1), "message": {"id": "a", "usage": {}}}, {"type": ["usage"], "usage": 1})
    (p / "gone.jsonl").symlink_to(p / "deleted")
    write(p / "beds/subagents/agent-1.jsonl", call("b", 2, 3.0), call("a", 1))
    write(p / "beds/subagents/workflows/wf_1/agent-2.jsonl", call("c", 61, 4.0))
    write(p / "seeds.jsonl", call("e", 5, 0.5))
    found = Spend().report([str(tmp_path)], START, END)
    beds, seeds = found["sessions"]
    buckets = beds.pop("buckets")
    assert beds == {"id": "beds", "title": "Plan the beds", "total": 9.0}
    assert (found["bucket_ms"], found["start"], len(buckets)) == (5 * MINUTE, START, 60)
    assert {i: v for i, v in enumerate(buckets) if v} == {0: 5.0, 12: 4.0}
    assert (seeds["title"], found["total"]) == (None, 9.5)


def test_the_digest_counts_a_workflows_helpers(tmp_path):
    write(tmp_path / "projects/p/s/subagents/workflows/wf_1/agent-1.jsonl", call("a", 1))
    assert sum(r["d"] for r in digest.spend([str(tmp_path)], [], END / 1000)) == 1.0


def test_only_appended_bytes_are_read_again(tmp_path, monkeypatch):
    path, spend, parsed = write(tmp_path / "projects/p/s.jsonl", call("a", 1)), Spend(), []
    loads = json.loads
    monkeypatch.setattr(claude_spend.json, "loads", lambda b: parsed.append(b) or loads(b))
    assert totals(tmp_path, spend) == {"s": 1.0}
    half = json.dumps(call("b", 2, 2.0)) + "\n"
    for text, total in ((half[:60], 1.0), (half[60:], 3.0)):  # a line still being written
        parsed.clear()
        with path.open("a") as f:
            f.write(text)
        os.utime(path, (END / 1000, END / 1000))
        assert totals(tmp_path, spend) == {"s": total}
    assert parsed == [half.encode()]  # not "a" again
    write(path, call("c", 3, 5.0))  # cut short
    assert totals(tmp_path, spend) == {"s": 5.0}


def test_the_route_answers_for_a_configured_claude_account(tmp_path, monkeypatch):
    monkeypatch.setattr(S.app.state, "usage", SimpleNamespace(accounts={
        ("claude", "u"): {"homes": [Path(tmp_path, "home")]},
        ("codex", "c"): {"homes": [Path(tmp_path, "codex")]}}), raising=False)
    monkeypatch.setattr(S, "_panes", lambda: [SimpleNamespace(id="%1"), SimpleNamespace(id="%2")])
    monkeypatch.setattr(S.transcript, "claude_session", lambda p: {
        "sessionId": "s1", "home": str(tmp_path / ("home" if p.id == "%1" else "work"))})
    for sid in ("s1", "s3"):
        write(tmp_path / f"home/projects/p/{sid}.jsonl", call(sid, 1))

    def get(**over):
        return TestClient(S.app).get("/api/usage/sessions", params={
            "provider": "claude", "dir": f"{tmp_path}/home/", "since": START, "until": END, **over})
    assert {s["id"]: s["pane"] for s in get().json()["sessions"]} == {"s1": "%1", "s3": None}
    for bad in ({"dir": "/etc"}, {"dir": f"{tmp_path}/codex"}, {"provider": "codex"},
                {"until": START}):
        assert get(**bad).status_code == 400


@pytest.mark.parametrize(("hours", "step"), [(1, 1), (5, 5), (168, 180), (720, 720), (9600, 1440)])
def test_buckets_are_round(hours, step):
    assert claude_spend.bucket(hours * 60 * MINUTE) == step * MINUTE
