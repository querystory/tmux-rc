"""Behavioural checks for the shared cursor walk in web/cursor-pick.js.

The module is plain ESM with no DOM dependency — everything surface-specific arrives as
an `io` object — so node can import it directly and a fake picker can stand in for tmux.
Each scenario builds a FakePicker (a highlight index, an options list, an advertised
keymap) plus a script of what each send is allowed to do, runs the walk against it, and
asserts on the keys that actually went out and where the highlight ended up.

Sends are logged and answered synchronously; parsed_at ticks on every delivered send, so
the walk's wait-for-a-fresh-frame resolves on its first poll. A send scripted as
undelivered ticks NOTHING, which is the whole point of the delivery contract: the walk
must not compute its next step from a move that never happened.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

MODULE = (Path(__file__).resolve().parent.parent / "web" / "cursor-pick.js").as_uri()

FULL_KM = {"next": "Down", "prev": "Up", "select": "Enter", "search": True}
NO_SEARCH_KM = {"next": "Down", "prev": "Up", "select": "Enter"}
ROWS = ["alpha", "beta", "gamma", "delta"]

# (description, picker, target text, tapped index, expected {sent, selected, notes})
CASES = [
    (
        "walks down to the tapped row and commits with the advertised select key",
        {"options": ROWS, "selected": 0, "keymap": FULL_KM},
        "gamma", 2,
        {"sent": ["Down", "Down", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # Codex's trust dialog ignored its digit; a select /send reads back on the very
        # screen it went to was ignored too. Said once, with nothing typed after it.
        "a select that leaves the screen as it was says so instead of searching",
        {"options": ROWS, "selected": 0, "keymap": FULL_KM, "dead_select": True},
        "beta", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": 1},
    ),
    (
        # The same through the search fallback: its select read back unchanged is no commit.
        "a far row's select that leaves the filtered screen as it was says so",
        {"options": [f"r{i}" for i in range(20)], "selected": 0, "keymap": FULL_KM,
         "reads": True, "filters": True, "dead_select": True},
        "r13", 13,
        {"sent": ["r13", "Enter"], "selected": 0, "notes": 1},
    ),
    (
        "walks UP when the row is above the highlight",
        {"options": ROWS, "selected": 3, "keymap": FULL_KM},
        "beta", 1,
        {"sent": ["Up", "Up", "Enter"], "selected": 1, "notes": []},
    ),
    (
        "already on the row: commits without moving",
        {"options": ROWS, "selected": 1, "keymap": FULL_KM},
        "beta", 1,
        {"sent": ["Enter"], "selected": 1, "notes": []},
    ),
    (
        # The whole point of reading the footer: a widget that never said how to commit
        # gets told to the user rather than guessed at with a bare Enter.
        "no advertised select key and no search: says so instead of guessing Enter",
        {"options": ROWS, "selected": 2, "keymap": {"next": "Down", "prev": "Up"}},
        "gamma", 2,
        {"sent": [], "selected": 2, "notes": 1},
    ),
    (
        # A different ask with the same rows replaced the tapped one mid-walk: its Enter
        # would answer a question nobody tapped.
        "a replacement question with the same rows is never committed",
        {"options": ["No", "Yes"], "selected": 0, "keymap": NO_SEARCH_KM, "reask_after": 1},
        "Yes", 1,
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        # The tap beat the reparse of the last change: /send refuses the step unsent and asks
        # for a reparse, and the walk goes again from that frame instead of giving up.
        "a step refused as stale is planned again off the next frame",
        {"options": ROWS, "selected": 0, "keymap": NO_SEARCH_KM, "refuse_first": True},
        "beta", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # Live on /resume: the reparse after the Down dropped the group header the previous
        # one listed, so the moved highlight came back on the same index. A new row list is
        # a new reading, not a move that did nothing.
        "a move whose reparse renumbers the rows onto the old index still lands",
        {"options": ["qs", "alpha", "beta", "gamma"], "selected": 1, "keymap": NO_SEARCH_KM,
         "drop_header_after": 1},
        "beta", 2,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # A refusal sends nothing, so it is not charged to the move budget.
        "a stale refusal does not spend one of the budgeted moves",
        {"options": [f"r{i}" for i in range(40)], "selected": 0, "keymap": NO_SEARCH_KM,
         "reads": True, "refuse_first": True},
        "r30", 30,
        {"sent": ["Down"] * 30 + ["Enter"], "selected": 30, "notes": []},
    ),
    (
        # A far row's filter refused as stale: walk there from the reparsed frame instead.
        "a far row whose filter is refused is walked to instead",
        {"options": [f"r{i}" for i in range(20)], "selected": 0, "keymap": FULL_KM,
         "reads": True, "refuse_text": True},
        "r13", 13,
        {"sent": ["Down"] * 13 + ["Enter"], "selected": 13, "notes": []},
    ),
    (
        "quoted picker readback walks to the second of two equally titled rows",
        {"options": ["Sort garden seeds"] * 2, "selected": 0, "keymap": FULL_KM,
         "reads": True, "layout": "unchanged"},
        "Sort garden seeds", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        "quoted picker cancels if a redraw changes the layout during the move",
        {"options": ["Sort garden seeds"] * 2, "selected": 0, "keymap": FULL_KM,
         "reads": True, "layout": "unchanged", "new_layout": "changed"},
        "Sort garden seeds", 1,
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        "quoted picker refuses a stale retry whose identical labels moved to other lines",
        {"options": ["Sort garden seeds"] * 2, "selected": 0, "keymap": FULL_KM,
         "reads": True, "layout": "unchanged", "refuse_first": True, "origin_shift": 1},
        "Sort garden seeds", 1,
        {"sent": [], "selected": 0, "notes": 1},
    ),
    (
        "a unique far title is still searched for where another title repeats",
        {"options": ["Sort garden seeds"] * 2 + [f"r{i}" for i in range(2, 40)], "selected": 0,
         "keymap": FULL_KM, "reads": True, "filters": True, "layout": "unchanged"},
        "r35", 35,
        {"sent": ["r35", "Enter"], "selected": 0, "notes": []},
    ),
    (
        "quoted picker cancels if the move skips a row",
        {"options": ["Sort garden seeds"] * 3, "selected": 0, "keymap": FULL_KM,
         "reads": True, "layout": "unchanged", "stride": 2},
        "Sort garden seeds", 2,
        {"sent": ["Down"], "selected": 2, "notes": 1},
    ),
    (
        # A duplicated title can't be filtered for, however far: walk to the tapped index.
        # Its read-back can't say which "beta" it is, so the walk takes the parse there.
        "a far duplicate title is walked to by its index, not searched for",
        {"options": ["beta", "a", "b", "c", "d", "e", "beta"], "selected": 5,
         "keymap": FULL_KM},
        "beta", 0,
        {"sent": ["Up"] * 5 + ["Enter"], "selected": 0, "notes": []},
    ),
    (
        # The filter for "r1" lands on "r1  x", which a value column could make look like
        # "r1": named against the whole list it is ambiguous, so it is never committed.
        "a filter landing on a row that only looks like the target is not committed",
        {"options": [f"r{i}" for i in range(2, 9)] + ["r1  x", "r1"], "selected": 0,
         "keymap": FULL_KM, "reads": True, "filters_to": "r1  x"},
        "r1", 8,
        {"sent": ["r1"], "selected": 0, "notes": 1},
    ),
    (
        # Each key jumps two rows, so a Down from "Start" lands on "Fix  login bug": the
        # read-back names exactly that row, and is never taken for the "Fix" it starts with
        # (which would commit the wrong row). The walk never gets there, so it never commits.
        "a read-back exactly naming a row is never taken for its prefix",
        {"options": ["Start", "Fix", "Fix  login bug"], "selected": 0, "keymap": NO_SEARCH_KM,
         "reads": True, "stride": 2},
        "Fix", 1,
        {"sent": ["Down", "Up"] * 15, "selected": 0, "notes": 1},
    ),
    (
        # A row whose title carries a control character is never typed into the box.
        "a far row with a control character is not filtered for",
        {"options": [f"r{i}" for i in range(19)] + ["r\u001b"], "selected": 0,
         "keymap": FULL_KM, "reads": True},
        "r\u001b", 19,
        {"sent": ["Down"] * 19 + ["Enter"], "selected": 19, "notes": []},
    ),
    (
        # A misread keymap: Enter as `next` would commit the highlighted row, not move.
        "a direction bound to the select key is no direction",
        {"options": ROWS, "selected": 0, "keymap": {"next": "Enter", "select": "Enter"}},
        "beta", 1,
        {"sent": [], "selected": 0, "notes": 1},
    ),
    (
        "no advertised direction: says so instead of inventing an arrow",
        {"options": ROWS, "selected": 0, "keymap": {"select": "Enter"}},
        "gamma", 2,
        {"sent": [], "selected": 0, "notes": 1},
    ),
    (
        # A wrong anchor walks confidently to the wrong row, so an unknown one must not
        # walk at all.
        "unknown anchor falls back to the search box rather than walking blind",
        {"options": ROWS, "selected": None, "keymap": FULL_KM, "filters": True},
        "gamma", 2,
        {"sent": ["gamma", "Enter"], "selected": 0, "notes": []},
    ),
    (
        "unknown anchor with no search binding: nothing is sent at all",
        {"options": ROWS, "selected": None, "keymap": NO_SEARCH_KM},
        "gamma", 2,
        {"sent": [], "selected": None, "notes": 1},
    ),
    (
        # Regression, Copilot: the budget counts MOVES, and the check happens before each
        # move — a row exactly CURSOR_MAX_STEPS away used to be reached by the last move
        # and then reported as a failure, with the highlight sitting on it.
        "a row exactly CURSOR_MAX_STEPS away is still committed",
        {"options": [f"r{i}" for i in range(40)], "selected": 0, "keymap": NO_SEARCH_KM},
        "r30", 30,
        {"sent": ["Down"] * 30 + ["Enter"], "selected": 30, "notes": []},
    ),
    (
        # Regression, Copilot: the extra pass that lets a row CURSOR_MAX_STEPS away be
        # noticed must only look. Allowing it to move too made the real budget one more.
        "a row beyond the step budget gives up without spending one more move",
        {"options": [f"r{i}" for i in range(40)], "selected": 0, "keymap": NO_SEARCH_KM},
        "r31", 31,
        {"sent": ["Down"] * 30, "selected": 30, "notes": 1},
    ),
    (
        # Each key is read back by /send, so a long walk never waits on the model's parse
        # (parsed_at never moves here): eighteen rows down is eighteen quick round trips.
        "a long walk completes off /send's read-backs without any parse",
        {"options": [f"r{i}" for i in range(20)], "selected": 0, "keymap": NO_SEARCH_KM,
         "reads": True},
        "r18", 18,
        {"sent": ["Down"] * 18 + ["Enter"], "selected": 18, "notes": []},
    ),
    (
        # A stepper row reads back drawn with its ‹ › arrows, which the option leaves out:
        # it still names the row, so the walk commits off /send with no parse at all. The
        # widget also ignores an Enter within 250ms of a move (its misfire guard): a walk
        # that commits without letting the arrow age gets a dead select and a notice.
        "a stepper row's read-back names its arrow-less option",
        {"options": ["Keep (2m)", "Wait 30s"], "drawn": ["Keep (2m)", "Wait ‹ 30s ›"],
         "selected": 0, "keymap": NO_SEARCH_KM, "reads": True, "guard_ms": 250},
        "Wait 30s", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # The stepper row's arrow-less option is an exact match, so the "Wait" it starts
        # with is never taken for it: the walk commits the stepper row, not "Wait".
        "a stepper row's read-back is its exact option, not a shorter one it starts with",
        {"options": ["Start", "Wait", "Wait 30s"], "drawn": ["Start", "Wait", "Wait ‹ 30s ›"],
         "selected": 0, "keymap": NO_SEARCH_KM, "reads": True, "stride": 2},
        "Wait 30s", 2,
        {"sent": ["Down", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # Beside a value column the stepper row reads as "Wait" and as "Wait 30s" alike, so
        # it names neither: a walk from "End" toward "Wait" stops there, never pressing Enter.
        "a read-back two options could be names neither",
        {"options": ["Wait", "Wait 30s", "End"],
         "drawn": ["Wait", "Wait ‹ 30s ›  timeout", "End"],
         "selected": 2, "keymap": NO_SEARCH_KM, "reads": True},
        "Wait", 0,
        {"sent": ["Up"], "selected": 1, "notes": 1},
    ),
    (
        # A row drawn with its description after a " · " (cut to a bare "·" where a narrow
        # pane wraps the rest) still names its option, so the walk commits off /send.
        "a row's read-back names its option ahead of a description",
        {"options": ["Pro plan", "Team plan"], "drawn": ["Pro plan ·", "Team plan · Shared"],
         "selected": 0, "keymap": NO_SEARCH_KM, "reads": True},
        "Team plan", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # A malformed (null) option the model sent beside the rows is skipped, not read.
        "a null option is passed over when naming a read-back",
        {"options": ["Start", "Team plan", None], "selected": 0, "keymap": NO_SEARCH_KM,
         "reads": True},
        "Team plan", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # The same rows with each description joined into its option: a row cut where it
        # wraps still names the option it starts.
        "a wrapped row's read-back names the described option it starts",
        {"options": ["Pro plan · Billed monthly", "Team plan · Shared"],
         "drawn": ["Pro plan ·", "Team plan ·"],
         "selected": 1, "keymap": NO_SEARCH_KM, "reads": True},
        "Pro plan · Billed monthly", 0,
        {"sent": ["Up", "Enter"], "selected": 0, "notes": []},
    ),
    (
        # Without a separator drawn on the row, a longer label is never inferred from it:
        # a read-back "Yes" is not "Yes please", so the walk stops instead of pressing Enter.
        "a read-back is never taken for a longer label it starts",
        {"options": ["Start", "Yes please", "Other"], "drawn": ["Start", "Yes please", "Yes"],
         "selected": 0, "keymap": NO_SEARCH_KM, "reads": True, "stride": 2},
        "Yes please", 1,
        {"sent": ["Down"], "selected": 2, "notes": 1},
    ),
    (
        # Each key jumps two rows, so a Down lands on a row reading back "Yes 𐐀𐐁": more
        # words of a longer label (astral letters included), never the "Yes" it starts with,
        # so the walk stops there rather than press Enter on it.
        "a read-back with more words after an option is not that option",
        {"options": ["Start", "Yes", "Other"],
         "drawn": ["Start", "Yes", "Yes \U00010400\U00010401"], "selected": 0,
         "keymap": NO_SEARCH_KM, "reads": True, "stride": 2},
        "Yes", 1,
        {"sent": ["Down"], "selected": 2, "notes": 1},
    ),
    (
        # Far, with a search box: filter for the row and commit it off the box's read-back.
        "a far row is filtered for and committed off the read-back",
        {"options": [f"r{i}" for i in range(20)], "selected": 0, "keymap": FULL_KM,
         "filters": True, "reads": True},
        "r13", 13,
        {"sent": ["r13", "Enter"], "selected": 0, "notes": []},
    ),
    (
        # Regression, Copilot: indexOf resolves both duplicates to the first one, so
        # tapping the SECOND "beta" used to select the first.
        "a duplicate row label follows the tapped index, not the first match",
        {"options": ["beta", "alpha", "beta"], "selected": 0, "keymap": FULL_KM},
        "beta", 2,
        {"sent": ["Down", "Down", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # Regression, Copilot: send() used to swallow POST failures, so the walk carried
        # on believing it had moved. `tick_on_fail` is what makes that visible — an
        # ordinary watcher tick lands a fresh frame while the key is still undelivered, so
        # waiting for a new parse is NOT on its own evidence that anything moved. Without
        # the delivery check the walk reads that frame, counts the move it never made, and
        # commits a row further down.
        "an undelivered move aborts the walk instead of counting as a step",
        {"options": ROWS, "selected": 0, "keymap": NO_SEARCH_KM,
         "fail_send": 2, "tick_on_fail": True},
        "delta", 3,
        {"sent": ["Down", "Down"], "selected": 1, "notes": 1},
    ),
    (
        # The fallback needs BOTH bindings: typing filters the list but does not commit
        # it, so a search box with no advertised select key is still a dead end — and
        # typing into it first would leave the picker filtered and the user staring at it.
        "search advertised but no select key: the fallback is not attempted",
        {"options": ROWS, "selected": None, "keymap": {"next": "Down", "prev": "Up",
                                                       "search": True}},
        "gamma", 2,
        {"sent": [], "selected": None, "notes": 1},
    ),
    (
        # The pane can move on to an entirely different prompt between two frames. Once
        # it is no longer a cursor list, the remaining moves would be typed into whatever
        # replaced it.
        "a picker that turns into an ordinary question mid-walk stops the walk",
        {"options": ROWS, "selected": 0, "keymap": NO_SEARCH_KM, "morph_after": 1},
        "delta", 3,
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        # A cursor question with no options at all is malformed; reading an index out of
        # it is how a guard-less walk throws inside a click handler and does nothing.
        "a cursor question carrying no options is refused, not indexed into",
        {"options": ROWS, "selected": 0, "keymap": NO_SEARCH_KM, "no_options": True},
        "delta", 3,
        {"sent": [], "selected": 0, "notes": 1},
    ),
    (
        "the picker closing mid-walk stops the walk",
        {"options": ROWS, "selected": 0, "keymap": NO_SEARCH_KM, "close_after": 1},
        "delta", 3,
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        # The fallback types the row into the search box WITHOUT Enter and then commits
        # with the advertised key. Appending a literal Enter — what `answer()` does — is
        # the unadvertised guess this module exists to stop.
        "a widget with search+select but no arrows filters instead of walking",
        {"options": ROWS, "selected": 0, "keymap": {"select": "Enter", "search": True},
         "filters": True},
        "gamma", 2,
        {"sent": ["gamma", "Enter"], "selected": 0, "notes": []},
    ),
    (
        # Regression, Copilot, and the sharpest of them: keymap is model output read off
        # TERMINAL CONTENT, and a key name reaches send-keys with literal:false. "C-b"
        # would arm tmux's prefix and turn the walk's next arrow into a tmux command. Only
        # the names the parser prompt actually translates into are ever sent.
        "a control-key binding is not a binding",
        {"options": ROWS, "selected": 0,
         "keymap": {"next": "Down", "prev": "Up", "select": "C-b"}},
        "gamma", 2,
        {"sent": ["Down", "Down"], "selected": 2, "notes": 1},
    ),
    (
        "an unknown key name is not a binding either",
        {"options": ROWS, "selected": 0, "keymap": {"next": "j", "prev": "k"}},
        "gamma", 2,
        {"sent": [], "selected": 0, "notes": 1},
    ),
    (
        # Regression, Copilot: bindings were captured from the first parse and reused for
        # every later move, so a list that changed what it advertises went on receiving the
        # old keys. Re-read each pass — press what the widget says NOW.
        "a keymap that changes mid-walk is honoured on the next pass",
        {"options": ROWS, "selected": 0, "keymap": FULL_KM,
         "keymap_after": {"next": "Down", "prev": "Up", "select": "Tab", "search": True}},
        "gamma", 2,
        {"sent": ["Down", "Down", "Tab"], "selected": 2, "notes": []},
    ),
    (
        # Regression, Copilot: parsed_at is read BEFORE the POST, so an ordinary watcher
        # tick can land a parse before the key is even accepted. `stale_frames` models
        # exactly that — the frame count advances at once, the highlight only later. A walk
        # that took "newer" as proof would compute its next step from the old anchor and
        # overshoot the row.
        "a frame that predates the keystroke does not count as the move landing",
        {"options": ROWS, "selected": 0, "keymap": FULL_KM, "stale_frames": 3},
        "gamma", 2,
        {"sent": ["Down", "Down", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # Regression, Copilot: a long picker scrolls its window as the highlight leaves the
        # edge, so index 2 can become a DIFFERENT session wearing the same title. Same text
        # at the same index is not proof; an unchanged list is.
        "a scrolled list gives up the tapped index even with matching text there",
        {"options": ["beta", "alpha", "beta"], "selected": 0, "keymap": NO_SEARCH_KM,
         "scroll_after": 1},
        "beta", 2,
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        # Regression, Copilot: `search` is declared boolean but arrives unvalidated, and
        # the string "false" is truthy. Typing into a list that does not filter is exactly
        # the stray-keystroke failure this module exists to prevent, so it fails closed.
        "a non-boolean search flag does not unlock the search fallback",
        {"options": ROWS, "selected": None,
         "keymap": {"next": "Down", "prev": "Up", "select": "Enter", "search": "false"}},
        "gamma", 2,
        {"sent": [], "selected": None, "notes": 1},
    ),
    (
        # Regression, Copilot: after a filter renumbers the list the tapped index is
        # spent, and two rows sharing a title cannot be told apart by text. Refusing is
        # the only honest answer — resuming the wrong session confidently is the failure.
        "an ambiguous duplicate after a renumber refuses rather than guessing",
        {"options": ["beta", "alpha", "beta"], "selected": 0, "keymap": FULL_KM,
         "renumber_after": 1},
        "beta", 2,
        # Not even the search text: filtering can only remove rows, so a title matching
        # twice here would still match twice filtered.
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        # Regression, Copilot: walk() can spend seconds waiting, and the pane can move on
        # to a different prompt in that time. Typing the old row's text and the old
        # picker's select key into whatever replaced it is worse than doing nothing.
        "a different question appearing before the fallback blocks the fallback",
        {"options": ROWS, "selected": 0, "keymap": FULL_KM, "morph_after": 1},
        "delta", 3,
        {"sent": ["Down"], "selected": 1, "notes": 1},
    ),
    (
        # Regression, Copilot: `selected` is model JSON, so "a number" is not enough —
        # an index off the end of the list would have the walk step a wrong distance in a
        # confident direction. Out of range is the unknown-anchor case.
        "an anchor past the end of the list is treated as no anchor",
        {"options": ROWS, "selected": 9, "keymap": NO_SEARCH_KM},
        "gamma", 2,
        {"sent": [], "selected": 9, "notes": 1},
    ),
    (
        "a fractional anchor is treated as no anchor",
        {"options": ROWS, "selected": 1.5, "keymap": NO_SEARCH_KM},
        "gamma", 2,
        {"sent": [], "selected": 1.5, "notes": 1},
    ),
    (
        # Regression, Copilot: classify() pipes model JSON through unvalidated, so a
        # keymap can arrive as a string. Nothing is advertised then, which is a fine
        # answer — but it must not throw inside a click handler.
        "a malformed keymap advertises nothing instead of throwing",
        {"options": ROWS, "selected": 0, "keymap": "Up/Down"},
        "gamma", 2,
        {"sent": [], "selected": 0, "notes": 1},
    ),
]


def render_script() -> str:
    return f"""
