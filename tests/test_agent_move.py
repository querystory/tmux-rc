"""Move to another agent: Codex -> Claude Code by writing a transcript, Claude Code -> Codex
through Codex's importer (a stand-in app-server here). Every conversation is invented."""
import hashlib
import io
import json
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openbus import agent_move, expunge

TID = "01a10000-0000-7000-8000-00000000000a"
IDLE = lambda _sid: False  # noqa: E731 - no thread runs on the target


def _rollout(path, *items):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(i) + "\n" for i in items) + "{half a line")
    return path


def _item(payload, kind="response_item"):
    return {"timestamp": "2026-10-09T10:00:00Z", "type": kind, "payload": payload}


def _said(role, text):
    return _item({"type": "message", "role": role,
                  "content": [{"type": "input_text" if role == "user" else "output_text",
                               "text": text}]})


CONVERSATION = [
    _item({"id": TID, "cwd": "/srv/garden"}, "session_meta"),
    _said("user", "<environment_context>\n  <cwd>/srv/garden</cwd>\n</environment_context>"),
    _said("user", "Water the tomatoes"),  # the model's copy of the ask: the event is the record
    _item({"type": "item_completed", "item": {
        "type": "UserMessage", "content": [{"type": "text", "text": "Water the tomatoes"}]}},
        "event_msg"),
    _item({"type": "reasoning", "summary": [], "encrypted_content": "sealed"}),
    _item({"type": "function_call", "name": "exec_command", "call_id": "c1",
           "arguments": json.dumps({"cmd": "water --bed tomatoes"})}),
    _item({"type": "function_call_output", "call_id": "c1", "output": "x" * 5000}),
    _item({"type": "agent_message", "author": "helper",
           "content": [{"type": "text", "text": "aside"}]}),
    _said("assistant", "Watered bed 3."),
]


def test_a_codex_thread_reads_as_the_importer_would_write_it(tmp_path):
    patch = _item({"type": "custom_tool_call", "name": "apply_patch", "input": "*** basil"})
    basil = _item({"type": "user_message", "message": "Now the basil"}, "event_msg")
    later = _rollout(tmp_path / f"rollout-2026-10-09T11-00-00-{TID}_2.jsonl", basil, patch)
    first = _rollout(tmp_path / f"rollout-2026-10-09T10-00-{TID}.jsonl", *CONVERSATION)
    turns = agent_move.codex_turns([first, later])
    assert [t[0] for t in turns] == ["user", "assistant", "user", "assistant"]
    assert turns[0][1] == "Water the tomatoes"  # injected context and the model's copy left out
    reply = turns[1][1]
    assert reply.startswith('[external_agent_tool_call: exec_command]\n{"cmd": "water')
    assert f"[external_agent_tool_result]\n{'x' * 4000}\n[/external_agent_tool_result]" in reply
    assert reply.endswith("Watered bed 3.") and "sealed" not in reply and "aside" not in reply
    note = "[external_agent_tool_call: apply_patch]\n*** basil\n[/external_agent_tool_call]"
    assert turns[2:] == [["user", "Now the basil"], ["assistant", note]]  # the older event too


def test_a_long_thread_keeps_its_first_ask_and_the_newest_turns():
    turns = [["user", "first ask"], *([["assistant", "a" * 10], ["user", "u" * 10]] * 5)]
    kept = agent_move.budget(turns, limit=45)
    assert kept[0] == ["user", "first ask"] and kept[-3:] == turns[-3:]
    assert kept[1][1].startswith("[Earlier turns were left out") and len(kept) == 5
    assert agent_move.budget(turns) == turns and agent_move.budget([]) == []
    huge = agent_move.budget([["user", "q" * 900], ["assistant", "w" * 900]], limit=400)
    assert [t[:100] for _, t in huge] == ["q" * 100, "w" * 100] and len(huge[1][1]) < 200
    assert "cut to fit" in huge[1][1]  # the newest turn kept, its start


