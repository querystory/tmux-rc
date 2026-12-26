"""Plan usage by session: whose calls they are, when, and reading only what is new."""
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from openbus import claude_spend
from openbus import server as S
from openbus.claude_spend import MINUTE, Spend, bucket
from scripts import digest

START = int(datetime(2027, 1, 15, 8, tzinfo=UTC).timestamp()) * 1000
END = START + 300 * MINUTE


def call(key, minute, usd=1.0, **usage):
    """An Opus call `minute` minutes into the window: $20 per 1M output tokens."""
    stamp = datetime.fromtimestamp((START + minute * MINUTE) / 1000, UTC).isoformat()
    return {"type": "assistant", "timestamp": stamp, "message": {
        "id": key, "model": "claude-opus", "usage": {"output_tokens": usd * 50_000, **usage}}}


def write(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    os.utime(path, (END / 1000, END / 1000))
    return path


def report(*dirs, others=(), spend=None, since=START, until=END):
    return (spend or Spend()).report([str(d) for d in dirs], [str(o) for o in others], since,
                                     until)


def raising(error):
    def fail():
        raise error
    return fail


def totals(found):
    return {s["id"]: s["total"] for s in found["sessions"]}


def test_helpers_and_workflows_count_for_their_session(tmp_path):
    p = tmp_path / "projects/-w-garden"
    write(p / "beds.jsonl", {"type": "custom-title", "customTitle": "Plan the beds"},
          {"type": "ai-title", "aiTitle": "Garden beds"}, call("a", 1), call("a", 1, 2.0))
    write(p / "beds/subagents/agent-1.jsonl", call("b", 2, 3.0), call("a", 1))
    write(p / "beds/subagents/workflows/wf_1/agent-2.jsonl", call("c", 61, 4.0))
    write(p / "soil.jsonl", {"type": "ai-title", "aiTitle": "Soil test"}, call("d", 5))
    write(p / "seeds.jsonl", call("e", 5, 0.5))
    found = report(tmp_path)
    beds, soil, seeds = found["sessions"]
    buckets = beds.pop("buckets")
    assert beds == {"id": "beds", "title": "Plan the beds", "total": 9.0}  # "a" once, whole
    assert (found["bucket_ms"], len(buckets)) == (5 * MINUTE, 60)
    assert {i: v for i, v in enumerate(buckets) if v} == {0: 5.0, 12: 4.0}
    assert (soil["title"], seeds["title"], found["total"]) == ("Soil test", None, 10.5)
    # The digest counts the same helpers, workflows' included.
    assert sum(r["d"] for r in digest.spend([str(tmp_path)], [], END / 1000)) == 10.5


def test_an_idle_sessions_title_is_read_for_its_running_helpers(tmp_path):
    p = tmp_path / "projects/-w-garden"
    own = write(p / "beds.jsonl", {"type": "ai-title", "aiTitle": "Garden beds"})
    os.utime(own, (1, 1))
    write(p / "beds/subagents/agent-1.jsonl", call("b", 2))
    assert report(tmp_path)["sessions"][0]["title"] == "Garden beds"


def test_a_window_holds_its_start_and_not_its_end(tmp_path):
    write(tmp_path / "projects/p/s.jsonl", call("a", -.01), call("b", 0), call("c", 299.99),
          call("d", 300))
    found = report(tmp_path)
    s = found["sessions"][0]
    assert (s["total"], s["buckets"][0], s["buckets"][-1]) == (2.0, 1.0, 1.0)
    assert report(tmp_path, since=END + 1, until=END + 2)["sessions"] == []


@pytest.mark.parametrize(("minutes", "step"), [(1, 1), (300, 5), (7 * 1440, 180), (30 * 1440, 720),
                                               (400 * 1440, 6 * 1440)])
def test_buckets_are_few_and_round(minutes, step):
    assert bucket(minutes * MINUTE) == step * MINUTE
    assert minutes / step <= claude_spend.BUCKETS


def test_only_appended_bytes_are_read_again(tmp_path, monkeypatch):
    path, spend, parsed = write(tmp_path / "projects/p/s.jsonl", call("a", 1)), Spend(), []
    loads = json.loads
    monkeypatch.setattr(claude_spend.json, "loads", lambda b: parsed.append(b) or loads(b))
    assert totals(report(tmp_path, spend=spend)) == {"s": 1.0}
    half = json.dumps(call("b", 2, 2.0)) + "\n"

    def append(text):
        with path.open("a") as f:
            f.write(text)
        os.utime(path, (END / 1000, END / 1000))

    append(half[:60])
    assert totals(report(tmp_path, spend=spend)) == {"s": 1.0}
    append(half[60:])
    parsed.clear()
    assert totals(report(tmp_path, spend=spend)) == {"s": 3.0}
    assert parsed == [half.encode()]  # not "a" again
    assert totals(report(tmp_path, spend=spend)) == {"s": 3.0} and len(parsed) == 1


def test_a_replaced_cut_or_deleted_file_is_not_remembered(tmp_path):
    path, spend = write(tmp_path / "projects/p/s.jsonl", call("a", 1), call("b", 2)), Spend()
    assert totals(report(tmp_path, spend=spend)) == {"s": 2.0}
    write(path, call("c", 3, 5.0))  # shorter, in place
    assert totals(report(tmp_path, spend=spend)) == {"s": 5.0}
    write(tmp_path / "new", call("d", 3, 6.0), call("e", 3, 6.0)).replace(path)  # longer
    assert totals(report(tmp_path, spend=spend)) == {"s": 12.0}
    path.unlink()
    assert report(tmp_path, spend=spend)["sessions"] == []
    assert not spend._files


def later():
    time.sleep(.02)  # past the clock's tick: which file is the older is what is tested


@pytest.mark.parametrize("on", [90, 4])  # the original runs on till minute 5
def test_a_moved_sessions_calls_stay_with_the_account_that_made_them(tmp_path, on):
    home, work = tmp_path / "home", tmp_path / "work"
    for config, more in ((home, call("o", 5)), (work, call("c", on, 4.0))):
        write(config / "projects/p/s.jsonl", call("a", 1), call("b", 2), more)
        write(config / "projects/p/s/subagents/agent-1.jsonl", call("h", 3, 8.0))
        later()
    assert totals(report(home, others=[work])) == {"s": 11.0}
    assert totals(report(work, others=[home])) == {"s": 4.0}
    assert totals(report(home, work)) == {"s": 15.0}  # two dirs of one account
    rows = digest.spend([str(work), str(home)], [], END / 1000)  # the digest credits them alike
    assert sum(r["d"] for r in rows if r["acct"] == str(work)) == 4.0


def test_copies_with_no_creation_time_or_in_another_folder_are_still_one(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_spend, "_made", lambda path: 0)
    home, work = tmp_path / "home", tmp_path / "work"
    write(home / "projects/p/s.jsonl", call("a", 1))
    write(work / "projects/q/s.jsonl", call("a", 1), call("b", 2, 2.0))
    assert totals(report(home, others=[work])) == {"s": 1.0}
    assert totals(report(work, others=[home])) == {"s": 2.0}


def test_a_forks_shared_calls_are_its_parents(tmp_path):
    write(tmp_path / "projects/p/parent.jsonl", call("a", 1), call("y", 20))
    later()
    write(tmp_path / "projects/p/fork.jsonl", call("a", 1), call("z", 9, 2.0))
    assert totals(report(tmp_path)) == {"fork": 2.0, "parent": 2.0}


def test_a_malformed_record_is_passed_over(tmp_path):
    bad = [{**call("x", 1), "timestamp": "noon"}, {**call("y", 1), "timestamp": None},
           {"type": "assistant", "message": {"id": "z", "usage": "lots"}}, call(["list"], 1),
           call("w", 1, float("inf")), call("v", 1, 10 ** 310)]
    write(tmp_path / "projects/p/s.jsonl", *bad, call("a", 1, 1e-6))
    assert totals(report(tmp_path)) == {"s": pytest.approx(1e-6)}  # nor is a tiny call lost


@pytest.fixture
def client(tmp_path, monkeypatch):
    def account(name):
        return {"homes": [Path(tmp_path, name)], "panes": []}
    monkeypatch.setattr(S.app.state, "usage", SimpleNamespace(accounts={
        ("claude", "u1"): account("home"), ("claude", "u2"): account("work"),
        ("codex", "c"): account("codex")}), raising=False)
    monkeypatch.setattr(S.app.state, "watcher", SimpleNamespace(
        states=[{"pane_id": "%1", "tool": "claude"}, {"pane_id": "%2", "tool": "claude"}]),
        raising=False)
    monkeypatch.setattr(S, "_spend", Spend())
    monkeypatch.setattr(S.tmux, "list_panes", lambda: [
        SimpleNamespace(id=i, pid=i[1:]) for i in ("%1", "%2", "%3")])
    monkeypatch.setattr(S.transcript, "claude_session", lambda p: {
        "sessionId": "s1", "home": str(tmp_path / {"1": "home", "2": "work"}.get(p.pid, ""))})
    return TestClient(S.app)


def test_the_route_names_each_sessions_pane(client, tmp_path, monkeypatch):
    for sid in ("s1", "s3"):
        write(tmp_path / f"home/projects/p/{sid}.jsonl", call(sid, 1))
    query = {"provider": "claude", "dir": f"{tmp_path}/home/", "since": START, "until": END}

    def panes():
        found = client.get("/api/usage/sessions", params=query).json()
        assert (found["start"], found["total"]) == (START, 2.0)
        return {s["id"]: s["pane"] for s in found["sessions"]}

    assert panes() == {"s1": "%1", "s3": None}  # not %2, its copy on another account
    monkeypatch.setattr(S.tmux, "list_panes", raising(OSError))
    assert panes() == {"s1": None, "s3": None}  # no tmux: the sums all the same


@pytest.mark.parametrize(("over", "says"), [
    ({"dir": "/etc"}, "configured"), ({"dir": "home/../../"}, "configured"),
    ({"dir": "codex"}, "configured"), ({"provider": "codex"}, "only Claude"),
    ({"until": START}, "after since")])
def test_the_route_refuses_what_it_cannot_answer(client, tmp_path, over, says):
    if over.get("dir", "/")[0] != "/":
        over = {"dir": f"{tmp_path}/{over['dir']}"}
    query = {"provider": "claude", "dir": f"{tmp_path}/home", "since": START, "until": END, **over}
    reply = client.get("/api/usage/sessions", params=query)
    assert reply.status_code == 400 and says in reply.json()["detail"]
