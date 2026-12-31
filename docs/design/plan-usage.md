# Design: plan usage — Claude, Codex, Antigravity and Gemini CLI limits in /m

Status: **implemented** (`openbus/plan_usage.py`, `openbus/google_quota.py`, `web/m/usage.js`,
`web/m/usage-view.js`).

## Why

A fleet of agents burns subscription limits much faster than one person typing. The
moment that matters is not "you are at 100%", it is "at this pace you hit 100% an hour
before the window resets": that is when you pause a sweep, move work to another account,
or let a pane idle. So the UI shows each window's percentage all the time (atop the phone's
list, after any Pinned group; the sidebar foot on desktop; the collapsed rail leaves it out, as it
leaves out every card's text), as one small card per window (colours below), and the usage view draws the trends.

The session list's strip (the phone's list top, the sidebar's foot) draws the tab bar mock's
"modern pass" card, which the user picked over everything else in it: a 30px ring that fills with what is used, "89% · resets Thu 8:00 PM", and a short line naming
the account and window. The cards sit in one row that swipes sideways and snaps per card,
and the next card peeks in at the edge so the row reads as one that scrolls. Nothing in a card
truncates. The dashboard's Plan usage card is not a strip and keeps its own design, a meter
per window with each wide one's trend (below): a card there was tried and taken back the same
day, because the dashboard is where the detail belongs.

