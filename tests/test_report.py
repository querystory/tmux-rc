"""The session report (openbus/report.py). Every session, message and PR here is invented, and
neither GitHub nor a model is reached."""

import json
import os
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from openbus import accounts, agent_history, pr_titles, report, server, stale, transcript
from openbus.expunge import Session
from openbus.watcher import Watcher

SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
REPO = "example-org/garden"
LEFT = {"asked": "Plan the beds.", "left": "The plan was in review.", "state": "loose",
        "title": "Garden bed plan"}


def entry(root, name, messages=(), **meta):
    """An agent-history entry, as agent-history/index.go renders one."""
    path = root / "index" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    front = {"harness": "claude", "started": "2026-06-12T09:10:00Z", **meta}
    path.write_text("---\n" + "".join(f"{k}: {json.dumps(v)}\n" for k, v in front.items())
                    + "---\n\n# A title\n" + "".join(
                        f"\n## 2026-06-12T09:1{i}:00Z · {how}\n\n{text}\n"
                        for i, (how, text) in enumerate(messages)))


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A Claude transcript, its index, GitHub's PRs by number and the model's answers."""
    monkeypatch.setattr(accounts, "store_path", lambda: tmp_path / "state/accounts.json")
    monkeypatch.setenv("AGENT_HISTORY_DIR", str(tmp_path / "the-daemons-own"))
    monkeypatch.setattr(agent_history, "binary", lambda: None)
    stale._judged.cache_clear()
    monkeypatch.setattr(report, "_merged", {})
    monkeypatch.setattr(stale, "_expunged", set())
    path = tmp_path / f"{SID}.jsonl"
    path.write_text(json.dumps({"type": "user", "origin": {"kind": "human"},
                                "message": {"content": "Plan the beds."}}) + "\n")
    w = SimpleNamespace(root=tmp_path / "ah", path=path, github={}, answers=[LEFT], asked=[],
                        read=[], session=Session("claude", SID, tmp_path,
                                                tmp_path / "ah/index/claude", 1, "1"))

    def read_prs(refs, fields, _until):
        w.read.append((list(refs), fields))
        return {r: w.github[r[1]] for r in refs if r[1] in w.github}

    def model(_system, text, **_):
        w.asked.append(text)
        return w.answers.pop(0) if len(w.answers) > 1 else w.answers[0]

    monkeypatch.setattr(report, "read_prs", read_prs)
    monkeypatch.setattr(report.llm, "classify_text", model)
    w.build = lambda worked=(): report.build(w.session, [path], list(worked))
    yield w
    stale._judged.cache_clear()


def pr(number, state, body="", comments=(), mentions=()):
    return {"number": number, "title": f"Bed {number}", "state": state, "isDraft": False,
            "bodyText": body, "repository": {"nameWithOwner": REPO},
            "comments": {"nodes": [{"bodyText": c} for c in comments]},
            "timelineItems": {"nodes": [{"source": m} for m in mentions]}}


def url(number):
    return f"https://github.com/{REPO}/pull/{number}"


def test_stepping_in_counts_the_persons_messages_after_the_first(world):
    entry(world.root, f"claude/{SID}.md", session_id=SID, messages=[
        ("typed", "Plan the beds.\n\n## 2 · not a message: a heading I pasted"),
        ("typed", "/model opus"), ("typed", "/compact"),  # the second asks for nothing
        ("queued", "Use larch."), ("sdk", "a headless prompt"), ("exec", "codex exec resume")])
    assert world.build()["stepped_in"] == 2


def test_the_index_refreshed_is_the_panes_own_the_one_expunge_clears(world, monkeypatch):
    ran = []
    monkeypatch.setattr(agent_history, "binary", lambda: "/bin/agent-history")
    monkeypatch.setattr(agent_history.subprocess, "run", lambda args, env, **_: ran.append(
        (args[1:], env["AGENT_HISTORY_DIR"])))
    world.build()
    assert ran == [(["session", world.path], str(world.root))]


def test_a_claude_session_its_hook_indexed_is_not_read_whole_again(world, monkeypatch):
    """Claude's Stop hook keeps the entry current, so a long session's report reads only
    its transcript's tail: the index is not rebuilt from the whole file on each open."""
    ran = []
    monkeypatch.setattr(agent_history, "binary", lambda: "/bin/agent-history")
    monkeypatch.setattr(agent_history.subprocess, "run", lambda *a, **_: ran.append(a))
    entry(world.root, f"claude/{SID}.md", session_id=SID, messages=[("typed", "Plan the beds.")])
    result = {"type": "tool_result", "content": "x" * 4000}
    said = {"type": "user", "message": {"content": [result]}}
    with world.path.open("a") as f:  # far more than the tail any read of the ending takes
        f.writelines(json.dumps(said) + "\n" for _ in range(2 * transcript._TAIL // 4000))
        f.write(json.dumps({"type": "assistant", "message": {"content": "Beds planned."}}) + "\n")
    out = world.build()
    assert ran == [] and out["stepped_in"] == 0 and "Beds planned." in world.asked[-1]


def test_a_session_the_index_lacks_is_not_counted_as_zero(world):
    out = world.build()
    assert out["stepped_in"] is None and out["prs"] == [] and out["left"] == LEFT


def test_the_model_is_asked_again_only_when_what_it_reads_changes(world):
    world.build()
    world.build()
    with world.path.open("a") as f:
        f.write(json.dumps({"type": "system"}) + "\n")  # bookkeeping: no new turn
    world.build()
    assert len(world.asked) == 1
    with world.path.open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": {"content": "Planned."}}) + "\n")
    world.build()
    assert len(world.asked) == 2


def test_a_failed_or_partial_answer_is_no_reading(world):
    world.answers = [None, {"asked": "Plan the beds."}, LEFT]
    assert [world.build()["left"] for _ in range(3)] == [None, None, LEFT]  # neither is kept


@pytest.mark.parametrize(("said", "title"), [
    (" Garden\nbed\tplan ", "Garden bed plan"), ("Beds\x1b[A\u202e\x7f", "Beds[A"),
    ("Fix @types and $ HOME", "Fix types and HOME"),  # either opens a Codex completion
    ("bed " * 40, ("bed " * 15).strip()), ("", None), ("\n", None), (None, None), (["x"], None)])
def test_the_title_is_one_line_safe_to_type_and_never_costs_the_rest(world, said, title):
    world.answers = [{**LEFT, "title": said}]
    assert world.build()["left"] == {**LEFT, "title": title}


def test_an_answer_without_a_title_keeps_the_rest(world):
    world.answers = [{k: v for k, v in LEFT.items() if k != "title"}]
    assert world.build()["left"] == {**LEFT, "title": None}


def test_an_answer_wrapped_in_a_list_is_still_the_answer(world):
    world.answers = [[LEFT]]
    assert world.build()["left"] == LEFT


def test_other_agents_messages_never_stand_in_for_the_ending(world):
    with world.path.open("a") as f:
        f.writelines(json.dumps(e) + "\n" for e in [
            {"type": "assistant", "message": {"content": "Want a cut list?"}},
            *[{"type": "user", "message": {"content": f"a peer's note {i}"}} for i in range(9)]])
    world.build()
    assert "Want a cut list?" in world.asked[0] and "peer's note" not in world.asked[0]


def test_prs_come_from_the_session_its_subagents_and_the_pane_once_each(world):
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(1), url(2), "not a link"])
    entry(world.root, f"claude/{SID}/agent-1.md", session_id="agent-1", parent_session=SID,
          prs=[url(2), url(3)])
    entry(world.root, "claude/other.md", session_id="other", prs=[url(9)])
    world.github = {1: pr(1, "MERGED"), 2: pr(2, "MERGED"), 4: pr(4, "OPEN")}
    prs = world.build([{"repo": REPO, "number": 4}])["prs"]
    assert [(p["number"], p["state"]) for p in prs] == [
        (4, "OPEN"), (3, None), (1, "MERGED"), (2, "MERGED")]  # what needs someone first
    world.read.clear()
    world.build()
    assert world.read[0][0] == [(REPO, 3)]  # a merge is final


