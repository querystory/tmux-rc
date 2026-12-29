"""The Help page: the agent's data is checked against the app, everything else is looked up, and
one renderer draws it (docs/design/help.md). The lending library here is invented."""

import copy
import fcntl
import io
import json
import os
import re
import time
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openbus import help_page

DAY = 86400
NOW = time.time()
SAMPLE = {
    "headline": "One approval frees two releases",
    "since": "The shelf scanner fix merged, and the catalogue import finished.",
    "decisions": [
        {"id": "fix", "move": "Merge the date fix", "note": "Approved. It frees two branches.",
         "question": "Merge the due date fix?", "advice": "Do this first. I'd merge it.",
         "panes": ["%1", "%3"], "asked": {"%1": 'Merge "#12"?'},
         "facts": [["The fix", "Loans made on the 31st no longer fall due a day late."],
                   ["After that", "The reminder mail and the kiosk can run their tests."]],
         "progress": [{"label": "loans corrected", "count": 11, "kind": "done"},
                      {"label": "to check by hand", "count": 1}],
         "pr": {"ref": "example-org/lending#12", "title": "Due dates at the end of a month",
                "facts": [["Change", "Adds a month by the calendar, not by 30 days."],
                          ["Watch out", "Loans already made keep their old due date."]]},
         "buttons": [{"label": "Merge it", "pane": "%1",
                      "text": "Merge #12 once its last check passes."}],
         "links": [{"label": "See the loans", "url": "/scratch/loans/"}]},
        {"id": "labels", "move": "Sort 60 book covers", "note": "45 of 105 done",
         "question": "Finish the covers?", "advice": "Only you know the house style.",
         "panes": ["%2"], "asked": {"%2": "Which covers?"},
         "facts": [["It settles", "Which covers the kiosk shows first."]],
         "progress": [{"label": "done", "count": 45, "kind": "done"},
                      {"label": "left", "count": 60, "kind": "yours"}],
         "buttons": [{"label": "Use my first picks", "pane": "%2",
                      "text": "Use the 45 covers I sorted and leave the rest out."}]}],
    "others": [{"id": "ana", "title": "Ana approves the poster", "note": "Sent on Monday"}],
    "stuck": [
        {"id": "mail", "title": "Reminder mail", "note": "Its tests need the fix", "pane": "%3",
         "after": ["fix"], "gives": ["late"]},
        {"id": "kiosk", "title": "Kiosk release", "note": "Waits for dates and covers",
         "after": ["fix", "labels"], "gives": ["self"]},
        {"id": "print", "title": "Poster printing", "note": "Booked for Friday",
         "after": ["ana"], "gives": ["self"]}],
    "gains": [{"id": "late", "title": "Fewer late books", "note": "A mail two days before"},
              {"id": "self", "title": "Borrowing without a queue", "note": "At both doors"}],
    "ready": [{"pr": {"ref": "example-org/lending#15", "title": "Search forgives typos",
                      "facts": [["Change", "Matches a title one letter off."]]},
               "pane": "%4", "button": {"label": "Merge after the fix", "pane": "%4",
                                        "text": "Merge #15 once #12 has landed."}}],
    "held": [{"heading": "Open risks", "risk": True, "items": [
        {"title": "The backup has not run since June", "note": "The disk is full.",
         "checked": "The log ends in June.",
         "pane": "%5"}]},
        {"heading": "To look at", "items": [
            {"title": "Poster drafts", "note": "Three to choose from",
             "checked": "All three open.", "pane": "%4",
             "url": "/scratch/posters/"}]}],
    "settled": [{"pane": "%6", "why": "It asked for a password that has been set since."}],
    "areas": {"Lending": ["%1", "%3", "%4"], "Kiosk": ["%2", "%5", "%6", "%7"]},
    "unchecked": ["Whether the printer confirmed the date."],
}


def pane(n: int, **more) -> dict:
    return {"pane_id": f"%{n}", "tool": "claude", "activity": "idle", "title": f"session {n}",
            "headline": f"Did job {n} <b>", **more}


PANES = {p["pane_id"]: p for p in [
    pane(1, activity="waiting", question={"prompt": 'Merge "#12"?'}),
    pane(2, activity="waiting", question={"prompt": "Which covers?"}), *map(pane, (3, 4, 5)),
    pane(6, activity="waiting"), pane(7), pane(8)]}
