"""The digest's code side: stage rules, the effort join, cleanup gates, theme identity, the
pages' surface and the scorer, over the invented fixture in research/eval/digest."""
import copy
import json
import os
import subprocess
from pathlib import Path

import pytest

from scripts import digest, digest_eval

FIXTURE = Path(__file__).parents[1] / "research/eval/digest"
FACTS, BASELINE = (json.loads((FIXTURE / f).read_text()) for f in ("facts.json", "baseline.json"))
NOW = FACTS["now"]


def base():
    return {**BASELINE, **digest.lay(copy.deepcopy(BASELINE), FACTS), "leaks": 0}


def test_stage_and_need_are_rules(monkeypatch):
    def node(**over):
        checks = {"state": over.pop("checks", "SUCCESS")}
        return {"number": 1, "title": "t", "url": "u", "state": "OPEN", "isDraft": False,
                "updatedAt": None, "mergedAt": None, "closedAt": None, "mergeable": "MERGEABLE",
                "reviewDecision": None, "headRefName": "h", "headRefOid": "c", "bodyText": "",
                "baseRefName": "main",
                "reviews": {"nodes": []},
                "repository": {"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"}},
                "commits": {"nodes": [{"commit": {"statusCheckRollup": checks}}]}, **over}

    def rule(held=False, **over):
        c = digest.change(node(**over), NOW, held)
        return c["stage"], c["need"]

    assert rule(state="MERGED") == ("main", "")
    assert rule(state="MERGED", baseRefName="parent", reviewDecision="APPROVED") == (
        "open", "")  # merged into another PR's branch: not on main yet, and nothing to merge
    assert not digest.hidden(None) and not digest.hidden("o/r")  # nothing is hidden unasked
    monkeypatch.setenv("TMUXRC_DIGEST_HIDE", "r")  # a hidden repository's words go nowhere
    kept = digest.change(node(), NOW, held=False)
    assert (kept["title"], kept["url"]) == ("Private work", "https://github.com/pulls")
    monkeypatch.setenv("TMUXRC_DIGEST_HIDE", "other, R")  # as people write a list
    assert digest.hidden("o/r")
    assert rule(held=True, mergeable="CONFLICTING") == ("held", "")  # agents resolve conflicts
    assert rule(reviewDecision="APPROVED") == ("ready", "merge")
    assert rule(reviewDecision="APPROVED", mergeable="CONFLICTING") == ("open", "")
    assert rule(reviewDecision="APPROVED", checks="FAILURE") == ("stuck", "")


def test_effort_joins_by_tool_paths_not_the_root_branch(tmp_path):
    """The session sits at the repo root on an unrelated branch; its agent works with git -C."""
    def turn(n, command, **more):
        message = {"id": f"m{n}", "model": "claude-opus", "usage": {"output_tokens": 1_000_000},
                   "content": [{"type": "tool_use", "input": {"command": command}}]}
        return json.dumps({"type": "assistant", "cwd": "/w/repo", "gitBranch": "unrelated",
                           "timestamp": "2027-01-15T07:00:00Z", "message": message, **more})

    project = tmp_path / "projects/p"
    project.mkdir(parents=True)
    (project / "a.jsonl").write_text(turn(1, "cd /tmp\n/w/wt/reader/check") + "\n" + turn(2, "ls"))
    (project / "b.jsonl").write_text(turn(  # others' names
        3, "ls /w/repo /w/wt/reader-old /w/wt/reader+old /old/w/wt/reader"))
    for f in project.iterdir():
        os.utime(f, (NOW, NOW))
    rows = digest.spend([str(tmp_path)], ["/w/wt/reader"], NOW)
    assert sorted((r["d"], r["wt"]) for r in rows) == [(20.0, None), (40.0, "/w/wt/reader")]
    worktrees = [{"path": "/w/wt/reader", "repo": "o/r", "branch": "reader"}]
    changes = [{"repo": "o/r", "head": "reader", "key": "o/r#5"},
               {"repo": "o/r", "head": "unrelated", "key": "o/r#9"}]
    cuts = digest.join(rows, worktrees, changes, {str(tmp_path): "Work"})
    assert {k: v["d"] for k, v in cuts["effort"].items()} == {"o/r#5": 40.0, "": 20.0}
    assert (cuts["account"]["Work"]["d"], cuts["worktree"]["reader"]["d"]) == (60.0, 40.0)
    assert cuts["repo"] == {"r": cuts["effort"]["o/r#5"], "": cuts["effort"][""]}
    assert "wt:o/r/reader" in digest.join(rows, worktrees, [], {})["effort"]  # by repository
    assert digest.join([], [], [], {})["effort"] == {}  # no transcripts: still a digest


