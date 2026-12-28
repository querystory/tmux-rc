"""Behavioural checks for the pure pane helpers in web/m/pane-model.js.

The module is plain ESM with no DOM dependency, so node can import it directly.
Each scenario below is rendered into one .mjs script that imports the module
and asserts with node:assert/strict; a passing script prints nothing, and a
failing one names the scenario in its stderr.
"""

import json
from pathlib import Path

from tests.helpers import node

WEB = Path(__file__).resolve().parent.parent / "web"
MODULE = (WEB / "m" / "pane-model.js").as_uri()

NOW_MS = 1_700_000_000_000
NOW_S = NOW_MS / 1000

IDLE_5_MIN_AGO = {"activity": "idle", "state_since": NOW_S - 300}
IDLE_11_MIN_AGO = {"activity": "idle", "state_since": NOW_S - 660}
IDLE_AT_BOUNDARY = {"activity": "idle", "state_since": NOW_S - 600}
STALE_9D = {**IDLE_11_MIN_AGO, "stale": {"since": NOW_S - 9 * 86400, "rss": 3.1e8}}

# (description, function, args, expected)
CASES = [
    ("constant: parked threshold is ten minutes", "PARKED_IDLE_SECS", None, 600),
    # needsYou
    (
        "needsYou: waiting with nobody named waits on the user",
        "needsYou",
        [{"activity": "waiting"}],
        True,
    ),
    (
        "needsYou: waiting on an external tool is not on the user",
        "needsYou",
        [{"activity": "waiting", "waiting_on": "external"}],
        False,
    ),
    (
        "needsYou: a running pane needs nobody",
        "needsYou",
        [{"activity": "running"}],
        False,
    ),
    # activityClass
    (
        "activityClass: waiting on external shows as running",
        "activityClass",
        [{"activity": "waiting", "waiting_on": "external"}],
        "running",
    ),
    (
        "activityClass: waiting on the user stays waiting",
        "activityClass",
        [{"activity": "waiting"}],
        "waiting",
    ),
    ("activityClass: idle stays idle", "activityClass", [{"activity": "idle"}], "idle"),
    ("activityLabel: quota blocked says when it resets", "activityLabel",
     [{"activity": "quota_blocked", "resets": "2:10pm"}], "Quota blocked · resets 2:10pm"),
    ("activityLabel: quota blocked with no reset read", "activityLabel",
     [{"activity": "quota_blocked"}], "Quota blocked"),
    ("isRunning: quota blocked is not running", "isRunning",
     [{"activity": "quota_blocked"}], False),
    ("matchesFilter: quota blocked is its own section, not just finished",
     "matchesFilter",
     [{"activity": "quota_blocked", "state_since": NOW_S}, ["finished"], NOW_MS], False),
    ("matchesFilter: the blocked filter keeps quota-blocked panes", "matchesFilter",
     [{"activity": "quota_blocked", "state_since": NOW_S}, ["blocked"], NOW_MS], True),
    # isRunning
    ("isRunning: running", "isRunning", [{"activity": "running"}], True),
    (
        "isRunning: compacting counts as running",
        "isRunning",
        [{"activity": "compacting"}],
        True,
    ),
    (
        "isRunning: waiting on external counts as running",
        "isRunning",
        [{"activity": "waiting", "waiting_on": "external"}],
        True,
    ),
    ("isRunning: idle is not running", "isRunning", [{"activity": "idle"}], False),
    (
        "isRunning: waiting on the user is not running",
        "isRunning",
        [{"activity": "waiting"}],
        False,
    ),
    # isRecent (nowMs injected)
    (
        "isRecent: idle for five minutes is recent",
        "isRecent",
        [IDLE_5_MIN_AGO, NOW_MS],
        True,
    ),
    (
        "isRecent: idle for eleven minutes is parked",
        "isRecent",
        [IDLE_11_MIN_AGO, NOW_MS],
        False,
    ),
    (
        "isRecent: idle for exactly ten minutes is parked",
        "isRecent",
        [IDLE_AT_BOUNDARY, NOW_MS],
        False,
    ),
    (
        "isRecent: without state_since, a short idle_seconds is recent",
        "isRecent",
        [{"activity": "idle", "idle_seconds": 30}, NOW_MS],
        True,
    ),
    (
        "isRecent: without state_since, a long idle_seconds is parked",
        "isRecent",
        [{"activity": "idle", "idle_seconds": 700}, NOW_MS],
        False,
    ),
    (
        "isRecent: a non-idle pane is recent however old its state",
        "isRecent",
        [{"activity": "running", "state_since": NOW_S - 86_400}, NOW_MS],
        True,
    ),
    (
        "isRecent: state_since as a numeric string is honoured",
        "isRecent",
        [{"activity": "idle", "state_since": str(NOW_S - 660)}, NOW_MS],
        False,
    ),
    # matchesFilter
    (
        "matchesFilter: attention keeps panes waiting on the user",
        "matchesFilter",
        [{"activity": "waiting"}, ["attention"], NOW_MS],
        True,
    ),
    (
        "matchesFilter: attention drops panes waiting on external",
        "matchesFilter",
        [{"activity": "waiting", "waiting_on": "external"}, ["attention"], NOW_MS],
        False,
    ),
    (
        "matchesFilter: working keeps compacting panes",
        "matchesFilter",
        [{"activity": "compacting"}, ["working"], NOW_MS],
        True,
    ),
    (
        "matchesFilter: working drops idle panes",
        "matchesFilter",
        [{"activity": "idle"}, ["working"], NOW_MS],
        False,
    ),
    (
        "matchesFilter: just finished keeps a pane idle for five minutes",
        "matchesFilter",
        [IDLE_5_MIN_AGO, ["finished"], NOW_MS],
        True,
    ),
    (
        "matchesFilter: just finished drops a pane idle for eleven minutes",
        "matchesFilter",
        [IDLE_11_MIN_AGO, ["finished"], NOW_MS],
        False,
    ),
    # The daemon's stale mark (openbus/stale.py) moves a parked pane from Idle to Stale.
    ("matchesFilter: stale keeps a pane the daemon marked", "matchesFilter",
     [STALE_9D, ["stale"], NOW_MS], True),
    ("matchesFilter: idle leaves a stale pane to Stale", "matchesFilter",
     [STALE_9D, ["idle"], NOW_MS], False),
    ("age: a stale pane's idle time and its memory", "age", [STALE_9D, NOW_MS], "9d · 310 MB"),
    (
        "matchesFilter: none (all) keeps a parked pane",
        "matchesFilter",
        [IDLE_11_MIN_AGO, [], NOW_MS],
        True,
    ),
    (
        "matchesFilter: an unknown filter behaves like all",
        "matchesFilter",
        [IDLE_11_MIN_AGO, ["bogus"], NOW_MS],
        True,
    ),
    (
        "matchesFilter: idle is what no other section holds",
        "matchesFilter",
        [IDLE_11_MIN_AGO, ["idle"], NOW_MS],
        True,
    ),
    (
        "matchesFilter: a running pane is not just finished (each filter is one section)",
        "matchesFilter",
        [{"activity": "running"}, ["finished"], NOW_MS],
        False,
    ),
    (
        "matchesFilter: a pane that needs you is not working",
        "matchesFilter",
        [{"activity": "waiting"}, ["working"], NOW_MS],
        False,
    ),
    (
        "matchesFilter: several states are a union",
        "matchesFilter",
        [IDLE_5_MIN_AGO, ["working", "finished"], NOW_MS],
        True,
    ),
    (
        "matchesFilter: a pane matching none of several states drops",
        "matchesFilter",
        [IDLE_11_MIN_AGO, ["working", "finished"], NOW_MS],
        False,
    ),
    # lastActivity
    (
        "lastActivity: a server-provided last_activity_at wins verbatim",
        "lastActivity",
        [
            {
                "activity": "idle",
                "last_activity_at": 1234.5,
                "updated_at": 9999,
                "idle_seconds": 1,
                "state_since": 1,
            }
        ],
        1234.5,
    ),
    (
        "lastActivity: falls back to updated_at minus idle_seconds",
        "lastActivity",
        [{"activity": "running", "updated_at": 1000, "idle_seconds": 40}],
        960,
    ),
    (
        "lastActivity: an idle pane takes the earlier of that and state_since",
        "lastActivity",
        [
            {
                "activity": "idle",
                "updated_at": 1000,
                "idle_seconds": 40,
                "state_since": 900,
            }
        ],
        900,
    ),
    (
        "lastActivity: an idle pane keeps the fallback when state_since is later",
        "lastActivity",
        [
            {
                "activity": "idle",
                "updated_at": 1000,
                "idle_seconds": 40,
                "state_since": 980,
            }
        ],
        960,
    ),
    (
        "lastActivity: a non-idle pane ignores state_since",
        "lastActivity",
        [
            {
                "activity": "running",
                "updated_at": 1000,
                "idle_seconds": 40,
                "state_since": 900,
            }
        ],
        960,
    ),
    (
        "lastActivity: non-numeric fields are treated as zero",
        "lastActivity",
        [
            {
                "activity": "idle",
                "updated_at": "soon",
                "idle_seconds": None,
                "state_since": "never",
            }
        ],
        0,
    ),
    # shownAt: what the age label counts from, so lists sort by it too.
    (
        "shownAt: state_since wins over a later last_activity_at, matching the age shown",
        "shownAt",
        [{"activity": "idle", "state_since": 100, "last_activity_at": 900}],
        100,
    ),
    (
        "shownAt: falls back to lastActivity without state_since",
        "shownAt",
        [{"activity": "idle", "last_activity_at": 900}],
        900,
    ),
    (
        "newestFirst: a working row (age 'now') sorts above a younger idle one",
        "newestFirst",
        [{"activity": "running", "state_since": 100}, {"activity": "idle", "state_since": 900}],
        -1,
    ),
    (
        "newestFirst: otherwise the youngest age shown comes first",
        "newestFirst",
        [
            {"activity": "idle", "state_since": 900, "last_activity_at": 100},
            {"activity": "idle", "state_since": 100, "last_activity_at": 900},
        ],
        -800,
    ),
    # Sub-agents: only the backend's busy states count, and its `agents` count wins when larger.
    (
        "liveSubagents: keeps running and compacting, drops done, waiting and junk",
        "liveSubagents",
        [{"subagents": [{"label": "a", "state": "running"}, {"label": "b", "state": "done"},
                        {"label": "c", "state": "waiting"}, {"label": "d", "state": "compacting"},
                        "junk", None]}],
        [{"label": "a", "state": "running"}, {"label": "d", "state": "compacting"}],
    ),
    (
        "subagentCount: the canonical agents count when the roster lists fewer",
        "subagentCount",
        [{"agents": 3, "subagents": [{"state": "running"}]}],
        3,
    ),
    (
        "subagentCount: the busy roster when agents is missing",
        "subagentCount",
        [{"subagents": [{"state": "running"}, {"state": "done"}]}],
        1,
    ),
]