PR = {"title": "Dates", "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE",
      "additions": 9, "deletions": 2, "changedFiles": 3,
      "files": [{"path": "docs/dates.md", "additions": 1, "deletions": 0},
                {"path": "tests/test_dates.py", "additions": 4, "deletions": 0},
                {"path": "lending/dates.py", "additions": 4, "deletions": 2}],
      "reviewDecision": "APPROVED", "mergeStateStatus": "CLEAN",
      "latestReviews": [{"author": {"login": "ana"}, "state": "APPROVED"}],
      "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"},
                            {"status": "COMPLETED", "conclusion": "SKIPPED"}]}
DIFF = """diff --git a/lending/dates.py b/lending/dates.py
index 1..2 100644
--- a/lending/dates.py
+++ b/lending/dates.py
@@ -7,3 +7,5 @@ def due(day):
 def due(day):
-    return day + days(30)
-
+    # </script><b>a month</b>
+    return add_month(day)
+
+
 # end
diff --git a/tests/test_dates.py b/tests/test_dates.py
--- /dev/null
+++ b/tests/test_dates.py
@@ -0,0 +1 @@
+assert due(JAN_31) == FEB_28
"""


@pytest.fixture
def sample():
    return copy.deepcopy(SAMPLE)


def gh(args, _timeout):
    return json.dumps(PR) if args[1] == "view" else DIFF


def draw(data: dict, prs=None) -> str:
    at = {f"%{n}": NOW - days * DAY for n, days in
          ((1, .1), (2, .2), (3, 3), (4, 9), (5, 20), (6, 0), (7, 30))}
    prs = prs or dict.fromkeys(("example-org/lending#12", "example-org/lending#15"))
    return help_page.Page(help_page.Help(**data), PANES, at, prs, NOW).html()


def wrong(data: dict) -> list[str]:
    return help_page.problems(help_page.Help(**data), PANES)


def test_the_sample_is_sound_and_every_part_is_drawn(sample, monkeypatch):
    monkeypatch.setattr(help_page, "run_gh", gh)
    assert wrong(sample) == []
    assert "yet to say" not in help_page.standing(PR)
    for field in ("mergeable", "mergeStateStatus"):
        unsure = {**PR, field: "UNKNOWN", "files": []}
        row = draw(sample, {"example-org/lending#12": unsure, "example-org/lending#15": unsure})
        assert "approved by ana · GitHub has yet to say if it can merge</small>" in row
    page = draw(sample, {r: help_page.pull(r) for r in
                         ("example-org/lending#12", "example-org/lending#15")})
    for text in ("2 things need a decision from you. Another 2 sessions look finished",
                 "3 files · checks pass · approved by ana", "Code 6", "Tests 4", "Docs 1",
                 "1 of your 8 sessions has been quiet for over a week", "Waiting 2 hours",
                 f"{datetime.fromtimestamp(NOW).astimezone():%-I:%M %p}",
                 "Not drawn: 1 session with no date", "Not checked: Whether the printer"):
        assert text in page, text
    assert page.count('<i class="done"></i>') == 11 + 2  # a cell a check, and two legends
    assert 'style="flex:60"' in page  # too many to count: a bar


def test_a_decision_without_counts_shows_its_pull_requests_checks(sample, monkeypatch):
    monkeypatch.setattr(help_page, "run_gh", gh)
    monkeypatch.setitem(PR, "statusCheckRollup", [{"state": "SUCCESS"}, {"state": "PENDING"}])
    sample["decisions"][0]["progress"] = []
    page = draw(sample, dict.fromkeys(("example-org/lending#12", "example-org/lending#15"),
                                      help_page.pull("example-org/lending#12")))
    assert "1 check passed" in page
    assert "1 check running</span>" in page
    monkeypatch.setitem(PR, "mergeable", "CONFLICTING")  # the checks of before the conflict
    page = draw(sample, dict.fromkeys(("example-org/lending#12", "example-org/lending#15"),
                                      help_page.pull("example-org/lending#12")))
    assert "1 check passed" not in page
    sample["decisions"][0]["progress"] = [{"label": "loans corrected", "count": 11}]
    assert "11 loans corrected" in draw(sample, dict.fromkeys(  # the agent's count is of the work
        ("example-org/lending#12", "example-org/lending#15"),
        help_page.pull("example-org/lending#12")))
    assert "conflicts with its base" in page


