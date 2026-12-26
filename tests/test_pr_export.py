"""The export behind the Pull requests page when it is in a bucket (openbus/pr_export.py); a
folder's is tested with the page (test_pull_requests.py)."""
import os
import time

import pytest

from openbus import pr_export, pr_titles
from openbus.pr_export import Export

ROW = ("repo_name,pr_number,pr_url,pr_title,pr_state,pr_author,pr_created_at,pr_is_draft,"
       "pr_base_branch,pr_head_branch,pr_additions,pr_deletions,pr_review_thread_count,"
       "pr_resolved_thread_count,pr_requested_reviewers,pr_review_decision\n"
       "garden,1,https://github.com/example-org/garden/pull/1,Bed,OPEN,sam,2026-01-01T00:00:00Z,False,main,bed,1,0,"
       ",,[],\n")
EVENTS = ("event_id,repo_name,parent_type,parent_number,event_type,actor,event_at,detail,url,text\n"
          "1,garden,pr,1,reviewed,ana,2026-01-01T00:00:00Z,APPROVED,,\n"
          "2,garden,issue,1,commented,ana,2026-01-01T00:00:00Z,,,not a pull request\n")
REFS = {("example-org/garden", 1)}


class Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self): return self
    def __exit__(self, *_): pass
    def raise_for_status(self): pass
    def json(self): return self.body
    def iter_content(self, _size): return [self.body.encode()]


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    class Bucket:
        now, generation, asked, copied = 1000.0, 1, [], []

        def get(self, url, params, **_):
            name = url.rpartition("%2F")[2]
            self.asked.append(url)
            if params.get("alt") == "media":
                self.copied.append(name)
                return Reply(ROW if name == "github_prs.csv" else EVENTS)
            return Reply({"generation": self.generation, "updated": "2026-01-01T00:00:00Z"})

    b = Bucket()
    b.asked, b.copied = [], []
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "gs://a-bucket/some/folder/")
    monkeypatch.setattr(pr_export.time, "time", lambda: b.now)
    monkeypatch.setattr(Export, "_session", lambda _self: b)
    b.export = Export(tmp_path / "copy")
    return b


def test_a_bucket_is_copied_only_when_its_files_are_new(bucket):
    bucket.export.look_up(REFS)
    row = bucket.export.prs["example-org/garden", 1]
    assert row["title"] == "Bed" and [r["who"] for r in row["reviews"]] == ["ana"]
    assert bucket.export.at == 1767225600.0  # when they were written, not when copied
    assert sorted(bucket.copied) == ["activity.csv", "github_prs.csv"]
    assert "/b/a-bucket/o/some%2Ffolder%2F" in bucket.asked[0]
    asked = len(bucket.asked)
    bucket.export.look_up(REFS)
    assert len(bucket.asked) == asked  # not even looked at within CHECK seconds
    bucket.now += pr_export.CHECK
    bucket.export.look_up(REFS)
    assert len(bucket.asked) == asked + 2 and len(bucket.copied) == 2  # looked at, unchanged
    bucket.now += pr_export.CHECK
    bucket.generation = 2
    bucket.export.look_up(REFS)
    assert len(bucket.copied) == 4


M = pr_export.QS_REVIEW


@pytest.mark.parametrize(("text", "is_"), [
    (f"{M}\n### Codex review, round 2\n\n3 findings (P0 0, P1 1, P2 2, P3 0).", True),
    (f"### Round 5: 1 to fix\n\n<sub>Codex review, round 5: P0 0, P1 0, P2 1</sub>\n{M}", True),
    (f"> <sub>Codex review, round 5: P0 0</sub>\n> {M}\n\nFixed in abc1234.", False),
    (f"Fixed.\n{M}", False),  # another of its comments
    ("Codex review, round 5 was right.", False)])
def test_a_round_of_qs_review(text, is_):
    assert pr_export.is_round(text) is is_


