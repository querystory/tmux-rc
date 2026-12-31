"""What gets a copy button, and exactly what it copies: one table over the shapes agents
write. Each case is an invented reply, drawn on a phone's and a desktop's width as Claude
Code draws Markdown (_draw), with what the model picked off that screen."""

import re
import textwrap

import pytest

from openbus.classify import VISIBLE_SCREEN, classify
from openbus.tmux import Pane

RULE = "─" * 40
PANE = Pane(id="%0", session="garden", window_index="0", window_name="main", pane_index="0",
            current_command="claude", title="")


def _draw(reply: str, width: int, rows: int) -> str:
    """The reply on Claude Code's screen: headings, bold and code marks gone, a bar down
    each row of a quote, long lines broken (a long word too), all but the last `rows`
    scrolled off. A link stays "[label](url)", as a capture spells a terminal hyperlink."""
    out, fenced = [], False
    for line in reply.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        bar = line.lstrip().startswith(">") and not fenced
        text = line.lstrip()[1:].strip() if bar else line
        if not fenced:
            text = re.sub(r"^#+ ", "", text).replace("**", "").replace("`", "")
        gap = " " * (len(text) - len(text.lstrip())) + ("" if fenced else "  ")
        wrapped = textwrap.wrap(text, width, subsequent_indent=gap if not bar else "",
                                break_on_hyphens=False) or [""]
        out += [f"⟪dim⟫▎ ⟪/dim⟫{row}" if bar else row for row in wrapped]
    above, shown = out[:-rows], out[-rows:]
    return "\n".join([*above, VISIBLE_SCREEN, *(f"  {row}" for row in shown), "",
                      "✻ Baked for 16s", RULE, "❯ ", RULE, "  ⏵⏵ auto mode on"])


def _copies(reply, picks=(), *, width=110, rows=60, screen=None, earlier=(), **read):
    read = {"tool": "claude", "activity": "idle",
            "copyables": [{"label": "Picked", "text": p} for p in picks], **read}
    card = classify(PANE, screen or _draw(reply, width, rows), lambda _s, _t, **_k: dict(read),
                    reply=reply, earlier=earlier)
    return [(c["label"], c["text"]) for c in card.get("copyables", [])], card


def _quote(text: str) -> str:
    return "\n".join(f"> {row}".rstrip() for row in text.split("\n"))


POST = ("Teach a kettle to whistle in tune.\n\nFree plans, CC0: https://example.com/kettle\n\n"
        "The bracket is printed flat in forty minutes and the reed is cut from an old can, so "
        "nothing here needs a workshop.")
EMAIL = ("Hi Noor,\n\nThanks for lending us the greenhouse. Two things before spring:\n\n"
         "1. The **north vent** sticks.\n2. We owe you a hose.\n\nBest,\nTam")
COMMIT = ("Water beds by soil moisture, not by the clock\n\nThe timer ran through two wet "
          "weeks.\n\n- read the probe every hour\n- skip a bed above 40%")
COMMAND = ("curl -fsSL https://example.com/releases/2031/seed-sorter/installers/linux-arm64.sh"
           " | sh -s -- --bed north")
OPTIONS = ["The squash that ate the fence is my favourite character this year.",
           "Forty kilos from one plant is absurd. What did you feed it?",
           "Next year the fence gets its own label."]
LONG = "\n\n".join(f"Paragraph {n} of the seed catalogue, long enough to wrap on a phone and to "
                   f"push the ones above it off the top of the screen." for n in range(1, 30))