@pytest.mark.parametrize(("minutes", "words"), [
    (0, "1 minute"), (59, "59 minutes"), (60, "1 hour"), (114, "1 hour"), (47 * 60, "47 hours"),
    (48 * 60, "2 days")])
def test_a_wait_is_told_in_its_largest_unit(minutes, words):
    assert help_page.ago(minutes * 60) == words


def test_nothing_from_an_agent_or_a_diff_becomes_markup(sample, monkeypatch):
    monkeypatch.setattr(help_page, "run_gh", gh)
    sample["decisions"][0]["question"] = '<img src=x onerror="go()">'
    sample["held"][0]["items"][0]["url"] = 'https://example.org/"><script>'
    page = draw(sample, {"example-org/lending#12": help_page.pull("example-org/lending#12"),
                         "example-org/lending#15": None})
    assert "<img" not in page
    assert ("Reminder mail, Kiosk release (once also: Sort 60 book covers)</dd><dt>You get</dt>"
            "<dd>Fewer late books, Borrowing without a queue") in page  # a phone's map
    assert "Did job 5 <b>" not in page
    assert page.count("<script") == page.count("</script>") == 3  # the page's own
    assert 'data-asked="Merge &quot;#12&quot;?"' in page
    assert "could not be read from GitHub" in page
    assert re.findall(r'class="btn alt snz" data-pane="([^"]+)"', page) == ["%1", "%2"]


def test_a_waiting_pane_only_a_button_targets_gets_a_snooze(sample, monkeypatch):
    # The app counts every button's pane toward Snoozed, so each needs a way to snooze it.
    monkeypatch.setattr(help_page, "run_gh", gh)
    sample["decisions"][1]["buttons"][0]["pane"] = "%1"
    page = draw(sample)
    assert re.findall(r'class="btn alt snz" data-pane="([^"]+)"', page) == ["%1", "%2", "%1"]

def test_names_that_lead_nowhere_are_listed(sample):
    sample["stuck"][0].update(after=["fxi"], gives=["lat"])
    sample["decisions"][1]["id"] = "fix"
    sample["decisions"][0]["buttons"][0]["pane"] = "%99"
    sample["settled"] = []
    said = "\n".join(wrong(sample))
    for text in ("id 'fix' is used twice", "after 'fxi' is no decision", "gives 'lat' is no gain",
                 "gain late is given by nothing", "%99 is no open pane",
                 "%6 waits on the person but"):
        assert text in said, text
    assert "%6" not in "\n".join(help_page.problems(help_page.Help(**sample), PANES, "%6"))


@pytest.mark.parametrize("text", ["two\nlines", "x" * 501, "", "an \x1b escape",
                                  f"hid{chr(0x202E)}den"])
def test_a_button_holds_one_plain_line(sample, text):
    sample["decisions"][0]["buttons"][0]["text"] = text
    with pytest.raises(ValueError, match=r"decisions\.0\.buttons\.0\.text"):
        help_page.Help(**sample)


def test_a_question_that_moved_on_is_sent_back(sample):
    sample["decisions"][0]["asked"] = {"%1": "Rebase first?"}
    sample["decisions"][1]["asked"] = {}
    said = "\n".join(wrong(sample))
    assert "decision fix: %1 asks 'Merge \"#12\"?' now" in said
    assert "decision labels: %2 asks 'Which covers?' now" in said
    sample["decisions"][0].update(panes=["%3"], asked={"%3": "Rebase first?"})
    assert "decision fix: %3 asks nothing now" in "\n".join(wrong(sample))  # answered meanwhile

    sample["decisions"][0]["buttons"][0]["pane"] = "%2"  # a Snooze for a question it never read
    assert "decision fix: %2 asks 'Which covers?' now" in "\n".join(wrong(sample))


def test_a_menu_gets_no_typed_line(sample, monkeypatch):
    menu = {"prompt": "Which covers?", "answer_style": "cursor"}
    monkeypatch.setitem(PANES["%2"], "question", menu)
    assert wrong(sample) == [("button 'Use my first picks': %2 shows choices to "
                             "pick from, which a typed line can't answer: leave the button out, "
                             "and the person opens the session")]