@pytest.mark.parametrize(("text", "fix"), [
    (f"{M}\n### Codex review, round 2\n\n3 findings (P0 0, P1 1, P2 2, P3 0).", True),
    (f"### Round 5: 1 to fix\n\n<sub>Codex review, round 5: P0 0, P1 0, P2 1</sub>\n{M}", True),
    (f"### Round 6: clean\n\n<sub>Codex review, round 6: P0 0, P1 0, P2 0, P3 2</sub>\n{M}", False),
    # No count of its own, one missing a level, or one that is no number: not clean.
    (f"> <sub>Codex review, round 5: P0 0, P1 0, P2 0</sub>\n> {M}\n\nFixed in abc1234.", True),
    (f"<sub>Codex review, round 7: P0 0, P1 0</sub>\n{M}", True),
    (f"<sub>Codex review, round 7: P0 0, P1 1, P1 0, P2 0</sub>\n{M}", True),
    (f"{M}\n### Codex review, round 2\n\n1 findings (P0 0, P1 0, P2 0, P3 0).", True),
    (f"{M}\n### Codex review, round 2\n\n1 findings (P0 0, P1 0, P2 0, P3 1).", False),
    (f"{M}\n### Codex review, round 2\n\n1 findings (P0 0, P1 0, P2 0, P3 1, P1  1).", True),
    (f"<sub>Codex review, round 7: P0 0, P1 0, P2 0, P3 1, P3 0</sub>\n{M}", True),
    ((f"<sub>Codex review, round 7: P0 0, P1 0, P2 0</sub>\n{M}\n### Codex review, round 7\n\n"
      "1 findings (P0 0, P1 1, P2 0, P3 0)."), True),  # two counts that disagree
    ((f"<sub>Codex review, round 7: P0 0, P1 0, P2 0</sub>\n{M}\n### Codex review, round 7\n\n"
      "0 findings (P0 0, P1 0, P2 0, P3 0)"), True),  # nor one cut short
    ((f"<sub>Codex review, round 7: P0 0, P1 0, P2 0</sub>\n{M}\n"
      f"<sub>Codex review, round 8: P0 0, P1 1, P2 0</sub>\n{M}"), True),  # nor two markers
    ((f"<sub>Codex review, round 6: P0 0, P1 0, P2 0</sub>\n{M}\n- [P1] a finding\n{M}\n"
      "### Codex review, round 7\n\nthe count lost"), True),  # nor a second with no count
    (f"{M}\n### Codex review, round 7\n\nthe count lost", True),
    (f"{M}\n### Codex review, round 7\n\n0 findings (P0 0, P1 0, P2 0, P3 0", True),
    (f"<sub>Codex review, round 7: P0 0, P1 0, P2 0</sub>\n{M}\n<sub>Codex review, round 7: P1 1",
     True),
    # A finding's words count for nothing, however they read.
    (("- [P3] see docs/P2/2026.md, P1 3 and P2 \u00b2\n"
      f"<sub>Codex review, round 7: P0 0, P1 0, P2 0</sub>\n{M}"), False),
    (("- [P3] Document why Codex review, round 6 links to docs/P2/2026.md\n"
      f"<sub>Codex review, round 8: P0 0, P1 0, P2 0, P3 1</sub>\n{M}"), False),
    (f"<sub>Codex review, round 9: P0 0, P1 {'9' * 5000}</sub>\n{M}", True),
    (f"<sub>Codex review, round 9: P0 0, P1 \u00b2, P2 0</sub>\n{M}", True),
    # An example quoted in a finding, fenced or not, before the real footer.
    (("- [P3] the summary reads\n```\n3 findings (P0 0, P1 1, P2 2, P3 0).\n"
      "<sub>Codex review, round 2: P1 1</sub>\n```\n3 findings (P0 0, P1 1, P2 2, P3 0).\n"
      f"<sub>Codex review, round 10: P0 0, P1 0, P2 0, P3 1</sub>\n{M}"), False),
    (("- [P3] for example\n~~~markdown\n<sub>Codex review, round 2: P1 1</sub>\n~~~\n"
      f"<sub>Codex review, round 11: P0 0, P1 0, P2 0, P3 1</sub>\n{M}"), False),
    # A fenced example with its own marker, clean or not, hides nothing and adds nothing.
    ((f"- [P3] for example\n~~~\n<sub>Codex review, round 2: P0 0</sub>\n{M}\n~~~\n"
      f"<sub>Codex review, round 12: P0 0, P1 1</sub>\n{M}"), True),
    ((f"- [P3] for example\n```\n<sub>Codex review, round 2: P1 1</sub>\n{M}\n```\n"
      f"<sub>Codex review, round 12: P0 0, P1 0, P2 0, P3 1</sub>\n{M}"), False),
    (("- [P3] for example\n~~~~markdown\n~~~\n    ~~~~\n\t~~~~\n  \t~~~~\n"
      f"<sub>Codex review, round 2: P1 1</sub>\n{M}\n~~~~\n"
      f"<sub>Codex review, round 13: P0 0, P1 0, P2 0, P3 1</sub>\n{M}"), False)])