@pytest.mark.parametrize(("comments", "body", "answer", "number"), [
    (["Superseded by #8."], "", {"by": f"{REPO}#8", "quote": "Superseded by #8"}, 8),
    ([], "Replaces #5, smaller.", {"by": f"{REPO}#8", "quote": "Replaces #5"}, 8),
    ([], "Seen in #5.", {"by": f"{REPO}#8", "quote": "Replaces #5"}, None),  # not on the page
    ([], "Seen in #5.", {"by": f"{REPO}#8", "quote": "Seen in"}, None),  # names neither PR
    (["Superseded by #8."], "", {"by": f"{REPO}#7", "quote": "Superseded by #8"}, None),
    (["Superseded by #8."], "", {"by": None, "quote": None}, None),
    ([f"Superseded by {REPO}#8."], "", {"by": f"{REPO}#8", "quote": f"by {REPO}#8"}, 8),
    ([f"See {url(8)}#issuecomment-1."], "", {"by": f"{REPO}#8", "quote": f"See {url(8)}"}, 8),
    (["Superseded by example-org/tools#8."], "",
     {"by": f"{REPO}#8", "quote": "Superseded by example-org/tools#8"}, None),
    (["Superseded by #80."], "", {"by": f"{REPO}#8", "quote": "Superseded by #80"}, None),
    (["Superseded by #80."], "", {"by": f"{REPO}#8", "quote": "Superseded by #8"}, None),
    (["Beside #5."], "", {"by": f"{REPO}#8", "quote": "Beside #5"}, None),  # not the new one's
])
def test_a_closed_prs_replacement_is_held_to_the_text(world, comments, body, answer, number):
    new = pr(8, "MERGED", body)
    world.github = {5: pr(5, "CLOSED", comments=comments, mentions=[new]), 8: new}
    world.answers = [{"replaced": [{"id": 1, **answer}, {"id": []}, "junk"]}]
    [old] = report.became([(REPO, 5)], SID)()
    assert old["state"] == "CLOSED" and old.get("by", {}).get("number") == number