def test_a_waiting_session_is_a_decision_wherever_else_it_is_named(sample):
    sample["settled"] = []
    sample["held"][0]["items"][0]["pane"] = "%6"
    sample["stuck"][1]["pane"] = ""
    said = "\n".join(wrong(sample))
    assert "%6 waits on the person but" in said
    assert "stuck kiosk:  is no open pane" in said


def test_a_picture_travels_in_the_page(sample, tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"pixels")
    sample["decisions"][0].update(image=str(shot), image_alt='A "cover"')
    assert wrong(sample) == []
    assert '<img src="data:image/png;base64,cGl4ZWxz" alt="A &quot;cover&quot;">' in draw(sample)
    shot.unlink()
    assert "<img" not in draw(sample)  # gone since it was checked
    sample["decisions"][0].update(image=str(tmp_path / "notes.txt"), image_alt=None)
    assert len(wrong(sample)) == 2  # no picture, and nothing to read out


def test_a_diff_gives_each_file_its_own_lines():
    by = help_page.hunks(DIFF + "diff --git a/old.txt b/old.txt\n--- a/old.txt\n+++ /dev/null\n"
                         "@@ -1 +0,0 @@\n--- a/looks like a header\n")
    assert by["lending/dates.py"][0] == "@@ -7,3 +7,5 @@ def due(day):"
    assert by["tests/test_dates.py"] == ["@@ -0,0 +1 @@", "+assert due(JAN_31) == FEB_28"]
    assert list(help_page.hunks('diff --git "a/b\\303\\251.py" "b/b\\303\\251.py"\n'
                                '--- "a/b\\303\\251.py"\n+++ "b/b\\303\\251.py"\n@@ -1 +1 @@\n'
                                )) == ["b\u00e9.py"]
    assert help_page._name('"b/a \\"quote\\""') == 'b/a "quote"'
    assert by["old.txt"] == ["@@ -1 +0,0 @@", "--- a/looks like a header"]


@pytest.fixture
def run(tmp_path, monkeypatch, sample):
    """main() on the sample, with the app and GitHub stood in for."""
    folder, source = tmp_path / "help", tmp_path / "data.json"
    monkeypatch.setattr(help_page, "run_gh", gh)
    monkeypatch.setattr(help_page, "said", lambda _panes: {})
    monkeypatch.setattr(help_page.urllib.request, "urlopen", lambda url, **_k: io.BytesIO(
        (json.dumps(listed) if url.endswith("/api/prs") else state).encode()))
    listed = {"configured": True, "complete": True, "failed": "", "prs": []}
    state = json.dumps({"panes": [*PANES.values(), pane(9, tool="shell")]})

    def go(data=sample, *more):
        source.write_text(json.dumps(data))
        return help_page.main([str(source), str(folder), *more])
    go.listed = listed
    return folder, go


def test_a_run_writes_the_page_and_ends_the_update(run, sample):
    folder, go = run
    folder.mkdir()
    assert "did not make" in go()
    help_page.note(folder, "%6", updating="Reading every session", made_by="help")
    assert go() is None
    meta = json.loads((folder / "meta.json").read_text())
    assert (meta["pane"], meta["description"]) == ("%6", sample["headline"])
    assert "updating" not in meta
    assert "One approval frees two releases" in (folder / "index.html").read_text()
    assert json.loads((folder.parent / "data-last.json").read_text()) == {"asked": [
        "Merge the due date fix?", "Finish the covers?", "example-org/lending#15"]}


def test_the_page_is_saved_under_its_folders_lock_and_through_an_archive(run, monkeypatch):
    # Archive moves a folder only under its lock: both files land while it is held, and a
    # folder archived just before the lock is made afresh.
    folder, go = run
    folder.mkdir()
    help_page.note(folder, "%6", made_by="help", created="2026-12-01T09:00:00.000001+00:00")
    replace, held = help_page.scratch.replace, []

    def tried(path, root, write):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(path.name)
        finally:
            os.close(fd)
        return replace(path, root, write)
    monkeypatch.setattr(help_page.scratch, "replace", tried)
    locked, moves = help_page.scratch.locked, [folder.parent / "archived"]

    def archived_first(path):
        if moves:
            path.rename(moves.pop())  # Archive wins the race for the lock
        return locked(path)
    monkeypatch.setattr(help_page.scratch, "locked", archived_first)
    assert go() is None
    assert held == ["meta.json", "index.html", "meta.json"]
    assert (folder / "index.html").exists()
    meta = json.loads((folder / "meta.json").read_text())  # the same run, by the same pane
    assert (meta["pane"], meta["created"]) == ("%6", "2026-12-01T09:00:00.000001+00:00")


