"""Prompt-eval harness: regression-test the production classifier prompt against a
corpus of blessed pane samples, and A/B models, with one pass/fail signal.

WHY this exists: prompt edits (#85's question-overfire fix) and model swaps (the
3.1-lite → 3.5-lite benchmark) were validated ad-hoc — hand-eyeballed JSON over a
throwaway script each time. This codifies that into standing infra: a committed corpus
+ a scoring model + one command that exits non-zero on any regression, so a prompt
change or model swap gets the same check every time and CI can gate on it.

WHAT it does: for each sample it runs the SAME code path production uses —
`openbus.classify.classify(pane, text, llm_fn)` with `llm_fn` calling the real Vertex
model under `openbus/parser_prompt.txt` — so the candidate output includes the
waiting_on / activity overrides that actually drive the UI badge, not just raw model
JSON. It then scores the candidate against the sample's blessed `expected`:

  STRUCTURED fields (exact match) — these drive the badge and behavior, so brittleness
  is correct here: `tool`, `activity`, `waiting_on`, plus the PRESENCE/shape of
  `question` (present-or-absent, and if present its `answer_style`), `rewind`, `tasks`,
  `copyables`, and — only where a sample names it — a RENDERABLE `tables`.
  A single structured mismatch fails the sample.

  FREE-TEXT fields (LLM-as-judge) — `headline` is prose; exact-match would be noise.
  A second Vertex call (temperature 0) rules PASS/FAIL on whether the candidate
  headline captures the SAME situation as the expected one, given the screen.
  A sample with `summary_language` also requires that language: the judge is told so,
  and a headline in a different writing system from the expected one fails even when
  the judge would pass it on meaning alone. An expected `question.ask` (the plain
  restatement of an approval prompt) is judged the same way: same most consequential
  effect, destructive steps named, no command text. A sample that pins
  `question.prompt` requires that exact text.

  A sample PASSES only if structured fields match AND the judge agrees. Both signals
  are surfaced so a failure tells you which half broke.

  A `"bootstrap": true` sample instead runs the session-summary read
  (`openbus.classify.bootstrap` under `openbus/bootstrap_prompt.txt`) and grades only
  its `summary`, with a judge prompt of its own (`_SUMMARY_JUDGE_SYSTEM`).

This module holds the reusable machinery; `__main__.py` is the CLI. The single
model-call helper (`run_classifier`) is the DRY consolidation of the three prior
one-offs (research/probe.py `_parse`, validate_question_overfire `_classify`, the 3.5
bench) — one place that assembles the production payload and calls the model.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

from openbus import classify as classify_mod
from openbus import tmux
from openbus.classify import classify
from openbus.tmux import Pane

SAMPLES_DIR = Path(__file__).parent / "samples"

# Fields whose EXACT value drives the UI badge / behavior — scored strictly. `question`,
# `rewind`, `tasks` are scored by PRESENCE (+ question.answer_style) separately below,
# because their free-text bodies are prose the judge handles.
_STRUCT_SCALAR = ("tool", "activity", "waiting_on")
# `session` becomes the pane's NAME on the phone, so a sample that pins it wants an exact
# match — but it is read off agent chrome that most screens don't show, so it is scored
# only when a sample states an expectation (including an explicit null for "must omit").
# Silently ignoring it would let a naming regression pass with the expectation in place.
_STRUCT_OPTIONAL = ("session", "agents", "model", "cost", "mode", "offers", "resets", "fresh",
                    "recent_sessions", "input_below")


@dataclass
class Sample:
    name: str
    description: str
    current_command: str
    capture: str
    expected: dict
    repository: str | None = None
    known_repositories: tuple[str, ...] = ()  # other local checkouts' GitHub repositories
    title: str | None = None  # tmux pane title, for agents identified by it (omp)
    prior: tuple[str, ...] = ()  # earlier frames, sent with the capture as in production
    reply: str | None = None  # the agent's last transcript message, as the watcher reads it
    turn_live: bool | None = None  # Codex's rollout has a turn open, as the watcher reads it
    processes: tuple[str, ...] = ()  # the process tree under the pane, argv space-joined
    summary_language: str | None = None
    bootstrap: bool = False  # run the session-summary read (classify.bootstrap) instead

    @classmethod
    def load(cls, path: Path) -> Sample:
        d = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            name=path.stem,
            description=d.get("description", ""),
            current_command=d.get("current_command", "bash"),
            repository=d.get("repository"),
            known_repositories=tuple(d.get("known_repositories", ())),
            title=d.get("title"),
            prior=tuple(d.get("prior", ())),
            reply=d.get("reply"),
            turn_live=d.get("turn_live"),
            processes=tuple(d.get("processes", ())),
            summary_language=d.get("summary_language"),
            bootstrap=d.get("bootstrap", False),
            capture=d["capture"],
            expected=d["expected"],
        )


def load_corpus(only: str | None = None) -> list[Sample]:
    """All samples in samples/ (or just `only`), sorted by name for a stable table."""
    paths = sorted(SAMPLES_DIR.glob("*.json"))
    samples = [Sample.load(p) for p in paths]
    if only:
        samples = [s for s in samples if s.name == only]
        if not samples:
            raise SystemExit(f"no sample named {only!r} in {SAMPLES_DIR}")
    return samples


def run_classifier(sample: Sample, llm_fn) -> dict:
    """Run ONE sample through the production classify() path (a bootstrap sample:
    bootstrap(), the session-summary read). `llm_fn(system, text)`
    is the model call (the harness injects a real-Vertex one; tests can inject a stub).
    A synthetic Pane carries the sample's foreground process so the `[tmux: …]` prefix
    and tool-anchoring behave exactly as in production; `processes` stands in for the /proc
    walk under the pane that names an agent hosted by node or bun."""
    procs = {str(i): argv.replace(" ", "\0") for i, argv in enumerate(sample.processes)}
    pane = Pane(
        session="eval",
        window_index="0",
        window_name="eval",
        pane_index="0",
        id="%0",
        current_command=sample.current_command,
        title=sample.title or "",
        pid="0" if procs else "",
    )
    with patch.dict(os.environ, {
        "TMUXRC_SUMMARY_LANGUAGE": sample.summary_language or "",
    }), patch.object(classify_mod, "processes", lambda _pid: list(procs)), \
         patch.object(tmux, "proc_read", lambda p, _name: procs[p]), \
         patch.dict(classify_mod._replies, clear=True), \
         patch.object(classify_mod, "_row_secret", lambda: b"eval row key"):  # no state dir
        if sample.bootstrap:  # a malformed reply is a failed sample, not a crashed run
            with contextlib.suppress(TypeError):
                return classify_mod.bootstrap(pane, sample.capture, llm_fn, sample.repository,
                                              sample.known_repositories) or {}
            return {}
        return classify(
            pane, sample.capture, llm_fn=llm_fn, prior=list(sample.prior),
            repository=sample.repository, known=sample.known_repositories,
            replies_fn=llm_fn, reply=sample.reply, turn_live=sample.turn_live,
        )


# ── scoring ────────────────────────────────────────────────────────────────────────


def _keymap(km: dict | None) -> tuple:
    """What the cursor walk actually reads off a keymap: the three keys it may press and
    whether type-to-filter was advertised. Both sides go through this so a model that
    omits `search` scores the same as a sample that writes `false`, and so a keymap
    carrying extra prose doesn't fail on fields nothing consumes."""
    # isinstance, not `or {}`: classify() pipes model JSON through unvalidated (see
    # classify.py), so a malformed keymap can be a string or a list, and .get would raise
    # — taking down the whole eval run instead of recording one structured mismatch.
    km = km if isinstance(km, dict) else {}
    # `is True`, not bool(): the field is declared boolean but the candidate is raw model
    # output, and bool("false") is True — which would let a malformed keymap score as
    # matching a pinned `search: true` and walk straight through the gate. Omitted and
    # explicitly false still agree, which is the point of normalizing at all.
    return (km.get("next"), km.get("prev"), km.get("select"), km.get("search") is True)


