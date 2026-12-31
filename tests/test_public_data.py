"""Committed data is invented, never a real capture (AGENTS.md: "This repository is public").

Cheap guards, not proofs. The terms below are already public (this file is too), so they
name only identity and credential shapes, never a product: the review before a push is what
catches a name-swapped capture of private work, and these catch its usual tells.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
SAMPLES = sorted((ROOT / "research/eval/samples").glob("*.json"))

# A login, an address outside the example domains, or a credential shape.
IDENTITY = (r"shapor|/Users/"
            r"|[\w.+-]+@(?!(?:[\w-]+\.)*(?:example\.(?:com|net|org)|example-org\.com)(?![\w-]|\.\w))"
            r"[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}\b|sk-[A-Za-z0-9]|ghp_|gho_|github_pat_"
            r"|AKIA[0-9A-Z]{8}|AIza[0-9A-Za-z_-]{10}|xox[bp]-|BEGIN [A-Z ]*PRIVATE KEY")
PRIVATE = re.compile(IDENTITY, re.IGNORECASE)
# How a sample says it was copied off a real screen.
PROVENANCE = re.compile(r"real (?:capture|pane)|anonymi[sz]ed|saniti[sz]ed", re.IGNORECASE)
# The longest invented sample is under 5k; a whole real pane runs to 9k and more.
CAPTURE_CAP = 6000

FIXTURES = [*(ROOT / "research/eval").glob("*/*.json"),  # SAMPLES among them
            *(ROOT / "research/samples").glob("*.txt")]


@pytest.mark.parametrize(("text", "private"), [
    ("user@example.com.", False), ("dev@ci.example-org.com", False), ("x@4.149.0", False),
    ("x@example.com.other.invalid", True), ("x@example.com-mail.invalid", True),
    ("x@examplebusiness.invalid", True), ("x@1mail.invalid", True),
    ("x@example-org.net", True), ("x@a.example-org.org", True),
    ("x@mail.рф", True), ("x@mail.公司", True)])
def test_only_example_addresses_pass(text, private):
    assert bool(PRIVATE.search(text)) is private


# Named by path: a basename can repeat (two cases.json), and pytest numbers repeats in listing
# order, which differs between runners, so CI's shards (tests/conftest.py) would disagree.
@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: str(p.relative_to(ROOT)))
def test_fixture_names_no_one(path):
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":  # decoded, so an escape (\/, \u0040) hides nothing
        text = json.dumps(json.loads(text), ensure_ascii=False)
    assert not PRIVATE.findall(text)


def test_every_fixture_has_an_id_of_its_own():
    mark = test_fixture_names_no_one.pytestmark[0]
    ids = [mark.kwargs["ids"](p) for p in mark.args[1]]
    assert len(set(ids)) == len(ids)


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_sample_is_invented_and_short(path):
    sample = json.loads(path.read_text(encoding="utf-8"))
    assert not PROVENANCE.search(f"{sample.get('title', '')} {sample['description']}")
    # Every text the classifier reads: the screen, earlier frames, the transcript's reply.
    frames = [sample["capture"], *sample.get("prior", ()), sample.get("reply") or ""]
    assert max(map(len, frames)) <= CAPTURE_CAP