@pytest.mark.parametrize("rows", [7, True, {"id": 1}])
def test_a_wrongly_shaped_answer_finds_no_replacement_each_time(world, rows):
    world.github = {5: pr(5, "CLOSED", comments=["Superseded by #8."]), 8: pr(8, "MERGED")}
    world.answers = [{"replaced": rows}]
    for _ in range(2):  # the second reads the kept answer
        assert "by" not in report.became([(REPO, 5)], SID)()[0]


def test_another_repositorys_own_number_is_not_this_pr(world):
    tools = {**pr(8, "MERGED", "Replaces #5."),
             "repository": {"nameWithOwner": "example-org/tools"}}
    world.github = {5: pr(5, "CLOSED", mentions=[tools])}
    world.answers = [{"replaced": [{"id": 1, "by": "example-org/tools#8",
                                    "quote": "Replaces #5."}]}]
    assert "by" not in report.became([(REPO, 5)], SID)()[0]


def test_a_comment_that_only_links_the_new_pr_still_offers_it(world):
    world.github = {5: pr(5, "CLOSED", comments=[f"Superseded by {url(8)}"]), 8: pr(8, "MERGED")}
    world.answers = [{"replaced": [{"id": 1, "by": f"{REPO}#8", "quote": url(8)}]}]
    assert report.became([(REPO, 5)], SID)()[0]["by"]["number"] == 8