import assert from "node:assert/strict";
import {{ pickCursorRow, STALE }} from {json.dumps(MODULE)};

// A picker that answers exactly like the daemon does: parsed_at only advances on a
// DELIVERED send, and Up/Down move the highlight the way the real widget would.
function fake(spec) {{
  const p = {{
    options: spec.options.slice(), selected: spec.selected, keymap: spec.keymap,
    parsed_at: 1, sent: [], notes: [], open: true, sends: 0, style: "cursor",
  }};
  const deliver = (what) => {{
    p.sent.push(what);
    p.sends += 1;
    if (spec.fail_send === p.sends) {{
      // An unrelated watcher tick can still land a frame while the key never went out.
      if (spec.tick_on_fail) p.parsed_at += 1;
      return false;
    }}
    if (!spec.reads) p.parsed_at += 1; // with reads, /send's read-back is the only news
    if (spec.close_after === p.sends) p.open = false;
    if (spec.morph_after === p.sends) p.style = "text";
    // A filter that renumbers the list without resolving the ambiguity: both rows sharing
    // the title survive, so the tapped index no longer names either of them.
    if (spec.renumber_after === p.sends) p.options = ["beta", "beta"];
    // A scroll: the window onto the list moves, so the rows renumber while a row with the
    // tapped text still happens to sit at the tapped index — a DIFFERENT session, though.
    if (spec.scroll_after === p.sends) p.options = ["beta", "gamma", "beta"];
    if (spec.drop_header_after === p.sends) {{ p.options = p.options.slice(1); p.selected -= 1; }}
    // The same list, now advertising a different commit key.
    if (spec.keymap_after && p.sends === 1) p.keymap = spec.keymap_after;
    return true;
  }};
  p.io = {{
    question: () => {{
      if (p.lag && --p.lag.left <= 0) {{ p.selected += p.lag.step; p.lag = null; }}
      return p.open
      ? {{
        answer_style: p.style, selected: p.selected, keymap: p.keymap,
        picker: spec.dead_select && "same",
        picker_layout: spec.layout,
        picker_line: 6 + p.selected + (p.refused ? spec.origin_shift ?? 0 : 0),
        prompt: spec.reask_after !== undefined && p.sends >= spec.reask_after ? "B?" : "A?",
        options: spec.no_options ? undefined : p.options,
      }}
      : null;
    }},
    parsedAt: () => p.parsed_at,
    sendKey: async (k, q) => {{
      if (spec.refuse_first && !p.refused) {{ p.refused = true; p.parsed_at += 1; return STALE; }}
      const moved = deliver(k);
      if (!moved) return false;
      const km = typeof p.keymap === "object" ? p.keymap : {{}};
      const step = k === km.next ? 1 : k === km.prev ? -1 : 0;
      // With `stale_frames`, deliver() has already advanced parsed_at (a watcher tick that
      // beat our key to the server) but the highlight does not follow until that many
      // frames have been read — so "newer" is true well before the move has happened.
      if (step && p.selected !== null) {{
        if (spec.stale_frames) p.lag = {{ step, left: spec.stale_frames }};
        else p.selected += step * (spec.stride || 1);
        p.moved_at = Date.now();
      }}
      // A committed picker goes away, which is what lets the post-commit hold end. The
      // exception models the real lag the hold exists for: the pane is still publishing
      // the old frame for a beat after Enter lands.
      // A select the widget ignores: the picker reads back exactly as it was sent to.
      // So is one inside the widget's misfire guard, too soon after the last move.
      const early = Date.now() - p.moved_at < spec.guard_ms;
      if (k === km.select && (spec.dead_select || early)) return {{ picker: q.picker, row: "" }};
      if (k === km.select && !spec.hold_open) p.open = false;
      const row = (spec.drawn || p.options)[p.selected]; // as drawn: a stepper's ‹ › too
      return spec.reads ? {{
        picker: `f${{p.sends}}`, row, layout: spec.new_layout ?? spec.layout, line: 6 + p.selected,
      }} : true;
    }},
    sendText: async (t) => {{
      if (spec.refuse_text && !p.refused) {{ p.refused = true; p.parsed_at += 1; return STALE; }}
      const ok = deliver(t);
      // "filters" models a widget that narrows to the typed row and lands the highlight
      // on it; without it the typed text merely re-reads the same list.
      if (ok && spec.filters) {{ p.options = [t]; p.selected = 0; }}
      if (ok && spec.filters_to) {{ p.options = [spec.filters_to, t]; p.selected = 0; }}
      return ok && spec.reads ? {{ picker: `f${{p.sends}}`, row: p.options[p.selected] }} : ok;
    }},
    note: (m) => p.notes.push(m),
  }};
  return p;
}}