def test_a_page_drawn_for_an_earlier_run_is_not_saved_over_a_new_one(run, sample, monkeypatch):
    folder, go = run
    folder.mkdir()
    help_page.note(folder, "%6", made_by="help", created="2026-12-01T09:00:00+00:00")

    def tapped(_panes):  # while the old page's facts are looked up
        help_page.note(folder, "%6", updating="Reading", created="2026-12-01T09:05:00+00:00")
        return {}
    monkeypatch.setattr(help_page, "said", tapped)
    assert "new Catch up run began" in go()
    assert not (folder / "index.html").exists()
    assert json.loads((folder / "meta.json").read_text())["updating"] == "Reading"
    # Begun before this render even started: the run it names is the one that launched it.
    monkeypatch.setattr(help_page, "said", lambda _panes: {})
    assert "new Catch up run began" in go(sample, "http://app", "2026-12-01T09:00:00+00:00")
    assert go(sample, "http://app", "2026-12-01T09:05:00+00:00") is None


def test_a_folder_made_again_for_a_new_run_is_not_taken_over(run, sample, monkeypatch):
    # Archived from under this render, made again by it, and a new run first to the lock.
    folder, go = run
    locked = help_page.scratch.locked

    def tapped(path):
        help_page.note(folder, "%7", held=True, made_by="help", created="2026-12-01T09:05:00+00:00")
        return locked(path)
    monkeypatch.setattr(help_page.scratch, "locked", tapped)
    assert "new Catch up run began" in go(sample, "http://app", "2026-12-01T09:00:00+00:00")
    assert not (folder / "index.html").exists()


def test_bad_data_writes_nothing_and_says_where(run, sample):
    folder, go = run
    sample["decisions"][0]["colour"] = "red"
    sample["headline"] = "x" * 80
    assert "decisions.0.colour: Extra inputs" in go()
    assert "headline: String should have at most 60" in go()
    assert not folder.exists()
    assert not (folder.parent / "data-last.json").exists()  # nothing was asked


def test_a_thirteenth_ready_pull_request_is_refused_before_any_is_looked_up(run, sample,
                                                                            monkeypatch):
    folder, go = run
    ready = sample["ready"][0]
    sample["ready"] = [{**ready, "pr": {**ready["pr"], "ref": f"example-org/lending#{n}"}}
                       for n in range(20, 33)]
    with monkeypatch.context() as m:
        m.setattr(help_page, "run_gh", lambda *_: pytest.fail("asked GitHub"))
        assert "ready: List should have at most 12 items" in go()
    over = sample["ready"].pop()["pr"]["ref"]
    sample["left_out"] = [{"refs": [over], "why": "After the others."}]
    assert go() is None
    assert (folder / "index.html").exists()


def test_a_pull_request_that_merged_is_no_question(run, monkeypatch):
    folder, go = run
    monkeypatch.setitem(PR, "state", "MERGED")
    assert "example-org/lending#12 is merged now" in go()
    assert not folder.exists()


def test_a_pull_request_the_app_has_waiting_is_placed_or_left_out_by_name(run, sample,
                                                                          monkeypatch):
    folder, go = run

    def waits(number: int, group: str = "ready") -> dict:
        return {"repo": "Example-Org/lending", "number": number, "group": group, "pane": "%4",
                "why": "approved by ana"}
    go.listed["prs"] = [waits(12), waits(15), waits(20), waits(21, "more")]
    assert go() == ("Example-Org/lending#20 waits on the person (approved by ana, %4) but is in no "
                    "decision, ready or left_out")  # not #21, which is not their move
    assert not folder.exists()
    sample["left_out"] = [{"refs": ["example-org/lending#20"], "why": "Held with the poster."}]
    assert go() is None
    page = (folder / "index.html").read_text()
    assert 'why they are not here</h3><p class="cap">Held with the poster. ' in page
    assert 'href="https://github.com/example-org/lending/pull/20">lending #20</a>' in page
    assert "has no list of them" not in page
    go.listed.update(failed="the export could not be read")  # holds stand all the same
    for i, ref in ((1, "example-org/lending#15"), (0, "example-org/lending#12")):  # ready, decision
        go.listed["prs"][i]["held"] = {"kind": "held", "reason": "after the poster"}
        assert go() == f"{ref} is held (after the poster): put it in left_out with that reason"
        del go.listed["prs"][i]["held"]
    pull = help_page.pull

    def held_meanwhile(ref: str) -> dict | None:  # Not yet, tapped while GitHub is asked
        go.listed["prs"][0]["held"] = {"kind": "held", "reason": "after the poster"}
        return pull(ref)
    monkeypatch.setattr(help_page, "pull", held_meanwhile)
    assert go() == ("example-org/lending#12 is held (after the poster): put it in left_out with "
                    "that reason")


