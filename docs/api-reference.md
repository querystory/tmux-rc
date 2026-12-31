---
title: API reference
---

The HTTP API runs on your own tmux-rc daemon. Its default address is
`http://127.0.0.1:18030`; use your authenticated tunnel address when connecting remotely.

## Machine-readable reference

`GET /openapi.json` describes the exact version you are running. The interactive pages
(`/apidocs` Swagger UI, `/apiredoc` ReDoc) are off by default because FastAPI's pages
load JavaScript from a third-party CDN on the origin that controls your terminals; set
`TMUXRC_API_DOCS=1` in the daemon's environment and restart to serve them. The public
documentation website does not proxy your daemon's API.

## Endpoints

Every pane endpoint takes a tmux pane id (`%3`); `send` also accepts `session:window.pane`
or the pane's label. Agents and scripts should start with `/api/digest`; `/api/state` is
shaped for the phone and carries only the events new since the last parse.

### Read the fleet

| Endpoint | Purpose |
| --- | --- |
| `GET /api/digest` | Per pane: headline, activity, idle time, pending question, idle summary, recent events. The one call that gives the whole picture |
| `GET /api/state` | The phone's deck; `?v=<version>` long-polls until something changes (~25s). Add `bg=1` when nobody is looking (a hidden tab, a script), so the poll doesn't count as a viewer |
| `GET /api/panes/{id}/events` | A pane's activity log ([design](design/activity-log.md)) |
| `GET /api/panes/{id}/prs`, `/prs/diff?repo=&number=&at=&path=` | The lines each of a pane's pull requests changes, by file; the changed lines of one file ([design](design/pr-lines.md)) |
| `GET /api/panes/{id}/snapshots`, `/snapshots/{snap_id}` | Saved screen captures; the second returns one as text |
| `GET /api/panes/{id}/live` | Current colored frame; long-polls with `?frame=` |
| `GET /api/panes/{id}/history` | Colored scrollback rows above a live frame (`?before=&lines=`) |
| `GET /api/history` | Fleet activity over time; `?before=<epoch ms>` pages back |
| `GET /api/history/panes?since=<epoch ms>` | Each pane's state runs since then, within a day ([design](design/activity-by-pane.md)) |
| `GET /api/usage` | Each Claude and Codex account's plan windows, trend and projection ([design](design/plan-usage.md)) |
| `GET /api/usage/sessions` | Which sessions a Claude or Codex account's plan usage came from: `provider` (`claude` or `codex`), `dir` (one of the account's `dirs`), `since` and `until` in epoch ms ([design](design/plan-usage.md#which-sessions)) |
| `GET /api/prs` | The pull requests that come from the panes ([design](design/pull-requests.md)); `of`, a link, repeated, for only those |
| `GET /api/prs/diff` | The changed lines of one file of one, out of local git |
| `POST /api/prs/explain` | What one does and how, in the model's words, from its title, description and diff; `at`, the diff range the page shows |
| `GET /api/prs/shot` | One of CI's screenshots of one, out of local git: before, after or the difference |
| `POST /api/prs/resume` | Resume the closed session one came from, in a new window |
| `GET /api/recent` | Panes last opened, and scratch pages last opened or changed; `/api/state`'s `scratch_rev` moves when the default five scratch rows do |
| `GET /api/version` | Web-asset hash plus feature flags the client gates on (`live_enabled`, `docs`, `scratch`) |

### Act on a pane

| Endpoint | Purpose |
| --- | --- |
| `POST /api/panes/{id}/send` | Type text or keys, including an answer to the pending question |
| `POST /api/panes/{id}/compose` | Send a draft of text and files (any type, 50MB each); a file goes in as a path the agent opens |
| `POST /api/panes/{id}/uploads/{upload}` | Append a slice of a draft's file, sent ahead because a tunnel caps each request at ~7 MB; the draft's `upload` field names it before the (empty) file part it fills |
| `POST /api/panes/{id}/image` | Attach one image (clipboard paste, falling back to a path) |
| `POST /api/panes/{id}/click`, `/wheel` | Mouse click and scroll for apps that take them |
| `POST /api/panes/{id}/fit` | Fit the pane's window width to the phone ([fit width](design/fit-width.md)) |
| `POST /api/panes/{id}/select` | Record opening the pane and focus it in tmux on the host; `?follow=0` (Settings, Desktop follows phone off) skips the focus, so voice and chat "here" stays tmux's active pane |
| `POST /api/panes/{id}/rename` | Rename the pane, its session, or both |
| `POST /api/panes/{id}/pin` | Pin the pane's session to the top of the list, or remove the pin named by `unpin`, the card's `pinned` in `/api/state` (when it was made). Both send the card's `birth`; Pin sends no `unpin`, or `null`. Scratch pages have their own, `/api/pins` |
| `POST /api/panes/{id}/close` | Kill the window that contains the pane |
| `GET`/`POST /api/panes/{id}/expunge` | Preview, then kill the window and delete the agent session's local files ([design](design/expunge.md)) |
| `POST /api/panes/{id}/move`, `/exit` | Resume the agent session on another account, or port it between Claude Code and Codex; type `/exit` into the pane an account move left behind ([design](design/agent-accounts.md)) |
| `GET /api/panes/{id}/handoff/options`, `POST .../handoff/preview`, `POST .../handoff` | What a pane can hand off and to which agents; write an editable brief, or with `paste` take the newest turns word for word (each cut to 8,000 characters, all within 10 kB), with no model writing it; start the chosen agent on the reviewed brief ([design](design/cross-harness-handoff.md)) |

### Sessions, accounts, workspace

| Endpoint | Purpose |
| --- | --- |
| `GET /api/launchers` | The **+** menu's entries (labels only; commands stay in the daemon, `TMUXRC_LAUNCHERS`), and `more`: each known agent that is missing and can be installed now, with its install command to show |
| `POST /api/agents/{name}/install` | Install a missing known agent, by name only, in a new `install-<name>` session (`install-<name>-2` and on beside an earlier one; the answer names its `pane_id`) ([setup](agent-setup.md)) |
| `POST /api/windows`, `POST /api/sessions`, `GET /api/sessions/dirs` | Open a window or session running a configured launcher; directory suggestions |
| `POST /api/help` | Start the Catch up session, or start it afresh in its pane once it is done, and answer with its pane and scratch page, and whether a run already working has drawn it ([design](design/help.md)) |
| `POST /api/launchers/models` `{launcher, cwd}` | The models a side-by-side entry may name |
| `GET`/`POST /api/side-by-side`, `POST /api/side-by-side/source` `{cwd}`, `/repos` | The runs, each entry with the scratch pages its agent made (`pages`), else its closing message (`reply`); start one, `{cwd, prompt, entries: [{launcher, model?}]}`; the commit one would start from and what is uncommitted ([design](design/side-by-side.md)) |
| `POST /api/side-by-side/{run}/{entry}`, `.../{run}/pick`, `.../{run}/continue`, `.../{run}/commit`, `.../{run}/read`, `.../{run}/review` `{launcher, model?, account?, transcripts?}` | How much of an entry's work is committed to its branch, committed elsewhere or uncommitted, from git; record the pick; go to the pick's pane, or open its session again in a new window; commit an entry's leftover work to its branch; ask a model where the results agree and differ (one paid call); send an agent to review them |
| `POST /api/teleport` | Continue a claude.ai/code session in a new window: `{cloud, session, account?}`, where `cloud` is the session's link or id ([design](design/teleport.md)) |
| `GET`/`POST`/`PUT /api/accounts`, `/accounts/login`, `/accounts/default` | Agent accounts, their sign-in windows, and turning their animations off |
| `GET`/`POST /api/restore`, `POST /api/restore/dismiss` | Offer and restore the workspace of a dead tmux server ([design](design/reboot-restore.md)) |
| `POST /api/stale/stop`, `/stale/resume`, `/stale/forget` | Stop ticked stale sessions keeping each resumable, resume one, or drop its Resume ([design](design/stale-sessions.md)) |
| `GET /api/stale/turns?session_id=&n=` | The Old sessions reader: the last `n` turns of a session in that view, tool calls one line each, and whether more are left |
| `GET /api/export?part=…` | The parts named (repeat `part`; none means only what every archive carries), as a `.tgz`, like `tmux-rc export`'s flags |
| `GET /api/export/parts` | JSON: each part's name, label, default and size on disk, what Settings › Export all… shows |
| `PUT /api/history/goal` | The goal line shown on the dashboard |

### Previews and push

| Endpoint | Purpose |
| --- | --- |
| `GET /scratch/`, `POST /api/scratch`, `GET`/`PUT /api/pins`, `GET /api/panes/{id}/scratch`, `GET /api/scratch/{name}/pane`, `POST /api/scratch/{name}/resume` | The [scratch gallery](scratch.md): listing, archive/delete, pins, which pane made a page, and reopening its conversation once that pane has closed |
| `GET /api/push/config`, `POST /api/push/subscribe`, `/unsubscribe`, `/revoke-all`, `/answer` | Web push ([design](design/push-notifications.md)) |
| `WS /api/live-mode` | Live Mode's voice and chat socket ([design](design/live-mode.md)); `?mode=dive` is [Dive mode](design/dive-mode.md) |
| `POST /api/client-error` | Browser-side failure reports, and session list scroll stutters (`kind: "jank"`, no failure), forwarded to telemetry when it is on; boot failures (WARNING) and stutters (INFO) also reach the journal at a log level that keeps them, one of each kind per 10 s ([hint.md](hint.md)) |

The web app is served at `/m/`; its assets also live under `/v/{version}/`, an immutable
prefix so a deploy never runs new code against cached old modules.

For agent-driven coordination, start with [orchestrating agents](agent-orchestration.md).
The [architecture](design/architecture.md) explains how observation and input reach tmux.

## Access

The daemon itself has no authentication. API access can control real terminals, so keep
it on a single-user machine and use an authenticating front end for remote access.
See [remote access](deploy/_index.md). Every state-changing call is audited to the journal
and to telemetry (see [telemetry hints](hint.md)).