const failures = [];
async function check(description, spec, target, index, want) {{
  try {{
    const p = fake(spec);
    await pickCursorRow(p.io, target, index);
    assert.deepEqual(p.sent, want.sent, "keys sent");
    if (!spec.filters) assert.deepEqual(p.selected, want.selected, "final highlight");
    assert.deepEqual(p.notes.length, Array.isArray(want.notes) ? 0 : want.notes, "notices");
  }} catch (err) {{ failures.push(`${{description}}: ${{err.message}}`); }}
}}

for (const [description, spec, target, index, want] of {json.dumps(CASES)}) {{
  await check(description, spec, target, index, want);
}}
const ROWS_JS = {json.dumps(ROWS)}, FULL_KM_JS = {json.dumps(FULL_KM)};

// Regression, Copilot: a walk releases each surface's send guard while it waits for the
// next frame, and a second tap in that gap used to start a rival walk whose moves
// interleaved with the first's — the committing Enter then landing on whatever row the
// mix reached. Both walks are started without awaiting the first, which is exactly what
// two taps do.
await (async () => {{
  const p = fake({{ options: ROWS_JS, selected: 0, keymap: FULL_KM_JS }});
  const [first, second] = await Promise.all([
    pickCursorRow(p.io, "gamma", 2),
    pickCursorRow(p.io, "alpha", 0),
  ]);
  try {{
    assert.deepEqual([first, second], [true, false], "only the first walk runs");
    assert.deepEqual(p.sent, ["Down", "Down", "Enter"], "no interleaved moves");
    assert.deepEqual(p.notes.length, 1, "the refused tap says so");
  }} catch (err) {{ failures.push(`concurrent taps: ${{err.message}}`); }}
}})();

