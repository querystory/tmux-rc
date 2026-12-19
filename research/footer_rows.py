"""Does openbus/footer_prompt.txt count the status rows under the input right?

    python -m research.footer_rows [runs]

Every screen is invented. Each is (rows, the count): the rows from the first status row under
the agent's input to the last, 0 where there is no input or the user answers by picking. A
blank spacer above the status stays with the input. Calls the model
the environment names, which needs the variables research.eval does.
"""
from __future__ import annotations

import sys
from concurrent.futures import ThreadPoolExecutor

from openbus import footer

RULE, NARROW = "─" * 90, "─" * 44
TALK = ["● Moved the tulip bed two rows north on the plan and redrew the paths.", "",
        "● Bash(npm test)", "  ⎿  18 passed (0.9s)", "",
        "● The plan now fits the fence. All 18 tests pass.", "", "✻ Worked for 41s", ""]
WORKING = [*TALK[:6], "", "✽ Pruning… (41s · ↓ 2.1k tokens · esc to interrupt)", ""]
BOX = [RULE, "❯ ", RULE]
STATUS = ["  ~/src/bed-plan on main | Opus 5 · 12% ctx", "  session: +9/-2 lines · $0.84"]
MODE = "  ⏵⏵ accept edits on (shift+tab to cycle)"


def agents(n: int) -> list[str]:
    return ["  ● main", *(f"  ◯ general-purpose  Checking path {i}      {i}m 4s · ↓ {i}.1k tokens"
                         for i in range(1, n))]


CODEX = ["› move the tulip bed north", "", "• Moved it two rows north in src/plan.ts.", "",
         "• Ran npm test: 18 passed.", ""]
CODEX_STATUS = "  gpt-5.5 high · 82% context left · ~/src/bed-plan"


def drafted(mark: str) -> list[str]:
    return [RULE, f"{mark} for the beds:", "  - tulips to the north", "  - beans by the fence",
            RULE]


CODEX_FOOT = ["  Move the tulip bed · GPT-5.5 high · ~/src/bed-plan",
              "  ← for agents · ? for shortcuts"]
BEDS = ["  " + "─" * 50, *(f"   {i:>3}   {plant}, {i} days old" for i, plant in enumerate(
    ["tulips", "beans", "peas"] * 6)), ""]
AGY = "auto · Gemini 3 Pro · high"
FREEHAND = "  gpt-5.5 · high   ? for shortcuts            2% context"
OPENCODE = ["  ┃", "  ┃  water the tulips twice a week", "  ┃", "  ┃  Build · Opus 5 · high",
            "  ╹" + "▀" * 60]
OMP = " π > ◒ GPT-5.5 > 🗑 ~/src/bed-plan ▶─4%─────────┃272K─"