def test_a_closed_pr_nothing_mentions_costs_no_model_call(world):
    world.github = {5: pr(5, "CLOSED", comments=["Not needed after all."])}
    assert "by" not in report.became([(REPO, 5)], SID)()[0] and not world.asked


def test_codex_turns_are_read_as_claudes_are(tmp_path):
    path = tmp_path / "rollout.jsonl"
    said = [{"type": "user_message", "message": "Plan the beds."},
            {"type": "item_completed", "item": {"type": "CommandExecution", "command": ["ls"]}},
            {"type": "item_completed", "item": {
                "type": "AgentMessage", "content": [{"type": "Text", "text": "Planned."}]}},
            {"type": "item_completed", "item": {
                "type": "UserMessage", "content": [{"type": "text", "text": "Thanks."}]}}]
    path.write_text("".join(json.dumps({"type": "event_msg", "payload": p}) + "\n" for p in said))
    assert transcript.turns(path, 5, reader=True) == [
        ("user", "Plan the beds."), ("assistant", "Planned."), ("user", "Thanks.")]


def test_many_prs_are_read_fifty_a_request_and_a_gap_is_left_out(monkeypatch):
    sent = []

    def gh(args, _timeout):
        sent.append(args[-1])
        return json.dumps({"data": {"p0": {"pullRequest": {"title": "x"}}, "p1": None}}) \
            if len(sent) == 1 else None  # the second request failed

    monkeypatch.setattr(pr_titles, "run_gh", gh)
    found = pr_titles.read_prs([(REPO, n) for n in range(60)], "title")
    assert found == {(REPO, 0): {"title": "x"}} and len(sent) == 2
    assert 'repository(owner: "example-org", name: "garden")' in sent[0]


def test_an_expunged_session_leaves_no_reading_behind(world):
    new = pr(8, "MERGED")
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(5)])
    world.github = {5: pr(5, "CLOSED", comments=["Superseded by #8."]), 8: new}
    world.answers = [LEFT, {"replaced": []}]
    world.build()
    stale.remember("report:other", "k", {"asked": "kept"})
    kept = stale._path("verdicts.json")
    assert len(json.loads(kept.read_text())) == 3
    stale.expunged(SID)
    stale.remember(f"report:{SID}", "k", LEFT)  # a report still running as it was deleted
    assert list(json.loads(kept.read_text())) == ["report:other"]


def test_a_resumed_codex_thread_keeps_the_ending_of_its_earlier_file(world, tmp_path):
    later = tmp_path / "later.jsonl"
    later.write_text(json.dumps({"type": "session_meta", "payload": {}}) + "\n")
    assert "USER: Plan the beds." in report.evidence([world.path, later], [])


def test_two_sessions_subagents_of_one_id_each_keep_their_own_prs(world):
    for sid, number in ((SID, 1), ("zz-other", 2)):  # a copied session keeps its agents' ids
        entry(world.root, f"claude/{sid}.md", session_id=sid)
        entry(world.root, f"claude/{sid}/agent-1.md", session_id="agent-1", parent_session=sid,
              prs=[url(number)])
    world.github = {1: pr(1, "OPEN"), 2: pr(2, "OPEN")}
    assert [p["number"] for p in world.build()["prs"]] == [1]
    other = agent_history.family("zz-other", world.root)
    assert [e.get("prs") for e in other] == [None, [url(2)]]


@pytest.fixture
def hung(world, tmp_path, monkeypatch):
    """A gh that never answers, as behind a locked keyring, its helper holding its pipes too,
    for a session with PR 5."""
    fake = tmp_path / "bin/gh"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\nsleep 30 &\nwait\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    monkeypatch.setattr(report, "read_prs", pr_titles.read_prs)
    monkeypatch.setattr(report, "GITHUB", .5, raising=False)
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(5)])
    return world