# since/age: the one age format both lists show. Units floor, each boundary rolls over.
def idle_since(secs):
    return {"activity": "idle", "state_since": NOW_S - secs}


AGES = ((0, "0s"), (59, "59s"), (60, "1m"), (3599, "59m"), (3600, "1h"), (86_399, "23h"),
        (86_400, "1d"), (-60, "0s"))  # a future state_since clamps to 0s
CASES += [(f"since: {secs}s ago reads {label}", "since", [idle_since(secs), NOW_MS], label)
          for secs, label in AGES]
CASES += [
    ("since: without state_since, falls back to lastActivity", "since",
     [{"activity": "idle", "updated_at": NOW_S, "idle_seconds": 120}, NOW_MS], "2m"),
    # A startup placeholder has no clock yet: no age, never "20735d" since the epoch.
    ("since: with no timestamp at all, reads no age", "since",
     [{"activity": "unknown"}, NOW_MS], ""),
    ("age: a running pane reads now", "age",
     [{"activity": "running", "state_since": NOW_S - 600}, NOW_MS], "now"),
    ("age: an idle pane reads its since", "age", [idle_since(600), NOW_MS], "10m"),
    # A startup placeholder is not yet read: "Summarizing…", not "No recent activity".
    ("panePending: a placeholder card is pending", "panePending",
     [{"activity": "unknown"}], True),
    ("panePending: a parsed card with nothing to say is not", "panePending",
     [{"activity": "idle", "parsed_at": NOW_S}], False),
]