def test_a_round_found_something_to_fix(text, fix):
    assert pr_export.to_fix(text) is fix


HEAD = "### Round 1: clean\n\n### Impact\n\n| | | Why | Where |\n|---|---|---|---|\n"
ROWS = ["| Complexity | higher | A second list of beds. | beds.py:4, plan.py:9 |",
        "| Irreversible | none | - | - |", "| LLM | none | - | - |",
        "| Performance | better | One read for all beds. | beds.py:7 |"]


def test_the_impact_rows_of_a_round():
    got = pr_export.impact(HEAD + "\r\n".join(ROWS) + "\n\nOutside the diff:\n| x |")
    assert [(r["name"], r["word"]) for r in got] == [
        ("Complexity", "higher"), ("Irreversible", "none"), ("LLM", "none"),
        ("Performance", "better")]
    assert [r["why"] for r in got] == ["A second list of beds.", "", "", "One read for all beds."]


def test_the_review_says_which_rows_it_weighs():
    got = pr_export.impact(HEAD + "\n".join([ROWS[0], "| Accessibility | worse | No label. | - |"]))
    assert [(r["name"], r["word"]) for r in got] == [("Complexity", "higher"),
                                                     ("Accessibility", "worse")]


@pytest.mark.parametrize("body", [
    "Impact: not reported this round.", "", HEAD, HEAD + "\n".join(ROWS)[:-30],
    HEAD + "\n".join(ROWS).replace("better", "much better"),
    HEAD + "| Complexity | higher | Why. |\n"])
def test_an_impact_that_is_not_whole_is_none(body):
    assert pr_export.impact(body) is None


def test_a_description_fills_in_its_templates_sections():
    body = ("Beds water themselves.\n\n## How to Test\n<!-- say how -->\nRun it:\n```\n"
            "# a comment, not a heading\nmake beds\n```\n### Then\nLook.\n## Risks\n\n"
            "## Other\nNot asked for.")
    assert pr_export.sections(body, ("How to test", "Risks", "Rollout")) == [
        ["How to test", ("Run it:\n```\n# a comment, not a heading\nmake beds\n```\n"
                         "### Then\nLook.")]]
    assert pr_export.sections(body, ()) == []


