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


def test_the_prs_a_page_names():
    text = """<a href="https://github.com/Example-Org/garden/pull/8/files">8</a>
    https://github.com/example-org/shed/pull/12. https://github.com/example-org/shed/issues/3"""
    assert pr_notes.named(text) == {"example-org/garden#8", "example-org/shed#12"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Notes over a scratch folder, a fake model and a fake GitHub."""
    class World:
        asked, bodies, html = [], {}, '<p><img src="https://camo.githubusercontent.com/a"></p>'

        def card(self, body, group="ready"):
            card = {"repo": KEY[0], "number": KEY[1], "state": "ready", "group": group}
            self.notes.add([card], {KEY: {"repo": KEY[0], "number": KEY[1], "title": "Beds",
                                          "body": body}})
            self.notes._working.result()
            return card

    w = World()
    png = io.BytesIO()
    Image.new("RGB", (1800, 600), "green").save(png, "PNG")
    monkeypatch.setattr(pr_notes, "_path", lambda name: tmp_path / name)
    monkeypatch.setattr(pr_notes, "_save",
                        lambda name, data: (tmp_path / name).write_text(json.dumps(data)))
    monkeypatch.setattr(pr_notes.llm, "classify_text", lambda _system, text, kind: (
        w.asked.append((kind, text)) or {"what": "You can drag a bed."}))
    monkeypatch.setattr(pr_notes, "read_prs", lambda refs, *_: {refs[0]: {"bodyHTML": w.html}})
    monkeypatch.setattr(pr_notes, "_bytes", lambda _src: png.getvalue())
    for name, prs in (("beds", 1), ("roll-up", 40)):
        (tmp_path / "scratch" / name).mkdir(parents=True)
        (tmp_path / "scratch" / name / "index.html").write_text(" ".join(
            f"https://github.com/example-org/garden/pull/{8 + n}" for n in range(prs)))
    (tmp_path / "scratch/beds/meta.json").write_text('{"title": "Two ways to lay a bed"}')
    w.notes = pr_notes.Notes(tmp_path / "scratch")
    yield w
    w.notes.close()


def test_a_note_is_made_once_and_kept_until_the_body_changes(world):
    body = "Drag a bed. ![shot](x)"
    assert world.card(body)["what"] == ""  # shown without it, until it is made
    card = world.card(body)
    assert card["what"] == "You can drag a bed." and [k for k, _ in world.asked] == ["pr"]
    assert [p["title"] for p in card["pages"]] == ["Two ways to lay a bed"]  # not the roll-up
    with Image.open(world.notes.shots / card["shots"][0]) as shot:
        assert shot.width == pr_notes.SHOT_WIDTH
    assert pr_notes.Notes()._kept == world.notes._kept  # a restart asks nothing again
    world.card("Drag a bed, or drop it.")
    assert len(world.asked) == 2
    assert not list(world.notes.shots.glob("*"))  # the new body shows no image


def test_a_parked_pr_costs_no_call_and_a_failed_one_waits(world, monkeypatch):
    world.card("x", group="parked")
    assert not world.asked
    monkeypatch.setattr(pr_notes.llm, "classify_text",
                        lambda *_a, **_k: world.asked.append(1))  # None: the call failed
    world.card("x")
    world.card("x")
    assert len(world.asked) == 1


def test_images_come_from_github_alone(monkeypatch):
    def no(*_a, **_k): raise AssertionError("fetched")
    monkeypatch.setattr(pr_notes.urllib.request, "urlopen", no)
    for src in ("https://example.com/a.png", "http://github.com/a.png", "file:///etc/passwd",
                "https://githubusercontent.com.example.com/a.png"):
        assert pr_notes._bytes(src) is None