# stillOnPane guards every involuntary exit from a pane. `active` lags a tap by one task, so
# the hash — which moves the instant the user taps — decides whether a pane that vanished is
# still the one on screen. (current hash, pane the caller thinks is on screen, still on it?)
for hash_value, pane_id, expected in [
    ("#pane=%251", "%1", True),
    ("pane=%251&view=terminal", "%1", True),
    # The race Copilot flagged: the URL already names the pane just tapped, so the old pane's
    # disappearance must NOT replace it.
    ("#pane=%252", "%1", False),
    ("#filter=attention", "%1", False),
    ("", "%1", False),
    ("#pane=%251", None, False),
]:
    CASES.append((
        f"stillOnPane: hash {hash_value!r} against pane {pane_id!r}",
        "stillOnPane", [hash_value, pane_id], expected,
    ))

# awaitingLaunch exempts a pane the app itself just created from the missing-pane
# eviction: POST /api/windows returns the id before the watcher has published it, so for
# a beat the pane the user is being sent to is in no state response. The exemption has to
# expire, or a launcher that resolves and then dies on its own would strand them on a
# screen that loads forever. (launch record, pane the caller thinks is on screen, now)
LAUNCH_AT = NOW_MS - 1000
for launched, pane_id, now, expected in [
    ({"id": "%1", "at": LAUNCH_AT}, "%1", NOW_MS, True),
    # A different pane's launch says nothing about this one.
    ({"id": "%2", "at": LAUNCH_AT}, "%1", NOW_MS, False),
    # Still pending well past a poll interval: the watcher's wake is not an interrupt, so
    # a tick already classifying holds the publish up for as long as an LLM call takes.
    ({"id": "%1", "at": NOW_MS - 20000}, "%1", NOW_MS, True),
    # Expired: the pane really is not coming.
    ({"id": "%1", "at": NOW_MS - 31000}, "%1", NOW_MS, False),
    # Nothing has been launched this session.
    (None, "%1", NOW_MS, False),
    ({"id": "%1", "at": LAUNCH_AT}, None, NOW_MS, False),
]:
    CASES.append((
        f"awaitingLaunch: {launched!r} against pane {pane_id!r}",
        "awaitingLaunch", [launched, pane_id, now], expected,
    ))