CASES = {
    # The shapes an agent marks itself: no pick of the model's is needed.
    "title and description quotes": (
        ("Go ahead and post it.\n\n## Title\n\n> Your kettle is flat. Tune it. #shorts\n\n"
        f"**Description**\n\n{_quote(POST)}\n\nGive it one watch first."), [],
        [("Title", "Your kettle is flat. Tune it. #shorts"), ("Description", POST)]),
    "title, description, tags and a first comment": (
        (f"**Title**\n> Kettle in C\n\n**Description**\n{_quote(POST)}\n\n**Tags**\n> kettle, "
        "reeds\n\n**First comment**\n> Plans are in the description."), [],
        [("Title", "Kettle in C"), ("Description", POST), ("Tags", "kettle, reeds"),
         ("First comment", "Plans are in the description.")]),
    "three replies, each under its own name": (
        "Pick one:\n\n" + "\n\n".join(f"**{n}. {name}:** use it as is.\n\n> {text}" for
                                      n, name, text in zip((1, 2, 3), ("Dry", "Curious", "Short"),
                                                           OPTIONS, strict=True)), [],
        list(zip(("Dry", "Curious", "Short"), OPTIONS, strict=True))),
    "three replies under one heading": (
        "**Comment (pick one)**\n\n" + "\n\n".join(f"> {text}" for text in OPTIONS), [],
        [("Comment (pick one)", text) for text in OPTIONS]),
    "an email with blank lines and a list": (
        f"That works. Here's a note to Noor:\n\n{_quote(EMAIL)}\n\nWant it warmer?", [],
        [("Text: Hi Noor, Thanks for lending us the green…", EMAIL)]),
    "a commit message": (
        f"**Commit message**\n\n```\n{COMMIT}\n```", [], [("Commit message", COMMIT)]),
    "a command with a wrapped URL": (
        f"Run this on the garden box. It is safe to repeat.\n\n```bash\n{COMMAND}\n```", [],
        [("Code: curl -fsSL https://example.com/releases/…", COMMAND)]),
    "a command over several rows, which the model joined": (
        "**Run**\n\n```\nenv BED=north \\\n  ROW=2 \\\n  make seeds\n```",
        ["env BED=north ROW=2 make seeds"],
        [("Run", "env BED=north \\\n  ROW=2 \\\n  make seeds")]),
    "a link between the heading and the block": (
        "## Post\n\nhttps://example.com/kettle\n\n> Tune it.", [], [("Post", "Tune it.")]),
    "a running sentence above, and the model's name for the same text": (
        f"It's on the page. The draft now reads:\n\n{_quote(POST)}", [POST],
        [("Picked", POST)]),
    "a running sentence above, and no name": (
        "It's on the page. The draft now reads:\n\n> Tune it.", [],
        [("Text: Tune it.", "Tune it.")]),
    "a quote with a link": (
        ("**For the forum**\n\n> Plans are [on the wiki](https://example.com/wiki_(old)), and so "
         "is the `reed.stl` file.\n\nThat's all."), [],
        [("For the forum", ("Plans are [on the wiki](https://example.com/wiki_(old)), and so is "
                           "the `reed.stl` file."))]),
    "a quoted list in a list item": (
        "1. **Post this**\n\n   > - beans\n   >   - dwarf\n   > - peas\n\n2. Then rest.", [],
        [("Post this", "- beans\n  - dwarf\n- peas")]),
    "a long text whose top has scrolled away": (
        f"**The catalogue page**\n\n{_quote(LONG)}", [], [("The catalogue page", LONG)]),
    "a block scrolled off above the end of its message": (
        f"**Reply for Noor**\n\n> See you Saturday.\n\nWhy this works:\n\n{LONG}", [],
        [("Reply for Noor", "See you Saturday.")]),
    "code and quotes mixed, in order": (
        ("**Post this**\n\n> Two steps:\n> ```\n> make seeds\n> ```\n> Then wait.\n\n"
         "**Then run it**\n\n```sh\n> /tmp/empty.log\nmake seeds\n```"), [],
        [("Post this", "Two steps:\n```\nmake seeds\n```\nThen wait."),
         ("Then run it", "> /tmp/empty.log\nmake seeds")]),
    "a quote whose last paragraph runs on unmarked": (
        "**For the sign**\n\n> Opened in\n2031 by the cat.\n\nThat's all.", [],
        [("For the sign", "Opened in\n2031 by the cat.")]),
    "a quote ending in code, straight above prose": (
        "**For the sign**\n\n> **Run**\n> ```\n> make seeds\n> ```\nThat's all.", [],
        [("For the sign", "**Run**\n```\nmake seeds\n```")]),
    "a quote ending in a heading, straight above prose": (
        "**For the sign**\n\n> ### Pickup\nOutside.", [], [("For the sign", "### Pickup")]),
    "a short reply, its fence's language not on screen": (
        "**Run**\n\n```sh\nmake seeds\n```\n\nOr `make water`.", ["make water"],
        [("Run", "make seeds"), ("Picked", "make water")]),
    "a quote ending in a spaced rule, straight above prose": (
        "**Post this**\n\n> Beans.\n>\n> * * *\nOutside.", [], [("Post this", "Beans.\n\n* * *")]),
    "a quote with a deep row of stars that runs on unmarked": (
        "**Post this**\n\n> Bring gloves.\n>     * * *\nMeet at noon.", [],
        [("Post this", "Bring gloves.\n    * * *\nMeet at noon.")]),
    "a quote opening in bold italics that runs on unmarked": (
        "## C#\n\n> ***Important***: bring gloves.\nMeet at the north gate.", [],
        [("C#", "***Important***: bring gloves.\nMeet at the north gate.")]),
    "a quoted value ending a listed instruction keeps its quotes": (
        '1. Set this value: "01234"\n2. Rest.', ['"01234"'], [("Picked", '"01234"')]),
    "quotes the message doesn't have": ("Set `01234` there.", ['"01234"'], []),
    "a command that begins like the block's": (
        "**Run**\n\n```\nmake seeds\n```\n\nor just `make seed`.", ["make seed"],
        [("Run", "make seeds"), ("Picked", "make seed")]),
    "a quoted list whose item runs on unmarked": (
        "**For the sign**\n\n> - Pick the beans\nand the peas.\n\nThat's all.", [],
        [("For the sign", "- Pick the beans\nand the peas.")]),
    "nested settings written without a fence": (
        "Add this:\n\nbed:\n  side: north\n\nThen restart.", ["bed:\n  side: north"],
        [("Picked", "bed:\n  side: north")]),
    "a command like the block's but for a space": (
        '**Run**\n\n```\ngrep "a b" beds.txt\n```\n\nor `grep "a  b" beds.txt`.',
        ['grep "a  b" beds.txt'],
        [("Run", 'grep "a b" beds.txt'), ("Picked", 'grep "a  b" beds.txt')]),
    "a quoted value mid-sentence keeps its quotes": (
        'Set the id to "01234" in the form.', ['"01234"'], [("Picked", '"01234"')]),
    "a quote straight above the next list item": (
        "1. **Post this**\n   > Beans are late.\n2. Then rest.", [],
        [("Post this", "Beans are late.")]),
    "hard breaks and a blank first line are payload": (
        "**Sign**\n\n> North bed  \n> South bed\n\n**File**\n\n```\n\n[beds]\n```", [],
        [("Sign", "North bed  \nSouth bed"), ("File", "\n[beds]")]),
    "a tilde fence whose note has a backtick": (
        "**Run**\n\n~~~ sh `seeds`\n> /tmp/empty.log\n~~~", [], [("Run", "> /tmp/empty.log")]),
    "a block with no heading": ("> Back at noon.", [], [("Text: Back at noon.", "Back at noon.")]),
    # What it left in running text: the model picks, the message vouches.
    "a command in code marks mid-sentence": (
        "It was the pump. To see its log, run `journalctl --user -u pump` on the box.",
        ["journalctl --user -u pump"], [("Picked", "journalctl --user -u pump")]),
    "two spaces inside a command, which the model closed up": (
        'Search with `grep "a  b" beds.txt` there.', ['grep "a b" beds.txt'],
        [("Picked", 'grep "a  b" beds.txt')]),
    "a tab inside a command": (
        "Cut it with `cut -d'\t' -f2 beds.tsv` there.", ["cut -d'\t' -f2 beds.tsv"],
        [("Picked", "cut -d'\t' -f2 beds.tsv")]),
    "a piece cut out of a command": ('Set `BED="north east"` first.', ["BED="], []),
    "a pick that a draft has without its space": (
        "**Post this**\n\n> Beds a b are dry.\n\nThe tag is `ab`.", ["ab"],
        [("Post this", "Beds a b are dry."), ("Picked", "ab")]),
    "a quoted string on its own row keeps its quotes": (
        'Set exactly this value:\n\n"01234"', ['"01234"'], [("Picked", '"01234"')]),
    "flags that differ by case": (
        "**Run**\n\n```\nsow -i beds\n```\n\nOr all of them, with `sow -I beds`.", ["sow -I beds"],
        [("Run", "sow -i beds"), ("Picked", "sow -I beds")]),
    "a quoted string in code marks keeps its quotes": (
        'Set the id to `"01234"` in the form.', ['"01234"'], [("Picked", '"01234"')]),
    "a sign-in code after its name": (
        "Open the link and approve it within five minutes.\n\nCode: KELP-4821\n\nThen say done.",
        ["KELP-4821"], [("Picked", "KELP-4821")]),
    "a sign-in code in a padded column": (
        "Approve it soon.\n\nCode:     KELP-4821\nAccount:  garden", ["KELP-4821"],
        [("Picked", "KELP-4821")]),
    "settings that start after a name": (
        "Add this: bed:\n  side: north", ["bed:\n  side: north"],
        [("Picked", "bed:\n  side: north")]),
    "a sign-in code after its name in bold": (
        "Approve it soon.\n\n- **Code:** KELP-4821\n- **Account:** garden", ["KELP-4821"],
        [("Picked", "KELP-4821")]),
    "advice cut out after a colon": (
        "How I'd do it: water the north bed first. Then rest.", ["water the north bed first."], []),
    "options in a numbered list": (
        "**Comment (pick one)**\n\n" + "\n\n".join(
            f'{n}. {"(drier) " * (n == 3)}"{text}"' for n, text in enumerate(OPTIONS, 1)),
        [*(f'"{text}"' for text in OPTIONS[:2]), OPTIONS[2]],
        [("Picked", text) for text in OPTIONS]),
    "a pick beside a block, and one repeating the block": (
        f"**Post this**\n\n{_quote(POST)}\n\nIts file is `/srv/kettle/reed.stl`.",
        [POST, POST.replace("\n\n", " "), "/srv/kettle/reed.stl"],
        [("Post this", POST), ("Picked", "/srv/kettle/reed.stl")]),
    # No button.
    "prose": ("The pump is fixed and the beds are dry. Nothing else is waiting on you.", [], []),
    "a summary the model wrote": (
        "The pump is fixed.\n\n- **Flow:** up 12%\n- **Noise:** gone",
        ["Pump fixed, flow up 12%, noise gone"], []),
    "a sentence cut out of prose": (
        "The pump is fixed. The beds are dry again. Nothing else is waiting on you.",
        ["The beds are dry again."], []),
    "a command the model made up": (
        "Merge #12 first, then #13.", ["git merge 12 && git merge 13"], []),
    "a command altered from the one written": (
        "Run `make seeds BED=north` now.", ["make seeds BED=south"], []),
    "an unfinished fence": ("**Run**\n\n```\nmake seeds", [], []),
}