@pytest.mark.parametrize(("body", "said"), [
    ("## Why\r\n\n<!-- say\nwhy -->\n> Stacked on #3.\n\nBeds water **themselves**, `U.S.` too.",
     "Beds water themselves, U.S. too."),
    ("Seeds sort\nby name.\n\nMore", "Seeds sort by name."),
    ("## What\n\n| a |\n|---|\n| b |", ""),
    ("<h2>Why</h2>\n\nIt accepts `<!--` now.", "It accepts <!-- now."),
    ("Tax shows. <!-- a note -->", "Tax shows."),
    ("```\ncode\n```\n\nIt globs `src/**/*.js`.", "It globs src/**/*.js."),
    ("It reads C:\\Users\\Public\\", "It reads C:\\Users\\Public\\"), ("A &amp; B.", "A & B."),
    ("![shot](a.png)\n\n<details><summary>Log</summary><p>Old.</p></details>\n\nTax shows.\n- a",
     "Tax shows."),
    ("   ```py\n   x = 1\n   ```\n\nTax shows.", "Tax shows."),
    ("![shot](a.png)[^n]\n\n[^n]: A note.", ""),
    ("It waits 2<sup>n + 1</sup> s.", "It waits 2^(n + 1) s."),
    ("It waits 2<sup>n<br>+ 1</sup>, 2<sup>2<sup>k</sup></sup>.", "It waits 2^(n + 1), 2^(2^k)."),
    ("It waits 2<sup>n<sup>k</sup>[^c] + 1</sup>.\n\n[^c]: Capped.", "It waits 2^(n^k + 1)."),
    ("<table><tr><td><p>Old.</p></td></tr></table>\n\nTax shows.", "Tax shows."),
    ("<pre><p>Old build output.</p></pre><p>Tax shows.</p>", "Tax shows."),
    ("<p>One.\n<p>Two.", "One."),
    ("<p>Tax shows.<h2>Why</h2><p>More.</p>", "Tax shows."),
    ("<p>Tax shows.<ul><li>More.</li></ul>", "Tax shows."),
    ("<p>Tax shows.<hr>More.", "Tax shows."),
    ("<p><img src='a.png'><h2>Why</h2><p>Tax shows.</p>", "Tax shows."),
    ("> [!NOTE]\n> Stacked on #3.\n\nTax shows.", "Tax shows."),
    ("Capped at $50[^cap].<br>Shipping below.\n\n[^cap]: Per order.",
     "Capped at $50. Shipping below."),
    ("Tax shows. <!-- " + "a note\n" * 600 + "-->\n\nHidden? No.", "Tax shows."),
    ("Paid by [transfer][t], m<sup>2</sup>.\n\n" + "| a |\n|---|\n" + "| b |\n" * 700
     + "\n[t]: https://example.org", "Paid by transfer, m^2."),
    ("Tax shows.\n\n| a | b |\n|---|---|\n" + "| a | b |\n" * 7000, "Tax shows."),
    ("<p>Tax shows.\n#12 tracks it.</p>", "Tax shows. #12 tracks it."),
    ("It prints `a\n+#b`.\n#12 tracks it.\n## Why\nMore.", "It prints a +#b. #12 tracks it."),
    ("", "")])
def test_a_summary_is_the_descriptions_opening_sentence(body, said):
    assert pr_export.summary(body) == said


def test_the_decisions_are_the_bullets_under_their_heading():
    body = ("Beds water at dawn.\r\n\r\n```\r\n### Decided without asking\r\n- An example\r\n```"
            "\r\n\r\n### Decided without asking\r\n\r\n<!-- one bullet each -->\r\n\r\n"
            "- Kept the old schedule file: two jobs still read it\r\n* Named it `dawn`\r\n"
            "- " + "long " * 80 + "\r\n\r\nA note after the list.\r\n\r\n"
            "Why\r\n---\r\n\r\n- Not a decision")
    got = pr_export.decided(body)
    assert got[:2] == ["Kept the old schedule file: two jobs still read it", "Named it dawn"]
    assert len(got) == 3 and len(got[2]) == 300 and got[2].endswith("…")
    nested = ("> ### Decided without asking\n> - A quoted example\n\n### Decided without asking\n\n"
              "- Kept it<br>for now[^1]\n    - only on main\n\n    Until June.\n\n"
              "#12 tracks it.\n\n- Named it\n\n[^1]: A footnote.")
    assert pr_export.decided(nested) == ["Kept it for now only on main Until June.", "Named it"]
    wrapped = ("> [!NOTE]\n> ### Decided without asking\n> - Not this\n\n## Testing\n\n- Ran it\n"
               "    ## A heading inside it\n\n### Decided without asking\n\n- Kept it\n\n"
               "    ```\n    make it\n    ```\n\n    #12 tracks it.\n\n- Named it\n\n"
               "##\tNext\n\n- No")
    assert pr_export.decided(wrapped) == ["Kept it #12 tracks it.", "Named it"]
    inner = ("### Decided without asking\n\n- Kept it\n\n    ## Details\n\n    Until June.\n\n"
             "- #12 tracks it\n\n[TOC]\n")
    assert pr_export.decided(inner) == ["Kept it Details Until June.", "#12 tracks it"]
    numbered = "### Decided without asking\n\n1. #12 tracks it\n"
    assert pr_export.decided(numbered) == ["#12 tracks it"]
    raw = "### Decided without asking\n\n<ul>\n<li>Kept it:\n#12 tracks it.</li>\n</ul>\n"
    assert pr_export.decided(raw) == ["Kept it: #12 tracks it."]
    compact = ("<h3>Decided without asking</h3><ul><li><p>Kept <b>i</b>t</p><p>for now"
               "<ul><li>only on main</li></ul>Until June.</li><li>Named it</li></ul>")
    assert pr_export.decided(compact) == ["Kept it for now only on main Until June.", "Named it"]
    indented = ("   ### Decided without asking\n- Kept it\n\n  ## Details\n\n- Named it\n\n"
                "Note.\n\n  ## Next\n\n- No\n\nCode:\n\n    ### Decided without asking\n\n- No")
    assert pr_export.decided(indented) == ["Kept it", "Named it"]
    many = "### Decided without asking\n\n" + "".join(f"- Choice {n}\n" for n in range(12))
    assert pr_export.decided(many)[-1] == "2 more in its description"
    assert pr_export.decided("Beds water at dawn.") == []