CASES += [
    (
        "awaitingLaunch: a stalled watcher keeps a launch waiting past its deadline",
        "awaitingLaunch",
        [{"id": "%1", "at": NOW_MS - 600_000}, "%1", NOW_MS, True],
        True,
    ),
    (
        "awaitingLaunch: a fresh state still expires an old launch",
        "awaitingLaunch",
        [{"id": "%1", "at": NOW_MS - 600_000}, "%1", NOW_MS, False],
        False,
    ),
]

CASES += [
    ("paneDeliverable: a pane in state is deliverable",
     "paneDeliverable", [[{"pane_id": "%1"}], "%1", None, NOW_MS], True),
    ("paneDeliverable: a fresh launch is deliverable before state lists it",
     "paneDeliverable", [[], "%1", {"id": "%1", "at": LAUNCH_AT}, NOW_MS], True),
    ("paneDeliverable: an absent launch stops being deliverable at the deadline",
     "paneDeliverable", [[], "%1", {"id": "%1", "at": NOW_MS - 30000}, NOW_MS], False),
    ("paneDeliverable: a fresh launch does not make a different pane deliverable",
     "paneDeliverable", [[], "%1", {"id": "%2", "at": LAUNCH_AT}, NOW_MS], False),
    ("paneDeliverable: an absent pane without a launch record is unavailable",
     "paneDeliverable", [[], "%1", None, NOW_MS], False),
    ("paneDeliverable: a stalled watcher keeps an absent launch deliverable",
     "paneDeliverable", [[], "%1", {"id": "%1", "at": NOW_MS - 600_000}, NOW_MS, True], True),
    ("paneDeliverable: a fresh state expires an absent launch",
     "paneDeliverable", [[], "%1", {"id": "%1", "at": NOW_MS - 600_000}, NOW_MS, False], False),
    ("loadedAssetVersion: reads the module's versioned URL",
     "loadedAssetVersion", ["https://tmux-rc.invalid/v/abc123/m/app.js"], "abc123"),
    ("loadedAssetVersion: an unversioned module has no baseline",
     "loadedAssetVersion", ["https://tmux-rc.invalid/m/app.js"], None),
    ("loadedAssetVersion: a malformed URL has no baseline",
     "loadedAssetVersion", ["http://["], None),
]

# paneName heads every card. The regression: the phone rendered `label` alone — a tmux
# fallback naming a WINDOW ("misc-5:1") and nothing about the work — while the agent's own
# title sat unused in the same record. A session holding five unrelated projects gave five
# cards headed by the session that contains them. (pane, expected heading)
for pane, expected in [
    ({"title": "PRs inventory and integration testing", "label": "misc-5:1", "pane_id": "%16"},
     "PRs inventory and integration testing"),
    # A plain shell names nothing, so the tmux label is still the best available heading.
    ({"title": "", "label": "misc-5:1", "pane_id": "%16"}, "misc-5:1"),
    ({"label": "", "window_name": "bash", "pane_id": "%16"}, "bash"),
    ({"pane_id": "%16"}, "%16"),
]:
    CASES.append((
        f"paneName: {pane!r}",
        "paneName", [pane], expected,
    ))

# Model strings as the parsers emit them (eval samples and the live daemon).
for tool, model, expected in [
    ("omp", "GPT-6.1-Sol", ["OpenAI", "/openai.svg"]),
    ("omp", "gpt-5.5 xhigh fast", ["OpenAI", "/openai.svg"]),
    ("omp", "Opus 4.8", ["Anthropic", "/claude.png"]),
    ("opencode", "Claude Opus 5.5", ["Anthropic", "/claude.png"]),
    ("opencode", "gemini-3.1-flash", ["Google", "/gemini.svg"]),
    ("freehand", "claude-opus-4-7", ["Anthropic", "/claude.png"]),
    ("freehand", "gpt-5.4", ["OpenAI", "/openai.svg"]),
    ("freehand", "gemini-3.1-pro", ["Google", "/gemini.svg"]),
    ("freehand", "Kimi K2", None),
    ("omp", "Kimi K2", None),
    ("omp", None, None),
    ("claude", "Opus 5.5", None),
    ("codex", "GPT-6.1-Sol medium", None),
]:
    CASES.append((
        f"modelProvider: {tool} running {model!r}",
        "modelProvider", [{"tool": tool, "model": model}], expected,
    ))

FILTER_NAMES = ["attention", "working", "blocked", "snoozed", "finished", "stale", "idle"]
INVALID_FILTERS = (
    "__proto__", "toString", "constructor", "hasOwnProperty", "valueOf", "", None,
)
for invalid_filter in INVALID_FILTERS:
    CASES.append((
        f"matchesFilter: unknown filter {invalid_filter!r} behaves like all",
        "matchesFilter", [IDLE_11_MIN_AGO, [invalid_filter], NOW_MS], True,
    ))

for invalid in (None, "", "idle extra-class", "__proto__", "constructor", 42, {}):
    for helper in ("activityClass", "activityLabel"):
        CASES.append((
            f"{helper}: reject unexpected activity {invalid!r}",
            helper, [{"activity": invalid}],
            "unknown" if helper == "activityClass" else "Unknown",
        ))


