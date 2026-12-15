"""What a Pull requests card says beyond the PR's state (openbus/pr_notes.py)."""
import io
import json

import pytest
from PIL import Image

from openbus import pr_notes, pr_titles

KEY = ("example-org/garden", 8)


@pytest.mark.parametrize(("body", "line"), [
    ("Adds a bed.\n\nTest: open the plan and drag one.\n\nMore.", "open the plan and drag one."),
    ("**Test:** open the plan,\nthen drag a bed. Then more.", "open the plan, then drag a bed."),
    ("## How to test\n\n- [ ] Open the plan on a phone\n- Drag", "Open the plan on a phone"),
    ("## Test plan\n\n```\nmake test\n```\n", ""),
    ("### Testing\n12 unit tests pass.", ""),
    ("## Testing the waters\n\nProse.\n", ""),
    ("The test: none of this matters", ""),
    ("No such section.", ""),
])
def test_the_line_to_check_by_hand(body, line):
    assert pr_notes.test_line(body) == line


@pytest.mark.parametrize(("body", "said"), [
    ("## Why\n\nBeds get lost. A plan finds them.\n", "Beds get lost."),
    (("<!-- fill\nthis in -->\n# Beds\n**Stacked on #7.**\n\nShows [the plan](x), e.g. a bed,\n"
      "as a map.\n\nMore."), "Shows the plan, e.g. a bed, as a map."),
    ("![shot](x)\n```\nmake beds\n```\n- Draws beds", "Draws beds"),
    ("> [!WARNING]\n> Drops every bed once.", "Drops every bed once."),
    ("| a | b |\n---\nCloses #3", "Beds"),
    ("", "Beds"),
])
def test_what_the_body_says_first(body, said):
    assert pr_notes.opening(body, "Beds") == said


def test_the_prs_a_page_names():
    text = """<a href="https://github.com/Example-Org/garden/pull/8/files">8</a>
    https://github.com/example-org/shed/pull/12. https://github.com/example-org/shed/issues/3"""
    assert pr_notes.named(text) == {"example-org/garden#8", "example-org/shed#12"}


COMMENT = f"""{pr_notes.CI_SHOTS}
### Screenshot diff

| shot | changed vs `abc` |
| --- | --- |
| hero | 0.00% |
| jitter | 0.02% (noise) |
| mobile-beds | 3.10% |
| mobile-plan | 21.50% |
| wide-plan | size (780, 900) -> (780, 940) |
| mobile-new | new |

| changed | base | head | diff |
| --- | --- | --- | --- |
| mobile-beds | <img src="https://x/base/b.png" width="280"> | <img src="https://x/head/b.png" \
width="280"> | <img src="https://x/diff/b.png" width="280"> |
| mobile-new | - | <img src="https://x/head/n.png" width="280"> | - |
""".replace("\\\n", "")
BOT, PERSON = {"__typename": "Bot"}, {"__typename": "User"}