def test_without_a_list_to_compare_with_the_page_says_so(run):
    folder, go = run
    go.listed.update(failed="the export could not be read", prs=[{  # merged since, perhaps
        "repo": "example-org/lending", "number": 20, "group": "ready", "pane": "%4", "why": ""}])
    assert go() is None
    assert "Not checked: Whether every pull request that can merge is here" in (
        folder / "index.html").read_text()


def test_a_repository_the_app_could_not_fetch_is_named(run):
    folder, go = run
    go.listed["prs"] = [{"repo": "example-org/kiosk", "number": 3, "group": "more", "pane": None,
                         "why": "conflicts", "stale": 0},
                        {"repo": "example-org/kiosk", "number": 4, "group": "ready", "pane": "%4",
                         "why": "approved by ana", "stale": 0}]  # by a commit since replaced
    assert go() is None
    assert "Not checked: Pull requests in example-org/kiosk: the app could not" in (
        folder / "index.html").read_text()


def test_only_deferred_pull_requests_are_not_called_ready(sample):
    sample["left_out"] = [{"refs": ["example-org/lending#15"], "why": "Held with the poster."}]
    sample["ready"] = []
    page = draw(sample)
    assert "Held with the poster." in page
    assert "Ready to merge" not in page


def test_an_app_without_the_list_is_no_error(monkeypatch):
    client = TestClient(FastAPI(), base_url="http://127.0.0.1")

    def get(url, **_):
        if (got := client.get(url.removeprefix("app"))).status_code != 200:
            raise help_page.urllib.request.HTTPError(url, got.status_code, "", {}, None)
        return io.BytesIO(got.content)
    monkeypatch.setattr(help_page.urllib.request, "urlopen", get)
    listed, held, unsure = help_page.deciding("app")
    assert listed == held == {}
    assert "has no list of them now" in unsure


def test_a_held_item_says_how_it_is_known(sample):
    assert ('<small class="how">The log ends in June. Its session was last active 20 days ago.'
            ) in draw(sample)
    sample["held"][0]["items"][0]["pane"] = "%8"
    assert "in June. When its session was last active is not known." in draw(sample)
    del sample["held"][0]["items"][0]["checked"]
    with pytest.raises(ValueError, match=r"held\.0\.items\.0\.checked"):
        help_page.Help(**sample)


def test_facts_take_the_room_of_a_picture_there_is_none_of(sample):
    assert draw(sample).count('class="body plain"') == 0
    sample["decisions"][1]["progress"] = []
    assert draw(sample).count('class="body plain"') == 1


@pytest.mark.parametrize(("change", "why"), [
    ({"isDraft": True}, "is a draft"), ({"mergeable": "CONFLICTING"}, "conflicts with its base"),
    ({"statusCheckRollup": [{"state": "FAILURE"}]}, "has failed checks"),
    ({"statusCheckRollup": [{"state": "PENDING"}]}, "has checks running"),
    ({"reviewDecision": "REVIEW_REQUIRED"}, "needs a review"),
    ({"mergeStateStatus": "BLOCKED"}, "is blocked by its branch's rules")])
def test_a_pull_request_that_cannot_merge_is_not_ready(run, monkeypatch, change, why):
    folder, go = run
    for key, value in change.items():
        monkeypatch.setitem(PR, key, value)
    said = go()
    assert f"example-org/lending#15 {why}, so it is not ready" in said
    assert "#12" not in said  # a decision's own may be any of these
    assert not folder.exists()