# A list row's label past its bullet and an "Option" noun: "1.", "- Option A:", "(b)".
_LABEL_RE = re.compile(r"[\s*•●-]*(?:(?i:option|plan|approach|choice)\s+)?\(?([A-Za-z]|\d{1,2})\b")


def _labels(items: object) -> tuple | None:
    """The label each quoted list row leads with ("1. Fix the cache." -> "1")."""
    if not isinstance(items, list):
        return None
    return tuple(m[1].upper() if (m := _LABEL_RE.match(str(i))) else str(i) for i in items)


def _shape(field: dict | list | None, extra: tuple[str, ...] = ()) -> object:
    """The structural signature we score `question` on: present-or-absent, and if a
    question, its answer_style (menu vs text vs cursor — the phone sends a keystroke,
    typed text, or a whole arrow walk, so this is behavior, not prose). Body text is
    left to the judge, unless the sample pins `prompt`, which is then exact.

    ABSENT (missing or explicit null) → None. A PRESENT question — even an empty `{}`,
    which the web UI's `if (s.question)` treats as truthy and would try (and fail) to
    render — is ("present", answer_style): so a spurious bare `{}` still scores as a
    question mismatch against an expected-absent, rather than slipping through.

    `extra` names further fields to fold in, and comes from what the SAMPLE declares —
    the same "takes no position" rule as _STRUCT_OPTIONAL, one level down. It exists for
    `selected` and `keymap`: answer_style alone says a cursor picker was recognized, but
    the walk that drives it is steered by the anchor and the advertised bindings, and a
    model that says "cursor" with a wrong anchor selects the WRONG SESSION — silently,
    and with an eval that was still green. Scored only where a sample asks for it, since
    most screens have nothing to say about either. `context` (the widget rows classify()
    reads around a menu's prompt), `items` (the list rows a typed question names) and
    `subject` (the paragraph leading into them) are pinned too. The model quotes items and
    subject, so items are scored by the labels they lead with ("1", "B") and subject by its
    presence; `context` is read by code and is exact. `picker` is scored by presence: code
    sets it where the model's highlighted label is on screen (on the ❯ row, if one is
    drawn), so a tap can walk it, or on a numbered list, whose ❯/› row (`pointed`, exact,
    a number apart from a bool) anchors the walk whatever the model reads. An
    `ask` pinned null asserts a menu is NOT restated (a present one is left to the judge)."""
    if field is None:
        return None
    if isinstance(field, dict):
        vals = tuple(_keymap(field.get(k)) if k == "keymap" else _labels(field.get(k))
                     if k == "items" else bool(field.get(k)) if k in _PRESENCE
                     else (isinstance(v := field.get(k), bool), v) if k in _TYPED
                     else field.get(k) for k in extra)  # JS false !== 0, true !== "true"
        return ("present", field.get("answer_style"), *vals)
    return ("present", None) if field else None


