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


def test_the_latest_command_shows_beside_an_earlier_draft():
    """The latest message's end is out of view, its command is not."""
    draft = "**Post this**\n\n> Beans are late, and the peas are later still this year."
    last = "**Then run**\n\n```\nmake greenhouse\n```\n\nIt takes an hour, so start before lunch."
    screen = _draw(f"{draft}\n\nThen run:\n\n```\nmake greenhouse\n```", 110, 60)
    assert [text for _, text in _copies(last, screen=screen, earlier=(draft,))[0]] == [
        "make greenhouse", "Beans are late, and the peas are later still this year."]


def test_a_short_link_shows_as_its_label():
    """Its block is all that is in view of the last message."""
    reply = ("> [North bed](https://example.com/north).\n\nThat goes on the sign by the gate, and "
             "the wording is yours to change before it is painted on the board.")
    assert _copies(reply, screen=f"{VISIBLE_SCREEN}\n● ▎ North bed.\n\n❯ ")[0] == [
        ("Text: North bed.", "[North bed](https://example.com/north).")]


def test_a_pick_is_one_messages_text():
    earlier, last = "beds-old.txt\n\nThat was it.", "Now the new one.\n\nbeds-new.txt"
    screen = _draw(f"{earlier}\n\n{last}", 110, 60)
    assert _copies(last, ["beds-new.txt\nbeds-old.txt"], screen=screen, earlier=(earlier,))[0] == []


def test_a_pick_takes_the_message_that_spells_it_so():
    earlier, last = 'Try `grep "a  b" beds.txt` first.', 'Or else `grep "a b" beds.txt` there.'
    screen = _draw(f"{earlier}\n\n{last}", 110, 60)
    assert _copies(last, ['grep "a  b" beds.txt'], screen=screen, earlier=(earlier,))[0] == [
        ("Picked", 'grep "a  b" beds.txt')]


def test_a_screen_command_longer_than_the_blocks_is_its_own():
    reply = "Run:\n\n```sh\nmake seeds\n```"
    for other in ("make seeds north", "make"):  # nor is a shorter one a part of it
        screen = f"{VISIBLE_SCREEN}\n$ {other}\n● Run:\n\n  make seeds\n\n❯ "
        assert _copies(reply, [other], screen=screen)[0] == [
            ("Code: make seeds", "make seeds"), ("Picked", other)]


def test_a_fence_shown_as_text_is_seen():
    """Only the example is in view, and it holds a fence of its own."""
    example = "Write it so:\n```bash\nmake seeds BED=north ROW=2\n```"
    reply = f"An example:\n\n````\n{example}\n````\n\nEach bed takes one of these, in its own file."
    screen = f"{VISIBLE_SCREEN}\n" + "\n".join(f"  {row}" for row in example.split("\n")) + "\n\n❯ "
    assert [text for _, text in _copies(reply, screen=screen)[0]] == [example]


def test_a_quote_is_seen_as_it_is_drawn():
    """Only the quote is in view; its fence is never on a screen."""
    reply = "> ```sh\n> make seeds\n> ```\n\nThat goes on the sign by the gate, as it stands now."
    copies, _ = _copies(reply, screen=f"{VISIBLE_SCREEN}\n  ▎ make seeds\n\n❯ ")
    assert [text for _, text in copies] == ["```sh\nmake seeds\n```"]


def test_one_command_in_two_messages_is_one_button():
    earlier, last = (f"{lead}:\n\n```sh\nmake seeds\n```" for lead in ("Run", "Or again"))
    screen = _draw(f"{earlier}\n\n{last}", 110, 60)
    copies, _ = _copies(last, screen=screen, earlier=(earlier,))
    assert copies == [("Code: make seeds", "make seeds")]


def test_a_short_command_that_wraps_is_seen():
    command = "printf '------------------------------------------'"
    reply = f"Run:\n\n```sh\n{command}\n```\n\nIt draws the line under the bed plan, once for each."
    screen = f"{VISIBLE_SCREEN}\n● Run:\n\n  {command[:30]}\n  {command[30:]}\n\n❯ "
    assert [text for _, text in _copies(reply, screen=screen)[0]] == [command]


def test_a_shells_quotes_are_data():
    card = classify(PANE, f'{VISIBLE_SCREEN}\n"01234"\n$ ', lambda _s, _t, **_k: {
        "tool": "shell", "activity": "idle", "copyables": [{"label": "Id", "text": '"01234"'}]})
    assert [c["text"] for c in card["copyables"]] == ['"01234"']


def test_a_message_not_on_screen_gives_no_button():
    """The agent has gone on to other work, or another view covers the pane."""
    reply = f"**Post this**\n\n{_quote(POST)}"
    other = f"{VISIBLE_SCREEN}\n● Reading the moisture probe\n  ⎿  41%\n{RULE}\n❯ \n{RULE}"
    assert _copies(reply, screen=other)[0] == []
    assert _copies("Run `make seeds` now.", ["make seeds"], screen=other)[0] == []
    # A short block's letters inside other words are no sign of it.
    other = f"{VISIBLE_SCREEN}\n● File search, then fi, returned no results\n{RULE}\n❯ \n{RULE}"
    assert _copies("End it:\n\n```\nfi\n```", screen=other)[0] == []
    other = f"{VISIBLE_SCREEN}\n● Next:\n\n  make\n{RULE}\n❯ \n{RULE}"
    assert _copies("Build it:\n\n```\ncd bed\nmake\n```", screen=other)[0] == []
    assert _copies("Build it:\n\n```\nMake\n```", screen=other)[0] == []
    other = f"{VISIBLE_SCREEN}\n● Next:\n\n  make\n  cd bed\n{RULE}\n❯ \n{RULE}"
    assert _copies("Build it:\n\n```\ncd bed\nmake\n```", screen=other)[0] == []


def test_a_draft_stays_when_the_agent_says_one_thing_more():
    """A background agent's notice starts another message under the draft; a message of the
    turn that has left the screen gives nothing."""
    gone, draft = "Old draft:\n\n> Beans are late.", f"**Post this**\n\n{_quote(POST)}"
    last = "The probe check is still running."
    screen = _draw(f"{draft}\n\n{last}", 110, 60)
    assert _copies(last, screen=screen, earlier=(gone, draft))[0] == [("Post this", POST)]


def test_a_codex_screen_shows_a_links_target():
    reply = "**Post this**\n\n> Plans are [on the wiki](https://example.com/wiki)."
    screen = (f"{VISIBLE_SCREEN}\n• **Post this**\n\n"
              "  > Plans are on the wiki (https://example.com/wiki).\n\n› ")
    assert _copies(reply, screen=screen)[0] == [
        ("Post this", "Plans are [on the wiki](https://example.com/wiki).")]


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
