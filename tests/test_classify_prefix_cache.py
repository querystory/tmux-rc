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


def test_codex_notes_come_before_the_screen_in_a_labelled_block():
    calls = []
    classify(_pane("codex"), "› ", lambda system, payload: calls.append(payload) or {})
    notes, screen = calls[0].split("]\n\n› ")[0], calls[0].rsplit("\n\n", 1)[-1]
    assert "[notes on reading this pane, not on its screen:" in notes
    assert "Reviewing approval request" in notes
    assert screen == "› "


def test_with_prior_sends_the_newest_earlier_frame_whole_unless_unchanged():
    screen = "line 1\nline 2\nline 3"
    assert _with_prior(screen, []) == screen
    assert _with_prior(screen, [screen]) == screen
    assert _with_prior(screen, [screen, screen]) == screen
    # Scrolled back: the newest frame still vouches for what was live, line for line.
    live = "\x1e[visible screen]\x1f\n● Working (3s)\n❯ "
    back = "● Working (3s)\n\x1e[visible screen]\x1f\nolder text"
    assert _with_prior(back, [live]) == (
        f"[earlier frame -1]\n{live}\n\n[current frame — report state for THIS one]\n{back}"
    )


def test_with_prior_keeps_only_lines_an_older_frame_lost():
    frame0 = "old header\n" + "same row\n" * 250 + "step 1"
    frame1 = "same row\n" * 250 + "step 2"
    curr = "same row\n" * 250 + "step 3"
    assert _with_prior(curr, [frame0, frame1]) == (
        "[earlier frame -2 — lines no longer on screen]\nold header\nstep 1\n\n"
        f"[earlier frame -1]\n{frame1}\n\n"
        f"[current frame — report state for THIS one]\n{curr}"
    )
    assert _with_prior(curr, [frame0, curr]) == (
        "[earlier frame -2 — lines no longer on screen]\nold header\nstep 1\n\n"
        f"[current frame — report state for THIS one]\n{curr}"
    )
