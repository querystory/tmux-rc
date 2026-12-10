from openbus.classify import _with_prior, classify, parser_prompt
from openbus.tmux import Pane


def _pane(cmd: str) -> Pane:
    return Pane("work", "0", cmd, "0", "%0", cmd, "", "/tmp/proj")


def test_system_prompt_is_byte_identical_across_panes_and_hints_move_to_payload():
    expected_system = parser_prompt()
    calls: list[tuple[str, str]] = []

    def llm(system: str, payload: str) -> dict:
        calls.append((system, payload))
        return {"tool": "claude", "activity": "idle"}

    cases = [
        ("claude", "❯ "),
        ("codex", "› "),
        ("agy", "Antigravity CLI\nGemini 4 Argon\n> "),
        ("freehand", "Freehand v0.4.0\n› \n"),
        ("codex", "Background terminals:\n exec session 1: tail -f log\n› "),
        ("claude", "Size: Large\n❯ 1. Submit answers\n  2. Cancel\n"),
    ]
    for cmd, screen in cases:
        classify(_pane(cmd), screen, llm)

    assert len(calls) == len(cases)
    assert all(system == expected_system for system, _ in calls)

    by_case = {i: payload for i, (_, payload) in enumerate(calls)}
    assert "report tool=antigravity" not in by_case[0]
    assert "AGENT COUNTS:" not in by_case[0]
    assert "report tool=antigravity" in by_case[2]
    assert "report tool=freehand" in by_case[3]
    assert "AGENT COUNTS:" in by_case[4]
    assert "Claude Code's review screen" in by_case[5]


def test_with_prior_omits_empty_identical_append_only_and_blank_only_frames():
    screen = "line 1\nline 2\nline 3"
    assert _with_prior(screen, []) == screen
    assert _with_prior(screen, [screen]) == screen
    assert _with_prior(screen, [screen, screen]) == screen
    grown = "line 1\nline 2\nline 3\nline 4"
    assert _with_prior(grown, ["line 1\nline 2", "line 1\nline 2\nline 3"]) == grown
    assert _with_prior("line 1\nline 2", ["line 1\n   \nline 2"]) == "line 1\nline 2"


def test_with_prior_emits_only_removed_or_replaced_lines_for_scrolling_screen():
    prev = "scrolled off 1\nkept a\nkept b\nstatus: running\nkept c"
    curr = "kept a\nkept b\nstatus: idle\nkept c\nnew footer"
    out = _with_prior(curr, [prev])
    assert out == (
        "[earlier frame -1 — lines no longer on screen]\n"
        "scrolled off 1\n"
        "status: running\n\n"
        "[current frame — report state for THIS one]\n"
        f"{curr}"
    )


def test_with_prior_multiple_frames_indexes_and_skips_redundant_frames():
    frame0 = "old header\nshared 1\nshared 2\nstep 1"
    frame1 = "shared 1\nshared 2\nstep 2"
    curr = "shared 1\nshared 2\nstep 3"
    out = _with_prior(curr, [frame0, frame1])
    assert out == (
        "[earlier frame -2 — lines no longer on screen]\n"
        "old header\n"
        "step 1\n\n"
        "[earlier frame -1 — lines no longer on screen]\n"
        "step 2\n\n"
        "[current frame — report state for THIS one]\n"
        f"{curr}"
    )

    out_skip = _with_prior(curr, [frame0, curr])
    assert out_skip == (
        "[earlier frame -2 — lines no longer on screen]\n"
        "old header\n"
        "step 1\n\n"
        "[current frame — report state for THIS one]\n"
        f"{curr}"
    )