_PRESENCE = {"subject", "picker"}  # question fields scored by presence
_TYPED = {"free_text", "pointed"}  # and by value with its JS type: bool or not


def score_structured(candidate: dict, expected: dict) -> tuple[bool, list[str]]:
    """Compare the STRUCTURED fields. Returns (ok, mismatches) — a human-readable diff
    line per field that disagrees. `waiting_on` is only meaningful when waiting, so it's
    compared as absent==absent there. `question` compares by shape (presence +
    answer_style), and by exact `prompt` when the sample pins one. `rewind`, `tasks`
    and `copyables` compare by presence. `tables` is presence too but
    OPT-IN — scored only on a sample whose `expected` names it, and counted present only
    when the phone could actually draw it (a table object carrying rows)."""
    diffs = []
    if "parse_ok" in expected:
        # Match the watcher: absent means the current classification is accepted.
        accepted = candidate.get("parse_ok", True)
        if accepted != expected["parse_ok"]:
            diffs.append(f"parse_ok: got {accepted!r} want {expected['parse_ok']!r}")
    # An optional field the sample doesn't name is one it takes no position on.
    for k in (*_STRUCT_SCALAR, *(k for k in _STRUCT_OPTIONAL if k in expected)):
        c, e = candidate.get(k), expected.get(k)
        if c != e:
            diffs.append(f"{k}: got {c!r} want {e!r}")
    # The PRs the session works on, and those its question names: opt-in, exact.
    def pr_key(pr):
        return (pr.get("repo"), pr.get("number")) if isinstance(pr, dict) else (None, None)

    def asked(owner):
        return owner.get("question") if isinstance(owner.get("question"), dict) else {}

    for name, got, want in (("working_prs", candidate, expected),
                            ("prs", asked(candidate), asked(expected))):
        if name not in want:
            continue
        got_prs, want_prs = ([pr_key(pr) for pr in d.get(name) or []] for d in (got, want))
        if name != "prs":  # only a question's are in an order worth showing
            got_prs, want_prs = sorted(got_prs), sorted(want_prs)
        required = {pr_key(pr) for pr in want[name] or [] if not pr.get("optional")}
        # A question's PRs are drawn in the order it names them, so that order is scored.
        ordered = name != "prs" or [k for k in want_prs if k in got_prs] == got_prs
        if not (required <= set(got_prs) <= set(want_prs) and ordered):
            diffs.append(f"{name}: got {got_prs!r} want {want_prs!r}")
    subs = candidate.get("subagents")
    subs = [a for a in subs if isinstance(a, dict)] if isinstance(subs, list) else []
    if "subagent_states" in expected:
        states = sorted(str(a.get("state")) for a in subs)
        if states != sorted(expected["subagent_states"]):
            diffs.append(f"subagent_states: got {states!r} want {expected['subagent_states']!r}")
    entries = candidate.get("status_entries")
    diffs.extend(f"status_entries: {e!r} repeats a field with its own chip"
                 for e in expected.get("status_entries_exclude", [])
                 if isinstance(entries, list) and e in entries)
    diffs.extend(f"subagents: no row matches {want!r}"  # each must match some row exactly
                 for want in expected.get("subagents_include", [])
                 if not any(all(a.get(k) == v for k, v in want.items()) for a in subs))
    # question — presence + answer_style, plus whichever cursor/context fields the sample pins
    want_q = expected.get("question")
    extra = tuple(k for k in ("selected", "keymap", "context", "items", "subject",
                              "free_text", "options", "ask", "picker", "pointed")
                  # ask: only its absence
                  if isinstance(want_q, dict) and k in want_q and (k != "ask" or not want_q[k]))
    cq, eq = _shape(candidate.get("question"), extra), _shape(want_q, extra)
    # `optional`: a handoff's Send it is the ask, so the model may quote it as a question or not.
    if cq != eq and not (cq is None and isinstance(want_q, dict) and want_q.get("optional")):
        diffs.append(f"question: got {cq!r} want {eq!r}")
    # Model-written reply buttons vary in wording: a sample opts in to "accept first, decline
    # second" with `reply_buttons`, instead of pinning text; false pins that there are none.
    want_q, got_q = (q if isinstance(q, dict) else {} for q in (want_q, candidate.get("question")))
    opts = got_q.get("options")
    if want_q.get("reply_buttons") is False and opts:
        diffs.append(f"question.options: want none, got {opts!r}")
    if want_q.get("reply_buttons"):
        first = [str(o).lower() for o in opts[:2]] if isinstance(opts, list) else []
        if len(first) < 2 or not re.match(r"yes\b", first[0]) or not re.match(r"no\b", first[1]):
            diffs.append(f"question.options: want accept then decline, got {opts!r}")
    # A key notice's `keys` ({"retry": "r"}) pins each action to its key: a button the card
    # draws must send its own action's key. An action left out sends nothing, so it is no
    # wrong key; a wrong or unknown one is.
    if isinstance(want := want_q.get("keys"), dict):
        lists = [v if isinstance(v, list) else [] for v in (opts, got_q.get("keys"))]
        sent = [(str(o).casefold(), k) for o, k in zip(*lists, strict=False)]
        if not sent or len(lists[0]) != len(lists[1]) or any(want.get(o) != k for o, k in sent):
            diffs.append(f"question.keys: got {sent!r} want a subset of {want!r}")
    # Opt-in: how many reply pills the card may draw, so a list of points stays one ask's
    # few replies. Counted as app.js answerOptions does: the question's options bar its
    # free-text row, then each reply offer (not a `! command`) not already among them.
    listed = lambda v: v if isinstance(v, list) else []  # noqa: E731  untrusted model JSON
    free = got_q.get("free_text")
    pills = [o for i, o in enumerate(listed(opts))  # JS's !== never equates a bool
             if isinstance(o, str) and o.strip() and (i != free or isinstance(free, bool))]
    said = {o.strip().lower() for o in pills}
    pills += [o for o in listed(candidate.get("offers")) if isinstance(o, str)
              and not o.startswith("! ") and o.strip().lower() not in said]
    if len(pills) > expected.get("buttons_at_most", len(pills)):
        diffs.append(f"buttons: {len(pills)} over {expected['buttons_at_most']}: {pills!r}")
    # Opt-in exact question text. Most prompts are prose and stay unscored; a sample
    # that names `prompt` is pinning the words the user would send, so a translation fails.
    if "prompt" in want_q and got_q.get("prompt") != want_q["prompt"]:
        diffs.append(f"question.prompt: got {got_q.get('prompt')!r} want {want_q['prompt']!r}")
    # Opt-in: text the question's prompt must not quote (a panel drawn beside the message).
    prompt = str(got_q.get("prompt") or "")
    if quoted := [t for t in want_q.get("prompt_excludes", []) if t in prompt]:
        diffs.append(f"question.prompt: quotes {quoted!r}")
    # Opt-in: the exact line the prompt must quote, when one line on screen is the ask.
    if (want_p := want_q.get("prompt_is")) is not None and prompt.strip() != want_p:
        diffs.append(f"question.prompt: got {prompt!r} want {want_p!r}")
    # Opt-in: the question as the phone prints it (its ask, else its prompt), away from the
    # screen: words it must carry, and words neither it nor a reply pill (above) may (a bare row
    # number says nothing there).
    if isinstance(candidate.get("question"), dict):
        shown = str(got_q.get("ask") or got_q.get("prompt")).lower()
        if missing := [t for t in want_q.get("shown_includes", []) if t.lower() not in shown]:
            diffs.append(f"question as shown: {shown!r} lacks {missing!r}")
        words = set(re.findall(r"\w+", " ".join([shown, *pills]).lower()))
        if bare := [t for t in want_q.get("shown_excludes", []) if t.lower() in words]:
            diffs.append(f"question as shown: {shown!r} / {pills!r} keeps {bare!r}")
    # Presence-only fields. `copyables` is here rather than compared by content: the
    # LABEL is free prose and the TEXT is a verbatim payload whose exact whitespace we
    # don't want to bless brittlely — what must not regress is "the model noticed there
    # was something paste-worthy on this screen (or correctly noticed there wasn't)".
    presence = {k: candidate.get(k) for k in ("rewind", "tasks", "copyables")}
    # `tables` is presence too, but OPT-IN — scored only on a sample that names it. Most
    # screens have no table and take no position, so scoring it everywhere would newly fail
    # existing samples on a field they were never blessed against. Score what the PHONE
    # would RENDER, not bare truthiness: app.js draws a table only where `rows` is an
    # ARRAY (and an empty one carries no rows), and nothing validates this field — the
    # model answers under a mime type, not a schema — so a string, a {} or `rows: "x"` would
    # otherwise score as a table the phone would never show.
    if "tables" in expected:
        tables = candidate.get("tables")
        valid = tables is None or (isinstance(tables, list) and all(
            isinstance(table, dict)
            and (table.get("headers") is None or (
                isinstance(table["headers"], list)
                and all(isinstance(cell, str) for cell in table["headers"])
            ))
            and isinstance(table.get("rows"), list)
            and all(isinstance(row, list) and all(isinstance(cell, str) for cell in row)
                    for row in table["rows"])
            for table in tables
        ))
        if not valid:
            diffs.append("tables: malformed headers, rows, or cells")
        presence["tables"] = valid and any(
            row for table in (tables or []) for row in table["rows"]
        )
    # Opt-in and exact, for copyables lifted from a transcript rather than re-typed by the
    # model: that payload is deterministic, so the bytes the phone would copy are pinned.
    if "copyable_texts" in expected:
        texts = [c.get("text") for c in candidate.get("copyables") or [] if isinstance(c, dict)]
        if texts != expected["copyable_texts"]:
            diffs.append(f"copyable_texts: got {texts!r}")
    # Opt-in: copyables that must be offered, compared with whitespace collapsed (the
    # model's line breaks vary), none of them carrying a quote or frame bar.
    cps = candidate.get("copyables")
    copied = [" ".join(str(c.get("text", "")).split()) for c in cps
              if isinstance(c, dict)] if isinstance(cps, list) else []
    wanted = expected.get("copyables_include", [])
    diffs.extend(f"copyables: missing {want[:40]!r}…" for want in wanted
                 if " ".join(want.split()) not in copied)
    if wanted:
        diffs.extend(f"copyables: kept a bar in {c[:40]!r}" for c in copied
                     if re.search("[▎│┃]", c))
    # Opt-in: each expected URL must be offered whole, however the screen wrapped it.
    if "links" in expected:
        links = candidate.get("links")  # untrusted model JSON: only http(s) string hrefs count
        # The phone offers the first three unique ones (web/pr-links.js), so look no further.
        hrefs = list(dict.fromkeys(
            link["href"].rstrip("/") for link in links if isinstance(link, dict)
            and isinstance(link.get("href"), str) and re.match(r"https?://", link["href"])
        ))[:3] if isinstance(links, list) else []
        if missing := [href for href in expected["links"] if href.rstrip("/") not in hrefs]:
            diffs.append(f"links: missing {missing!r}")
    for k, got in presence.items():
        c, e = bool(got), bool(expected.get(k))
        if c != e:
            diffs.append(f"{k} present: got {c} want {e}")
    return (not diffs), diffs