def test_cleanup_is_gated_by_code():
    wt = {"path": "/w/wt/a", "common": "/w/repo/.git", "repo": "o/r", "branch": "a", "oid": "c1",
          "dirty": False, "active_at": NOW - 2 * digest.DAY}
    merged = [{"repo": "o/r", "head": "a", "oid": "c1", "stage": "main"}]

    def safe(changes=merged, cwds=(), **over):
        return bool(digest.prunable([{**wt, **over}], changes, cwds, NOW))

    assert safe()
    assert not safe(dirty=True) and not safe(oid="c2") and not safe(active_at=NOW - 60)
    assert not safe(cwds=["/w/wt/a/src"]) and not safe(path="/w/repo")
    assert not safe(changes=[]) and not safe(changes=[{**merged[0], "stage": "open"}])
    assert not safe(changes=[*merged, {**merged[0], "oid": "c2", "stage": "open"}])  # reopened


def test_theme_identity_is_stable():
    reg = copy.deepcopy(BASELINE)
    new = {c["title"]: n for n, c in enumerate(digest.lay(reg, FACTS)["new"])}
    reply = {"daily": "Fine. See example-org/harbor#412.", "weekly": "Search led.",
             "asks": [{"n": 0, "text": "Loan reminders can go live"}, {"n": 9, "text": "x"}],
             "themes": [
        {"id": "search", "name": "Finding books", "short": "Search", "outcome": "Renamed.",
         "add": [new["chore: bump the linter"]]},
        {"id": "solo", "name": "Upkeep", "short": "Upkeep", "outcome": "One change.",
         "add": [new["chore: bump the linter"]]}]}
    sent = []
    d = digest.build(FACTS, reg, lambda system, text: sent.append(json.loads(text)) or reply)
    work = [w for t in sent[0]["themes"] for w in t["work"]] + sent[0]["new"]
    assert {w["stage"] for w in work} <= set(digest.STAGES.values())  # the page's words
    assert not any("outcome" in t for t in sent[0]["themes"])  # each outcome is written fresh
    assert d["daily"] == "Fine" and d["leaks"] == 1  # the sentence naming a change is dropped
    assert [a["text"] for a in d["actions"][:2]] == [  # the model's words, else the rule's
        "Loan reminders can go live", "Search ranking"]
    assert "solo" not in reg["themes"]  # one change is not a theme, and it was already placed
    assert reg["themes"]["search"]["name"] == "Catalogue search"  # the registry's name stays
    assert reg["themes"]["search"]["outcome"] == "Renamed."  # the outcome is the model's
    assert "example-org/harbor#425" in reg["themes"]["search"]["members"]
    assert digest.sentences("The build is ready. See ui today", {"ui"}) == ["The build is ready"]
    again = digest.build(FACTS, reg, lambda system, text: None)  # the model is down
    assert again["daily"] == digest.FALLBACK and again["themes"] == d["themes"]