@pytest.mark.parametrize("width", [38, 110])
@pytest.mark.parametrize("case", CASES)
def test_copies(case, width):
    reply, picks, expected = CASES[case]
    assert _copies(reply, picks, width=width)[0] == expected


def _shot(*rows: str) -> str:
    """A screen showing just these rows above the prompt."""
    return "\n".join([VISIBLE_SCREEN, *rows, RULE, "❯ ", RULE])


def _both(*messages: str) -> str:
    return _draw("\n\n".join(messages), 110, 60)


LATE = "Beans are late, and the peas are later still this year."
DRAFT = f"**Post this**\n\n> {LATE}"
POSTED = f"**Post this**\n\n{_quote(POST)}"
EXAMPLE = "Write it so:\n```bash\nmake seeds BED=north ROW=2\n```"
DASHES = "printf '------------------------------------------'"
RUN = "Run:\n\n```sh\nmake seeds\n```"
BUILD = "Build it:\n\n```\ncd bed\nmake\n```"
LINK = "[North bed](https://example.com/north)."
TAIL = "\n\nThat goes on the sign by the gate, as it stands now."
PROBE = _shot("● Reading the moisture probe", "  ⎿  41%")
NEXT = _shot("● Next:", "", "  make")
TWO = [RUN, "Or again:\n\n```sh\nmake seeds\n```"]
GREP = ['Try `grep "a  b" beds.txt` first.', 'Or else `grep "a b" beds.txt` there.']
FILES = ["beds-old.txt\n\nThat was it.", "Now the new one.\n\nbeds-new.txt"]
NOTICE = "The probe check is still running."