This replaced three earlier designs, and each one taught something.
- **Sparklines** (24px, in the sidebar's strip) said less than a number does at that size.
- **Bar gauges in a grid**, two to a row under a heading per account, kept everything
  visible but made the strip about 550px tall on a phone with three accounts, two thirds of
  the screen above the list. Compacted to two lines, they still read as "all these charts".
- **One swiped row of bar gauges**, each with its account chip in a corner, cut the third
  gauge off at the edge and repeated the chip at a different spot under every gauge.

The ring card is a single fixed-size object, so a row of them is one line high however many
accounts there are. The peek, unlike a hard cut, says there is more.

**A forecast and a reset never read alike.** "Full in 16h" in the reset's place was taken for the reset, and "full 5:26 PM" for a fact. So everywhere the forecast is "may fill ~Sun 5:26 PM", in red, and the reset "resets Thu 8:00 PM", in grey: clock times rather than countdowns, so the two compare, always with the day (and the date from a week on, when the weekday comes round again). The forecast never hides the reset: a card moves it to the end of its second line, which keeps the strip one row high. A window that reads 100% is full, so it has no forecast.

A reading kept through failed reads is noted once, by the oldest, in the row's last card beside the "+N", rather than on every card.

The dashboard's card draws a meter per window. Its first version showed a bare "68%" and "59m", and that read either way: remaining or used, time left or time gone. So each meter now says "used", the time says "resets", and the bar carries direction itself. The fill is what is used. A faint stretch past it is where the fitted pace ends by the reset. A thin tick marks the even pace (the share of the window already gone), so a fill past the tick is ahead of it. Colour follows the projection, not the current value: amber when it ends at 90% or more, red when it runs out before the reset. That case adds the forecast's line, in the meter's colour, above the reset rather than in place of it: the reset is still when the room comes back, and a forecast without it left no way to plan around the stall. All meters share one flat grid, two to a row, instead of a block per account under a header. The windows differ by plan (Claude has 5h, 7d and a per-model weekly limit, "7d Fable"; a weekly-only Codex plan has one), so per-account rows with fixed 5h and 7d columns left holes and spent a whole row on each header. Packed, Claude's three and Codex's one make a 2×2. Each label carries its provider's icon instead of a header, and the order (provider, then 5h, 7d, per-model) keeps an account's meters together. In the narrowest cells the word "used" drops out so the window name and percentage still fit; the trend line already shows direction there.

### When the phone shows it

Even as one row, the strip sits at the top of the list (under any Pinned group, so a tall one
puts it a scroll down), and most of the time nothing in it asks for anything. So Settings has a Plan usage choice of Auto, On and Off,
remembered per browser like the theme. On is the full strip and Off hides it. Auto, the
default, shows the meters worth a glance and folds the rest into a "+N", the strip's last
card, which opens Plan usage. A meter qualifies when the projection has it full before the
reset (the same `limit_at` that draws "may fill", so phone and server cannot disagree), or
when it is at 50% used or more. The threshold is needed because the fit lags a sudden burst
(see Projection): a sweep started late in a window can burn what is left before the line
catches up, and past half used that remainder is worth watching. Auto once hid every meter
under 70% and the strip with them; a steady week's pace then kept nothing in view, and the
strip came and went with no say in why. Folding instead keeps the count of what is quiet in
sight, and when nothing qualifies the single most urgent meter still shows, so the strip
never stands empty. An unreadable account folds too, named in the "+N"'s tooltip.
The desktop sidebar has room to spare, so it keeps every meter, and the same setting is
one choice in Settings, "Plan usage", that is On (Auto and On, since every meter shows) or
Off. It is the one setting rather than a second, desktop-only one, so a browser that crosses
the breakpoint never shows a strip its other layout was told to hide; someone paying per
token, with no plan limits at all, turns it off once.

On a phone the strip scrolls away with the list instead of staying pinned over it, while the
search row (search and the filter button) stays pinned. The meters are a glance on the way in,
and once the list is scrolled they only cost room; search is what you reach for
mid-list.

The strip's top edge is a seam, as the fleet chart's is: dragged taller, its cards wrap into
rows rather than swipe, so a tall strip shows more cards rather than bigger ones. The height is per browser, like the sidebar's width, and a double-click
restores the natural one. Dragged under one row it closes, which sets the switch Off with
an Undo in the notice, rather than snapping back with a hint. Snapping back fights a
gesture that plainly meant "away", and a zero height would hide the strip somewhere
Settings does not show, so the switch is the only place hidden can live.

The meters wait for the accounts before they first draw. Drawn before them, several
accounts' meters had no strip to fold into yet and stood for a moment as a tall grid
reaching up the sidebar, then collapsed into their row.

### The dashboard panel

A phone's bar says where a window stands but not how it got there, and the sidebar's trend
is a thumbnail. So the dashboard has a Plan usage panel, right under the activity chart:
every meter, whatever the Usage setting, as a trend tall enough to read. It sits under the
chart, not above it, because the activity chart is what the dashboard is for; above it, the
panel pushed the page's main subject below the fold on a phone. Tapping the strip, on the phone or in the
sidebar, opens the dashboard at that panel rather than a sheet of its own, so there is one
larger view to maintain and it sits beside the fleet history it is usually read against.
Tapping the panel opens the usage view, below.

### The usage view: a sawtooth over time

Every meter climbs toward 100% and drops to zero at its reset, so over weeks it is a
sawtooth, and the questions the view answers are about that shape: am I using more than
last week, how often do I hit the 5h wall, when does this window run out. So the view
(#view=usage) draws one chart per window the accounts report (5-hour, Weekly, and Daily for a
Gemini CLI login), stacked to fill the page, with
each account's quota a series in its chip's colour. Codex's week sits in Weekly beside
Claude's, since it is the same question, and so do the model-specific quotas (below). Past windows are the earlier teeth,
muted; the current one is bold and runs dashed on to its reset at the fitted pace. A red
triangle marks each time a window hit the limit, and a hollow one where the current window
will at this pace. Each chart's heading keeps the numbers the strip shows: the chip, the
current %, any forecast, and the reset, with a countdown beside it on a desktop when it is the only time. Every account's chip
here, and its row in the account menu and the touch reading, leads with its provider's
logo ("All accounts" has none): one chart mixes Claude and Codex, and an account named by
its email can be signed in to both, so the name alone left two identical chips. A profile's
logo names the provider in its alt, and its chip's label does too, so a screen reader
tells them apart as well; a Google login's chip already says its tool in words. The colour
dot stays after the logo, since it is the series' colour on the chart; an account without a
profile (a Google login) takes its colour from its place in the list, the same in the menu
as on the chart whatever is picked, and a colour no profile has while one is left (with
all six taken by profiles, colours repeat).

**A quota type is a series, not a chart.** Some plans meter a model on its own: Claude's
weekly limit for Fable beside the plain weekly one, and an Antigravity login's two pools
(Gemini, and Claude with GPT), each its own quota. The first view gave Fable a chart of its
own ("Weekly Fable") and drew each Antigravity pool as if it were a second account, so one
login showed up twice with the same chip. Both were wrong for the same reason a pool was
not a window (Antigravity, below): the question is still "which plan has room this week?",
and one chart answers it. So every quota of a window is one more series on that window's
chart, and an account's quotas share its colour, so one account reads as one family. They
are told apart twice over, never by colour alone: the row says the quota ("Work · Fable"), and
the line's pattern differs. An account's other quotas follow its row, grouped with it so a
wrapping legend never parts them (beside it on a desktop, wrapping within the group when there is no room; indented under it on a phone): each shows its line and quota only ("· Fable"), not the
account's chip again, since the row above already names the account. A provider with one account does not name it: its chip says the
quota beside the provider's logo ("Gemini", "Claude & GPT"), or the provider for its plain one
("Codex"), as its row in the account menu does; an email repeated on every row said nothing and
truncated differently on each. A provider with several keeps each account's chip, its quota
after it. Each row leads with its line, so the lines align whatever the chips' widths. The
patterns: an account's primary quota is solid, and only its others are patterned (dotted,
dash-dot, long dashes, then dash-dot-dot, `DASHES`), so the pattern itself says "a model's own
quota". The primary is the plain quota, or a Google login's own Gemini pool, so Antigravity's
Gemini is solid and "Claude & GPT" dotted; it is read off the quota names /api/usage sends, in
one comparator (`byQuota`). An account with no primary (Gemini CLI's Pro and Flash) has its
first quota solid. Each row draws its
line as its key. The account filter still saves its picks by row, a Google login with its
family ("<login> Gemini"), and its menu picks or drops a login's rows together; a login counts
as picked by any family's key saved for it, reported now or not. So a pick
saved before this still works, with nothing to migrate. One kind cannot be read once its row is
gone: an old pick of a dir-named Gemini CLI login's family with a "/" in it (a resource-style
model name), which from the key alone looks like a login in a dir inside that one's; it applies
again when that row reports, and is not guessed at meanwhile. A pick made now saves the same row keys
the old view read (a rollback keeps every pick whose row the old view finds reported), plus the
login's own id, so it holds while the login reports only an error, and, in a second key, which
rows it was picked with, so dropping it drops them all even while they are not reported. Migrating saved picks to one id per login was tried first and dropped: each way of
reading a family off the end of an id guessed wrong in some case. The quota comes from what `/api/usage` already says, a Google row's `family` or the
model after a window's length ("7d Fable"), so no server field was added. Splitting Claude's
row by model on the server, as Google's are, was rejected: the strip and the dashboard name
a meter by its window and would have needed the same change for no gain there.