def render_script() -> str:
    checks = "\n".join(
        f"check({json.dumps(description)}, () => m.{name}"
        + ("" if args is None else f"(...{json.dumps(args)})")
        + f", {json.dumps(expected)});"
        for description, name, args, expected in CASES
    )
    return f"""
import assert from "node:assert/strict";
import * as m from {json.dumps(MODULE)};

const failures = [];
const check = (description, actual, expected) => {{
  try {{ assert.deepEqual(actual(), expected); }}
  catch (err) {{ failures.push(`${{description}}: ${{err.message}}`); }}
}};

{checks}
check("FILTERS exposes exactly the seven filter names",
      () => Object.keys(m.FILTERS).sort(), {json.dumps(sorted(FILTER_NAMES))});

if (failures.length) {{
  console.error(failures.join("\\n\\n"));
  process.exit(1);
}}
"""


def test_pane_model_behaviour(tmp_path):
    script = tmp_path / "pane_model_test.mjs"
    script.write_text(render_script())
    node(script)


APP_DELIVERY_SCRIPT = r"""
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { setImmediate } from "node:timers/promises";
import { runInNewContext } from "node:vm";

const mobile = process.argv[2];
const { block, sendBlock, draftForm } = await import(new URL("composer.js", mobile));
const paneModel = await import(new URL("pane-model.js", mobile));
const { STALE, UNTAKEN } = await import(new URL("../cursor-pick.js", mobile));
const { inputQueue } = await import(new URL("keys.js", mobile));
const { LAUNCH_GRACE_MS } = paneModel;
const source = readFileSync(new URL("app.js", mobile), "utf8");
const paneImport = source.match(/^import\s*\{([^}]+)\}\s*from\s*"\/m\/pane-model\.js";/m);
assert.ok(paneImport, "Could not extract the pane-model import from app.js");
const paneBindings = Object.fromEntries(
  paneImport[1].split(",").map((name) => name.trim()).filter(Boolean).map((name) => {
    assert.ok(Object.hasOwn(paneModel, name), `pane-model.js does not export ${name}`);
    return [name, paneModel[name]];
  }),
);
const functionNames = [
  "updateComposer", "sendWhy", "sendKeys", "compose", "leaveMissingPane", "warn",
];
const functions = functionNames.map((name) => {
  const match = source.match(new RegExp(`^(?:async )?function ${name}\\(.*\\n[\\s\\S]*?^}`, "m"));
  assert.ok(match, `Could not extract ${name} from app.js`);
  return match[0];
});
const consts = [
  "KEPT", "inFlight", "online", "paneUrl", "post", "text", "machineOf", "peerOf",
  "staleFor", "sending", "same", "sentTo",
];
for (const name of consts) {
  const match = source.match(new RegExp(`^const ${name} = .+$`, "m"));
  assert.ok(match, `Could not extract ${name} from app.js`);
  functions.push(match[0]);
}
const replySubmit = source.match(/^\$\("reply-form"\)\.onsubmit = [\s\S]*?^};/m);
assert.ok(replySubmit, "Could not extract the reply-form submit handler from app.js");
functions.push(replySubmit[0]);
const paneInput = source.match(/^const paneInput = inputQueue\([\s\S]*?\n.*?\)\);/m);
assert.ok(paneInput, "Could not extract paneInput from app.js");
functions.push(paneInput[0]);
const selectPattern = [
  'post\\(paneUrl\\(id, followPhone === "on" \\? "select" : "select\\?follow=0"\\)\\)',
  '\\.catch\\(\\(error\\) => \\{[\\s\\S]*?\\n    \\}\\);',
].join("");
const selectCatch = source.match(new RegExp(selectPattern, "m"));
assert.ok(selectCatch, "Could not extract the select 404 handler from app.js");
functions.push(`function selectMissingFor(id) {
  const followPhone = "off";
  return ${selectCatch[0]}
}`);
const livePattern = [
  'if \\(error\\.status === 404\\) \\{[\\s\\S]*?leaveMissingPane\\(id\\);',
  '\\n        return;\\n      \\}',
].join("");
const liveCatch = source.match(new RegExp(livePattern, "m"));
assert.ok(liveCatch, "Could not extract the live-stream 404 handler from app.js");
functions.push(`function liveGoneFor(id) {
  const error = { status: 404 };
  ${liveCatch[0]}
}`);

const active = "%7", other = "%8", keys = { keys: "Tab" };
const unavailable = "This pane is not available right now.";
const message = [{ text: "Sort the seed packets." }];
const leavePane = [null, "summary", { mode: "replace" }];

function app({
  panes = [], launched = { id: active, at: Date.now() }, status = 200, stateStale = false,
} = {}) {
  let segments = message;
  const draft = {
    segments: () => segments,
    replace: (value) => { segments = value; },
    adopt: (value) => value,
  };
  const button = () => ({
    dataset: {},
    setAttribute(name, value) { this[name] = value; },
  });
  const keyButtons = [button(), button()];
  const nodes = {
    send: button(), attach: button(), secret: {}, reply: {}, "draft-status": {},
    "reply-form": { onsubmit: null }, "terminal-status": {},
    keys: { querySelectorAll: () => keyButtons },
    app: { classList: { contains: (name) => name === "online" } },
  };
  const requests = [], notices = [], actions = [], navigations = [], holds = [], settlements = [];
  const request = async (url, { method = "GET", body } = {}) => {
    requests.push({ url, method, body });
    if (status !== 200) throw Object.assign(new Error(`Request failed (${status})`), { status });
    return { ok: true };
  };
  const context = {
    ...paneBindings, active, panes, launched, stateStale, machines: [], STALE, UNTAKEN, inputQueue,
    block, sendBlock, draftForm, warned: [],
    drafts: new Map([[active, draft], [other, draft]]),
    $: (id) => nodes[id], draft: () => draft, FormData,
    paneInput: { run: (_id, send) => send() },
    viewerDrafts: new Map(), renderSidebar: { drafts: new Map() },
    request,
    notice: (value, _ms, action) => {
      const [said, act] = Array.isArray(value) ? value.at(-1) : [value, action];
      notices.push(said); actions.push(act);
    },
    render: () => context.updateComposer(),
    location: { hash: "#pane=%257" }, ending: new Map(),
    navigate: (id, view, options) => navigations.push([id, view, { ...options }]),
    isAnswered: () => false, questionKey: (question) => question.prompt,
    hold: (...args) => {
      holds.push(args);
      return (delivered) => settlements.push(delivered);
    },
    startState: () => {},
  };
  runInNewContext(`${functions.join("\n")}\nObject.assign(globalThis, { paneInput });`, context);
  return {
    context, draft, keyButtons, nodes, notices, actions, requests, navigations, holds, settlements,
  };
}

function assertComposeRequest(requests, url) {
  assert.equal(requests.length, 1);
  const [request] = requests;
  assert.equal(request.url, url);
  assert.equal(request.method, "POST");
  assert.ok(request.body instanceof FormData);
  assert.deepEqual(Array.from(request.body), [["text", message[0].text]]);
}

for (const [name, options, why] of [
  ["fresh launch missing from state", {}, ""],
  ["missing pane with no launch", { launched: null }, unavailable],
  ["expired launch missing from state",
    { launched: { id: active, at: Date.now() - LAUNCH_GRACE_MS } }, unavailable],
]) {
  test(`updateComposer sets the key row and Send: ${name}`, () => {
    const { context, keyButtons, nodes } = app(options);
    context.updateComposer();
    for (const button of [...keyButtons, nodes.send]) {
      assert.equal(button["aria-disabled"], String(Boolean(why)));
      assert.equal(button.dataset.why, why);
    }
  });

  test(`sendWhy checks: ${name}`, () => {
    assert.equal(app(options).context.sendWhy(), why);
  });

  test(`sendKeys checks: ${name}`, async () => {
    const { context, requests } = app(options);
    assert.equal(await context.sendKeys(keys), !why);
    assert.deepEqual(requests, why ? [] : [
      { url: "/api/panes/%257/send", method: "POST", body: JSON.stringify(keys) },
    ]);
  });
}

test("Reply form sends a fresh launch missing from state", async () => {
  const { context, draft, nodes, requests } = app();
  context.updateComposer();
  let prevented = false;
  nodes["reply-form"].onsubmit({ preventDefault: () => { prevented = true; } });
  await setImmediate();
  assert.equal(prevented, true);
  assertComposeRequest(requests, "/api/panes/%257/compose");
  assert.equal(draft.segments().length, 0);
  assert.equal(nodes["draft-status"].textContent, "Sent");
});

test("Reply form refuses an expired launch", async () => {
  const { context, nodes, notices, requests } = app({
    launched: { id: active, at: Date.now() - LAUNCH_GRACE_MS },
  });
  context.updateComposer();
  nodes["reply-form"].onsubmit({ preventDefault() {} });
  await setImmediate();
  assert.deepEqual(requests, []);
  assert.equal(notices.at(-1), unavailable);
});

test("A listed pane is deliverable without launch grace", async () => {
  const { context, keyButtons, nodes, requests } = app({
    panes: [{ pane_id: active }], launched: null,
  });
  context.updateComposer();
  assert.equal(nodes.send["aria-disabled"], "false");
  for (const button of keyButtons) assert.equal(button["aria-disabled"], "false");
  assert.equal(context.sendWhy(), "");
  nodes["reply-form"].onsubmit({ preventDefault() {} });
  await setImmediate();
  assertComposeRequest(requests, "/api/panes/%257/compose");
});

test("A stalled watcher keeps a launched pane sendable", async () => {
  const { context, nodes, requests } = app({
    launched: { id: active, at: Date.now() - LAUNCH_GRACE_MS - 1000 },
    stateStale: true,
  });
  context.updateComposer();
  assert.equal(nodes.send["aria-disabled"], "false");
  assert.equal(context.sendWhy(), "");
  assert.equal(await context.sendKeys(keys), true);
  assert.deepEqual(requests, [
    { url: "/api/panes/%257/send", method: "POST", body: JSON.stringify(keys) },
  ]);
});

test("Terminal passthrough 404 clears the launch grace", async () => {
  const { context, navigations } = app({ status: 404 });
  context.paneInput({ pane: active, keys: "Tab", literal: false });
  await setImmediate();
  await setImmediate();
  assert.equal(context.launched, null);
  assert.deepEqual(navigations, [leavePane]);
});

test("Terminal passthrough 500 keeps the launch grace", async () => {
  const { context, navigations } = app({ status: 500 });
  context.paneInput({ pane: active, keys: "Tab", literal: false });
  await setImmediate();
  await setImmediate();
  assert.equal(context.launched?.id, active);
  assert.deepEqual(navigations, []);
});

test("The select 404 leaves the missing pane", async () => {
  const { context, navigations } = app({ status: 404 });
  await context.selectMissingFor(active);
  assert.equal(context.launched, null);
  assert.deepEqual(navigations, [leavePane]);
});

test("The live-stream 404 leaves the missing pane", () => {
  const { context, navigations } = app();
  context.liveGoneFor(active);
  assert.equal(context.launched, null);
  assert.deepEqual(navigations, [leavePane]);
});

test("A cursor-walk 409 reports a stale step", async () => {
  const { context } = app({ panes: [{ pane_id: active }], status: 409 });
  assert.equal(await context.sendKeys({ ...keys, picker: { rows: 1 } }, active), STALE);
});

test("compose sends to its explicit target while another pane is active", async () => {
  const { context, draft, requests } = app({ panes: [{ pane_id: other }] });
  assert.equal(await context.compose(other, draft), true);
  assertComposeRequest(requests, "/api/panes/%258/compose");
});

test("a send in flight holds only its own pane", async () => {
  const panes = [{ pane_id: active }, { pane_id: other }];
  const { context, draft, requests } = app({ panes });
  const request = context.request, releases = [], started = [];
  const held = (url, ...rest) => {
    started.push(url);
    return new Promise((done) => releases.push(() => done(request(url, ...rest))));
  };
  context.request = held;
  const pending = context.compose(other, draft);
  await setImmediate();
  draft.replace(message);
  assert.equal(context.sendWhy(), "");
  context.request = request;
  assert.equal(await context.compose(active, draft), true);
  // Held while its send, then a confirmed message queued behind it, are still going.
  draft.replace(message);
  context.request = held;
  const queued = context.compose(other, draft);
  await setImmediate();
  assert.equal(started.length, 1); // the queued message waits for the pane's send
  releases[0]();
  assert.equal(await pending, true);
  await setImmediate();
  assert.equal(await context.sendKeys(keys, other), false);
  context.request = request;
  releases[1]();
  assert.equal(await queued, true);
  assert.equal(await context.sendKeys(keys, other), true);
  assert.deepEqual(requests.map((r) => r.url), ["/api/panes/%257/compose",
    "/api/panes/%258/compose", "/api/panes/%258/compose", "/api/panes/%258/send"]);
});

test("a held draft offers Send anyway, which sends it unchecked", async () => {
  const { context, draft, requests, actions } = app({ panes: [{ pane_id: active }] });
  const { request } = context;
  context.request = async () => {
    context.request = request;
    throw Object.assign(new Error("held"), { held: true, detail: "A picker is up.", birth: "b" });
  };
  assert.equal(await context.compose(active, draft), null);
  const [label, go] = actions.at(-1);
  assert.equal(label, "Send anyway");
  assert.equal(await go(), true);
  assert.equal(requests.at(-1).body.get("anyway"), "1");
});

test("a Reply's Send anyway does nothing once its draft has moved into the pane", async () => {
  const { context, requests, actions, notices } = app({ panes: [{ pane_id: active }] });
  let segments = message;
  const reply = {
    segments: () => segments, replace: (value) => { segments = value; }, adopt: (value) => value,
  };
  context.renderSidebar.drafts.set(active, reply);
  const { request } = context;
  context.request = async () => {
    context.request = request;
    throw Object.assign(new Error("held"), { held: true, detail: "A picker is up.", birth: "b" });
  };
  assert.equal(await context.compose(active, reply), null);
  context.renderSidebar.drafts.delete(active); // the pane opened: its composer took the draft
  actions.at(-1)[1]();
  assert.equal(requests.length, 0);
  assert.match(notices.at(-1), /moved/);
});

test("a failed send's warning tells apart panes that share a name", async () => {
  const panes = [active, other].map((pane_id, i) => ({ pane_id, title: "Test", session: "ab"[i] }));
  const { context, notices } = app({ panes, status: 500 });
  assert.equal(await context.sendKeys(keys, other), false);
  assert.match(notices.at(-1), /^Test \(b, %8\): Delivery could not be confirmed/);
});

test("sendKeys sends to its explicit target while another pane is active", async () => {
  const { context, requests } = app({ panes: [{ pane_id: other }] });
  assert.equal(await context.sendKeys(keys, other), true);
  assert.deepEqual(requests, [
    { url: "/api/panes/%258/send", method: "POST", body: JSON.stringify(keys) },
  ]);
});

for (const status of [200, 404]) {
  test(`compose settles the needs-you hold on HTTP ${status}`, async () => {
    const pane = { pane_id: active, activity: "waiting", state_since: 123,
      question: { prompt: "Which seeds should go first?" } };
    const { context, draft, holds, settlements } = app({ panes: [pane], status });
    const delivered = status === 200;
    assert.equal(await context.compose(active, draft), delivered);
    assert.equal(holds.length, 1);
    const [[id, pending]] = holds;
    assert.equal(id, active);
    assert.equal(pending.key, pane.question.prompt);
    assert.equal(pending.since, pane.state_since);
    assert.deepEqual(settlements, [delivered]);
    assert.deepEqual(Array.from(draft.segments()), delivered ? [] : message);
  });
}

test("leaveMissingPane clears the current launch and disables Send", () => {
  const { context, navigations, notices } = app();
  assert.equal(context.sendWhy(), "");
  context.leaveMissingPane(active);
  assert.equal(context.launched, null);
  assert.equal(context.sendWhy(), unavailable);
  assert.deepEqual(navigations, [leavePane]);
  assert.deepEqual(notices, ["That pane isn't running."]);
});

test("leaveMissingPane clears a launch even after the user moves to another pane", () => {
  const { context, navigations, notices } = app();
  context.location.hash = "#pane=%258";
  context.leaveMissingPane(active);
  assert.equal(context.launched, null);
  assert.deepEqual(navigations, []);
  assert.deepEqual(notices, []);
  context.location.hash = "#pane=%257";
  assert.equal(context.sendWhy(), unavailable);
});

test("leaveMissingPane keeps a different pane's launch", () => {
  const launched = { id: other, at: Date.now() };
  const { context, navigations } = app({ launched });
  context.leaveMissingPane(active);
  assert.equal(context.launched, launched);
  assert.deepEqual(navigations, [leavePane]);
});

test("A password whose send failed is not put back, and one typed since stays", async () => {
  for (const typed of ["", "typed since"]) {
    const { context, nodes, notices } = app({ panes: [{ pane_id: active, secret: true }] });
    context.request = async () => { nodes.secret.value = typed; throw new Error("offline"); };
    nodes.secret.value = "swordfish";
    await context.compose(active, nodes.secret);
    assert.equal(nodes.secret.value, typed);
    assert.match(notices.at(-1), /typing the password again/);
  }
});

const rejectedSends = [[active, 404, true], [other, 404, false],
  [active, 500, false], [active, 409, false]];
for (const method of ["compose", "sendKeys"]) {
  for (const [id, status, clear] of rejectedSends) {
    test(`${method} handles HTTP ${status} for ${id}`, async () => {
      const panes = id === other ? [{ pane_id: other }] : [];
      const { context, draft, nodes, notices, requests, navigations } = app({ panes, status });
      const launch = context.launched;
      const result = method === "compose"
        ? await context.compose(id, draft)
        : await context.sendKeys(keys, id);
      assert.equal(result, false);
      const target = id === active ? "%257" : "%258";
      if (method === "compose") assertComposeRequest(requests, `/api/panes/${target}/compose`);
      else assert.deepEqual(requests, [
        { url: `/api/panes/${target}/send`, method: "POST", body: JSON.stringify(keys) },
      ]);
      assert.deepEqual(Array.from(draft.segments()), message);
      assert.equal(notices.at(-1), `${id}: ` + (method === "compose"
        ? status === 404 ? "Nothing was sent: the request failed."
          : "Delivery could not be confirmed. Draft kept; check the terminal before retrying."
        : "Delivery could not be confirmed. Check the terminal before retrying."));
      assert.equal(context.launched, clear ? null : launch);
      assert.deepEqual(navigations, clear ? [leavePane] : []);
      assert.equal(context.sendWhy(), clear ? unavailable : "");
      assert.equal(nodes.send["aria-disabled"], String(clear));
      if (clear) {
        assert.equal(await context.sendKeys(keys), false);
        assert.equal(requests.length, 1);
      }
    });
  }
}
"""


def test_mobile_app_pane_delivery(tmp_path):
    script = tmp_path / "mobile_app_pane_delivery.mjs"
    script.write_text(APP_DELIVERY_SCRIPT)
    node(script, (WEB / "m").as_uri() + "/")


def test_app_seeds_asset_version_from_its_module_url():
    app = (WEB / "m" / "app.js").read_text().splitlines()
    assert "let assetVersion = loadedAssetVersion(import.meta.url);" in app
