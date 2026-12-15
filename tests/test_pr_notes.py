"""What a Pull requests card says beyond the PR's state (openbus/pr_notes.py)."""
import io
import json

import pytest
from PIL import Image

from openbus import pr_notes

KEY = ("example-org/garden", 8)


@pytest.mark.parametrize(("body", "line"), [
    ("Adds a bed.\n\nTest: open the plan and drag one.\n\nMore.", "open the plan and drag one."),
    ("**Test:** open the plan,\nthen drag a bed.", "open the plan, then drag a bed."),
    ("## How to test\n\n- [ ] Open the plan on a phone\n- Drag", "Open the plan on a phone"),
    ("## Test plan\n\n```\nmake test\n```\n", pr_notes.NO_CHECK),
    ("### Testing\n12 unit tests pass.", pr_notes.NO_CHECK),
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
    ("| a | b |\n---\nCloses #3", "Beds"),
    ("", "Beds"),
])
def test_what_the_body_says_first(body, said):
    assert pr_notes.opening(body, "Beds") == said


def test_the_prs_a_page_names():
    text = """<a href="https://github.com/Example-Org/garden/pull/8/files">8</a>
    https://github.com/example-org/shed/pull/12. https://github.com/example-org/shed/issues/3"""
    assert pr_notes.named(text) == {"example-org/garden#8", "example-org/shed#12"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Notes over a scratch folder and a fake GitHub."""
    class World:
        read, html = [], '<p><img src="https://camo.githubusercontent.com/a"></p>'

        def card(self, body, group="ready"):
            card = {"repo": KEY[0], "number": KEY[1], "state": "ready", "group": group}
            self.notes.add([card], {KEY: {"repo": KEY[0], "number": KEY[1], "title": "Beds",
                                          "body": body}})
            self.notes._working.result()
            return card

        def github(self, refs, *_):
            self.read.append(refs)
            return {refs[0]: {"bodyHTML": self.html}} if self.html else {}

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


def test_images_are_fetched_once_and_kept_until_the_body_changes(world):
    body = "Drag a bed. ![shot](x)"
    assert world.card(body)["shots"] == []  # shown without, until they are fetched
    card = world.card(body)
    assert card["what"] == "Drag a bed." and len(world.read) == 1
    assert [p["title"] for p in card["pages"]] == ["Two ways to lay a bed"]  # not the roll-up
    with Image.open(world.notes.shots / card["shots"][0]) as shot:
        assert shot.width == pr_notes.SHOT_WIDTH
    assert pr_notes.Notes()._kept == world.notes._kept  # a restart fetches nothing again
    world.html = "<p>Drag a bed.</p>"
    world.card("Drag a bed.")
    assert world.card("Drag a bed.")["shots"] == []
    assert len(world.read) == 2 and not list(world.notes.shots.glob("*"))


def test_nothing_is_fetched_for_a_parked_pr_and_a_failure_waits(world):
    world.card("![shot](x)", group="parked")
    world.card("No image.")
    assert not world.read
    world.html = None
    world.card("![shot](x)")
    world.card("![shot](x)")
    assert len(world.read) == 1


def test_images_come_from_github_alone(monkeypatch):
    def no(*_a, **_k): raise AssertionError("fetched")
    monkeypatch.setattr(pr_notes.urllib.request, "urlopen", no)
    for src in ("https://example.com/a.png", "http://github.com/a.png", "file:///etc/passwd",
                "https://githubusercontent.com.example.com/a.png"):
        assert pr_notes._bytes(src) is None
