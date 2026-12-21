"""openbus/footer.py: when an open terminal's footer is read, and what is used meanwhile."""
import pytest

from openbus import footer

TALK = [f"output {i}" for i in range(30)]
BOX = ["-----", "> ", "-----"]
STATUS = ["  bed-plan | 12%", "  mode: plan", "  agent one 1s"]
MENU = ["Run it?", "1. Yes", "2. No", "esc to cancel"]


@pytest.fixture
def pane(monkeypatch):
    """A watched pane on a clock: `pane(rows, after)` is the count its next frame goes out
    with; `pane.answers` are the model's next ones (the last repeats), `pane.asked` its calls."""
    class Pane:
        now, answers, asked, queued = 0.0, [3], [], []

        def __call__(self, rows, after=1.0):
            self.now += after
            got = footer.count("%1", "\n".join(rows))
            while self.queued:  # the read lands before the next frame
                fn, *args = self.queued.pop(0)
                fn(*args)
            return got

        def submit(self, *job):
            self.queued.append(job)

        def read(self, rows, _command, _pane_id):
            self.asked.append(rows)
            return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    pane = Pane()
    pane.answers, pane.asked, pane.queued = [3], [], []
    monkeypatch.setattr(footer, "_reads", {})
    monkeypatch.setattr(footer, "_pool", pane)
    monkeypatch.setattr(footer, "read", pane.read)
    monkeypatch.setattr(footer.time, "monotonic", lambda: pane.now)
    monkeypatch.setattr(footer, "_run", lambda _args: "claude\n")
    return pane


def test_output_above_the_footer_is_never_a_call(pane):
    """The first frame goes out at the plain bottom; then a stream costs nothing."""
    assert pane([*TALK, *BOX, *STATUS]) == 0
    for i in range(600):
        assert pane([*TALK, f"more {i}", *BOX, *STATUS], 0.25) == 3
    assert len(pane.asked) == 1


def test_a_ticking_footer_is_read_ever_less_often(pane):
    for i in range(2400):  # ten minutes
        got = pane([*TALK, *BOX, *STATUS[:2], f"  agent one {i}s"], 0.25)
    assert got == 3
    assert len(pane.asked) < 16


def test_a_list_that_shrinks_is_placed_by_its_first_row(pane):
    pane([*TALK, *BOX, *STATUS])
    assert pane([*TALK, *BOX, *STATUS[:2]], 0.25) == 2


@pytest.mark.parametrize("rows", [
    [*BOX, *STATUS, "", "Resume with: agent --resume", "dev@garden:~$ "],  # it exited
    [*BOX, *STATUS[1:]]])  # its first row went: the border is now where that was
def test_an_old_footer_that_moved_is_read_again_and_dropped_without_an_answer(pane, rows):
    pane.answers = [3, None]
    pane([*TALK, *BOX, *STATUS])
    pane([*TALK, *rows], 30)
    assert pane([*TALK, *rows], 0.25) == 0


def test_a_menu_in_the_footers_place_is_read_at_once(pane):
    pane.answers = [3, 0]
    pane([*TALK, *BOX, *STATUS])
    assert pane([*TALK, *BOX, *STATUS], 30) == 3
    assert pane([*TALK, *MENU], 0.25) == 0  # no longer there while it is read
    assert pane([*TALK, *MENU], 0.25) == 0
    assert len(pane.asked) == 2


def test_a_menu_above_the_same_status_rows_is_read(pane):
    """Its rows are unchanged, but what they were under is not."""
    pane.answers = [3, 0]
    pane([*TALK, *BOX, *STATUS])
    pane([*TALK, *MENU, *STATUS], 30)
    assert pane([*TALK, *MENU, *STATUS], 0.25) == 0


@pytest.mark.parametrize("left", [0, 1])
def test_no_answer_keeps_a_footer_only_while_some_of_it_is_there(pane, left):
    pane.answers = [3, None]
    pane([*TALK, *BOX, *STATUS])
    rows = [*TALK, *BOX, STATUS[0], "  mode: edit", "  agent one 9s"] if left else [*TALK, *MENU]
    pane(rows, 30)
    assert bool(pane(rows, 0.25)) == bool(left)


