"""Plan usage by session: whose calls they are, when, and reading only what is new."""
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import server as S
from openbus import spend as spend_module
from openbus.spend import Spend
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
            (spend or Spend()).report("claude", [str(home)], START, END)["sessions"]}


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
    found = Spend().report("claude", [str(tmp_path)], START, END)
    beds, seeds = found["sessions"]
    buckets = beds.pop("buckets")
    assert beds == {"id": "beds", "title": "Plan the beds", "total": 9.0, "cwd": None,
                    "headless": False, "runs": 1}
    assert (found["bucket_ms"], found["start"], len(buckets)) == (5 * MINUTE, START, 60)
    assert {i: v for i, v in enumerate(buckets) if v} == {0: 5.0, 12: 4.0}
    assert (seeds["title"], found["total"]) == (None, 9.5)


def test_the_digest_counts_a_workflows_helpers(tmp_path):
    write(tmp_path / "projects/p/s/subagents/workflows/wf_1/agent-1.jsonl", call("a", 1))
    assert sum(r["d"] for r in digest.spend([str(tmp_path)], [], END / 1000)) == 1.0


def test_only_appended_bytes_are_read_again(tmp_path, monkeypatch):
    path, spend, parsed = write(tmp_path / "projects/p/s.jsonl", call("a", 1)), Spend(), []
    loads = json.loads
    monkeypatch.setattr(spend_module.json, "loads", lambda b: parsed.append(b) or loads(b))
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
    path.unlink()  # its calls are let go too
    assert totals(tmp_path, spend) == {}
    assert not spend._files


def test_the_route_answers_for_a_configured_account(tmp_path, monkeypatch):
    monkeypatch.setattr(S.app.state, "usage", SimpleNamespace(accounts={
        ("claude", "u"): {"homes": [Path(tmp_path, "home")]},
        ("codex", "c"): {"homes": [Path(tmp_path, "codex")]}}), raising=False)
    monkeypatch.setattr(S.app.state, "watcher", SimpleNamespace(states=[
        {"pane_id": "%1", "turn": "s1.jsonl:ab"}, {"pane_id": "%2", "turn": "9f3e"},
        {"pane_id": "%3", "turn": f"rollout-2027-01-15T08-00-00-{THREAD}0.jsonl:cd"}]),
        raising=False)
    for sid in ("s1", "s3"):
        write(tmp_path / f"home/projects/p/{sid}.jsonl", call(sid, 1))
    write(tmp_path / f"codex/sessions/2027/01/15/rollout-2027-01-15T08-00-00-{THREAD}0.jsonl",
          meta(THREAD + "0"), count(1, 9, out=1))

    def get(**over):
        return TestClient(S.app).get("/api/usage/sessions", params={
            "provider": "claude", "dir": f"{tmp_path}/home/", "since": START, "until": END, **over})
    assert {s["id"]: s["pane"] for s in get().json()["sessions"]} == {"s1": "%1", "s3": None}
    codex = get(provider="codex", dir=f"{tmp_path}/codex").json()["sessions"]
    assert [(s["id"], s["pane"]) for s in codex] == [(THREAD + "0", "%3")]
    for bad in ({"dir": "/etc"}, {"dir": f"{tmp_path}/codex"}, {"provider": "gemini"},
                {"until": START}):
        assert get(**bad).status_code == 400


THREAD = "01a2be98-0000-7000-8000-00000000000"


def meta(thread, parent=None, cwd="/w/garden", originator="codex_cli_rs", source="cli"):
    return {"type": "session_meta", "payload": {"id": thread, "parent_thread_id": parent,
                                                "cwd": cwd, "originator": originator,
                                                "source": source}}


def count(minute, total, out=0, cached=0, fresh=0):
    """A Codex token_count: `total` the thread's running total, and this call's tokens."""
    stamp = datetime.fromtimestamp((START + minute * MINUTE) / 1000, UTC).isoformat()
    return {"timestamp": stamp, "type": "event_msg", "payload": {"type": "token_count", "info": {
        "total_token_usage": {"total_tokens": total}, "last_token_usage": {
            "input_tokens": fresh + cached, "cached_input_tokens": cached, "output_tokens": out}}}}


def test_codex_threads_helpers_and_headless_runs(tmp_path):
    day = tmp_path / "sessions/2027/01/15"
    rollout = lambda t: day / f"rollout-2027-01-15T08-00-00-{t}.jsonl"  # noqa: E731
    index = {"id": THREAD + "1", "thread_name": "Prune"}
    (tmp_path / "session_index.jsonl").write_text(json.dumps(index) + "\n")
    # $10 per 1M output, $1.25 fresh input, $0.125 cached.
    # A repeat, even out of the window, stays the first call's; an archived thread counts.
    write(rollout(THREAD + "1"), meta(THREAD + "1"), count(1, 10, out=100_000),
          count(400, 10, out=100_000), count(2, 20, fresh=800_000, cached=8_000_000))
    write(tmp_path / f"archived_sessions/rollout-2027-01-15T08-00-00-{THREAD}2.jsonl",
          meta(THREAD + "2", parent=THREAD + "1"), count(3, 5, out=100_000))
    write(day / f"rollout-2027-01-15T14-00-00-{THREAD}2.jsonl",  # resumed: its copy, read first
          meta(THREAD + "2", parent=THREAD + "1"), count(400, 5, out=100_000))
    write(rollout(THREAD + "6"), meta(THREAD + "6", THREAD + "7"), count(6, 2, out=50_000))
    old = write(rollout(THREAD + "7"), meta(THREAD + "7", THREAD + "2"))  # idle since before
    was = write(day / f"rollout-2027-01-15T06-00-00-{THREAD}8.jsonl",  # and its resumed copy
                meta(THREAD + "8"), count(-60, 7, out=100_000))
    for idle in (old, was):
        os.utime(idle, (START / 1000 - 60, START / 1000 - 60))
    write(rollout(THREAD + "8"), meta(THREAD + "8"), count(7, 7, out=100_000))
    # Two `codex exec` runs in one folder, either way a rollout says so, and a helper of one
    # that ran elsewhere.
    for n, how in ((3, {"originator": "codex_exec"}), (4, {"originator": None, "source": "exec"})):
        write(rollout(THREAD + str(n)), meta(THREAD + str(n), None, "/w/shed", **how),
              count(4, 5, out=200_000))
    write(rollout(THREAD + "5"), meta(THREAD + "5", THREAD + "3", "/w/elsewhere"),
          count(5, 1, out=100_000))
    rows = Spend().report("codex", [str(tmp_path)], START, END)["sessions"]
    assert [(r["id"], r["title"], r["headless"], r["runs"], round(r["total"], 2))
            for r in rows] == [
        ("cwd:/w/shed", None, True, 2, 5.0), (THREAD + "1", "Prune", False, 1, 4.5)]


def test_a_headless_claude_run_counts_for_its_folder(tmp_path):
    p = tmp_path / "projects/-w"
    for sid in ("a", "b"):
        write(p / f"{sid}.jsonl", {**call(sid, 1), "entrypoint": "sdk-cli", "cwd": "/w/shed"})
    write(p / "c.jsonl", {**call("c", 1), "entrypoint": "cli", "cwd": "/w/shed"})
    assert totals(tmp_path) == {"cwd:/w/shed": 2.0, "c": 1.0}


@pytest.mark.parametrize(("hours", "step"),
                         [(1, 1), (5, 5), (168, 180), (720, 720), (1800, 1440), (9600, 8640)])
def test_buckets_are_round(hours, step):
    assert spend_module.bucket(hours * 60 * MINUTE) == step * MINUTE
