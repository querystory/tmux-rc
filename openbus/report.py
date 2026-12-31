"""A session's report (docs/design/session-report.md): what it was asked, where its last turns
left the work, what became of that work since, and how often the person stepped in.

The first two are the model's reading of the transcript alone, so they stand until the
transcript changes. What became of the work is read from GitHub each time. Each part that has
no evidence is None, which the page prints as "Can't tell"."""
from __future__ import annotations

import hashlib
import itertools
import json
import threading
from pathlib import Path

from . import agent_history, expunge, llm, stale, transcript
from .classify import _load_prompt
from .pr_titles import read_prs

READS = ("claude", "codex", "antigravity")  # the agents whose sessions it reads
TURNS = 6  # the last turns the model reads, as stale.py's verdict does
SAMPLE, CHARS = 10, 400  # what it reads of the person's messages: how many, how much of each
CLOSED = 40  # the most recent closed PRs whose replacement is looked for
FIELDS = "title state isDraft"
CANDIDATE = "number title state isDraft bodyText repository { nameWithOwner }"
MENTIONS = f"""title repository {{ nameWithOwner }} comments(last: 3) {{ nodes {{ bodyText }} }}
timelineItems(last: 15, itemTypes: [CROSS_REFERENCED_EVENT]) {{ nodes {{
... on CrossReferencedEvent {{ source {{ ... on PullRequest {{ {CANDIDATE} }} }} }} }} }}"""
_ONE = threading.Lock()  # one report at a time: two taps on one session share its model call
_merged: dict[tuple[str, int], dict] = {}  # merged is final: never asked about again


def build(session: expunge.Session, files: list[Path], worked: list[dict]) -> dict:
    """The report on a pane's session. `files` are its transcript's, oldest first; `worked`
    the PRs the watcher saw it work on, beside those the index says it opened."""
    with _ONE:
        sid, index = session.session_id, session.index.parents[1]  # the one Expunge clears
        with expunge.lock:  # an entry written while its session is deleted would outlive it,
            agent_history.refresh(session.harness, sid, files[-1], session.root, index)
            family = agent_history.family(sid, index)  # and one read then could vanish
            own = family[0] if family and family[0]["session_id"] == sid else None
            agy = session.harness == "antigravity"
            typed = agent_history.typed(own) if own and not agy else None
        if agy:  # its entry is only as fresh as the last reconcile, so its transcript is read
            typed = _agy_typed(files[-1])
        refs = [_ref(url) for e in family for url in e.get("prs") or []]
        refs += [(p["repo"].lower(), p["number"]) for p in worked]
        prs = became(list(dict.fromkeys(r for r in refs if r)), sid)
        return {"session_id": sid, "left": _left(files, typed or [], sid),
                "prs": prs,
                # The first message is the request itself, so it is not stepping in.
                "stepped_in": max(0, len(typed) - 1) if typed is not None else None,
                "started": own and own.get("started")}


def _agy_typed(path: Path) -> list[str] | None:
    """What the person typed into an agy conversation, read whole (only its USER_INPUT
    lines are parsed), or None when it can't be read. agy marks no headless prompt."""
    def record(line: str) -> dict:
        try:
            return json.loads(line)
        except ValueError:  # a line cut short by a crash
            return {}
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            said = [transcript._spoken(e) for line in f  # noqa: SLF001 - one reading of a record
                    if '"USER_INPUT"' in line and isinstance(e := record(line), dict)]
    except OSError:
        return None
    return agent_history.asking([text for who, text in said if who == "user"])


def _ref(word: str, home: str = "") -> tuple[str, int] | None:
    """The PR a word names: a GitHub PR link, "owner/name#8", or "#8" in the repository
    `home`. Lowercased, as GitHub's names ignore case."""
    repo, _, rest = word.partition("#")
    link = word.partition("https://github.com/")[2].split("/")
    if len(link) >= 4 and link[2] == "pull":
        repo, rest = f"{link[0]}/{link[1]}", link[3]
    digits = "".join(itertools.takewhile(str.isdecimal, rest))
    repo = repo or home
    return (repo.lower(), int(digits)) if digits and repo.count("/") == 1 else None


def _refs(text: str, home: str) -> list[tuple[str, int]]:
    """Every PR `text`, written in the repository `home`, names."""
    return [r for w in text.split() if (r := _ref(w.strip("()[]<>.,:;*`\"'"), home))]


def _ask(sid: str, prompt: str, text: str, *needs: str, kind: str = "report",
         tap: bool = False, shape=lambda out: out) -> dict | None:
    """The model's answer about `sid`, kept with the stale verdicts until the prompt or what
    it reads changes; None when the call fails or lacks one of `needs`, which the next look
    asks again. `tap`: a call a person asked for, apart from the panes' (llm.ask), whose
    failure raises its ValueError. `shape`: the answer as kept, None for one unusable."""
    system = _load_prompt(prompt)
    key = hashlib.sha256(f"{system}\0{text}".encode()).hexdigest()
    if (out := stale.recall(sid, key)) is not None and (out := shape(out)) is not None:
        return out  # kept by an older build too: shaped again, a miss if that fails
    out = (llm.ask(system, text, kind=kind) if tap
           else llm.classify_text(system, text, kind=kind))
    if isinstance(out, list) and len(out) == 1:
        out = out[0]  # the one object asked for, in a list: seen about once in ninety
    if (not isinstance(out, dict) or any(out.get(k) in (None, "") for k in needs)
            or (out := shape(out)) is None):
        return None
    stale.remember(sid, key, out)
    return out