def test_reopening_shows_the_old_footer_only_if_it_is_still_there(pane):
    pane([*TALK, *BOX, *STATUS])
    assert pane([*TALK, "more", *BOX, *STATUS], 3600) == 3
    assert pane([*TALK, *MENU], 3600) == 0


def test_a_log_with_no_input_is_read_at_most_once_a_minute_in_the_end(pane):
    pane.answers = [0]
    for i in range(2400):
        pane([f"line {i + k}" for k in range(30)], 0.25)
    assert len(pane.asked) < 16


def types(prompt, border, status):
    return {"keyboard": "types", "prompt": prompt, "border": border, "status": status}


@pytest.mark.parametrize(("answer", "count"), [
    (types(4, 3, 2), 2), (types(3, None, 2), 2), (types(2, 1, 0), 0), (types(1, None, None), 0),
    (types(4, 2, 3), 1), (types(5, 4, 1), 1),  # the two differ: the fewer rows
    ({"keyboard": "picks", "prompt": None, "border": 3, "status": 2}, 0),
    ({"keyboard": "other"}, 0), (types(1, None, 2), 0),  # status above the input is none below
    (types(2, 4, 1), None), (types(5, 5, 3), None),  # a closing border on the input line
    (types(4, 3, -100), None), (types(4, -1, 2), None),
    (types(40, 3, 2), None), (types("4", 3, 2), None),
    ({}, None), (None, None)])
def test_only_an_answer_that_adds_up_is_used(monkeypatch, answer, count):
    monkeypatch.setattr(footer.llm, "classify_text", lambda *_a, **_kw: answer)
    assert footer.read(["a", "b", "c", "d", "e"], "claude") == count


def test_a_read_queued_past_its_viewer_is_skipped_and_counts_for_nothing(pane):
    pane([*TALK, *BOX, *STATUS])
    was = footer._reads["%1"]
    was.busy, was.seen, gap, last = True, pane.now - 30, was.gap, was.last
    footer._refresh(was, "%1", [*TALK, *MENU])
    assert (was.busy, was.gap, was.last, len(pane.asked)) == (False, gap, last, 1)


def test_reopening_on_a_new_screen_is_read_at_the_first_gap(pane):
    """A slow read landed after the viewer left: back on a menu, the old footer goes and the
    menu is read once the short gap from that read has passed, not the long one."""
    pane.answers = [3, 0]
    pane([*TALK, *BOX, *STATUS])
    was = footer._reads["%1"]
    was.gap, was.last = footer.MAX_GAP, pane.now + 3599  # the slow read lands a second before
    pane([*TALK, *MENU], 3600)
    pane([*TALK, *MENU], footer.GAP - 1.01)
    assert len(pane.asked) == 1
    pane([*TALK, *MENU], 0.01)
    assert len(pane.asked) == 2


def test_the_screen_last_read_is_read_again_after_reopening_cleared_it(pane):
    """Reopened on a menu that closes before it is read: the composer is back as last read,
    and is read again rather than left at the plain bottom."""
    pane.answers = [3, 3]
    pane([*TALK, *BOX, *STATUS])
    footer._reads["%1"].last = pane.now + 3599
    pane([*TALK, *MENU], 3600)
    pane([*TALK, *BOX, *STATUS], footer.GAP)
    assert pane([*TALK, *BOX, *STATUS], 0.25) == 3


def test_the_screen_last_read_is_read_again_after_a_failed_read_cleared_it(pane):
    pane.answers = [3, None, 3]
    pane([*TALK, *BOX, *STATUS])
    for _ in range(40):  # watched all along; its read fails: the plain bottom
        pane([*TALK, *MENU], 0.25)
    for _ in range(40):
        got = pane([*TALK, *BOX, *STATUS], 0.25)
    assert (got, len(pane.asked)) == (3, 3)