# ── LLM-as-judge (free-text) ─────────────────────────────────────────────────────────

_JUDGE_SYSTEM = (
    "You are a strict grader for a terminal-pane classifier. You are given the SCREEN "
    "the classifier saw, the EXPECTED classification (blessed by a human), and the "
    "CANDIDATE classification a model produced. Judge the free-text 'headline' "
    "field: does the candidate headline describe the SAME situation on the screen as "
    "the expected one? Be lenient on wording, phrasing, and length — different words "
    "for the same situation PASS. Fail only if the candidate headline is about a "
    "materially DIFFERENT situation, is misleading, or contradicts the screen. If "
    "neither side has a headline, that check passes. When expected_ask is provided, "
    "ALSO judge candidate_ask, the card's plain "
    "restatement of an approval prompt: it must be one short plain-English sentence "
    "(about 120 characters at most) ending in a question such as 'Continue?', say what "
    "approving actually does with the SAME most consequential effect as expected_ask, "
    "name every destructive step and any description/command mismatch that expected_ask "
    "names, claim no effect the command does not have (a 'Latest blocked action' note "
    "is about an earlier action, not this one), and contain no command text, flags or "
    "tool name. Missing or empty fails. "
    "Reply with compact JSON only: "
    '{"verdict":"PASS"|"FAIL","reason":"<one short line>"}.'
)