@pytest.mark.parametrize("state", [None, "CLOSED"])  # by the export, where there is one
def test_a_gh_that_never_answers_costs_the_report_only_what_it_would_say(hung, monkeypatch, state):
    export = SimpleNamespace(configured=lambda: bool(state), shared=lambda: SimpleNamespace(
        title=lambda *_: {"title": "Bed 5", "state": state, "draft": False},
        covers=lambda _: True, failed=False))
    monkeypatch.setattr(report, "pr_export", export)
    started = time.monotonic()
    out = hung.build()
    assert time.monotonic() - started < 3
    assert out["left"]["title"] == "Garden bed plan"
    assert [(p["number"], p["state"], p["title"]) for p in out["prs"]] == [
        (5, state, state and "Bed 5")]


@pytest.mark.usefixtures("hung")
def test_a_gh_out_of_time_is_stopped_with_its_helpers():
    started = time.monotonic()
    assert pr_titles.run_gh(["api"], .2) is None
    assert time.monotonic() - started < .9


def exported(monkeypatch, rows, *, covers=True, failed=False):
    export = SimpleNamespace(title=lambda _repo, n: rows[n], covers=lambda _: covers, failed=failed)
    monkeypatch.setattr(report, "pr_export", SimpleNamespace(
        configured=lambda: True, shared=lambda: export))


def test_with_githubs_export_its_states_cost_no_gh(world, monkeypatch):
    rows = {1: {"title": "Bed 1", "state": "MERGED", "draft": False},
            2: {"title": "Bed 2", "state": "OPEN", "draft": True},
            4: None}  # newer than the export
    exported(monkeypatch, rows)
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(n) for n in rows])
    assert [(p["number"], p["state"], p["draft"]) for p in world.build()["prs"]] == [
        (2, "OPEN", True), (4, None, False), (1, "MERGED", False)]
    assert not any(refs for refs, _ in world.read)


def test_an_old_copy_of_the_export_vouches_only_for_merged_prs(world, monkeypatch):
    exported(monkeypatch, {1: {"title": "Bed 1", "state": "MERGED", "draft": False},
                           2: {"title": "Bed 2", "state": "OPEN", "draft": False}}, failed=True)
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(1), url(2)])
    assert [(p["number"], p["state"]) for p in world.build()["prs"]] == [(2, None), (1, "MERGED")]
    assert not any(refs for refs, _ in world.read)


def test_github_is_asked_about_a_repository_the_export_does_not_cover(world, monkeypatch):
    exported(monkeypatch, {5: None}, covers=False)
    world.github = {5: pr(5, "OPEN")}
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(5)])
    assert [(p["number"], p["state"]) for p in world.build()["prs"]] == [(5, "OPEN")]


def test_the_model_reads_the_session_while_github_is_asked(world, monkeypatch):
    asked, waited = threading.Event(), []
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(5)])
    monkeypatch.setattr(report, "read_prs", lambda *_: waited.append(asked.wait(3)) or {})
    monkeypatch.setattr(report.llm, "classify_text", lambda *_, **__: asked.set() or LEFT)
    assert world.build()["left"] == LEFT and waited == [True]


def test_a_report_asks_the_model_one_thing_at_a_time(world, monkeypatch):
    # Two at once could take the daemon's last slots, which holds up its pane reads.
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(5)])
    world.github = {5: pr(5, "CLOSED", comments=["Superseded by #8."]), 8: pr(8, "MERGED")}
    busy, most = [], []

    def model(system, *_, **__):
        busy.append(1)
        most.append(len(busy))
        time.sleep(.1)
        busy.pop()
        return {"replaced": [{"id": 1, "by": f"{REPO}#8", "quote": "Superseded by #8"}]} \
            if "replaced" in system else LEFT

    monkeypatch.setattr(report.llm, "classify_text", model)
    out = world.build()
    assert most == [1, 1] and out["left"] == LEFT and out["prs"][0]["by"]["number"] == 8