// Regression, Copilot: the commit does not end the exposure. /m clears `sending` and sets
// no pendingAnswer, so the stale question is still rendered with live buttons until the
// reparse lands — and a tap in THAT window walks a list that is no longer on screen.
await (async () => {{
  const p = fake({{ options: ROWS_JS, selected: 0, keymap: FULL_KM_JS, hold_open: true }});
  const first = pickCursorRow(p.io, "gamma", 2);
  // Long enough for the first walk to finish committing (three sends, ~120ms apart) and
  // be sitting in its post-commit hold with the picker still on screen.
  await new Promise((resolve) => setTimeout(resolve, 1000));
  const second = await pickCursorRow(p.io, "alpha", 0);
  p.open = false; // the reparse finally lands and the picker goes away
  try {{
    assert.deepEqual([await first, second], [true, false], "the commit keeps the lock");
    assert.deepEqual(p.sent, ["Down", "Down", "Enter"], "nothing sent after the commit");
  }} catch (err) {{ failures.push(`lock held until the picker clears: ${{err.message}}`); }}
}})();

// The lock must be RELEASED on every exit, or one dead end disables picking for the life
// of the page.
await (async () => {{
  const p = fake({{ options: ROWS_JS, selected: 0, keymap: {{}} }});
  await pickCursorRow(p.io, "gamma", 2);           // refused: nothing advertised
  await pickCursorRow(p.io, "gamma", 2);           // must be allowed to try again
  try {{ assert.deepEqual(p.notes.length, 2, "both taps answered"); }}
  catch (err) {{ failures.push(`lock released on every exit: ${{err.message}}`); }}
}})();

if (failures.length) {{
  console.error(failures.join("\\n\\n"));
  process.exit(1);
}}
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_cursor_pick_behaviour(tmp_path):
    script = tmp_path / "cursor_pick_test.mjs"
    script.write_text(render_script())
    res = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=120, check=False,
    )
    assert res.returncode == 0, res.stderr
