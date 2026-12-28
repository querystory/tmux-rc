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
from pathlib import Path

from tests.helpers import node

MODULE = (Path(__file__).resolve().parent.parent / "web" / "cursor-pick.js").as_uri()

FULL_KM = {"next": "Down", "prev": "Up", "select": "Enter", "search": True}
NO_SEARCH_KM = {"next": "Down", "prev": "Up", "select": "Enter"}
ROWS = ["alpha", "beta", "gamma", "delta"]
SIX = ["one", "two", "three", "four", "five", "six"]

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
        "a read-back walk reaches the second of two equally titled rows",
        {"options": ["Sort garden seeds"] * 2, "selected": 0, "keymap": FULL_KM,
         "reads": True},
        "Sort garden seeds", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        "a unique far title is still searched for where another title repeats",
        {"options": ["Sort garden seeds"] * 2 + [f"r{i}" for i in range(2, 40)], "selected": 0,
         "keymap": FULL_KM, "reads": True, "filters": True},
        "r35", 35,
        {"sent": ["r35", "Enter"], "selected": 0, "notes": []},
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
        # Each key jumps two rows, so a Down from "Start" lands on "Fix  login bug", not the
        # "Fix" the read-back's count reckons: the model's parse of that screen says so
        # before any Enter, and the walk never gets there, so it never commits.
        "a row reckoned from read-backs is confirmed by the parse before it commits",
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
        # Each key is read back by /send, so a long walk waits on the model's parse only
        # once, to confirm the row it arrived at: eighteen quick round trips, one parse.
        "a long walk completes off /send's read-backs and one parse",
        {"options": [f"r{i}" for i in range(20)], "selected": 0, "keymap": NO_SEARCH_KM,
         "reads": True},
        "r18", 18,
        {"sent": ["Down"] * 18 + ["Enter"], "selected": 18, "notes": []},
    ),
    (
        # The widget ignores an Enter within 250ms of a move (its misfire guard): a walk
        # that commits without letting the arrow age gets a dead select and a notice.
        "the select after a read-back move waits out the misfire guard",
        {"options": ["Keep (2m)", "Wait 30s"],
         "selected": 0, "keymap": NO_SEARCH_KM, "reads": True, "guard_ms": 250},
        "Wait 30s", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # A move /send reads back on the very screen it went to moved nothing: stop there.
        "a move that leaves the screen as it was stops the walk",
        {"options": ROWS, "selected": 0, "keymap": NO_SEARCH_KM, "reads": True, "frozen": True},
        "gamma", 2,
        {"sent": ["Down"], "selected": 0, "notes": 1},
    ),
    (
        # A malformed (null) option the model sent beside the rows does not stop the walk.
        "a null option is passed over in a read-back walk",
        {"options": ["Start", "Team plan", None], "selected": 0, "keymap": NO_SEARCH_KM,
         "reads": True},
        "Team plan", 1,
        {"sent": ["Down", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # Far, with a search box: filter for the row and commit it once the parse shows it.
        "a far row is filtered for and committed",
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
        # A Codex picker numbers its rows: a digit moves the highlight there and Enter
        # commits. The model read the "(current)" row as the highlight; the digit needs no
        # anchor, so the tapped row is the one committed.
        "a numbered picker commits the tapped row by its digit, whatever `selected` says",
        {"options": SIX, "selected": 3, "misread": 2, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True},
        "two", 1,
        {"sent": ["2", "Enter"], "selected": 1, "notes": []},
    ),
    (
        # classify read the marker onto the tapped row: Enter alone commits it.
        "the row the marker is on already is committed with Enter alone",
        {"options": SIX, "selected": 3, "numbered": True, "keymap": NO_SEARCH_KM, "reads": True},
        "four", 3,
        {"sent": ["Enter"], "selected": 3, "notes": []},
    ),
    (
        "a one-row numbered picker commits its row",
        {"options": ["only"], "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True},
        "only", 0,
        {"sent": ["Enter"], "selected": 0, "notes": []},
    ),
    (
        # A list that ignores digits: the marker stays put, so no Enter goes to that
        # screen, and the arrows take over from it.
        "a dropped digit hands the row to the arrow walk",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "dead_digits": True},
        "three", 2,
        {"sent": ["3", "Down", "Down", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # The refusal's reparse lists the rows in a new order: the digit is the tapped
        # row's on that list, not its old index's.
        "a refused digit finds the tapped row again in the reordered list",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "refuse_text": True, "reorder_on_refuse": True},
        "two", 1,
        {"sent": ["5", "Enter"], "selected": 4, "notes": []},
    ),
    (
        # Two "blue" rows, one still at the tapped index once the others reorder: which
        # one was tapped cannot be told, so nothing is sent.
        "a refused digit stops when a twin of its row keeps the tapped index",
        {"options": ["blue", "red", "blue", "green"], "selected": 1, "numbered": True,
         "keymap": NO_SEARCH_KM, "reads": True, "refuse_text": True,
         "reorder_on_refuse": ["blue", "green", "red", "blue"]},
        "blue", 0,
        {"sent": [], "selected": 1, "notes": 1},
    ),
    (
        # Enter refused (the screen moved on): sent again once the reparse confirms the row.
        "a refused Enter is retried, never reported as sent",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "refuse_first": True},
        "three", 2,
        {"sent": ["3", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # Row 10 has no digit: the arrows walk from the marker's row, not the misread.
        "past row 9 the arrow walk anchors on the marker's row",
        {"options": [*SIX, "seven", "eight", "nine", "ten"], "selected": 0, "misread": None,
         "numbered": True, "keymap": NO_SEARCH_KM, "reads": True},
        "ten", 9,
        {"sent": [*["Down"] * 9, "Enter"], "selected": 9, "notes": []},
    ),
    (
        # The refusal's reparse puts the two "blue" rows where neither is the tapped one.
        "a refused digit stops once its row's text names two rows",
        {"options": ["red", "blue", "green", "blue"], "selected": 0, "numbered": True,
         "keymap": NO_SEARCH_KM, "reads": True, "refuse_text": True, "reorder_on_refuse": True},
        "blue", 1,
        {"sent": [], "selected": 0, "notes": 1},
    ),
    (
        # Codex's /model picker commits on the digit itself: the picker goes, nothing follows.
        "a digit that commits its row sends nothing after it",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "close_after": 1},
        "two", 1,
        {"sent": ["2"], "selected": 1, "notes": []},
    ),
    (
        # The digit redraws the list with the marker on another row: no Enter goes to it,
        # and the arrows bring the marker back to the tapped row first.
        "a digit that lands the marker elsewhere is corrected by the arrows",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "stray_digit": 1},
        "two", 1,
        {"sent": ["2", "Up", "Enter"], "selected": 1, "notes": []},
    ),
    (
        "a numbered picker with no select key sends nothing",
        {"options": SIX, "selected": 1, "numbered": True, "keymap": {"next": "Down"},
         "reads": True},
        "two", 1,
        {"sent": [], "selected": 1, "notes": 1},
    ),
    (
        # Typing filters this list, so a digit would too: the arrows walk it as before.
        "a numbered picker that filters by typing is walked with arrows",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": FULL_KM, "reads": True},
        "three", 2,
        {"sent": ["Down", "Down", "Enter"], "selected": 2, "notes": []},
    ),
    (
        # The digit committed and the next dialog, under the same heading, holds the row too.
        # (Unnumbered, so neither a digit nor the arrows may answer it.)
        "no key goes to the dialog a digit opened",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "next_dialog": ["two", "zwei"]},
        "two", 1,
        {"sent": ["2"], "selected": 0, "notes": 1},
    ),
    (
        # The card is cleared at once, before any newer parse: the digit took the row.
        "a digit whose card clears without a parse committed",
        {"options": SIX, "selected": 0, "numbered": True, "keymap": NO_SEARCH_KM,
         "reads": True, "close_quietly": True},
        "two", 1,
        {"sent": ["2"], "selected": 1, "notes": []},
    ),
    (
        # Unnumbered: a misread first frame sends one wrong move, and the next parse's
        # reading re-anchors the walk, which comes back to the row.
        "a misread anchor is corrected by the next frame's reading",
        {"options": SIX, "selected": 3, "misread": 2, "misread_frames": 1,
         "keymap": NO_SEARCH_KM, "reads": True},
        "four", 3,
        {"sent": ["Down", "Up", "Enter"], "selected": 3, "notes": []},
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

// A virtual clock: the walk's waits (polls, settles, 15s deadlines) take no real time. The
// earliest timer fires once every promise has settled, as on an idle event loop.
let now = Date.now(), seq = 0, armed = false;
const timers = [];
Date.now = () => now;
const arm = () => {{ if (!armed && timers.length) {{ armed = true; setImmediate(fire); }} }};
function fire() {{
  armed = false;
  timers.sort((a, b) => a.at - b.at || a.seq - b.seq);
  const t = timers.shift();
  now = Math.max(now, t.at);
  t.fn();
  arm();
}}
globalThis.setTimeout = (fn, ms = 0) => {{
  timers.push({{ at: now + ms, fn, seq: seq++ }});
  arm();
}};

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
    p.parsed_at += 1; // the daemon reparses after every delivered send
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
  const digest = () => `${{p.selected}}|${{p.options}}`; // the screen, as /send hashes it
  p.io = {{
    question: () => {{
      if (p.lag && --p.lag.left <= 0) {{ p.selected += p.lag.step; p.lag = null; }}
      return p.open
      ? {{
        answer_style: p.style, keymap: p.keymap, numbered: spec.numbered && !p.plain,
        // classify reads it off the marker row
        pointed: spec.numbered && !p.plain ? p.selected : undefined,
        // The model's reading: `misread` until `misread_frames` sends have gone, if set.
        selected: "misread" in spec && !(p.sends >= spec.misread_frames)
          ? spec.misread : p.selected,
        picker: spec.dead_select ? "same" : digest(),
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
        else p.selected += spec.frozen ? 0 : step * (spec.stride || 1);
        p.moved_at = Date.now();
      }}
      // A committed picker goes away, which is what lets the post-commit hold end. The
      // exception models the real lag the hold exists for: the pane is still publishing
      // the old frame for a beat after Enter lands.
      // A select the widget ignores: the picker reads back exactly as it was sent to.
      // So is one inside the widget's misfire guard, too soon after the last move.
      const early = Date.now() - p.moved_at < spec.guard_ms;
      if (k === km.select && (spec.dead_select || early)) return {{ picker: q.picker }};
      if (k === km.select && !spec.hold_open) p.open = false;
      return spec.reads ? {{ picker: k === km.select ? null : digest() }} : true;
    }},
    sendText: async (t) => {{
      if (spec.refuse_text && !p.refused) {{
        p.refused = true; p.parsed_at += 1;
        // A new array, as each parse brings: the old frame's rows stay as they were.
        if (spec.reorder_on_refuse) {{
          p.options = spec.reorder_on_refuse === true ? [...p.options].reverse()
            : spec.reorder_on_refuse.slice();
        }}
        return STALE;
      }}
      const ok = deliver(t);
      // A numbered picker: the row's digit moves the highlight onto it (`stray_digit`
      // rows past it: a redraw that is not the digit's work).
      const lands = Number(t) - 1 + (spec.stray_digit || 0);
      if (ok && spec.numbered && !spec.dead_digits) p.selected = lands;
      if (ok && spec.next_dialog) {{
        p.options = spec.next_dialog; p.selected = 0; p.plain = true; // unnumbered
      }}
      if (ok && spec.close_quietly) {{ p.open = false; p.parsed_at -= 1; }}
      // "filters" models a widget that narrows to the typed row and lands the highlight
      // on it; without it the typed text merely re-reads the same list.
      if (ok && spec.filters) {{ p.options = [t]; p.selected = 0; }}
      return ok && spec.reads ? {{ picker: p.open ? digest() : null }} : ok;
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


def test_cursor_pick_behaviour(tmp_path):
    script = tmp_path / "cursor_pick_test.mjs"
    script.write_text(render_script())
    node(script, timeout=120)