def test_a_codex_session_becomes_a_claude_transcript_it_can_resume(tmp_path):
    codex, claude = tmp_path / ".codex", tmp_path / ".claude"
    _rollout(codex / f"sessions/2026/10/09/rollout-2026-10-09T10-00-00-{TID}.jsonl", *CONVERSATION)
    s = expunge.Session("codex", TID, codex, tmp_path / "agent-history", 0, "")
    sid = agent_move.move(s, "claude", claude, "/srv/garden", "claude", None, IDLE)
    out = claude / f"projects/-srv-garden/{sid}.jsonl"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["type"] for r in rows] == ["user", "assistant"]
    assert [r["parentUuid"] for r in rows] == [None, rows[0]["uuid"]]  # one chain
    assert {r["sessionId"] for r in rows} == {sid} and rows[0]["cwd"] == "/srv/garden"
    assert rows[0]["message"] == {"role": "user", "content": "Water the tomatoes"}
    assert rows[0]["origin"] == {"kind": "human"} and "origin" not in rows[1]
    with pytest.raises(LookupError, match="too long"):
        agent_move.move(s, "claude", claude, "/srv/" + "g" * 300, "claude", None, IDLE)
    assert agent_move._text([{"type": "input_image"}, {"type": "text", "text": "this"}]) == \
        "[An image was here; it did not carry over.]\nthis"
    assert rows[1]["message"]["content"][0]["text"].endswith("Watered bed 3.")


# Codex's app-server, as far as the import goes, with the real one's rules (0.178.0): one
# ledger record per path, with the hash of the whole staged file; a thread grows only while it
# ends as the importer left it and the copy extends it; else it reports no success, no failure.
# A thread is a file of texts in $CODEX_HOME. It also records what it was run with.
FAKE = """#!{python}
import hashlib, json, os, sys
home = os.environ["CODEX_HOME"]
ledger = os.path.join(home, "external_agent_session_imports.json")
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") != "externalAgentConfig/import":
        continue
    path = m["params"]["migrationItems"][0]["details"]["sessions"][0]["path"]
    data = open(path).read()
    json.dump({{"env": sorted(os.environ), "path": path, "text": data, "under_home":
        path.startswith(os.environ["HOME"] + "/.claude/projects/")}},
        open(os.path.join(home, "seen.json"), "w"))
    if "fail" in data:
        print(json.dumps({{"method": "externalAgentConfig/import/completed", "params": {{
            "itemTypeResults": [{{"successes": [], "failures": [{{"message": path}}]}}]}}}}),
            flush=True)
        continue
    texts = [r["message"]["content"] for r in map(json.loads, data.splitlines()) if "message" in r]
    records = json.load(open(ledger))["records"] if os.path.exists(ledger) else []
    old = next((r for r in records if r["source_path"] == path), None)
    tid = old["imported_thread_id"] if old else f"thread-{{len(records)}}"
    thread = os.path.join(home, tid)
    was = json.load(open(thread)) if old else []
    done, digest = [], hashlib.sha256(data.encode()).hexdigest()
    if len(texts) > len(was) and texts[:len(was)] == was:
        json.dump(texts, open(thread, "w"))
        records = [r for r in records if r is not old] + [{{"source_path": path,
            "imported_thread_id": tid, "content_sha256": digest, "title": next((r["customTitle"]
            for r in map(json.loads, data.splitlines()) if "customTitle" in r), texts[0])}}]
        json.dump({{"records": records}}, open(ledger, "w"))
        done = [{{"target": tid}}]
    print(json.dumps({{"method": "externalAgentConfig/import/completed", "params": {{
        "itemTypeResults": [{{"itemType": "SESSIONS", "successes": done, "failures": []}}]}}}}),
        flush=True)
"""


def _claude(kind, text=None, **more):
    said = {"message": {"role": kind, "content": text}} if text else {}
    return {"type": kind, "uuid": f"u-{text}", **said, **more}


def _compacted(*kept, before=False, named=("preservedSegment", "preservedMessages"), uuid="cut"):
    """A compaction that kept these messages, named by the first and last of them, by a list,
    or by both."""
    ids, anchor = [f"u-{t}" for t in kept], {"anchorUuid": uuid if before else "u-Summary: beds"}
    names = {"preservedSegment": {"headUuid": ids[0], "tailUuid": ids[-1], **anchor},
             "preservedMessages": {"uuids": ids, **anchor}}
    return {"type": "system", "subtype": "compact_boundary", "uuid": uuid,
            "compactMetadata": {k: names[k] for k in named}}


ENDS, LIST = ["preservedSegment"], ["preservedMessages"]
SUMMARY = _claude("user", "Summary: beds", isCompactSummary=True)


def _lines(*records):
    return "".join(json.dumps(r) + "\n" for r in records)