def test_a_late_report_comes_without_the_second_answer(world, monkeypatch):
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(5)])
    world.github = {5: pr(5, "CLOSED", comments=["Superseded by #8."]), 8: pr(8, "MERGED")}
    world.answers = [LEFT, {"replaced": [{"id": 1, "by": f"{REPO}#8",
                                          "quote": "Superseded by #8"}]}]
    limit = report.LATE
    monkeypatch.setattr(report, "LATE", 0)
    out = world.build()
    assert out["left"] == LEFT and len(world.asked) == 1
    assert out["prs"][0]["state"] == "CLOSED" and "by" not in out["prs"][0]
    monkeypatch.setattr(report, "LATE", limit)
    assert world.build()["prs"][0]["by"]["number"] == 8
    monkeypatch.setattr(report, "LATE", 0)
    assert world.build()["prs"][0]["by"]["number"] == 8
    assert len(world.asked) == 2  # kept, so it costs no call


def test_a_slow_report_holds_up_no_other_sessions(world, monkeypatch):
    slow, go = threading.Event(), threading.Event()
    monkeypatch.setattr(report.llm, "classify_text",
                        lambda *_, **__: slow.set() or (go.wait(5) and LEFT))
    first = threading.Thread(target=world.build)
    first.start()
    assert slow.wait(3)
    monkeypatch.setattr(report.llm, "classify_text", lambda *_, **__: LEFT)
    other = Session("claude", "zz-other", world.session.root, world.session.index, 2, "1")
    done = threading.Thread(target=report.build, args=(other, [world.path], []))
    done.start()
    done.join(2)
    waited = done.is_alive()
    go.set()
    first.join()
    done.join()
    assert not waited


def test_one_pr_spelled_two_ways_is_one(world):
    entry(world.root, f"claude/{SID}.md", session_id=SID, prs=[url(1).replace("garden", "Garden")])
    world.github = {1: pr(1, "OPEN")}
    assert len(world.build([{"repo": REPO, "number": 1}])["prs"]) == 1


def test_a_codex_sessions_report_lists_the_pr_its_pane_worked_on(world, monkeypatch):
    w, pane = Watcher(None, use_llm=False), SimpleNamespace(id="%5")
    world.session = replace(world.session, harness="codex", index=world.root / "index/codex")
    world.github = {4: pr(4, "OPEN")}
    monkeypatch.setattr(transcript, "claude_session", lambda pane: None)
    monkeypatch.setattr(transcript, "codex_session", lambda pane, text: (world.path.parent, SID))
    monkeypatch.setattr(server, "_pane_session", lambda *_: (pane, world.session,
                                                             ([world.path], [])))
    monkeypatch.setattr(server.app.state, "watcher", w, raising=False)
    w._accumulate_prs("%5", [{"repo": REPO, "number": 4}], pane, "the thread's screen")
    assert [p["number"] for p in server.session_report("%5", "1")["prs"]] == [4]


def test_the_route_reports_on_the_panes_own_session(world, monkeypatch):
    pane = SimpleNamespace(id="%5")
    own = [world.path]
    monkeypatch.setattr(server, "_pane_session", lambda *_: (pane, world.session, (own, [])))
    monkeypatch.setattr(server.app.state, "watcher", SimpleNamespace(
        session_prs=lambda pane_id, sid: [{"number": 1, "session": sid}, {"number": 2}]),
        raising=False)
    monkeypatch.setattr(report, "build", lambda s, files, prs: {"files": files, "prs": prs})
    assert server.session_report("%5", "1") == {
        "files": own, "prs": [{"number": 1, "session": SID}]}  # 2 may be an earlier session's
    old, new = world.path.with_name("z.jsonl"), world.path.with_name("a.jsonl")
    for at, path in ((100, old), (200, new)):  # one id in two project dirs: the newer is read
        path.write_text("{}")
        os.utime(path, (at, at))
    own[:] = [new, old]
    assert server.session_report("%5", "1")["files"] == [new]
    own.clear()
    with pytest.raises(HTTPException, match="transcript is gone"):
        server.session_report("%5", "1")