SHOWN = {  # reply, picks, screen, the turn's earlier messages, copies
    "the latest command beside an earlier draft, the latest's end out of view": (
        "**Then run**\n\n```\nmake greenhouse\n```\n\nIt takes an hour, so start at ten.", [],
        _both(DRAFT, "Then run:\n\n```\nmake greenhouse\n```"), [DRAFT],
        [("Then run", "make greenhouse"), ("Post this", LATE)]),
    "a draft stays when the agent says one thing more, a gone one doesn't": (
        NOTICE, [], _both(POSTED, NOTICE), ["Old draft:\n\n> Beans are late.", POSTED],
        [("Post this", POST)]),
    "one command in two messages is one button": (
        TWO[1], [], _both(*TWO), TWO[:1], [("Code: make seeds", "make seeds")]),
    "a pick takes the message that spells it so": (
        GREP[1], ['grep "a  b" beds.txt'], _both(*GREP), GREP[:1],
        [("Picked", 'grep "a  b" beds.txt')]),
    "a pick spanning two messages": (
        FILES[1], ["beds-new.txt\nbeds-old.txt"], _both(*FILES), FILES[:1], []),
    "a short link shown as its label, the block all that is in view": (
        f"> {LINK}{TAIL}", [], _shot("● ▎ North bed."), [], [("Text: North bed.", LINK)]),
    "a screen command longer than the block's is its own": (
        RUN, ["make seeds north"], _shot("$ make seeds north", "● Run:", "", "  make seeds"), [],
        [("Code: make seeds", "make seeds"), ("Picked", "make seeds north")]),
    "nor is a shorter one a part of it": (
        RUN, ["make"], _shot("$ make", "● Run:", "", "  make seeds"), [],
        [("Code: make seeds", "make seeds"), ("Picked", "make")]),
    "only an example holding a fence of its own in view": (
        f"An example:\n\n````\n{EXAMPLE}\n````{TAIL}", [],
        _shot(*(f"  {row}" for row in EXAMPLE.split("\n"))), [],
        [("Text: Write it so: bash make seeds BED=north R…", EXAMPLE)]),
    "only a quote in view, its fence never on a screen": (
        f"> ```sh\n> make seeds\n> ```{TAIL}", [], _shot("  ▎ make seeds"), [],
        [("Text: sh make seeds", "```sh\nmake seeds\n```")]),
    "a short command that wraps": (
        f"Run:\n\n```sh\n{DASHES}\n```{TAIL}", [],
        _shot("● Run:", "", f"  {DASHES[:30]}", f"  {DASHES[30:]}"), [],
        [(f"Code: {DASHES[:40]}…", DASHES)]),
    "a codex screen shows a link's target": (
        "**Post this**\n\n> Plans are [on the wiki](https://example.com/wiki).", [],
        _shot("• **Post this**", "", "  > Plans are on the wiki (https://example.com/wiki)."), [],
        [("Post this", "Plans are [on the wiki](https://example.com/wiki).")]),
    # The agent has gone on to other work, or another view covers the pane.
    "a draft not on screen": (POSTED, [], PROBE, [], []),
    "a command not on screen": ("Run `make seeds` now.", ["make seeds"], PROBE, [], []),
    # A short block's letters inside other words are no sign of it.
    "a short block inside a word": (
        "End it:\n\n```\nfi\n```", [], _shot("● File search, then fi, returned nothing"), [], []),
    "a block's last row alone": (BUILD, [], NEXT, [], []),
    "a block's row in another case": ("Build it:\n\n```\nMake\n```", [], NEXT, [], []),
    "a block's rows in another order": (
        BUILD, [], _shot("● Next:", "", "  make", "  cd bed"), [], []),
}