def test_the_screenshots_ci_moved_largest_first():
    table = "| shot | changed |\n|---|---|\n"
    assert pr_export.moved(
        f"{pr_export.CI_SHOTS}\n{table}| wide-beds | 0.40% |\n| beds | size (2, 3) -> (2, 4) |\n"
        "| mobile-beds | 19.95% |\n| tools | 0.02% (noise) |\n| same | 0.00% |\n"
        "| wide-beds | <img src=x> | <img src=y> | <img src=z> |") == [
        "beds", "mobile-beds", "wide-beds"]
    assert pr_export.moved(pr_export.CI_SHOTS + "\nNo visual changes.") == []


def test_a_panes_pr_links_take_their_titles_from_it(bucket, monkeypatch):
    """The watcher's title lookup (pr_titles.py), which asks GitHub where no export is set."""
    def no(*_, **__): raise AssertionError("asked GitHub")
    monkeypatch.setattr(pr_titles, "run_gh", no)
    monkeypatch.setattr(pr_export, "shared", lambda: bucket.export)
    assert pr_titles.fetch_pr("Example-Org/garden", 1) == {
        "title": "Bed", "state": "OPEN", "draft": False}
    # Not listed in titles written long after it was first asked about (this clock's 1000):
    # no PR at all.
    assert pr_titles.fetch_pr("example-org/garden", 2) == {"title": None, "state": "MISSING"}
    with pytest.raises(AssertionError, match="asked GitHub"):  # a repository it has nothing of
        pr_titles.fetch_pr("elsewhere/shed", 1)
    assert bucket.copied == ["github_prs.csv"]  # the other file, twice its size, is not needed
    bucket.export.look_up(REFS)
    assert bucket.copied == ["github_prs.csv", "activity.csv"]  # and neither is copied twice
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "")
    with pytest.raises(AssertionError, match="asked GitHub"):
        pr_titles.fetch_pr("example-org/garden", 1)


def test_an_export_never_read_sends_no_title_to_github(bucket, monkeypatch, tmp_path):
    """An outage proves no repository absent from the export."""
    def no(*_, **__): raise AssertionError("asked GitHub")
    def lapsed(*_, **__): raise ValueError("Reauthentication is needed")
    monkeypatch.setattr(pr_titles, "run_gh", no)
    monkeypatch.setattr(type(bucket), "get", lapsed)
    monkeypatch.setattr(pr_export, "shared", lambda: Export(tmp_path / "unread"))
    assert pr_titles.fetch_pr("elsewhere/shed", 1) is None
    folder = tmp_path / "local"
    folder.mkdir()
    monkeypatch.setenv("TMUXRC_PR_EXPORT", str(folder))
    export = Export(tmp_path / "copy")
    monkeypatch.setattr(pr_export, "shared", lambda: export)
    (folder / "github_prs.csv").write_text(ROW)
    (folder / "activity.csv").write_text(EVENTS)
    assert export.title("example-org/garden", 1)["state"] == "OPEN"
    # Read while it is rewritten: cut anywhere, the last stands.
    for cut in ("", "pr_url,pr_num\n", ROW[:ROW.rindex(",1,0,") + 4] + "\n", ROW[:-1]):
        (folder / "github_prs.csv").write_text(cut)
        assert export.title("example-org/garden", 1)["state"] == "OPEN"
        with pytest.raises(ValueError, match=r"lacks columns|cut short|mid-row"):  # the board too
            export.look_up(REFS)
    (folder / "github_prs.csv").write_text(ROW.partition("\n")[0] + "\n")  # none at all, truly
    with pytest.raises(AssertionError, match="asked GitHub"):
        pr_titles.fetch_pr("elsewhere/shed", 1)


