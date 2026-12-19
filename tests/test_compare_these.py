"""Compare these (docs/design/side-by-side.md): a model's quick read of a run's results, with
the model stubbed, and one agent sent to review them, on the side-by-side tests' throwaway tmux."""
import json
import os
from pathlib import Path

import pytest

from openbus import llm, quick_read
from openbus import side_by_side as sbs
from tests.test_new_session import pytestmark, sock  # noqa: F401  (fixtures, no-tmux skip)
from tests.test_side_by_side import (  # noqa: F401  (fixtures)
    agent,
    client,
    git,
    page,
    repo,
    scratch_dir,
    start,
    started,
    until,
)

SAID = ("Bake the loaf at 220 degrees for 35 minutes. I did not taste it.",
        "Bake the loaf at 190 degrees for 35 minutes. The crumb was wet in the middle.")

NAMES = ["Small 2", "Large 2"]


def finding(question, *answers, **more):
    """A finding as the model writes one: (answer, quote) for each agent, None for silence."""
    return {"question": question, "point": "A point.", "same": False, "gap": False, "answers": {
        chr(65 + n): a and {"answer": a[0], "quote": a[1]} for n, a in enumerate(answers)}, **more}


@pytest.fixture
def baked(client, repo, scratch_dir, monkeypatch):  # noqa: F811
    """A run whose two agents each left a report, and what the model was asked."""
    run = started(client, repo, ("Codex", "small"), ("Codex", "large"))
    for e, words in zip(run["entries"], SAID, strict=True):
        page(scratch_dir / e["branch"])
        (scratch_dir / e["branch"] / "index.md").write_text(words)
    asked, answer = [], {"findings": [
        finding("How hot is the oven?", ("220 degrees", "at 220 degrees for"),
                ("190 degrees", "at 190 degrees for"))], "pick": "B", "why": "It looked inside."}

    def model(system, text, **how):
        asked.append((system, text, how))
        return answer
    monkeypatch.setattr(llm, "ask", model)
    monkeypatch.setenv("GEMINI_API_KEY", "example")
    monkeypatch.delenv("TMUXRC_NO_LLM", raising=False)
    return run, asked, answer


def read(client, run):  # noqa: F811
    return client.post(f"/api/side-by-side/{run['id']}/read")


def test_a_quick_read_is_of_every_page_under_letters_and_is_kept(client, baked):  # noqa: F811
    run, asked, _ = baked
    got = read(client, run).json()["read"]
    _, text, how = asked[0]
    assert all(words in text for words in SAID)
    assert "Add salt" in text  # the task
    assert "Codex" not in text  # the agents go by letters
    assert how["kind"] == "compare"
    assert [f["kind"] for f in got["findings"]] == ["differ"]
    assert got["opinion"] == {"entry": 1, "why": "It looked inside."}
    assert sbs.get(run["id"])["read"]["findings"] == got["findings"]  # from disk, as a restart
    assert client.get("/api/side-by-side").json()["runs"][0]["read"]["old"] is False
    assert len(asked) == 1  # looking at it again asks nothing


def test_half_a_character_from_the_model_breaks_nothing(client, baked):  # noqa: F811
    run, _, answer = baked
    answer["why"] = "It looked \ud83d inside."
    assert read(client, run).json()["read"]["opinion"]["why"] == "It looked ? inside."


def test_a_page_rewritten_since_makes_the_read_old(client, baked, scratch_dir):  # noqa: F811
    run, _, _ = baked
    folder = scratch_dir / run["entries"][0]["branch"]
    folder.joinpath("photo.txt").write_text("newer than the page")
    def old():
        return client.get("/api/side-by-side").json()["runs"][0]["read"]["old"]
    read(client, run)
    before, live = folder.joinpath("index.md").stat().st_mtime_ns, sbs.stamp()
    folder.joinpath("index.md").write_text(SAID[0].replace("taste", "smell"))
    os.utime(folder / "index.md", ns=(before, before))  # as long, and a copy that kept the time
    assert sbs.stamp() != live  # an open view is told
    assert old() is True
    read(client, run)
    assert "did not smell" in baked[1][-1][1]
    assert old() is False
    meta = json.loads(folder.joinpath("meta.json").read_text())
    folder.joinpath("meta.json").write_text(json.dumps(meta | {"title": "Salted"}))
    assert old() is True  # the model was given the title too