@pytest.fixture
def garden(tmp_path, monkeypatch):
    """A Claude session, the Codex account beside it, and a move between them."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "never passed on")
    fake = tmp_path / "codex"
    fake.write_text(FAKE.format(python=sys.executable))
    fake.chmod(0o755)
    claude, codex = tmp_path / ".claude-personal", tmp_path / ".codex"
    log = claude / "projects/-srv-garden/ab12.jsonl"
    log.parent.mkdir(parents=True)
    codex.mkdir()
    s = expunge.Session("claude", "ab12", claude, tmp_path / "agent-history", 0, "")

    def move(busy=IDLE, *, grows=False):
        before = log.read_bytes()
        try:
            return agent_move.move(s, "codex", codex, "/srv/garden", str(fake), os.defpath, busy)
        finally:
            assert grows or log.read_bytes() == before  # the source is never touched
            assert not list((tmp_path / "state").rglob("*.jsonl"))  # and the copy is gone

    def add(*records):
        with log.open("a") as f:
            f.write(_lines(*records))
    return SimpleNamespace(log=log, codex=codex, move=move, add=add,
                           thread=lambda t: json.loads((codex / t).read_text()))


def test_a_claude_session_goes_through_codexs_own_importer(garden):
    ask = _lines(_claude("user", "Plant basil"))
    garden.log.write_text(ask + '{"type": "assist')  # mid-append: the copy ends whole
    first = garden.move()
    seen = json.loads((garden.codex / "seen.json").read_text())
    assert seen["under_home"] and seen["text"] == ask
    # Nothing of the daemon's (LC_CTYPE is the stand-in's own Python coercing its locale).
    assert set(seen["env"]) - {"LC_CTYPE"} == {"CODEX_HOME", "HOME", "PATH"}
    Path(seen["path"]).write_text("left by a crash")  # under _MOVES, any copy here is stale
    garden.log.write_text(ask)
    assert garden.move() == first  # unchanged: the thread its ledger names
    (garden.codex / "seen.json").unlink()
    with pytest.raises(LookupError, match="running"):  # refused before any import
        garden.move({first}.__contains__)
    assert not (garden.codex / "seen.json").exists()


def test_nothing_to_import_or_a_reported_failure_is_refused(garden):
    garden.log.write_text(_lines({"type": "mode"}))
    with pytest.raises(LookupError, match="nothing to import"):
        garden.move()
    garden.add(_claude("user", "Plant basil"))
    garden.move()
    garden.add(_claude("user", "fail"))
    with pytest.raises(LookupError, match="could not import"):  # never the old thread instead
        garden.move()


def test_a_session_moved_again_never_drops_its_new_turns(garden):
    garden.add(_claude("user", "Plant basil"), _claude("assistant", "Planted"))
    first = garden.move()
    garden.add(_claude("user", "Now thyme"))
    assert garden.move() == first and garden.thread(first)[-1] == "Now thyme"
    with_codex_turn = [*garden.thread(first), "Codex: watered"]
    (garden.codex / first).write_text(json.dumps(with_codex_turn))
    title = {"type": "ai-title", "aiTitle": "Herbs"}
    garden.add(title, {"type": "mode"}, _claude("user", "aside", isSidechain=True),
               _claude("user", "hidden", isMeta=True))
    assert garden.move() == first  # nothing was said since: Codex's own turn stays in view
    garden.add(title, _claude("user", "Now mint"))
    second = garden.move()
    assert second != first and garden.thread(first) == with_codex_turn
    assert garden.thread(second) == ["Plant basil", "Planted", "Now thyme", "Now mint"]
    garden.add({"type": "custom-title", "customTitle": "Spring"})  # renamed, nothing said
    assert garden.move({first}.__contains__) == second  # the newest thread is the current one
    with pytest.raises(LookupError, match="running"):
        garden.move({second}.__contains__)
    garden.add(_compacted("Now mint"), SUMMARY)  # no longer an extension of what was imported
    third = garden.move()
    assert third not in (first, second) and garden.thread(third) == ["Summary: beds", "Now mint"]
    garden.add(_claude("user", "Now sage"))
    assert garden.move() == third and garden.thread(third)[-1] == "Now sage"


def test_a_thread_imported_from_a_whole_copy_is_still_the_one(garden):
    garden.add({"type": "mode"}, _claude("user", "Plant basil"))
    first = garden.move()
    ledger = garden.codex / "external_agent_session_imports.json"
    records = json.loads(ledger.read_text())
    records["records"][0]["content_sha256"] = hashlib.sha256(garden.log.read_bytes()).hexdigest()
    ledger.write_text(json.dumps(records))
    garden.add({"type": "mode"}, {"type": "ai-title", "aiTitle": "Herbs"})  # idle since
    assert garden.move() == first


def test_both_imports_of_a_move_read_the_same_conversation(garden, monkeypatch):
    garden.add(_claude("user", "Plant basil"))
    first, run = garden.move(), agent_move._import
    (garden.codex / first).write_text('["Plant basil", "Codex: watered"]')
    garden.add(_claude("user", "Now thyme"))

    def then_claude_goes_on(*args):
        done = run(*args)
        garden.add(_claude("user", "said while the first import ran"))
        garden.log.rename(garden.log.with_suffix(".old"))  # or replaced by another, as long
        garden.log.write_text("x" * garden.log.with_suffix(".old").stat().st_size)
        return done
    monkeypatch.setattr(agent_move, "_import", then_claude_goes_on)
    second = garden.move(grows=True)
    assert second != first and garden.thread(second) == ["Plant basil", "Now thyme"]


def _staged(tmp_path, *records):
    (log := tmp_path / "log.jsonl").write_text(_lines(*records))
    with log.open("rb") as src:
        agent_move.stage_copy(src, log.stat().st_size, out := io.BytesIO(), {})
    rows = map(json.loads, out.getvalue().splitlines())
    return [r["message"]["content"] if "message" in r else r["customTitle"] for r in rows]


def test_the_copy_starts_at_the_last_finished_compaction(tmp_path):
    old = [{"type": "ai-title", "aiTitle": "Herbs"}, _claude("user", "Plant basil"),
           _claude("assistant", "Planted", parentUuid="u-Plant basil")]
    said = _claude("user", 'What is "compact_boundary"?')
    once = [*old, _compacted("Planted"), SUMMARY, said]
    cut = ["Summary: beds", "Planted", 'What is "compact_boundary"?', "Herbs"]
    assert _staged(tmp_path, *old) == ["Plant basil", "Planted", "Herbs"]
    assert _staged(tmp_path, *once) == cut
    both = _compacted("Plant basil", "Planted", before=True)  # kept ahead of the summary
    assert _staged(tmp_path, *old, both, SUMMARY, said) == [
        "Plant basil", "Planted", "Summary: beds", *cut[2:]]
    ends = [_compacted("Plant basil", "Planted", before=True, named=ENDS), SUMMARY, said]
    assert _staged(tmp_path, *old, *ends) == ["Plant basil", "Planted", "Summary: beds", *cut[2:]]
    # Mid-compaction there is no summary yet: the last finished one still counts, or none.
    assert _staged(tmp_path, *once, _compacted("Planted")) == cut
    assert _staged(tmp_path, *old, _compacted("Planted")) == ["Plant basil", "Planted", "Herbs"]
    again = _claude("user", "Summary: again", isCompactSummary=True)
    over = _compacted("Planted", said["message"]["content"], uuid="cut 2")
    assert _staged(tmp_path, *once, over, again) == [  # not the summary between the two kept
        "Summary: again", "Planted", *cut[2:]]
    then = _claude("user", "Now mint", parentUuid="u-Planted")
    over = _compacted("Summary: beds", "Now mint", named=ENDS, uuid="cut 2")
    later = {**then, "parentUuid": SUMMARY["uuid"]}
    wide = _compacted("Planted", "Now mint", named=ENDS, uuid="cut 2")
    for named in (ENDS, LIST):  # the ends alone, across a compaction that relinked the chain
        assert _staged(tmp_path, *old, _compacted("Planted", named=named), SUMMARY, then, over,
                       again) == ["Summary: again", "Summary: beds", "Planted", "Now mint", "Herbs"]
        assert _staged(tmp_path, *old, _compacted("Planted", before=True, named=named), SUMMARY,
                       later, wide, again) == ["Summary: again", "Planted", "Summary: beds",
                                               "Now mint", "Herbs"]
    gap = [*old, _compacted("Plant basil", "Planted", named=LIST), SUMMARY, then]
    gap.insert(2, _claude("assistant", "dropped", parentUuid="u-Plant basil"))
    gap[3] = {**gap[3], "parentUuid": "u-dropped"}  # listed without the reply between them
    wide = _compacted("Plant basil", "Now mint", named=ENDS, uuid="cut 2")
    assert _staged(tmp_path, *gap, wide, again) == ["Summary: again", "Plant basil", "Planted",
                                                    "Now mint", "Herbs"]
    side = [{**r, "isSidechain": True} for r in (_compacted("Planted"), again)]
    assert _staged(tmp_path, *once, *side) == cut  # a subagent's compaction is not the session's


def test_a_transcript_cut_short_while_it_is_read_is_refused():
    with pytest.raises(LookupError, match="try again"):
        list(agent_move._lines(io.BytesIO(b"{}\n"), 0, 9))
    half = [d for _, _, d in agent_move._lines(io.BytesIO(b'{"type": "user"}\n'), 0, 9)]
    assert half == [{}]  # finished only after its size was taken: not part of this move