**A tap picks one quota out.** With every quota on one chart a busy week is a tangle, so a
tap on a row (the chip, or anywhere on a phone's row) picks its quota out: its lines go bold,
the bands follow it, every other series and row fades, and the touch reading and tooltip
name it alone. A second tap lets go. The same tap works with a mouse, and there is no hover
state to learn. The account filter still decides which accounts are drawn at all.

**One range control, not arrows per chart.** The first version stepped each meter back
one window at a time with arrows in its corner. A week's trend at a time cannot show a
month's pattern, a dozen arrows were a dozen controls for one question ("how far back am
I looking?"), and nothing said what time a chart showed. So there is one segmented control
at the card's top right (1d, 7d, 30d, All; the Activity chart's control and look) and,
beside it, the range in words: "May 17 – Jun 21 · last 30 days". The charts share one time
axis and one zoom, so a wheel zoom or a drag on any of them moves all three and the words
follow ("8 days shown"). Each range also runs on past now by a fifth of itself (at least
six hours), so the forecasts show without a short range spending its width on the future.

**Bands for one account's windows.** Behind the lines, the current window is shaded a
light blue from its start to its reset (not amber, which the app uses for "needs you"), and the windows before it alternate clear
and grey (clear first, against the blue), so "where we are in this window, and how it is going" reads before any line does.
A chart holds several accounts whose windows start and end at different times, and bands
for all of them overlapped into mush, so the bands follow one quota per chart: the
fullest by default, or the one picked out (above). Its lines go bold and the others step
back. A window's band runs from its start to its
reset, but a quota sometimes resets early: when the samples fall from well up to near 0
before the scheduled reset, the band ends at the fall and a fresh one starts there. A
stretch with no known window (a 5h quota not yet opened, a gap in the history) is left
unshaded rather than guessed at. A one-line key under the charts names the shading and the dashes.

