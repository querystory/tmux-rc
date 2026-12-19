"""The export behind the Pull requests page when it is in a bucket (openbus/pr_export.py); a
folder's is tested with the page (test_pull_requests.py)."""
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


@pytest.mark.parametrize("body", [
    "Impact: not reported this round.", "", HEAD, HEAD + "\n".join(ROWS[:3]),
    HEAD + "\n".join(reversed(ROWS)), HEAD + "\n".join(ROWS).replace("better", "great")])
def test_an_impact_that_is_not_whole_is_none(body):
    assert pr_export.impact(body) is None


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
    assert pr_titles.fetch_pr("example-org/garden", 2) is None  # not listed: unknown, not missing
    assert bucket.copied == ["github_prs.csv"]  # the other file, twice its size, is not needed
    bucket.export.look_up(REFS)
    assert bucket.copied == ["github_prs.csv", "activity.csv"]  # and neither is copied twice
    monkeypatch.setenv("TMUXRC_PR_EXPORT", "")
    with pytest.raises(AssertionError, match="asked GitHub"):
        pr_titles.fetch_pr("example-org/garden", 1)


def test_a_pr_the_export_rules_out_is_missing_once_the_board_has_read_it(bucket, monkeypatch):
    """A bare #N put on the pane's repository though it was another's (Export.ruled_out)."""
    monkeypatch.setattr(pr_export, "shared", lambda: bucket.export)
    named = pr_export.when("2026-01-01T00:00:00Z") - 1  # before the newest it lists opened
    assert pr_titles.fetch_pr("example-org/garden", 2, None, named) is None  # not read yet
    assert pr_titles.fetch_pr("example-org/garden", 1, None, named)["title"] == "Bed"
    bucket.export.look_up(REFS)
    assert pr_titles.fetch_pr("example-org/garden", 2, None, named) == {
        "title": None, "state": "MISSING"}
    assert pr_titles.fetch_pr("example-org/garden", 2, None, named + 2) is None  # maybe new
    assert pr_titles.fetch_pr("example-org/garden", 1, None, named)["title"] == "Bed"
    # A lagging folder's export only guesses (another repository's newest is nearer): no proof.
    bucket.export.source, bucket.export.newest["example-org/orchard"] = "~/export", (4, "")
    assert bucket.export.ruled_out("example-org/garden", 3, named + 2)
    assert pr_titles.fetch_pr("example-org/garden", 3, None, named + 2) is None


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
    assert pr_titles.fetch_pr("example-org/garden", 3, None, 1.0) is None
    with prs.open("a") as rows:
        rows.write(row.replace(",1,", ",3,").replace("/pull/1,", "/pull/3,") + "\n")
    assert pr_titles.fetch_pr("example-org/garden", 3, None, 1.0)["title"] == "Bed"


def test_the_board_and_the_titles_must_have_read_the_same_file(bucket, monkeypatch):
    monkeypatch.setattr(pr_export, "shared", lambda: bucket.export)
    named = pr_export.when("2026-01-01T00:00:00Z") - 1
    bucket.export.look_up(REFS)
    bucket.export._titles = ([(0.0, "older")], {})  # their last good read was another file
    def unreadable(_folder): raise ValueError("a malformed row")
    monkeypatch.setattr(pr_export, "_titles", unreadable)
    assert pr_titles.fetch_pr("example-org/garden", 2, None, named) is None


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


def test_a_bucket_rules_out_a_number_named_before_its_repositorys_newest_opened(bucket):
    """#1 opened at NEW is listed and #2 isn't: named before then, it is no PR of garden. With
    no time, #2 past #1 may be new; a folder's file proves nothing by its time."""
    bucket.export.look_up(REFS)
    new, garden = pr_export.when("2026-01-01T00:00:00Z"), "example-org/garden"
    assert bucket.export.ruled_out(garden, 2, since=new - 1)
    assert not bucket.export.ruled_out(garden, 2, since=new + 1)
    assert not bucket.export.ruled_out(garden, 2)
    bucket.export.source = "~/export"
    assert not bucket.export.ruled_out(garden, 2, since=new - 1)
    bucket.export.source, bucket.export.newest["example-org/orchard"] = "gs://b", (4, "")
    bucket.export.newest[garden] = (1, "2026-01-0")  # half a date: the numbers decide
    assert bucket.export.ruled_out(garden, 3, since=new + 1)  # nearer orchard's #4
    bucket.export.newest[garden] = (1, "2026-01-01T00:00:00Z")  # a date overrides that guess
    assert not bucket.export.ruled_out(garden, 3, since=new + 1)
