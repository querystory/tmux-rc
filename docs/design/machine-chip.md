# The machine chip and filter

Status: implemented (`web/m/machines.js`, the `.mach-chip` rules in `web/m/style.css`).

With peers (multi-machine.md) a pane's machine showed only as the `lab:` in its session's
name. Now a peer's pane wears a chip naming its machine, and the filter menu narrows by
machine.

## Decision

- **Only peers' panes get a chip.** The hub's own panes stay bare, and with no peers
  configured nothing changes anywhere: `/api/state` lists no machines, so no chip, no menu
  section and no lens draws.
- **The chip replaces the prefix where it shows.** Rows, the sidebar, its hover card, the
  Needs-you cards and the pane header ("qs / Claude · lab") show `main` beside the chip;
  search, tooltips and session headings keep `lab:main`.
- **Style: an outline chip with square corners and a small Lucide `server` icon**, in the
  machine's colour (a mock compared it with the two styles below and picked it). The
  account chip beside it is a round, filled tint with a dot, so the two never read as one
  kind. In a sidebar row with both chips the session text shrinks before the pane's name.
  Six colours of their own (`--mach-0..5`), none an account's hue, handed out by the
  peer's place in `TMUXRC_PEERS`, so a machine keeps its colour across reloads and the
  first six never share one. The whole look is the `.mach-chip` rules, so another style is
  a swap there.
- **Offline:** grey, a dashed outline, the server icon struck through and "· offline",
  titled with the error. Through a short drop the machine keeps its panes and its chip
  looks online; once its inventory is dropped it has no panes in the list
  (multi-machine.md), so this shows where the machine itself is named: the filter menu.
- **Filter:** tapping a chip filters to that machine; the pill names it, and its x
  clears it. The filter menu has a Machine section just before Account, multi-select,
  shown only with peers: All machines, the hub as "this machine", then each peer's chip,
  each with its pane count. A phone shows no pill, as for accounts: the filter button's
  count and the list's foot ("3 lab panes of 49 · Show all") say a filter is on. It
  composes with the account, state, agent and search filters, Clear all resets it, and it is the URL's `mach=` beside `acct=`, so a reload
  keeps it. Needs-you panes outside it stay listed, marked as outside, as for accounts.
  The usage strip keeps the accounts that have a dir on a filtered machine, and the graph
  and the dashboard show only the filtered machines' panes.
- **Graph:** a Machine lens (machine, then session), shown only with peers; in the other
  lenses a peer's node carries its machine's name under its own.

## Rejected

- A chip on the hub's panes too: most panes are the hub's, and a chip on each says what
  the absence of one already says.
- A filled tint: it reads as another account next to the tinted account pill.
- A monospace tag: the weakest when offline and in the light theme.
- A colour hashed from the name: two machines often collided in six colours.
- Grouping the list by machine: the session grouping already shows `lab:` sessions together,
  and a third grouping is a setting nobody asked for.