def test_the_shots_ci_says_moved_largest_change_first():
    got = pr_notes.moved(COMMENT)
    assert [(s["name"], s["change"]) for s in got] == [
        ("wide-plan", "resized"), ("mobile-new", "new"), ("mobile-plan", "21.50% changed"),
        ("mobile-beds", "3.10% changed")]
    assert got[-1]["before"] == "https://x/base/b.png" and got[-1]["diff"].endswith("diff/b.png")
    assert got[1]["before"] == "" and got[1]["after"] == "https://x/head/n.png"
    assert pr_notes.moved(f"{pr_notes.CI_SHOTS}\n| shot | changed |\n| hero | 0.00% |") == []


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Notes over a scratch folder and a fake GitHub."""
    class World:
        asked, html, comments = [], '<p><img src="https://camo.githubusercontent.com/a"></p>', []
        head, down = "c1", False

        def card(self, body, group="ready"):
            card = {"repo": KEY[0], "number": KEY[1], "state": "ready", "group": group}
            self.notes.add([card], {KEY: {"repo": KEY[0], "number": KEY[1], "title": "Beds",
                                          "body": body, "head": self.head, "ci": "green"}})
            self.notes._working.result()
            return card

        def github(self, refs, fields, *_):
            self.asked.append("html" if fields == "bodyHTML" else "comments")
            return {} if self.down else {r: {"bodyHTML": self.html, "comments": {"nodes": [
                {"author": who, "body": said} for who, said in self.comments]}} for r in refs}

    w = World()
    png = io.BytesIO()
    Image.new("RGB", (1800, 600), "green").save(png, "PNG")
    monkeypatch.setattr(pr_notes, "_path", lambda name: tmp_path / name)
    monkeypatch.setattr(pr_notes, "_save",
                        lambda name, data: (tmp_path / name).write_text(json.dumps(data)))
    monkeypatch.setattr(pr_notes, "read_prs", w.github)
    monkeypatch.setattr(pr_notes, "_bytes", lambda _src: png.getvalue())
    for name, prs in (("beds", 1), ("roll-up", 40)):
        (tmp_path / "scratch" / name).mkdir(parents=True)
        (tmp_path / "scratch" / name / "index.html").write_text(" ".join(
            f"https://github.com/example-org/garden/pull/{8 + n}" for n in range(prs)))
    (tmp_path / "scratch/beds/meta.json").write_text('{"title": "Two ways to lay a bed"}')
    w.notes = pr_notes.Notes(tmp_path / "scratch")
    yield w
    w.notes.close()


def test_the_authors_images_show_where_ci_shot_nothing(world):
    body = "Drag a bed. ![shot](x)"
    assert world.card(body)["shots"] is None  # shown without, until they are fetched
    card = world.card(body)
    assert card["what"] == "Drag a bed." and world.asked == ["comments", "html"]
    assert [p["title"] for p in card["pages"]] == ["Two ways to lay a bed"]  # not the roll-up
    assert (card["shots"]["by"], card["shots"]["count"]) == ("author", 1)
    with Image.open(world.notes.shots / card["shots"]["images"][0]["after"]) as shot:
        assert shot.width == pr_notes.SHOT_WIDTH
    assert pr_notes.Notes()._kept == world.notes._kept  # a restart fetches nothing again
    world.card("Drag a bed.")
    assert world.card("Drag a bed.")["shots"] is None  # nothing shown, and nothing claimed
    assert not list(world.notes.shots.glob("*"))


def test_cis_shots_come_first_and_again_on_a_push(world):
    world.comments = [(BOT, COMMENT), (PERSON, f"{pr_notes.CI_SHOTS}\nforged")]
    world.card("![shot](x)")
    shots = world.card("![shot](x)")["shots"]
    assert (shots["by"], shots["count"]) == ("ci", 4)
    assert [i["name"] for i in shots["images"]] == ["mobile-new", "mobile-beds"]  # the pictured
    world.comments, world.head = [(BOT, f"{pr_notes.CI_SHOTS}\n| hero | 0.00% |")], "c2"
    world.card("![shot](x)")
    assert world.card("![shot](x)")["shots"] == {"by": "ci", "count": 0, "images": []}


def test_nothing_is_fetched_for_a_parked_pr_and_a_failure_waits(world):
    world.card("![shot](x)", group="parked")
    assert not world.asked
    world.down = True
    world.card("![shot](x)")
    world.card("![shot](x)")
    assert world.asked == ["comments"]


def test_a_changed_files_list_leaves_out_the_diffs_nobody_reads(monkeypatch):
    files = [{"filename": "a.py", "additions": 1, "deletions": 0, "patch": "+x\n" * 500},
             {"filename": "uv.lock", "additions": 9, "deletions": 9, "patch": "+y"},
             {"filename": "b.bin", "additions": 0, "deletions": 0}]
    monkeypatch.setattr(pr_titles, "run_gh", lambda *_: json.dumps(files))
    got = pr_titles.read_files(KEY[0], 8)
    assert [(f["path"], bool(f["diff"]), f["more"]) for f in got] == [
        ("a.py", True, 500 - pr_titles.DIFF_LINES), ("uv.lock", False, 0), ("b.bin", False, 0)]
    monkeypatch.setattr(pr_titles, "run_gh", lambda *_: None)
    assert pr_titles.read_files(KEY[0], 8) is None


def test_images_come_from_github_alone(monkeypatch):
    def no(*_a, **_k): raise AssertionError("fetched")
    monkeypatch.setattr(pr_notes.urllib.request, "urlopen", no)
    for src in ("https://example.com/a.png", "http://github.com/a.png", "file:///etc/passwd",
                "https://githubusercontent.com.example.com/a.png"):
        assert pr_notes._bytes(src) is None