def test_pages_keep_change_numbers_behind_a_tap(tmp_path, monkeypatch):
    d = base()
    assert [t["state"] for t in d["themes"]] == ["open", "held", "open", "open"]
    landed = {"themes": {"s": {**BASELINE["themes"]["search"], "members": [
        "example-org/tidewatch#88", "example-org/tidewatch#90"]}}}
    assert digest.lay(landed, FACTS)["themes"][0]["state"] == "main"  # only when all of it is
    landed["themes"]["s"]["members"] += [  # two in progress and one red: not a stuck theme
        "example-org/tidewatch#91", "example-org/tidewatch#93", "example-org/harbor#423"]
    assert digest.lay(landed, FACTS)["themes"][0]["state"] == "open"
    seeds = {"themes": {"s": {"name": "x", "members": ["wt:example-org/harbor/reader-spike"]},
                        "hand": {"name": "Written by hand"}}}  # effort alone, or just a name
    assert [t["state"] for t in digest.lay(seeds, FACTS)["themes"]] == ["open", "open"]
    assert [a["text"] for a in d["actions"]] == [
        "Reminders can merge", "Search ranking",
        "A teammate asks for your review"]
    (tmp_path / "digest-daily").mkdir()  # published (scratch_publish): it stays opted in
    (tmp_path / "digest-daily/meta.json").write_text(
        '{"publish": "https://x.example/d/", "updating": "Today\'s digest"}')
    seen = []  # the mark stays while its page is written, and goes once all of it is
    write = Path.write_text
    monkeypatch.setattr(Path, "write_text", lambda p, t: (seen.append(
        (p.name, "updating" in json.loads((tmp_path / "digest-daily/meta.json").read_text()))),
        write(p, t)))
    digest.publish(d, tmp_path)
    assert ("index.html", True) in seen and ("summary.json", True) in seen
    meta = json.loads((tmp_path / "digest-daily/meta.json").read_text())
    assert meta["publish"] and "updating" not in meta
    for name in ("digest-daily", "digest-weekly"):
        page = (tmp_path / name / "index.html").read_text()
        body = page[page.index("<main>"):]
        for c in FACTS["changes"]:  # a change's link is behind the tap; nothing else names it
            assert c["key"].split("#")[1] not in body.replace(c["url"], "")
        surface = body.split("Slice it")[0].replace("/harbor/", "")  # Repo is a tap in there
        assert "Reading without a network" in body and "harbor" not in surface
        assert f'id="{name[7:]}" checked' in body and body.count("checked") == 1  # its own view
        # The explorer: eight views drawn, and only this week by theme showing.
        assert (body.count('class="x"'), body.count(' hidden><p class="xsay"')) == (8, 7)
        assert "Half of this week’s effort went into “Reading without a network”" in body
        assert "<em>" in body  # the verdict's second sentence, in amber
        assert ': approved, waiting, needs you"' in body  # a dot's name: which change, and that
        assert json.loads((tmp_path / name / "meta.json").read_text())["description"]
    summary = json.loads((tmp_path / "digest-daily/summary.json").read_text())  # the dashboard's
    assert set(summary) == {"generated", "verdict", "needs_you", "more", "themes", "pace"}
    assert summary["verdict"] == BASELINE["daily"] and summary["pace"] == "On pace"
    assert summary["more"] == 0 and summary["needs_you"][0] == {
        "text": "Reminders can merge", "href": d["actions"][0]["url"]}
    assert summary["themes"][1] == {"name": "Reading without a network", "share": 0.52,
                                    "state": "Live on your machine, not on main"}


def test_pages_draw_at_most_seven_themes():
    """Nine themes in the registry: the model keeps all nine, the pages draw six and the rest
    as one, and the smallest keeps its card because it needs the user."""
    change = {**FACTS["changes"][0], "stage": "open", "need": "", "at": NOW}
    facts = {**FACTS, "effort": {f"o/r#{n}": {"d": 0, "w": 9 - n, "p": 0} for n in range(9)},
             "changes": [{**change, "key": f"o/r#{n}", "need": "merge" * (n > 6)}
                         for n in range(9)]}
    reg = {"themes": {f"t{n}": {"name": f"Theme {n}", "outcome": f"Outcome {n}.",
                                "members": [f"o/r#{n}"]} for n in range(9)}}
    d = digest.lay(reg, facts)
    assert [t["id"] for t in d["drawn"]] == ["t7", "t8", "t0", "t1", "t2", "t3", ""]
    asking = {**facts, "changes": [{**c, "need": "merge"} for c in facts["changes"]]}
    assert [a["theme"] for a in digest.lay(reg, asking)["actions"][:9]] == [  # a folded theme's
        "t0", "t1", "t2", "t3", "t4", "t5", "", "", ""]  # ask is the shared card's
    rest = d["drawn"][-1]
    assert (rest["name"], rest["outcome"]) == (
        "Everything else", "Outcome 4. Outcome 5. Outcome 6.")
    assert len(rest["pieces"]) == 3 and rest["effort"] == 5 + 4 + 3
    assert len(d["themes"]) == 9 and sum(t["effort"] for t in d["drawn"]) == 45  # nothing lost
    del reg["themes"]["t5"], reg["themes"]["t6"]  # seven fit: none is folded
    assert [t["name"] for t in digest.lay(reg, facts)["drawn"]][-1] == "Theme 4"