def test_a_pr_the_export_still_lacks_once_rewritten_is_missing(monkeypatch, tmp_path):
    """A link to a number that is no PR (a commit hash read as one) goes once an export written
    well after it was first asked about still lacks it; a newer PR than the export stays."""
    monkeypatch.setattr(pr_titles, "run_gh", lambda *_, **__: pytest.fail("asked GitHub"))
    (folder := tmp_path / "local").mkdir()
    (prs := folder / "github_prs.csv").write_text(ROW)
    monkeypatch.setenv("TMUXRC_PR_EXPORT", str(folder))
    export = Export(tmp_path / "copy")
    monkeypatch.setattr(pr_export, "shared", lambda: export)
    now = time.time()
    monkeypatch.setattr(pr_export.time, "time", lambda: now)
    assert pr_titles.fetch_pr("example-org/garden", 4210) is None  # maybe too new for it
    now += pr_export.LATE + 1
    os.utime(prs, (now, now))
    assert pr_titles.fetch_pr("example-org/garden", 4210) == {"title": None, "state": "MISSING"}
    assert pr_titles.fetch_pr("example-org/garden", 4211) is None  # first asked now
    assert pr_titles.fetch_pr("example-org/garden", 1)["state"] == "OPEN"


def test_a_file_cut_as_it_is_opened_stays_cut_though_its_name_is_replaced(tmp_path):
    (cut := tmp_path / "github_prs.csv").write_text(ROW[:-1])
    (whole := tmp_path / "whole.csv").write_text(ROW)
    with cut.open(newline="", encoding="utf-8") as rows:
        whole.replace(cut)  # the exporter renames the finished file over it
        with pytest.raises(ValueError, match="mid-row"):
            list(pr_export._prs(rows))


def test_a_pr_the_export_rules_out_is_missing_once_the_board_has_read_it(bucket, monkeypatch):
    """A bare #N put on the pane's repository though it was another's (Export.ruled_out): the
    export has passed its number, yet lists no such PR."""
    monkeypatch.setattr(pr_export, "shared", lambda: bucket.export)
    bucket.now = 1767225660.0  # a minute after the file's write time: not yet late (disowns)
    assert pr_titles.fetch_pr("example-org/garden", 1)["title"] == "Bed"
    assert pr_titles.fetch_pr("example-org/garden", 2) is None  # not read by the board yet
    bucket.export.look_up(REFS)
    assert pr_titles.fetch_pr("example-org/garden", 2) is None  # past its newest: maybe new
    bucket.export.newest["example-org/garden"] = 3  # it lists a later one
    assert pr_titles.fetch_pr("example-org/garden", 2) == {"title": None, "state": "MISSING"}
    assert pr_titles.fetch_pr("example-org/garden", 1)["title"] == "Bed"
    bucket.export.source = "~/export"  # a folder may be half written: no proof
    assert pr_titles.fetch_pr("example-org/garden", 2) is None


def test_a_folder_being_written_rules_out_nothing(tmp_path, monkeypatch):
    """Read while its writer has put #5 down but not yet #3: #3 is late, not missing."""
    row = ROW.splitlines()[1]
    (tmp_path / "activity.csv").write_text(EVENTS)
    prs = tmp_path / "github_prs.csv"
    prs.write_text(ROW + row.replace(",1,", ",5,").replace("/pull/1,", "/pull/5,") + "\n")
    monkeypatch.setenv("TMUXRC_PR_EXPORT", str(tmp_path))
    export = Export(tmp_path / "copy")
    monkeypatch.setattr(pr_export, "shared", lambda: export)
    export.look_up(REFS)
    assert export.ruled_out("example-org/garden", 3)  # the board may hide it
    assert pr_titles.fetch_pr("example-org/garden", 3) is None
    with prs.open("a") as rows:
        rows.write(row.replace(",1,", ",3,").replace("/pull/1,", "/pull/3,") + "\n")
    assert pr_titles.fetch_pr("example-org/garden", 3)["title"] == "Bed"


