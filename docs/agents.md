# Supported agents

tmux-rc reads what a pane shows, so any terminal agent gets a card. How much more works
depends on the agent. Support comes in four levels, each building on the one before:

1. **Seen and answerable.** Its state and questions show on a card, and a tapped answer lands.
2. **Named.** Its own name and icon, and a place in the **+** menu.
3. **History and resume.** Past conversations are listed and resumable, and come back after
   a reboot.
4. **Accounts, usage and moves.** Several accounts, plan usage shown, and conversations
   moved between accounts.

A level marked "with the PR" takes effect when that pull request merges; until then the
agent is not at that level. Extras from a higher level, such as plan usage, are listed
under what works.

| Agent | Level | What works | What doesn't yet | Pending PR |
|---|---|---|---|---|
| Claude Code | 4 of 4 | Everything | | |
| Codex | 4 of 4 | Everything | | |
| omp | 3 of 4 | History, resume after a reboot; its use counts toward a matching Claude plan's usage | Several accounts, moves | |
| Freehand | 2 of 4 | Its past conversations are indexed, and side by side resumes one | Back after a reboot: tmux-rc can't yet tell which conversation a pane runs | |
| Antigravity | 2 of 4; 3 with the PR | Plan usage; with the PR, history and resume after a reboot | Several accounts, moves | [#904](https://github.com/querystory/tmux-rc/pull/904) |
| OpenCode | 2 of 4 | Its past conversations are indexed; Resume opens its own picker | Back after a reboot | |
| Gemini CLI | 2 of 4 | Plan usage; Resume opens its own picker | Indexed history, back after a reboot. Google ended it for consumer plans in June 2026, so no new work is planned | |
| GitHub Copilot CLI | 2 of 4 with the PR | Name and icon; Yes and "don't ask again" land | A tapped No may only move the highlight: check it, then press Enter in the Keys row. Side by side misnames it | [#907](https://github.com/querystory/tmux-rc/pull/907) |
| Qwen Code | 2 of 4 with the PR | Name and icon; permission and multiple-choice taps land | An error can show as a question | [#908](https://github.com/querystory/tmux-rc/pull/908) |
| pi | 1 of 4 with the PRs | Its state and questions; Yes and No land | The card calls it omp | [#906](https://github.com/querystory/tmux-rc/pull/906), [#912](https://github.com/querystory/tmux-rc/pull/912) |
| Goose | 1 of 4 with the PR | Permission taps land | Not named; the card leaves out the command it asks about | [#912](https://github.com/querystory/tmux-rc/pull/912) |
| Cline | 1 of 4 with the PR | Permission taps land while its spinner moves | Many permission boxes show no buttons; not named | [#909](https://github.com/querystory/tmux-rc/pull/909) |
| Mistral Vibe | 1 of 4 with the PR | Permission taps land while its spinner moves | Multiple choice lands about half the time; not named | [#909](https://github.com/querystory/tmux-rc/pull/909) |
| Hermes Agent | 1 of 4 with the PR | Permission taps land while its spinner moves | Multiple choice shows but can't be tapped; not named | [#909](https://github.com/querystory/tmux-rc/pull/909) |
| Grok Build | 2 of 4 with the PR | Name, icon and a place in the **+** menu; installs with x.ai's unified installer | That installer also adds `agent` and `cursor-agent`, so tmux-rc names Grok only by `grok` or `gork` | [#931](https://github.com/querystory/tmux-rc/pull/931) |
| Devin, Amp, Droid, Kiro, Auggie | Named, untested, with the PR | Name, icon and a place in the **+** menu, from each vendor's docs | Never run here: each needs a vendor account, so no level is claimed | [#927](https://github.com/querystory/tmux-rc/pull/927) |

**Tap, don't type, to answer a permission box.** In most agents the box ignores typed
words, and the Enter after them accepts the highlighted answer, usually Yes. Claude Code is
the exception. Today nothing stops such an Enter; once
[#911](https://github.com/querystory/tmux-rc/pull/911) merges, tmux-rc holds a typed message
while it sees a pick list open, which needs its model reads on.

Levels 1 and 2 are where a new agent starts, because they need only the screen and one
entry in the shared agent list (`web/m/agents.js`). Level 3 is added only where an agent
resumes a given conversation with one documented command, and level 4 only where an agent
keeps its login in a folder of its own, so a second account is a second folder rather than
an undocumented switch.

## Not yet supported

Each of these was tried on the real program unless noted.

- **Crush:** no tap lands. It shows the highlighted answer only by colour, which tmux-rc
  does not read. Its own keys work from the Keys row.
- **Kimi Code:** its permission box shows no buttons. It marks the first row with a symbol
  the option check does not know.
- **Kilo:** the highlight is only a colour, as in Crush, and it is usually read as
  OpenCode, which it is built on.
- **OpenClaw:** its questions show with #909, but its highlight is not recognised, so taps
  do not land.
- **OpenHands:** left out. Its own docs say it is no longer actively maintained, and its
  documented install crashes at start.
- **Aider:** not planned while its releases have stopped; the last was in February 2026.
- **Cursor:** no separate entry. cursor.com/cli now points to x.ai's unified installer, and an
  installed Cursor CLI switches its `agent` and `cursor-agent` links to Grok Build's binary on
  first use, so the Grok Build row covers it.