# A bootstrap sample grades only its summary, alone: folded into the headline question
# above, a lenient headline grader passed summaries that opened on the user's mood.
_SUMMARY_JUDGE_SYSTEM = (
    "You are a strict grader of a session summary: a handoff note about a terminal "
    "coding session. You are given the SCREEN, the EXPECTED summary (blessed by a "
    "human) and the CANDIDATE summary. PASS only if the candidate tells the same story "
    "of the work as the expected one (the problem, what was found, what was done or is "
    "under way; wording may differ) AND describes the work and the system, not the "
    "user. FAIL if it is missing, if it says anything about the user's mood, feelings, "
    "frustration or tone in any words (e.g. 'the user was frustrated', 'the user was "
    "experiencing'), or if it quotes the user or narrates their complaint; stating the "
    "behavior the session confirmed, in neutral terms, is the story and passes. "
    'Reply with compact JSON only: {"verdict":"PASS"|"FAIL","reason":"<one short line>"}.'
)

# Inserted into the headline question for a sample that sets summary_language. Wording
# of the same situation still passes; a different language does not.
_JUDGE_LANGUAGE = "and in the same language as the expected headline"

# Writing systems a summary language can require. Latin-script languages share English's
# letters, so only the judge can tell them apart. A different system is rejected here:
# the judge is lenient on wording, and an English paraphrase would otherwise pass.
_SCRIPT_PATTERNS = (
    ("han", re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")),
    ("kana", re.compile(r"[\u3040-\u30ff]")),
    ("hangul", re.compile(r"[\uac00-\ud7af]")),
    ("arabic", re.compile(r"[\u0600-\u06ff]")),
    ("cyrillic", re.compile(r"[\u0400-\u04ff]")),
    ("hebrew", re.compile(r"[\u0590-\u05ff]")),
    ("devanagari", re.compile(r"[\u0900-\u097f]")),
)


def _judge_system(sample: Sample) -> str:
    """The grader prompt. Samples with a summary language also grade the headline's language."""
    if not sample.summary_language:
        return _JUDGE_SYSTEM
    system = _JUDGE_SYSTEM.replace(
        "the expected one?",
        f"the expected one, {_JUDGE_LANGUAGE}?",
        1,
    )
    return system.replace(
        "or contradicts the screen.",
        "contradicts the screen, or is not in the same language as the expected headline.",
        1,
    )


def _non_latin_scripts(text: object) -> frozenset[str]:
    if not isinstance(text, str):
        return frozenset()
    return frozenset(name for name, pattern in _SCRIPT_PATTERNS if pattern.search(text))


def _language_rejected(sample: Sample, candidate: dict, field: str = "headline") -> bool:
    """True when a summary-language headline (or `field`) shares no non-Latin writing
    system with the expected one (Japanese may drop Han, a kept filename may add another).

    The judge call still happens, and its prompt names the language, but a PASS on
    meaning must not carry an English headline past a Chinese (or other non-Latin)
    expectation. Matching systems, including two Latin languages, are the judge's call.
    """
    if not sample.summary_language:
        return False
    want = _non_latin_scripts(sample.expected.get(field))
    return bool(want) and not _non_latin_scripts(candidate.get(field)) & want


def judge_freetext(sample: Sample, candidate: dict, llm_fn) -> tuple[bool, str]:
    """Second opinion on the prose. Returns (passed, reason). `llm_fn(system, text)`
    returns the judge's parsed JSON dict; a malformed/None reply is treated as a FAIL
    (visible, not silently swallowed) with the reason noting it."""
    if sample.bootstrap:
        system = _SUMMARY_JUDGE_SYSTEM + (
            " It must also be in the same language as the expected summary."
            if sample.summary_language else "")
        def grade(summary: object) -> object:
            return llm_fn(system, json.dumps({
                "screen": sample.capture, "expected_summary": sample.expected["summary"],
                "candidate_summary": summary}, ensure_ascii=False))
        reply = grade(candidate.get("summary"))
        if _language_rejected(sample, candidate, "summary"):
            return False, "summary is not in the same language as the expected summary"
        # Calibration: a known-bad summary the sample names must fail, or the judge is lenient.
        bad = sample.expected.get("judge_rejects")
        if bad and (check := (grade(bad) or {}).get("verdict")) != "FAIL":
            return False, ("judge passed the sample's judge_rejects summary: it is too lenient"
                           if check == "PASS" else "judge gave no verdict on judge_rejects")
        return _verdict(reply)
    fields = {
        "screen": sample.capture,
        "expected_headline": sample.expected.get("headline"),
        "candidate_headline": candidate.get("headline"),
    }
    want_q = sample.expected.get("question")
    if isinstance(want_q, dict) and want_q.get("ask"):
        got_q = candidate.get("question")
        fields["expected_ask"] = want_q["ask"]
        fields["candidate_ask"] = got_q.get("ask") if isinstance(got_q, dict) else None
    payload = json.dumps(fields, ensure_ascii=False)
    reply = llm_fn(_judge_system(sample), payload)
    # After the judge, so its prompt is the one a live run sends, and a meaning-only
    # PASS still cannot accept another writing system.
    if _language_rejected(sample, candidate):
        return False, "headline is not in the same language as the expected headline"
    return _verdict(reply)


def _verdict(reply: object) -> tuple[bool, str]:
    if not isinstance(reply, dict) or reply.get("verdict") not in ("PASS", "FAIL"):
        return False, f"judge returned no verdict: {str(reply)[:80]}"
    return reply["verdict"] == "PASS", str(reply.get("reason", ""))[:120]


# ── one-sample evaluation ────────────────────────────────────────────────────────────


@dataclass
class Result:
    name: str
    passed: bool
    struct_ok: bool
    judge_ok: bool
    struct_diffs: list[str]
    judge_reason: str
    candidate: dict


def evaluate(sample: Sample, classify_llm, judge_llm) -> Result:
    """Full evaluation of one sample: run the classifier, score structured fields, and
    (only if it's worth the judge call — always, so the judge signal is present even
    when structured already failed) run the free-text judge. Pass = both."""
    candidate = run_classifier(sample, classify_llm)
    if sample.bootstrap:  # a summary sample has no badges: only whether a summary came back
        struct_ok, diffs = bool(candidate), [] if candidate else ["summary: none came back"]
    else:
        struct_ok, diffs = score_structured(candidate, sample.expected)
        # Opt-in: the rows a tap is held to (classify.question_rows) must hold the command
        # the question approves.
        q = candidate.get("question")
        held = (sample.expected.get("question") or {}).get("rows_hold")
        rows = classify_mod.question_rows(q if isinstance(q, dict) else {}, sample.capture)
        if held and held not in rows:
            struct_ok, diffs = False, [*diffs, f"question: its rows lack {held!r}: {q!r}"]
    judge_ok, reason = judge_freetext(sample, candidate, judge_llm)
    return Result(
        name=sample.name,
        passed=struct_ok and judge_ok,
        struct_ok=struct_ok,
        judge_ok=judge_ok,
        struct_diffs=diffs,
        judge_reason=reason,
        candidate=candidate,
    )


def majority(runs: list[Result]) -> Result:
    """One verdict from repeated runs of a sample: it passes when most of them did, and
    reads as the first run that agrees, its name carrying the count ("… (2/3)")."""
    passes = sum(r.passed for r in runs)
    verdict = passes * 2 > len(runs)
    first = next(r for r in runs if r.passed == verdict)
    return replace(first, name=f"{first.name} ({passes}/{len(runs)})") if len(runs) > 1 else first


def format_table(results: list[Result]) -> str:
    """A per-sample PASS/FAIL table + totals, for the CLI. Structured and judge columns
    are separate so a failure points at which half broke."""
    lines = [f"{'sample':30} {'struct':>7} {'judge':>6}  verdict", "-" * 60]
    for r in results:
        lines.append(
            f"{r.name:30} {'ok' if r.struct_ok else 'FAIL':>7} "
            f"{'ok' if r.judge_ok else 'FAIL':>6}  {'PASS' if r.passed else 'FAIL'}"
        )
        if not r.struct_ok:
            lines.extend(f"    struct: {d}" for d in r.struct_diffs)
        if not r.judge_ok:
            lines.append(f"    judge: {r.judge_reason}")
    passed = sum(r.passed for r in results)
    lines.append("-" * 60)
    lines.append(f"{passed}/{len(results)} passed")
    return "\n".join(lines)
