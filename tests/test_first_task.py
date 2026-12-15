"""What each agent's own record says of the first prompt's work (openbus/first_task.py), in
records invented in the shape each one writes."""

import json

import pytest

from openbus import first_task


def at(minute, second=0):
    return f"2026-01-02T03:{minute:02}:{second:02}Z"


def claude(*, sub=False):
    def said(mid, when, stop, out):
        return {"type": "assistant", "timestamp": when, "isSidechain": sub, "message": {
            "id": mid, "stop_reason": stop, "usage": {
                "input_tokens": 2, "cache_creation_input_tokens": 100,
                "cache_read_input_tokens": 90_000, "output_tokens": out}}}

    def typed(when):
        return {"type": "user", "timestamp": when, "origin": {"kind": "human"}}
    return [{"type": "mode"}, typed(at(0)),
            said("a", at(1), None, 1), said("a", at(1), "tool_use", 8),
            {"type": "user", "timestamp": at(2)}, said("b", at(3), "end_turn", 10),
            # A background job it started wakes it: still the same task.
            {"type": "user", "timestamp": at(4), "origin": {"kind": "task-notification"}},
            said("c", at(5), "end_turn", 10)], [typed(at(50)), said("d", at(59), "end_turn", 999)]


def codex(*, helper=False):
    def event(when, kind, **more):
        return {"type": "event_msg", "timestamp": when, "payload": {"type": kind, **more}}

    def total(when, read, cached, out):
        return event(when, "token_count", info={"total_token_usage": {
            "input_tokens": read, "cached_input_tokens": cached, "output_tokens": out}})
    return [{"type": "session_meta", "payload": {}}, event(at(0), "task_started"),
            event(at(1), "token_count", info=None), total(at(2), 1000, 900, 5),
            {"type": "response_item", "payload": {
                "type": "function_call", "name": "spawn_agent" if helper else "shell"}},
            total(at(4), 90_000, 89_700, 30), event(at(5), "task_complete")], [
        event(at(50), "task_started"), total(at(51), 999_999, 0, 9), event(at(59), "task_complete")]


def freehand():
    def call(n, when, out):
        return {"kind": "model_call", "ts": when, "request": n, "input_tokens": 9100,
                "cached_tokens": 9000, "output_tokens": out}
    return [{"kind": "user", "ts": 0}, call(1, 60, 20), {"kind": "assistant", "ts": 60},
            {"kind": "tool_call", "ts": 60}, {"kind": "tool_result", "ts": 70},
            call(2, 300, 110), {"kind": "assistant", "ts": 300}], [
        {"kind": "user", "ts": 3000}, call(3, 3600, 999), {"kind": "assistant", "ts": 3600}]


def antigravity():
    def step(n, when, out, **more):
        return {"type": "PLANNER_RESPONSE", "step_index": n, "created_at": when,
                "input_tokens": 100, "cache_read_tokens": 80_000, "output_tokens": out, **more}

    def typed(when):
        return {"type": "USER_INPUT", "created_at": when}
    return [typed(at(0)), step(1, at(1), 20, tool_calls=[{}]), {"type": "GENERIC"},
            step(2, at(5), 110)], [typed(at(50)), step(4, at(59), 999)]


def read(tmp_path, icon, records):
    path = tmp_path / "record.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in records))
    return first_task.read(icon, path)


@pytest.mark.parametrize(("icon", "record"), [
    ("claude", claude), ("codex", codex), ("freehand", freehand), ("antigravity", antigravity)])
def test_the_first_prompts_work_is_measured_alike_and_no_later_ones(tmp_path, icon, record):
    first, later = record()
    tokens = {"claude": 334}.get(icon, 330)
    if icon != "codex":  # its turn's end is the task's: the others may be woken again
        assert read(tmp_path, icon, first) == {"seconds": 300, "tokens": tokens}
    assert read(tmp_path, icon, first + later) == {"seconds": 300, "tokens": tokens, "done": True}


def test_what_a_record_does_not_say_is_left_out(tmp_path):
    first, later = claude()
    assert read(tmp_path, "claude", first[:4]) == {}  # still at work
    assert read(tmp_path, "claude", [*first[:4], *later]) == {"done": True}  # cut short
    assert read(tmp_path, "claude", [*first, claude(sub=True)[0][2]]) == {"seconds": 300}
    assert read(tmp_path, "codex", codex(helper=True)[0]) == {"seconds": 300, "done": True}
    helpers = tmp_path / "record/subagents/workflows/w"
    helpers.mkdir(parents=True)
    helper = helpers / "agent-1.jsonl"
    helper.write_text(json.dumps({"type": "user", "timestamp": at(55)}) + "\n")
    whole = {"seconds": 300, "tokens": 334, "done": True}
    assert read(tmp_path, "claude", first + later) == whole  # a later request's helper
    helper.write_text("null\n")  # unreadable: it may be the task's
    assert read(tmp_path, "claude", first + later) == {"seconds": 300, "done": True}
    helper.write_text('{"type": "mode"}\n' + json.dumps({"timestamp": at(2)}) + "\n")
    assert read(tmp_path, "claude", first + later) == {"seconds": 300, "done": True}
    helper.unlink()
    cut = [x for x in codex()[0] if (x["payload"].get("type") != "task_complete")]
    cut.append({"type": "event_msg", "timestamp": at(6), "payload": {"type": "turn_aborted"}})
    assert read(tmp_path, "codex", cut) == {"done": True}
    assert read(tmp_path, "claude", [{"type": "assistant", "message": "another shape"}]) == {}
    (tmp_path / "record.jsonl").write_text('{"type": "us')
    assert first_task.read("claude", tmp_path / "record.jsonl") == {}


def test_a_resumed_codex_threads_first_rollout_is_the_one_measured(tmp_path):
    folder = tmp_path / "sessions/2026/01/02"
    folder.mkdir(parents=True)
    first = folder / "rollout-2026-01-02T03-00-00-abc.jsonl"
    resumed = tmp_path / "sessions/2026/01/03/rollout-2026-01-03T03-00-00-abc_def.jsonl"
    resumed.parent.mkdir()
    for path in (first, resumed):
        path.touch()
    assert first_task.record("codex", "abc", str(resumed)) == first
    assert first_task.record("omp", "abc", "/x") is None
    assert first_task.record("claude", "abc", None) is None