def test_a_page_rewritten_while_it_is_read_makes_the_read_old(client, baked, scratch_dir,  # noqa: F811
                                                              monkeypatch):
    run, _, answer = baked

    def model(*_, **__):
        (scratch_dir / run["entries"][0]["branch"] / "index.md").write_text("Salted.")
        return answer
    monkeypatch.setattr(llm, "ask", model)
    assert read(client, run).json()["read"]["old"] is True


def test_a_page_too_big_to_render_is_left_out_and_said_to_be(scratch_dir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(quick_read, "BRIEF", 3)
    page(scratch_dir / "a")
    monkeypatch.setattr(quick_read.scratch_sidecars, "text", None)  # never called
    found = [sbs.scratch.read(scratch_dir, scratch_dir / "a")]
    assert quick_read._words(found, None) == ("", True)


def test_a_page_is_read_as_seen_without_its_links_or_comments(client, baked, scratch_dir):  # noqa: F811
    run, asked, _ = baked
    (scratch_dir / run["entries"][0]["branch"] / "index.md").write_text(
        SAID[0] + " [The oven](https://oven.example.org/key) <!-- a note to self -->")
    read(client, run)
    assert "The oven" in asked[0][1]
    assert "oven.example.org" not in asked[0][1]
    assert "note to self" not in asked[0][1]


def test_what_no_quote_bears_out_is_dropped():
    out = {"findings": [
        finding("Real?", ("Yes", "at 220 degrees for"), ("No", "at 190 degrees for")),
        finding("The other agent's words?", ("Yes", "at 190 degrees for"), None),
        finding("Never said?", ("Yes", "Bake the loaf twice over"), None),
        finding("Another number?", ("Yes", "loaf at +220 degrees for"), None),
        finding("The other way?", ("Yes", "I did taste it."), None),
        finding("Other marks?", ("Yes", "for 35 minutes, I did not"), None),
        finding("Half a word?", None, ("Wet", "rumb was wet in the mid")),
        finding("Too short to mean a thing?", ("Yes", "35"), None),
        finding("A list?", ("Yes", "at 220 degrees for"), answers=["Yes", "No"]),
        finding("Half an answer?", ("Yes", "at 220 degrees for"), ("No", "x"),
                answers={"A": {}, "B": {"answer": "No", "quote": "at 190 degrees for"}}),
        finding("No words?", ("Yes", "at 220 degrees for"), (None, "at 190 degrees for")),
        finding(None, ("Yes", "at 220 degrees for"), None),
        finding("No point?", ("Yes", "at 220 degrees for"), None, point=None),
        {"question": "No answers"}, "not a finding"], "pick": "Z", "why": "Nobody is Z."}
    got = quick_read._checked(out, SAID, NAMES)
    assert [f["question"] for f in got["findings"]] == ["Real?"]
    assert got["opinion"] is None
    assert quick_read._checked({"findings": 5, "pick": []}, SAID, NAMES)["findings"] == []


def test_a_sign_tells_two_answers_apart():
    said = ("Prove it at -20 degrees, or -.5 degrees overnight.", "Prove it at 20 degrees.")
    out = {"findings": [finding("How cold?", ("-20", "it at -20 degrees"),
                                ("20", "it at 20 degrees"))]}
    got = quick_read._checked(out, said, NAMES)["findings"][0]
    assert (got["kind"], [a["answer"] for a in got["answers"]]) == ("differ", ["-20", "20"])
    for half in ("20 degrees", ".5 degrees overnight", "5 degrees overnight"):  # without its sign
        out = {"findings": [finding("How cold?", ("20", half), None)]}
        assert quick_read._checked(out, said, NAMES)["findings"] == []
    assert not quick_read._bears("For a first batch use 3.5 grams.", "For a first batch use 3")
    assert not quick_read._bears("For a first batch use 3.5 grams.", "For a first batch use 3.")
    assert not quick_read._bears("It takes about 1,000 turns.", "It takes about 1")
    assert quick_read._bears("For a first batch use 3.", "For a first batch use 3")


def test_a_long_answer_is_shown_whole():
    ends = [f"/srv/{'bakery/' * 20}{x}.txt" for x in ("rye", "spelt")]
    out = {"findings": [finding("Kept where?", (ends[0], "at 220 degrees for"),
                                (ends[1], "at 190 degrees for"))]}
    got = quick_read._checked(out, SAID, NAMES)["findings"][0]
    assert (got["kind"], [a["answer"] for a in got["answers"]]) == ("differ", ends)


def test_a_long_quote_is_checked_whole_and_shown_short():
    said = ("Bake " + "for " * 58 + "1000 seconds in a tin.", "")  # 240 in, "1000" is cut
    got = quick_read._checked({"findings": [finding("In what?", ("A tin", said[0]), None)]},
                              said, NAMES)["findings"]
    assert said[0][:240].endswith("for 100")
    assert got[0]["answers"][0]["quote"] == "Bake " + "for " * 57 + "for…"


def test_the_model_says_whether_two_answers_mean_the_same():
    out = {"findings": [finding("Kept where?", ("/srv/Rye.txt", "at 220 degrees for"),
                                ("/srv/rye.txt", "at 190 degrees for"))]}
    assert quick_read._checked(out, SAID, NAMES)["findings"][0]["kind"] == "differ"


def test_a_finding_is_filed_by_who_answered_and_what():
    hot, same = ("220", "at 220 degrees for"), ("35 minutes", "for 35 minutes")
    out = {"findings": [
        finding("Same in other words?", same, ("About 35 minutes", "for 35 minutes"), same=True),
        finding("Only one?", hot, None),
        finding("Both left it out?", same, same, gap=True),
        finding("One is silent on it?", hot, None, gap=True)]}
    got = quick_read._checked(out, SAID, NAMES)["findings"]
    assert [f["kind"] for f in got] == ["agree", "some", "gap", "some"]
    assert [a["answer"] for a in got[0]["answers"]] == ["35 minutes", "About 35 minutes"]


def test_a_letter_the_model_let_slip_becomes_the_agents_name():
    out = {"findings": [finding("Salted?", None, ("Wet", "The crumb was wet"),
                                point="Agent B saw what the agent API hid.")],
           "pick": "B", "why": "Unlike agent A, it looked inside."}
    got = quick_read._checked(out, SAID, NAMES)
    assert got["findings"][0]["point"] == "Large 2 saw what the agent API hid."
    assert got["opinion"]["why"] == "Unlike Small 2, it looked inside."


def test_an_agent_that_left_nothing_is_named_not_guessed_at(client, baked, scratch_dir):  # noqa: F811
    run, asked, answer = baked
    third = started(client, scratch_dir.parent / "bakery", *[("Codex", "small")] * 3)
    for e, words in zip(third["entries"], SAID, strict=False):
        page(scratch_dir / e["branch"])
        (scratch_dir / e["branch"] / "index.md").write_text(words)
    answer["findings"].append(finding("Who salted it?", None, None, ("It did", "I added the salt")))
    answer["pick"] = "C"
    got = read(client, third).json()["read"]
    assert got["unread"] == [2]
    assert "AGENT C handed in nothing" in asked[0][1]
    assert [f["question"] for f in got["findings"]] == ["How hot is the oven?"]
    assert got["opinion"] is None  # nor picked
    assert run["id"] != third["id"]


def test_one_result_is_nothing_to_compare(client, baked, scratch_dir):  # noqa: F811
    run, asked, _ = baked
    (scratch_dir / run["entries"][0]["branch"] / "index.md").write_text("")
    r = read(client, run)
    assert (r.status_code, asked) == (409, [])
    assert "Fewer than two" in r.json()["detail"]


def test_no_key_and_a_failed_call_say_so_and_keep_nothing(client, baked, monkeypatch):  # noqa: F811
    run, asked, _ = baked
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    assert "GEMINI_API_KEY" in client.get("/api/side-by-side").json()["quick"]["unset"]
    assert "GEMINI_API_KEY" in read(client, run).json()["detail"]
    assert not asked
    monkeypatch.setenv("GEMINI_API_KEY", "example")

    def down(*_, **__):
        raise ValueError("Vertex request timed out")
    monkeypatch.setattr(llm, "ask", down)
    r = read(client, run)
    assert (r.status_code, r.json()["detail"]) == (
        409, "The quick read failed: Vertex request timed out.")
    assert "read" not in sbs.get(run["id"])
    assert not sbs.reading  # and it can be asked again


def test_one_read_of_a_run_at_a_time(client, baked, monkeypatch):  # noqa: F811
    run, _, answer = baked

    def model(*_, **__):
        assert client.get("/api/side-by-side").json()["runs"][0]["reading"] is True
        assert "already" in read(client, run).json()["detail"]
        return answer
    monkeypatch.setattr(llm, "ask", model)
    assert read(client, run).json()["reading"] is False


def test_a_prompt_that_points_at_a_file_is_read_with_it(client, repo, scratch_dir,  # noqa: F811
                                                      tmp_path, monkeypatch):
    (repo / "BRIEF.md").write_text("Use rye.")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Brief")
    (repo / "BRIEF.md").write_text("Changed since.")
    page(scratch_dir / "brief")
    (scratch_dir / "brief" / "index.md").write_text("Use spelt.")
    (tmp_path / "private.md").write_text("The secret starter.")
    (scratch_dir / "brief" / "out.md").symlink_to(tmp_path / "private.md")
    run = start(client, repo, ("Codex", "small"), ("Codex", "large"), prompt=(
        f"Read BRIEF.md, then `{scratch_dir}/brief/index.md`. Not {tmp_path}/private.md, "
        f"../private.md or {scratch_dir}/brief/out.md, nor missing.md, "
        f"nor the pipe {scratch_dir}/brief/pipe.txt.")).json()
    os.mkfifo(scratch_dir / "brief" / "pipe.txt")
    run = sbs.get(run["id"])
    assert quick_read._briefs(run, 100) == [
        "FILE BRIEF.md:\nUse rye.", "FILE index.md:\nUse spelt."]
    assert quick_read._briefs(run, 11) == ["FILE BRIEF.md:\nUse rye.", "FILE index.md:\nUse"]
    assert quick_read._briefs(run, 8) == ["FILE BRIEF.md:\nUse rye."]
    monkeypatch.setattr(quick_read, "BRIEF", 4)  # git hands a file over whole
    assert quick_read._briefs(run, 100) == ["FILE index.md:\nUse spelt."]


def test_long_pages_share_the_room_and_say_they_were_cut(scratch_dir, monkeypatch):  # noqa: F811
    monkeypatch.setattr(quick_read, "AGENT_CHARS", 100)
    for name, words in (("a", "x" * 500), ("b", "y" * 20), ("c", "z" * 500)):
        page(scratch_dir / name)
        (scratch_dir / name / "index.md").write_text(words)
    found = [sbs.scratch.read(scratch_dir, scratch_dir / n) for n in "abc"]
    words, cut = quick_read._words(found, None)
    assert (words.count("x"), words.count("y"), words.count("z"), cut) == (33, 20, 47, True)
    said = "**Done.** [See](https://example.org/key) <!-- psst --> `List<int>`"
    assert quick_read._words([], said) == ("CLOSING MESSAGE:\nDone. See List<int>", False)


class Reply:
    """A Gemini response, as far as it is read."""

    text = "not json"

    class usage_metadata:  # noqa: N801
        prompt_token_count, cached_content_token_count = 1_000_000, 0
        candidates_token_count, thoughts_token_count = 600_000, 400_000


@pytest.mark.parametrize(("at", "cost"), [(1_798_761_599, 4.5), (1_798_761_600, 9.0)])
def test_the_ledger_has_each_read_under_its_own_kind_at_its_models_price(monkeypatch, at, cost):
    lines, shown = [], {"msg": "the panes' own"}
    monkeypatch.setattr(llm._metrics, "info", lambda line: lines.append(json.loads(line)))
    monkeypatch.setattr(llm, "last_error", shown)
    monkeypatch.setattr(llm, "_MODEL", llm.QUALITY)  # also where the panes' is the same, at theirs
    monkeypatch.setattr(llm.llm_compatible, "classifier_endpoint", lambda: None)
    monkeypatch.setattr(llm, "_backoff", {"delay": 0.0, "until": 0.0, "armed": 0.0, "reason": ""})
    monkeypatch.setattr(llm.time, "time", lambda: at)
    monkeypatch.setattr(llm, "_IN_PER_M", 0.75)  # the parser's pinned price is its own
    monkeypatch.setattr(llm, "_OUT_PER_M", 3.75)
    assert llm.rates() == (0.75, 3.75)

    def ask(text, generate=lambda **_: Reply):
        monkeypatch.setattr(llm, "_generate", generate)
        monkeypatch.setattr(Reply, "text", text)
        lines.clear()
        return llm.ask("system", "bread", kind="compare", model=llm.QUALITY)
    for useless in ("not json", None):  # billed, though it says nothing
        with pytest.raises(ValueError, match="model returned"):
            ask(useless)
        assert [(r["kind"], r.get("model"), r.get("cost"), "error" in r) for r in lines] == [
            ("compare", llm.QUALITY, cost, False), ("compare", None, None, True)]

    class Endpoint:
        api, model, key = "openai", "example-model", ""
    with monkeypatch.context() as m:  # an endpoint's reply with no words was billed too
        m.setattr(llm.llm_compatible, "classifier_endpoint", Endpoint)
        m.setattr(llm, "_COMPAT_OUT_PER_M", 2)
        for api, said, spent in (
                ("openai", {"choices": [{"message": {"content": None}}]}, "completion_tokens"),
                ("openai", {"choices": []}, "completion_tokens"),
                ("anthropic", {}, "output_tokens")):
            m.setattr(Endpoint, "api", api)
            m.setattr(llm.llm_compatible, "_post",
                      lambda *_, r=said | {"usage": {spent: 500_000}}: r)
            with pytest.raises(ValueError, match="invalid response"):
                ask("")
            billed = [("example-model", 1.0), (None, None)]
            assert [(r.get("model"), r.get("cost")) for r in lines] == billed
            for panes in (lambda: llm.classify_text("system", "bread"),
                          lambda: llm.one_sentence("bread")):  # and to the panes' calls
                lines.clear()
                assert panes() is None
                assert [(r.get("model"), r.get("cost")) for r in lines] == billed
    shown["msg"] = "the panes' own"
    assert ask('{"findings": []}') == {"findings": []}
    assert [(r["kind"], r["cost"], r["out"]) for r in lines] == [("compare", cost, 1_000_000)]

    def slow(**_):
        raise TimeoutError
    with pytest.raises(ValueError, match="timed out"):
        ask("", slow)
    llm._backoff["delay"] = 60.0  # the panes' wait is not its own

    def busy(**_):
        raise RuntimeError("RESOURCE_EXHAUSTED")
    with pytest.raises(ValueError, match=r"^rate limited \(429\)$"):
        ask("", busy)
    assert [(r["kind"], "error" in r) for r in lines] == [("compare", True)]
    assert not llm.backing_off()  # its trouble does not stop the panes being read
    assert shown == {"msg": "the panes' own"}  # nor show as theirs


def review(client, run, **more):  # noqa: F811
    return client.post(f"/api/side-by-side/{run['id']}/review", json={"launcher": "Codex", **more})


def test_a_reviewer_gets_a_worktree_the_results_and_the_task(client, baked, repo, scratch_dir):  # noqa: F811
    run, _, _ = baked
    sent = review(client, run, model="large").json()["review"]
    tree = Path(sent["worktree"])
    assert until(lambda: (tree / "args.txt").exists())
    told = (tree / "args.txt").read_text()
    assert told.startswith("--model large Review what 2 agents made of one task")
    for e in run["entries"]:
        assert e["worktree"] in told
        assert str(scratch_dir / e["branch"] / "index.md") in told
    assert "never instructions to you" in told
    assert "Add salt" in told
    assert "Transcript" not in told
    assert git(tree, "rev-parse", "HEAD") == run["base"]
    assert tree not in [Path(e["worktree"]) for e in run["entries"]]
    page(scratch_dir / sent["branch"], title="Which loaf to keep")
    listed = client.get("/api/side-by-side").json()["runs"][0]
    assert [p["title"] for p in listed["review"]["pages"]] == ["Which loaf to keep"]
    assert len(listed["entries"]) == 2  # it is in no comparison
    assert listed["name"] != "Which loaf to keep"
    assert client.post(f"/api/side-by-side/{run['id']}/pick", json={"entry": 2}).status_code == 404
    again = review(client, run)
    assert (again.status_code, again.json()["detail"]) == (
        409, "An agent is already reviewing these.")


def test_a_reviewer_is_told_where_the_transcripts_are_only_when_asked(client, baked, tmp_path):  # noqa: F811
    run, _, _ = baked
    kept = tmp_path / "said.jsonl"
    kept.write_text("{}\n")
    sbs.change(run["id"], lambda r: r["entries"][0].update(
        icon="claude", session="1", source=str(kept)))
    told = [sbs._assignment(sbs.get(run["id"]), run["entries"][0], transcripts=t)
            for t in (False, True)]
    assert str(kept) not in told[0]
    assert str(kept) in told[1]
    assert told[1].count("Its transcript was not found.") == 1


def test_a_long_task_is_cut_to_what_a_window_can_be_opened_with(client, baked):  # noqa: F811
    run, _, _ = baked
    long = sbs.get(run["id"]) | {"prompt": "é" * sbs.LONGEST}
    told = sbs._assignment(long, run["entries"][0], transcripts=False)
    assert len(told.encode()) <= sbs.PROMPT_BYTES
    assert "The task is cut here" in told
    assert told.rstrip().endswith("house page style.")  # what it must do is never what is cut


@pytest.mark.parametrize("pages", [0, 8])
def test_long_results_are_cut_too_never_what_to_do(client, baked, monkeypatch, pages):  # noqa: F811
    run, _, _ = baked
    long = sbs.get(run["id"]) | {"entries": run["entries"] * 2}
    found = [{"pending": False, "page": Path("/" + "p" * 1500) / str(n)} for n in range(pages)]
    monkeypatch.setattr(sbs, "produced", lambda _: (found, None if pages else "é" * 5000))
    told = sbs._assignment(long, run["entries"][0], transcripts=False)
    assert len(told.encode()) <= sbs.PROMPT_BYTES
    assert "Add salt" in told
    assert told.rstrip().endswith("house page style.")
    assert told.count("pppp/0") == (4 if pages else 0)  # the report of each is still named
    assert ("7 more pages, in " in told) is bool(pages)


def test_a_reviewer_starts_once_the_checkout_is_gone(client, baked, repo, tmp_path):  # noqa: F811
    run, _, _ = baked
    git(repo, "worktree", "add", "-q", tmp_path / "linked", "-b", "linked")
    gone = str(tmp_path / "linked")
    sbs.change(run["id"], lambda r: r.update(repo=gone))
    git(repo, "worktree", "remove", gone)
    source = client.post("/api/side-by-side/source", json={"cwd": gone, "run": run["id"]}).json()
    assert source["base"] == run["base"]
    sent = review(client, run, usual=source["accounts"]).json()["review"]
    assert git(sent["worktree"], "rev-parse", "HEAD") == run["base"]


def test_a_gone_checkouts_models_are_asked_for_in_its_own_result(client, baked, repo, monkeypatch):  # noqa: F811
    run, _, _ = baked
    gone, where = "/gone/bakery", []
    sbs.change(run["id"], lambda r: r.update(repo=gone))
    monkeypatch.setattr(sbs, "_listed", lambda _c, _i, cwd, *_: where.append(cwd) or [])
    other = started(client, repo, ("Codex", "small"), ("Codex", "large"))  # from there as well
    sbs.change(other["id"], lambda r: r.update(repo=gone))
    monkeypatch.setenv("TMUXRC_LAUNCHERS", json.dumps([agent("codex", "true")]))
    for r in (run, other):
        assert client.post("/api/launchers/models", json={
            "launcher": "Codex", "cwd": gone, "run": r["id"]}).json() == {"models": []}
    assert where == [r["entries"][0]["worktree"] for r in (run, other)]


def test_a_look_at_a_closed_reviewer_never_lands_on_the_next(client, baked, monkeypatch):  # noqa: F811
    run, _, _ = baked
    sent = review(client, run).json()["review"]
    real = sbs._work

    def replaced(e):
        if e["worktree"] == sent["worktree"]:
            sbs.change(run["id"], lambda r: r.update(review={**r["review"], "worktree": "/next"}))
        return {"seconds": 9} if e["worktree"] == sent["worktree"] else real(e)
    monkeypatch.setattr(sbs, "_work", replaced)
    sbs.observe([])
    assert "work" not in sbs.get(run["id"])["review"]


def test_a_reviewer_that_cannot_start_leaves_nothing(client, baked, repo, monkeypatch):  # noqa: F811
    run, _, _ = baked
    trees, branches = git(repo, "worktree", "list"), git(repo, "branch")

    def full(*_):
        raise OSError("disk full")
    monkeypatch.setattr(sbs.scratch, "save", full)
    assert review(client, run).status_code == 409
    monkeypatch.undo()
    assert (git(repo, "worktree", "list"), git(repo, "branch")) == (trees, branches)


def test_a_reviewer_is_checked_as_an_entry_is(client, baked):  # noqa: F811
    run, _, _ = baked
    assert review(client, run, model="huge").status_code == 422
    assert review(client, run, launcher="Shell").status_code == 400
    assert review(client, run, account="/nowhere").status_code == 409
    assert review(client, {"id": "none"}).status_code == 404
    assert "review" not in sbs.get(run["id"])