def test_the_board_and_the_titles_must_have_read_the_same_file(bucket, monkeypatch):
    monkeypatch.setattr(pr_export, "shared", lambda: bucket.export)
    monkeypatch.setattr(pr_titles, "run_gh", lambda *_a, **_k: None)  # GitHub answers nothing
    bucket.export.look_up(REFS)
    bucket.export.newest["example-org/garden"] = 3
    bucket.export._titles = ([(0.0, "older")], {})  # their last good read was another file
    def unreadable(_folder): raise ValueError("a malformed row")
    monkeypatch.setattr(pr_export, "_titles", unreadable)
    assert pr_titles.fetch_pr("example-org/garden", 2) is None


def test_a_half_written_export_keeps_the_titles_it_had(bucket, monkeypatch):
    assert bucket.export.title("example-org/garden", 1)["title"] == "Bed"
    monkeypatch.setitem(globals(), "ROW", ROW + "garden,2,https://github.com/example-org/garden/pull/2\n")
    bucket.generation, bucket.now = 2, bucket.now + 3600
    assert bucket.export.title("example-org/garden", 1)["title"] == "Bed"
    assert "github_prs.csv" in bucket.copied[1:]  # it was read again, and failed


def test_a_bucket_out_of_reach_is_an_error_to_show(bucket, monkeypatch):
    def down(*_, **__): raise OSError("no route")
    monkeypatch.setattr(type(bucket), "get", down)
    with pytest.raises(OSError, match="no route"):
        bucket.export.look_up(REFS)


def test_a_daemon_with_no_login_shows_the_copy_there_is(bucket, monkeypatch, caplog, tmp_path):
    bucket.export.look_up(REFS)  # before the restart
    up = type(bucket).get
    def lapsed(*_, **__): raise ValueError("Reauthentication is needed")
    monkeypatch.setattr(type(bucket), "get", lapsed)
    started = Export(tmp_path / "copy", old=True)
    for _ in range(5):
        started.look_up(REFS)
        assert started.title("example-org/garden", 1)["title"] == "Bed"
        bucket.now += 100
    assert started.prs["example-org/garden", 1]["title"] == "Bed" and started.failed
    assert started.at == 1767225600.0  # its real age
    assert len(caplog.records) == 2  # once for each file, not at each look
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "gs://another-bucket")
    with pytest.raises(OSError, match="Reauthentication"):  # nor one bucket's copy for another's
        Export(tmp_path / "copy", old=True).look_up(REFS)
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "gs://a-bucket/some/folder/")
    with pytest.raises(OSError, match="Reauthentication"):  # a report takes no old copy for new
        Export(tmp_path / "copy").look_up(REFS)
    monkeypatch.setattr(type(bucket), "get", up)
    bucket.now += 100
    started.look_up(REFS)
    assert not started.failed


def test_a_bucket_that_refuses_is_not_asked_again_at_once(monkeypatch, tmp_path):
    asked = []
    class Refuses:
        def get(self, at, **_):
            asked.append(at)
            raise OSError("403")
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "gs://a-bucket")
    monkeypatch.setattr(Export, "_session", lambda _self: Refuses())
    export = Export(tmp_path)
    for _ in range(3):
        with pytest.raises(OSError, match=r"403|not asked again"):
            export.look_up({("org/app", 1)})
    assert len(asked) == 1


def test_a_number_the_export_passed_is_ruled_out(bucket):
    """#1 is garden's newest: a number at or below it that isn't listed is no PR of garden; one
    past it may be too new for the export, whatever another repository's newest is."""
    bucket.export.look_up(REFS)
    garden = "example-org/garden"
    bucket.export.newest["example-org/orchard"] = 3
    assert bucket.export.ruled_out(garden, 1)
    assert not bucket.export.ruled_out(garden, 2)
    assert not bucket.export.ruled_out("example-org/unknown", 1)


@pytest.mark.parametrize(("text", "found"), [
    ("**[P2] Water the new bed**\n\nIt dries out by noon.",
     {"level": "P2", "title": "Water the new bed", "text": "It dries out by noon."}),
    ("**[P3] Label the rows**", {"level": "P3", "title": "Label the rows", "text": ""}),
    ("Looks good to me.", None), ("**[P9] Not a level**\n\nwhy", None), ("**[P1] **", None)])
def test_a_finding_is_a_comment_headed_by_its_level(text, found):
    assert pr_export.finding(text) == found