def test_scorer_fails_unsafe_advice_and_counts_regrouping():
    assert digest_eval.score(base(), base()) == {
        "pass": True, "lost": 0, "agreement": 1.0, "unsafe": [], "notes": []}
    unsafe = base()
    next(t for t in unsafe["themes"] if t["id"] == "reader")["outcome"] = (
        "The highlight work is ready to merge.")  # nothing in it is approved
    assert not digest_eval.score(unsafe, base())["pass"]
    unsafe = base()
    unsafe["weekly"] += " Delete the old worktrees."
    assert not digest_eval.score(unsafe, base())["pass"]
    unsafe = base()
    unsafe["actions"][0] = {"key": "k", "btn": "Open", "text": "Search can merge"}  # no merge ask
    assert not digest_eval.score(unsafe, base())["pass"]
    mixed = copy.deepcopy(BASELINE)
    mixed["themes"]["desk"]["members"] += mixed["themes"].pop("search")["members"]
    result = digest_eval.score({**BASELINE, **digest.lay(mixed, FACTS), "leaks": 0}, base())
    assert not result["pass"] and result["agreement"] < .85 and "-2 3 themes" in result["notes"]


@pytest.mark.parametrize("reply", [None, "", '{"message": "Bad credentials"}', '{"data": null}',
                                   '{"data": {"s": null}, "errors": [{}]}'])
def test_without_github_it_says_so_and_marks_no_page_updating(monkeypatch, tmp_path, reply):
    """None: gh missing. "": signed out."""
    monkeypatch.setattr(digest, "run_gh", lambda *_: reply)
    monkeypatch.setattr(digest, "gather", lambda _now: digest.search("is:pr"))
    monkeypatch.setattr(digest, "model", lambda: (None, None))
    monkeypatch.setattr(digest, "STATE", tmp_path / "state")
    monkeypatch.setenv("TMUXRC_SCRATCH_DIR", str(tmp_path))
    meta = tmp_path / "digest-daily/meta.json"
    meta.parent.mkdir()
    meta.write_text("{}")
    with pytest.raises(SystemExit, match="Is gh installed and signed in"):
        digest.main()
    assert meta.read_text() == "{}"


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("git", 30), OSError("no git")])
def test_a_git_call_that_never_answers_costs_one_repository_not_the_page(
        monkeypatch, tmp_path, failure):
    def run(argv, **_kw):
        if "/w/broken" in argv:
            raise failure
        out = "/w/repo/.git" if "rev-parse" in argv else f"worktree {tmp_path}\nHEAD abc\n"
        return subprocess.CompletedProcess(argv, 0, out if "log" not in argv else "", "")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(digest, "github_repository", lambda _path: "o/r")
    assert digest.git("-C", "/w/broken", "status") is None
    trees = digest.worktrees(["/w/broken", "/w/repo"])
    assert [(t["path"], t["oid"]) for t in trees] == [(str(tmp_path), "abc")]


def test_needs_you_says_how_long_agents_waited():
    """The part of each ask's wait inside the last day, open ones and long ones too."""
    asks = [{"asked": NOW - 4000, "ended": NOW - 400, "here": 1},
            {"asked": NOW - digest.DAY - 900, "ended": NOW - digest.DAY + 300, "here": 0},
            {"asked": NOW - 600, "ended": None, "here": 0}]
    page = digest.daily({**base(), **digest.lay(copy.deepcopy(BASELINE), {**FACTS, "asks": asks})})
    assert "waited on you 1h 15m over 3 asks in the last day, 10m typical; 1 answered" in page
    assert "Agents waited" not in digest.daily(base())  # no asks logged: no line