SCREENS: dict[str, tuple[list[str], int]] = {
    "claude mode line only": ([*TALK, *BOX, MODE], 1),
    "claude status and mode": ([*TALK, *BOX, *STATUS, MODE], 3),
    "claude agent list": ([*TALK, *BOX, STATUS[0], MODE, "", *agents(3)], 6),
    "claude long agent list": ([*TALK, *BOX, *STATUS, MODE, "", *agents(8)], 12),
    "claude working, agents": ([*WORKING, *BOX, STATUS[0], MODE, "", *agents(4)], 7),
    "claude multi-line draft": ([*TALK, RULE, "❯ also check that", "    - the gate still opens",
                                 "    - the hose reaches", RULE, STATUS[0], MODE], 2),
    "claude titled box": ([*TALK, "─" * 70 + " bed-plan " + "─" * 10, "❯ water it twice a week",
                           RULE, *STATUS, MODE], 3),
    "claude bash mode": ([*TALK, RULE, "! npm run plant", RULE, "  ! for bash mode"], 1),
    "claude narrow phone": ([*[r[:44] for r in TALK], NARROW, "❯ and keep the gate where",
                             "  it is", NARROW, "  ~/src/bed-plan | Opus 5 · 12%",
                             "  ⏵⏵ accept edits on (shift+tab", "  to cycle)"], 3),
    "claude nothing below": ([*TALK, *BOX], 0),
    "claude permission": ([TALK[0], "", "● Bash(npm run plant)", "", RULE, " Bash command", "",
                           "   npm run plant", "   Write the planting plan", "",
                           " Do you want to proceed?", " ❯ 1. Yes",
                           "   2. Yes, and don't ask again for: npm run plant", "   3. No", "",
                           " Esc to cancel · Tab to amend"], 0),
    "claude picker": ([TALK[0], "", RULE, " ☐ Path", "", "Which path should go first?", "",
                       "❯ 1. Gravel", "     Cheapest, drains well", "  2. Brick",
                       "     Lasts longest", "  3. Type something.", RULE, "  4. Chat about this",
                       "", "Enter to select · ↑/↓ to navigate · Esc to cancel"], 0),
    "codex": ([*CODEX, "› ", "", CODEX_STATUS], 1),
    "codex draft": ([*CODEX, "› and water it twice a week", "", CODEX_STATUS], 1),
    "codex approval": ([*CODEX[2:], "  Would you like to run the following command?", "",
                        "  $ npm run plant", "", "› 1. Yes, proceed (y)",
                        "  2. No, and tell Codex what to do differently (esc)", "",
                        "  Press enter to confirm or esc to cancel"], 0),
    "shell": (["dev@garden:~/beds$ ls", "north.csv  south.csv  frost.json",
               "dev@garden:~/beds$ "], 0),
    "server log": ([f"INFO:     GET /beds/{i} 200 OK" for i in range(20)], 0),
    "vim": (["# Beds", "", "- tulips: north", "- beans: south", *["~"] * 14,
             '"beds.md" 4L, 52B                              4,1           All'], 0),
    "pager": ([f"{i:>4}  bed {i}: {'tulips' if i % 2 else 'beans'}" for i in range(40, 62)]
              + ["beds.txt lines 40-61/118 52%"], 0),
    # Written after the prompt was settled on the ones above, so they test it.
    "claude plan approval": ([TALK[0], "", RULE, " Ready to code?", "", " Here is the plan:",
                              "   1. Move the bed", "   2. Redraw the paths", "",
                              " Would you like to proceed?", "", " ❯ 1. Yes, and auto-accept edits",
                              "   2. Yes, and manually approve edits", "   3. No, keep planning",
                              "", " ctrl+g to edit the plan"], 0),
    "claude wide, todo list": (["● Reading the plan.", "", "✻ Digging… (12s · esc to interrupt)",
                                "  ⎿  ☒ Read the plan", "     ☐ Move the bed", "", "─" * 180, "❯ ",
                                "─" * 180, "  bed-plan (main) · Opus 5 · 31% · $1.10",
                                "  ⏵⏵ auto mode on · 2 shells · ↓ to manage"], 2),
    "claude draft is a list": ([*TALK, RULE, "❯ 1. gravel path", "  2. brick path",
                                "  3. both, in that order", RULE, MODE], 1),
    "claude long draft": ([*TALK, RULE, "❯ first row of the note",
                           *[f"  row {i} of the note, about the beds" for i in range(2, 9)], RULE,
                           STATUS[0], MODE], 2),
    "claude exited to a shell": ([*TALK, *BOX, MODE, "", "Resume this session with:",
                                  "claude --resume 5f3a9c1e", "dev@garden:~/beds$ "], 0),
    "gemini boxed": (["✦ I moved the bed two rows north.", "", "╭" + "─" * 70 + "╮",
                      "│ > Type your message or @path/to/file" + " " * 33 + "│",
                      "╰" + "─" * 70 + "╯",
                      "~/src/bed-plan (main*)   no sandbox   gemini-3-pro (82% context left)"], 1),
    "codex working": ([*CODEX[:4], "• Working (14s • esc to interrupt)", "", "› ", "",
                       CODEX_STATUS], 1),
    "python prompt": ([">>> beds = ['north', 'south']", ">>> len(beds)", "2", ">>> "], 0),
    "system monitor": (["  PID USER   %CPU  COMMAND", *[f" {4000 + i} dev     {i}.0  python plan.py"
                        for i in range(12)], "F1Help  F3Search  F9Kill  F10Quit"], 0),
    "test run": ([f"tests/test_beds.py::test_row_{i} PASSED" for i in range(12)]
                 + ["", "===== 12 passed in 0.31s =====", "dev@garden:~/beds$ "], 0),
    # Each agent's screen as it is laid out today, and the kinds of screen that were misread.
    "claude long footer": ([*TALK, *BOX, STATUS[0], *BEDS, MODE], 22),
    "claude long footer, draft": ([*TALK, *drafted("❯"), STATUS[0], *BEDS, MODE], 22),
    "claude command list": ([*TALK, "  ❯ /prune             Cut back a bed",
                             "    /plant             Add a row to the plan", RULE, "❯ /", RULE,
                             *STATUS, MODE], 3),
    "claude suggested reply": ([*TALK[:5], "● I can also run it in the background.", "",
                                "✻ Worked for 6s", "", RULE,
                                "❯ run it in the background", RULE, *STATUS, MODE], 3),
    "codex ruled": ([*CODEX, RULE, "› Ask Codex to do anything", RULE, *CODEX_FOOT], 2),
    "codex ruled, draft": ([*CODEX, *drafted("›"), *CODEX_FOOT], 2),
    "codex ruled, working": ([*CODEX[:4], "• Running npm run plant", "",
                              "Working (13s • esc to interrupt)", "", RULE,
                              "› Ask Codex to do anything", RULE, *CODEX_FOOT], 2),
    "codex command list": ([*CODEX, "› /prune         cut back a bed",
                            "  /plant         add a row to the plan",
                            "  /water         set how often a bed is", "                 watered",
                            RULE, "› /", RULE, *CODEX_FOOT], 2),
    "codex picker": ([*CODEX, "  Select Bed", "", "", "› 1. North (current)", "  2. South",
                      "  3. By the fence", "", "  enter select · esc back"], 0),
    "codex draft is a list": ([*CODEX, RULE, "› 1. gravel path", "  2. brick path", "  3. both",
                               RULE, *CODEX_FOOT], 2),
    "antigravity": (["● Ran (npm test) (ctrl+o to expand)", "", "  All 18 tests pass.", "", RULE,
                     ">", RULE, "? for shortcuts      " + AGY], 1),
    "antigravity wide draft": (["  All 18 tests pass.", "", "─" * 150,
                                "> water the tulips twice a week", "─" * 150, " " * 120 + AGY], 1),
    "antigravity working": (["● Running (npm run plant) (ctrl+o to expand)", "", RULE, ">", RULE,
                             "  ● [10:14:08] npm run plant running", RULE,
                             "esc to cancel        " + AGY], 3),
    "antigravity command list": (["  All 18 tests pass.", "", RULE, "> /", RULE,
                                  "> /prune               Cut back a bed",
                                  "  /plant               Add a row to the plan",
                                  "  /water               Set how often", "   ↓ 12 more", "",
                                  "  ↑/↓ Navigate · enter Select · tab Complete",
                                  "esc to cancel"], 0),
    "antigravity trust": (["Accessing workspace:", "", "~/src/bed-plan", "",
                           "Do you trust the contents of this project?", "",
                           "> Yes, I trust this folder", "  No, exit", "",
                           "  ↑/↓ Navigate · enter Confirm", " " * 21 + AGY], 0),
    "freehand": ([" ├─ Moved the bed two rows north.", " ╰─ ✓ Worked for 6s", "", "", RULE,
                  "› Ask anything · / commands · @ files", RULE, FREEHAND], 1),
    "freehand working, draft": ([" ● Running…  13s · ↓ 12 tokens", " │  $ npm run plant · 9s", "",
                                 *drafted("›"), FREEHAND], 1),
    "freehand command list": ([" ╰─ ✓ Worked for 6s", "", RULE, "› /", RULE,
                               " ❯ /prune                cut back a bed",
                               "   /plant                add a row to the plan",
                               "   /water                set how often",
                               "   1 of 12 · ↑↓ for more"], 0),
    "freehand picker": ([" Bed", " Used for this plan and new ones", "", " ❯ north  current",
                         "   south", "   by the fence", "",
                         " ↑↓ move · enter select · esc cancel"], 0),
    "opencode start": (["     █▀▀█ █▀▀█ █▀▀█ █▀▀▄", "", *OPENCODE,
                        "                   tab agents  ctrl+p commands", *[""] * 12,
                        "  ~/src/bed-plan                      1.18.0"], 14),
    "opencode draft": (["     ▣  Build · Opus 5 · 6.1s", "", *OPENCODE,
                        "   ~/src/bed-plan    22.1K (2%)  ctrl+p commands"], 1),
    "opencode working": (["  ┃  move the tulip bed north", "", "     Reading the plan.", "",
                          *OPENCODE, "   ⬝⬝⬝■■■■■  esc       tab agents  ctrl+p",
                          "             interrupt          commands"], 2),
    "opencode permission": (["     Writing the plan.", "", "  ┃", "  ┃  △ Permission required",
                             "  ┃    # Shell command", "  ┃", "  ┃  $ npm run plant", "  ┃", "  ┃",
                             "  ┃   Allow once   Allow always   Reject", "  ┃",
                             "  ┃  ctrl+f fullscreen  ⇆ select  enter confirm", "  ┃"], 0),
    "omp": ([" The bed is two rows further north.", "", OMP, "╰─"], 0),
    "omp draft": ([" The bed is two rows further north.", "", OMP, "╰─ for the beds:",
                   "   - tulips to the north", "   - beans by the fence"], 0),
    "omp working": ([" move the tulip bed north", "", "╭" + "─" * 60 + "╮",
                     "│ $ npm run plant" + " " * 44 + "│", "╰" + "─" * 60 + "╯", "",
                     "  ⎋ Running the planting script", OMP.replace("π", "⠼ 12s"), "╰─"], 0),
    "omp command list": ([" The bed is two rows further north.", "", OMP, "╰─ /",
                          "❯ ✏  prune             Cut back a bed",
                          "  🛡  plant             Add a row to the plan",
                          "  🎛  water             Set how often"], 0),
    "gemini login": (["Please visit the following URL to sign in:", "",
                      "https://accounts.example.org/signin?code=1234", "",
                      "Enter the authorization code:"], 0),
}


# The foreground process tmux reports, by the first word of the screen's name.
COMMANDS = {"claude": "claude", "codex": "codex", "gemini": "node", "antigravity": "agy",
            "freehand": "python", "opencode": "opencode", "omp": "bun", "server": "uvicorn",
            "vim": "vim", "pager": "less", "python": "python3", "system": "htop"}


def command(name: str) -> str:
    return "bash" if "exited" in name else COMMANDS.get(name.split(maxsplit=1)[0], "bash")


def main() -> int:
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    with ThreadPoolExecutor(4) as pool:
        got = {name: list(pool.map(footer.read, [footer.last_rows("\n".join(rows))] * runs,
                                   [command(name)] * runs))
               for name, (rows, _) in SCREENS.items()}
    for name, (_, want) in SCREENS.items():
        miss = "" if set(got[name]) == {want} else "  <"
        print(f"{name:<28} want {want:>2}  got {got[name]}{miss}")
    right = sum(n == SCREENS[name][1] for name, ns in got.items() for n in ns)
    print(f"{right}/{runs * len(SCREENS)} exact")
    return right != runs * len(SCREENS)


if __name__ == "__main__":
    raise SystemExit(main())