@pytest.mark.parametrize("case", SHOWN)
def test_copies_beside_other_text(case):
    reply, picks, screen, earlier, expected = SHOWN[case]
    assert _copies(reply, picks, screen=screen, earlier=tuple(earlier))[0] == expected


def test_a_shells_quotes_are_data():
    screen = f'{VISIBLE_SCREEN}\n"01234"\n$ '
    assert _copies("", ['"01234"'], screen=screen, tool="shell")[0] == [("Picked", '"01234"')]


def test_a_held_menu_keeps_the_draft_but_not_the_command_it_asks_about():
    reply = f"**The post**\n\n{_quote(POST)}\n\nThe command:\n\n```\nmake post\n```"
    menu = "\nRun make post?\n❯ 1. Yes\n  2. No\n"
    copies, card = _copies(reply, screen=_draw(reply, 110, 60) + menu, activity="waiting",
                           question={"prompt": "Run make post?", "answer_style": "cursor",
                                     "options": ["Yes", "No"]})
    assert copies == [("The post", POST)]
    assert [t["rows"] for t in card["tables"]] == [[["make post"]]]


def test_a_quoted_command_awaiting_approval_is_not_for_copying():
    reply = f"May I run this?\n\n> make post\n\n**The post**\n\n{_quote(POST)}"
    menu = "\nRun make post?\n❯ 1. Yes\n  2. No\n"
    copies, _ = _copies(reply, screen=_draw(reply, 110, 60) + menu, activity="waiting",
                        question={"prompt": "Run make post?", "answer_style": "cursor",
                                  "options": ["Yes", "No"]})
    assert copies == [("The post", POST)]


def test_what_rides_every_poll_is_bounded():
    """Whole blocks, the first ones that fit: never a clipped one, never a giant card."""
    many = "\n\n".join(f"**Part {n}**\n> Text {n}" for n in range(25))
    assert [label for label, _ in _copies(many)[0]] == [f"Part {n}" for n in range(20)]
    big = "seed " * 2000
    assert [label for label, _ in _copies(
        f"**One**\n> {big}\n\n**Two**\n> {big}\n\n**Three**\n> small")[0]] == ["One", "Three"]
    giants = "\n\n".join(f"**Giant {n}**\n> {big}{big}" for n in range(21))
    assert [label for label, _ in _copies(f"{giants}\n\n**Last**\n> small")[0]] == ["Last"]