def evidence(files: list[Path], typed: list[str]) -> str:
    """What the model reads: the person's messages, spread evenly over the session and always
    the first, and its last turns. Other agents' messages are in neither: a run of them
    buried the ending in a trial."""
    step = max(1, (len(typed) - 1) / (SAMPLE - 1))
    sample = [typed[round(i * step)] for i in range(min(SAMPLE, len(typed)))]
    asked = "\n".join(f"- {' '.join(t.split())[:CHARS]}" for t in sample) or "- none on record"
    said: list[tuple[str, str]] = []
    for path in reversed(files):  # a resumed Codex thread's newest file may hold no turn yet
        if len(said) < TURNS:
            said = transcript.turns(path, TURNS - len(said), reader=True) + said
    turns = "\n\n".join(f"{who.upper()}: {text}" for who, text in said)
    return f"WHAT THE PERSON TYPED ({len(typed)} messages):\n{asked}\n\nLAST TURNS:\n{turns}"


def _left(files: list[Path], typed: list[str], sid: str) -> dict | None:
    out = _ask(f"report:{sid}", "report_prompt.txt", evidence(files, typed), "asked", "left")
    if not out:
        return None
    state = out.get("state") if out.get("state") in stale.VERDICTS else "unclear"
    return {"asked": str(out["asked"])[:240], "left": str(out["left"])[:280], "state": state}


def became(refs: list[tuple[str, int]], sid: str) -> list[dict]:
    """Each PR with its state on GitHub now (None when GitHub didn't say), and the one that
    took over a closed one's work as its `by`. What still needs someone comes first."""
    read = read_prs([r for r in refs if r not in _merged], FIELDS)
    _merged.update({r: pr for r, pr in read.items() if pr["state"] == "MERGED"})
    found = {**_merged, **read}
    closed = [r for r in refs if found.get(r, {}).get("state") == "CLOSED"][-CLOSED:]
    by = replaced(closed, sid) if closed else {}
    prs = [{**_shown(r, found.get(r, {})), **({"by": by[r]} if r in by else {})} for r in refs]
    return sorted(prs, key=lambda p: ("OPEN", None, "CLOSED", "MERGED").index(p["state"]))


def _shown(ref: tuple[str, int], pr: dict) -> dict:
    return {"repo": ref[0], "number": ref[1], "title": pr.get("title"),
            "state": pr.get("state"), "draft": pr.get("isDraft") is True}


def replaced(closed: list[tuple[str, int]], sid: str) -> dict[tuple[str, int], dict]:
    """The PR that took over each closed one's work, where the model finds one among the live
    or merged PRs that mention it or that its last comments name. A mention alone says
    nothing: lists and follow-ups mention PRs too."""
    read = read_prs(closed, MENTIONS)
    said = {ref: [c["bodyText"][-600:] for c in pr["comments"]["nodes"]]
            for ref, pr in read.items()}
    names = {ref: [n for c in said[ref] for n in _refs(c, ref[0])] for ref in read}
    named = read_prs(list(dict.fromkeys(n for ns in names.values() for n in ns)), CANDIDATE)
    asked, candidates = [], {}
    for at, (ref, pr) in enumerate(read.items(), 1):
        sources = [n.get("source") or {} for n in pr["timelineItems"]["nodes"]]
        sources += [named.get(n, {}) for n in names[ref]]
        given = {f"{s['repository']['nameWithOwner']}#{s['number']}": s for s in sources
                 if s.get("state") in ("OPEN", "MERGED")}
        if not given:
            continue
        says = {k: [x[:400] for x in s["bodyText"].splitlines()
                    if ref in _refs(x, s["repository"]["nameWithOwner"])][:3]
                for k, s in given.items()}
        candidates[at] = ref, given, says
        asked.append(json.dumps({
            "id": at, "closed": f"{ref[0]}#{ref[1]}", "title": pr["title"],
            "comments": said[ref],
            "candidates": [{"ref": k, "state": s["state"], "title": s["title"], "says": says[k]}
                           for k, s in given.items()]}, ensure_ascii=False))
    if not asked:
        return {}
    rows = (_ask(f"replaced:{sid}", "replaced_prompt.txt", "\n".join(asked),
                 "replaced") or {}).get("replaced")
    found = {}
    for row in rows if isinstance(rows, list) else []:  # a kept answer of another shape too
        if not isinstance(row, dict) or not isinstance(row.get("id"), int) \
                or row["id"] not in candidates:
            continue
        ref, given, says = candidates[row["id"]]
        quote, by = str(row.get("quote") or ""), str(row.get("by"))
        if not (s := given.get(by)):
            continue
        # Held to the text: a comment on the closed PR that names the new one, or the new
        # one's own words naming the closed, each read in its own repository. The source
        # must name it too, so a quote cut short ("#8" of "#80") proves nothing.
        if (_ref(by) in _refs(quote, ref[0])
                and any(quote in c and _ref(by) in _refs(c, ref[0]) for c in said[ref])) or (
                ref in _refs(quote, s["repository"]["nameWithOwner"])
                and any(quote in x for x in says[by])):
            found[ref] = _shown((s["repository"]["nameWithOwner"], s["number"]), s)
    return found