**Which accounts: the view's own pick.** A filter button beside the range opens the same
menu the list's account filter uses (its markup and styles: a check on each pick, "All
accounts" when none is), several at once and open while picking. It keeps its own
selection, per browser, rather than the list's `acct=`. Sharing it was tried first, so one
choice scoped both, and it was wrong in use: narrowing the charts to one plan to read it
also hid every other account's panes from the list, which is not what anyone picking a
chart meant. The menu lists an account once, however many quotas it has. A chart the pick
empties (5-hour with only a weekly-only Codex picked) collapses to
one line saying so, rather than vanishing and shifting the others, and band focus picks
among the shown accounts only. On a phone this button sits in the view's title bar, where every
other card view puts the list's filter, and the list's filter is left out: two funnels, one of
which filtered panes the screen does not show, read as a bug. The view's own pick covers what the
list's agent filter did here, since every account belongs to one tool.

**A chart per window type, not per account.** A per-account chart overlays its 5h teeth
on the weekly line they feed, which reads well for one account and badly for three; and
the comparison people make is across accounts on the same limit ("which plan has room
for this sweep?"). Grouping by window keeps every y axis meaning the same thing.

**The tooltip reads the samples, not echarts' nearest point.** Every series has its own
sample times, so echarts' per-series nearest point would show different instants side by
side. The tooltip interpolates each meter at the pointer's time instead.

**A phone scrolls, like the page it is.** The first phone layout showed one chart at a time
behind window tabs. That was a control where none was needed, and each chart came out tall
and thin, the wrong shape for time. Now the charts stack as they do on a wide screen and
the page scrolls. Each chart is landscape, about 180px tall at 390px wide, with its
legend as a small table above it: a row per quota with the chip, the quota, its line, the %, and one
status (the filter menu, by contrast, lists each account once).
5-hour fits on the first screen and Weekly is a scroll away. A drag on a
phone's chart scrolls the page rather than panning it, because a stray pan once pushed
the charts into the empty forecast. Zooming on a phone is the range control and the slider
under the last chart.

**Data.** `/api/usage?past=<days>` adds, per window, the windows that ended in those days,
each with its samples thinned to the same 120 points as a current window. The view asks
for 30 days (All asks for every window, `past=Infinity`), so 1d, 7d and 30d switch without a fetch; a month
of three accounts' meters is about 150 KB. Only the view asks: the strip polls the same
endpoint every minute without it. The read is bounded by time, which is what the range
control speaks in, rather than by a count of windows. Windows are still told apart by
their reset time rather than stored as records: a reset that moves by an hour or less
between reads is the same window, since no two windows reset closer than five hours apart.

The charts are the app's vendored ECharts, styled as the Activity chart is, and load only
with the view. Hand-drawn SVG was tried first, as small sparklines, and had no axes, no
zoom and no exact values; those are what a chart library is for.

The sidebar strip stays. It is the only place the limits show while a pane is open, and both
draw from one renderer (`renderUsage`), so the panel is a size and a flag, not a copy.

### Usage over time: the heatmap instead (#377)

Issue #377 proposed keeping usage history long term and charting burn against running
agents, to answer what a busy day costs. The mocks tried hand-drawn line and scatter charts
of exactly that, and a heatmap of hour of day by date. **The heatmap was chosen and the
burn charts were not built**: it shipped as the dashboard's Running by hour card and its own
view (#378), drawn from pane history, which is kept for good. The hand-drawn charts were
rejected as janky next to the app's own charts, and each would have been one more bespoke
chart to maintain. So what the heatmap shows is when agents run, not what they cost: usage
history is kept (thinned to hourly after eight days, below), but nothing draws burn from it
yet, and cost per agent-hour, burn by tool and the "will this burst hit a limit" question
stay open under #377. The dashboard as a whole is
recorded in [its layout](dashboard-layout.md).

## Accounts, not providers

One person often runs several Claude or Codex logins side by side, each with its own plan.
Claude Code picks its config dir from `CLAUDE_CONFIG_DIR` (else `~/.claude`), Codex from
`CODEX_HOME` (else `~/.codex`). So the daemon finds, for each Claude or Codex pane, the
agent process under the pane and reads just those variables (plus `HOME`) from its
`/proc/<pid>/environ`; every other variable is discarded unread. The one exception decides
whether a blocked card may clear on the meter's reset: the names that sign an agent in
elsewhere (an API key, a token, a cloud backend, Claude's `apiKeyHelper`, a Codex `model_provider` or
`*_base_url`), looked up in the
environment and in the agent's settings files. Each is read only to decide, then dropped,
never kept or sent: a variable counts unless its value means off (`0`, `false`), and a
Codex `model_provider` unless it is `openai`. The agent process, not
the pane's shell, because an inline `CLAUDE_CONFIG_DIR=… claude` sets it only there. The
signed-in accounts tmux-rc lists ([agent accounts](agent-accounts.md)) are always included,
so the strip works with no panes open; the daemon's own environment no longer adds one.

Accounts are deduplicated before anything is fetched, so ten panes on one login cost one
request:

- **Claude** is keyed by `oauthAccount.accountUuid` from the config's `.claude.json`
  (inside an overridden config dir, else `~/.claude.json`). Two config dirs logged into
  one account collapse to one row.
- **Codex** is keyed by its login: a digest of the user id from `auth.json`'s id_token and
  the workspace id beside it (or in the token), read for those alone; no token is used or
  sent. It was keyed by its home at first, to keep the
  Codex path away from the file holding its tokens, but a home changes hands: when
  `~/.codex` was signed in to another login, that login's readings carried on the old
  one's line, so a full meter seemed to fall to 19%, while two homes on one login showed
  as two meters. Homes on one login now fold into one meter with the newest reading. A
  session names the login it ran on in its first line, with the same two ids, so a session
  still running on a home's previous login after a sign-in is not counted for the new
  one. A log from a Codex too old to say counts only if written after the home's
  `auth.json` (the token's `auth_time` was rejected as that bound: a browser that reuses
  its session signs a new workspace in under an old time). On upgrade, a home's readings
  since that write are copied to the login's meter, keeping the folder's rows for a
  rollback, unless a session log of another login was written there since (no saved row
  says whose a reading is, so that home's chart starts over); older ones stay unread rather than be pinned on a login that may not have made
  them. A keyring login has no readable id, so its home still names it.

**omp** can sign in to a Claude plan too, and its use counts against the same 5h and 7d as
Claude Code's. Without it, an account used only from omp panes read as idle, so the strip
could fold it into "+N" while omp burned it. omp ignores `CLAUDE_CONFIG_DIR`: each omp
profile (`--profile`, else `OMP_PROFILE`) keeps its own logins, and may rotate between
several. So rather than read omp's credential store, the daemon asks omp, at most once a
minute per profile its panes run: `omp usage --json --provider anthropic` names each login
by an account id that equals Claude's `accountUuid`. It runs omp the way that pane does
(its executable, and the script bun or a wrapper runs, from the pane's cwd) and with its
`HOME`, since the daemon's PATH need not hold a bun install and a profile's logins live
under that HOME. An omp pane then counts as a pane of
every listed Claude account its profile holds, for the chip and the account filter. Every one,
not a guess at one: which login a rotating profile is on at a given moment is not exposed.
The pane still wears one chip, the first such account's: several chips would claim more
than is known, and the account filter matches the pane on any of them.
Only `--provider anthropic`, since asking every provider takes about 15 seconds against
about one. A request never waits on omp; it reads the last answer, which a failed read
keeps. omp's numbers are not new meters (yet): the account's own Claude meters already
show them, and a Claude login only omp uses would be one that tmux-rc has not listed.

Each row reports the config dirs it was read from, and the UI names it after the account
those dirs belong to. A meter shows just its provider's icon while there is one account
per provider; with several, each card names its account too, ordered by urgency (see
[agent accounts](agent-accounts.md)).

The strip orders every card by urgency alone: already full, then full soonest, then the
highest projected fill at the reset, whatever the account. It once named only the accounts
in use (any pane busy, or active within the hour), most busy panes first, with urgency only
within an account and the idle accounts folded into the "+N". That answered a question
nobody asked: the order looked arbitrary, and the card that most needed a glance could sit
behind a busier account's quiet ones. A limit binds whether or not a pane is on it right
now, so one global order reads at a glance and Auto's fold keeps the row short. The cost is
the sidebar at its default height, where about one card shows: it is now the most urgent
meter, which may be an account no pane is using; dragging the strip taller shows more.
The dashboard's card is unchanged, and still shows every account. Ordering
the strip by the open pane's account was mocked and rejected. It answers "how is the account
I'm on?" in the sidebar, away from the pane, and it reshuffles the strip on every switch.
Putting the open pane's 5h and 7d on its account chip in the header was tried and removed:
it crowded the header, truncated the pane title, and a red percentage there read as an error.

## Sources, and why each

**Codex: its own session logs.** Every `token_count` event in
`<home>/sessions/YYYY/MM/DD/*.jsonl` carries `rate_limits` with `used_percent`,
`window_minutes` and `resets_at`. No token, no network, and the numbers are exactly
what Codex itself was told (which login they belong to is read locally from `auth.json`,
under Accounts above). Fragile, undocumented points: the slot names lie (a
weekly-only plan reports its week as `primary`, with no `secondary`), so windows are named
by `window_minutes`; older builds sent `resets_in_seconds` instead of `resets_at`; and a
`limit_id` other than `codex` is a different meter and is skipped. Logs reach hundreds of
MB, so only a log's first line (the session's login) and its last MiB are read. Concurrent sessions each write their own log,
so the most recently touched file need not hold the newest numbers: logs are scanned
newest-touched first and the newest event wins, stopping at the first log last written
before that event (it cannot hold a newer one). A sample is
stamped with its event's time, so re-reading the same event adds nothing.

**Claude: the OAuth usage endpoint.** Claude Code does hand `rate_limits.five_hour` and
`seven_day` to statusline commands, but only on stdin to a script the user configures,
per running session; using it would mean asking every user to edit their statusline to tee
a file. Nothing else on disk holds the numbers. So the daemon calls
`GET https://api.anthropic.com/api/oauth/usage` (`anthropic-beta: oauth-2025-04-20`) with
the account's access token from `.credentials.json`. This is undocumented and may change
shape or disappear; the parser reads only `five_hour` / `seven_day` →
`utilization` and `resets_at`, and treats a null window as 0% (not yet opened). A failed
read keeps showing the last reading, marked "as of 6m ago", while it is at most three polls
(15 minutes) old: the endpoint drops the odd request, and a meter that blanks for five
minutes over one dropped request is worse than one a few points behind. Past that the
account reads "unavailable", since older numbers would mislead. A network error (no
HTTP status) is retried once after 2s; an HTTP status is not, as a 401 or 429 will not
change in that time. Per-model weekly limits come
from the `limits` list: each `weekly_scoped` entry naming a model becomes "7d <model>",
with its `percent` and `resets_at`. The response also has `seven_day_opus`-style keys,
but they are null on current plans while `limits` carries the number Claude Code's own
status line shows, so `limits` is the one read; any model it names appears, none is
hardcoded.

The token is read in-process per request and never logged, returned, or put in argv;
failures log only the exception type, since an HTTP error's text could echo request
details. An expired token is not refreshed — Claude Code owns that file, and a second
writer racing it could log the user out — it just reads "unavailable" until Claude Code
refreshes it. macOS keeps these credentials in the Keychain, not a file, so there Claude
reads unavailable; the daemon is deployed on Linux.

**Antigravity and Gemini CLI: Cloud Code's quota.** Both CLIs talk to Google's Cloud Code
service (`cloudcode-pa.googleapis.com/v1internal`), and both ask it how much is
left. Both calls are undocumented, in the same risk class as Claude's endpoint: a changed
shape reads "unavailable", never 0%. Used is `1 − remainingFraction`.

`agy` calls `retrieveUserQuotaSummary` on the `daily-` host, the source of its own `/usage`
screen. It answers with a group per pool of models (Gemini, and Claude with GPT), each with
a `5h` and a `weekly` bucket holding `remainingFraction` and `resetTime`. What it answers
depends on the client's name. A User-Agent without "antigravity" is refused, and the Gemini
group is left out, with no error, unless the name is `antigravity/cli/<version>` with a
recent version. So the daemon sends `tmux-rc antigravity/cli/<version>`, its own name beside
the version whose answer it was written against. When Google raises that floor the Gemini
group goes missing again; then Gemini falls back to `fetchAvailableModels` and the log says so.

We read only `fetchAvailableModels` at first, and it misled twice. It gives each model one
fraction, the tighter of its limits, so the weekly limit was invisible until it was the one
that bound, and we wrongly took that to mean Google had no weekly figure. And it reports the
Claude models untouched while their pool is spent, so the meter read 0% with agents blocked.
That is why only Gemini falls back to it: no Claude reading is better than a false one.

Gemini CLI calls `retrieveUserQuota` with its Code Assist project (`GOOGLE_CLOUD_PROJECT`,
else the one `loadCodeAssist` assigns the login) and gets a bucket per model, with the same
two fields and no window length. An untouched quota resets one full window from now, so its
window is named by the shortest of 5h, 1d and 7d that fits the time to its reset, and no
shorter than the open window was already read as, since a weekly quota's last hours also fit
in 5h. A quota first read late in its day can be named 5h until it resets; after that it
reads 1d. The agy fallback is named the same way.

**One series per pool, not per model.** Antigravity offers about twenty models that draw on
two pools. A meter per model would be twenty identical cards; the single most constrained
bucket would hide the decision the meters exist for ("Gemini is spent, switch this pane to
Claude"). Claude and GPT models share a pool, so they are one series, "Claude & GPT": two
would show the same numbers twice. Gemini CLI's buckets are per model, so each family is one
meter at the lowest fraction among its models, which keeps a series stable when a model is
added or renamed.

**A family is a series, not a window.** The first cut named each pool's window "5h Gemini",
as Claude's per-model weekly limit is "7d Fable", and the usage view then drew a chart per
pool ("5-hour Gemini", "5-hour Claude", "5-hour GPT"), each one line on its own. That was
wrong in use: an Antigravity pool is a five-hour quota like any other, and the question is
the same one the 5-hour chart answers ("which plan has room?"). So `/api/usage` reports a
Google login as one row per family, with a `family` field and plain "5h" / "1d" / "7d"
windows; the strip, the dashboard and the usage view name the row "Antigravity · Gemini"
and draw it as one more line on the ordinary chart. History still stores a pool's samples
under "5h Gemini" (provider, email, window), so the family survives a restart without a
column of its own; `by_family` splits them when reporting.

**An untouched pool is not started, and an unused family is not shown.** A pool nobody has
drawn on reads 100% left with a reset exactly one window from now, and that reset rolls
forward on every read: no window has begun. Shown as is, it put "0% · resets 4h55m" on the
chart for every pool, with a countdown that never arrives. So a pool at 100% left is stored
as a window not yet opened (no reset), as Claude's null windows are, and reads "not
started". And agy reports every family it serves, so a Gemini-only user saw Claude and GPT
pools at 0% beside the one in use, as noise. A family is reported only while its window has
started, or it read above 0% in the last 30 days (the usage view's range), so the Claude
pool appears the first time agy draws on it and stays while its history is worth charting.
The strip, dashboard and usage view all read `/api/usage`, so the rule holds in each. Gemini CLI's buckets are per model, so its families come
from the model id ("gemini-2.5-flash-lite" is "Flash Lite") and every Pro version shares
one meter. A model with no reset time (Antigravity's autocomplete) has no plan limit and is
left out.

**Accounts and tokens.** Neither CLI documents a config-dir override for its login: `agy`
keeps one Google OAuth token in the OS keyring (go-keyring: service `gemini`, user
`antigravity`), Gemini CLI one in its keytar slot (`gemini-cli-oauth` / `main-account`), or
in `~/.gemini/oauth_creds.json` on older builds or with file storage forced. So there is one
usual account per CLI per machine; `agy`'s further accounts, each a dir it is pointed at by
undocumented switches ([agent accounts](agent-accounts.md#antigravity)), each keep a token
file there, read the same way. Each is keyed by the login's email (from agy's item, or Gemini CLI's
`google_accounts.json`), so a different login is a different series. The keyring is read over
the Secret Service's D-Bus API (`jeepney`, pure Python) in a plain session on the user's own
bus; a locked item is left alone, since unlocking would prompt on the desktop. The token is
used in-process like Claude's, never logged, and never refreshed: the CLI owns it. `agy`
renews its token while it runs, so with no `agy` pane an expired token takes the account off
the strip rather than leaving an "unavailable" meter nobody can act on; with a pane it reads
"unavailable" until `agy` renews it.

Gemini CLI's logins have no profile (accounts.py manages config dirs, and these logins
have none), so the server names each by its email, and the UI shows it only when a provider
has several, as it does profiles; Antigravity's are profiles, one per dir. A pane on gcloud ADC (`AGY_ADC_AUTH=true`) is not on the
personal login and is not metered: it bills a Google Cloud project, and Cloud Code's quota
API refuses ADC without a quota project that has the private API enabled. The quota is read
at most every CLAUDE_TTL per login, and agy itself polls about once a minute.

## Polling and storage

A background loop runs every minute: discovery and Codex logs are local and cheap. The
Claude endpoint is called at most every five minutes per account, which is gentle for an
undocumented endpoint and fine for windows measured in hours. Samples go into the existing
history database (a `plan_usage` table keyed by provider, account, window and time) rather
than a new store, so the trend survives restarts under the same permissions and migrations
as the fleet chart. Raw samples are kept for eight days (the longest window plus a day), so
a current window's trend and projection see every poll. Past that they are thinned to the
last sample of each hour, per window, rather than deleted: an hour is fine enough to see
how a past window climbed and when it hit the limit, and keeps a year to about eleven
thousand rows per meter (8,500 hourly ones, plus eight days of five-minute ones). Old
samples of a window not yet opened are dropped: they say only "0%", and no past window can
be drawn from them. The hour is split by window as well, so the final reading of a
window that reset mid-hour survives, and its first sample at the limit is kept rather than
its last, so "hit the limit" keeps the time it was hit. Thinning scans every old row, so it runs once an hour,
not on every poll. The long history is also the base for correlating burn with running
agents (#377). The UI fetches `/api/usage` once a minute; it is a separate endpoint,
not part of the `/api/state` long-poll, because that one returns on every pane change.

## Which sessions

A meter says how much of the plan is gone, not what took it. Neither Claude's endpoint nor
Codex's gives a breakdown, but both CLIs record every model call in their transcripts, so the
daemon adds those up per session (`openbus/spend.py`). Under the charts, "By session" stacks
the sums on the charts' own axis and lists each session's share of the span on screen.

- **It is always there, under the charts, for the fullest account.** An earlier version opened
  only when a Claude row was picked, and nothing on screen said so: it went unfound. A link in
  the span line jumps down to it, its own buttons switch account, and picking an account's row
  (or, with a mouse, its line) switches to it too. A phone's tap on a line stays the reading it
  always was.
- **Claude and Codex.** Codex reports a running total after each call (`token_count`); a count
  is keyed by its thread and total, so a repeat, or a copy in a resumed thread's rollout,
  counts once.
- **Work nobody sat at is one row per folder.** `codex exec` (review bots) and `claude -p`
  start a session per run, hundreds a night: as separate rows they would sink into "Other"
  and the meter would look unexplained. Grouped by the folder they ran in, with a run count,
  they name the worktree that drove it, and the label says what share ran with no pane.
- **The unit is list-price dollars, as a weight.** The plans' formulas are not published, and
  raw tokens overrate cache reads. It is for shares, never a bill. Codex calls are priced at
  one reference rate whatever the model, as its rollouts' models change faster than a price
  table would. All models count, so a model's own quota (Fable) is a part of the account's.
- **Only this machine's sessions count**, as the label says. Scaling them up to the meter would
  charge them for use from elsewhere.
- **Helpers count for the session that started them**, the one a person can open; a session
  links to the pane whose card was last read from its transcript.
- **A Claude call is counted once per account, for the first file that holds it.** So a session
  moved to another account also counts there for the calls it copied, and a fork may be
  credited with its parent's. Telling the original apart needs file creation times, which was
  not worth the code.
- **Transcripts are read on request, then only what was appended.** They run to gigabytes: the
  first look at a week takes seconds, the next ones a fraction of one.

The digest (`scripts/digest.py`) reads transcripts and prices calls through the same module.

## Projection

A least-squares line over the current window's samples, plus a 0% anchor at the window's
start (`resets_at − length`; both windows restart from zero), extended from now to the
reset. The latest value is held until now: Codex writes an event on every turn, so silence
means no use, and without that point a quiet afternoon would leave a "may fill" forecast
sitting in the past. The slope is clamped at zero since usage never falls inside a window.
The anchor keeps a single sample meaningful (it becomes the window's average pace) and
stops one noisy reading from swinging the line. A fit over the whole window lags a sudden
burst, which we accept: it is meant to answer "at this rate", not to forecast. The server
computes it, so it is tested in Python and phone and desktop agree. Only ~120 thinned
samples per window are sent, the sparkline's width; the fit uses all of them.

The dashboard's sparklines are a few lines of inline SVG rather than ECharts:
four 24px trends do not justify loading a chart library on screens that otherwise would
not. The usage view, which is about the charts, loads it.
