"""A session's report (docs/design/session-report.md): what it was asked, where its last turns
left the work, what became of that work since, and how often the person stepped in.

The first two are the model's reading of the transcript alone, so they stand until the
transcript changes. What became of the work is read from GitHub each time. Each part that has
no evidence is None, which the page prints as "Can't tell"."""
from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

from . import agent_history, llm, stale, transcript
from .classify import _load_prompt
from .expunge import Session
from .pr_titles import read_prs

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


def build(session: Session, files: list[Path], worked: list[dict]) -> dict:
    """The report on a pane's session. `files` are its transcript's, oldest first; `worked`
    the PRs the watcher saw it work on, beside those the index says it opened."""
    with _ONE:
        agent_history.refresh(session.harness, files, session.root)
        family = agent_history.family(session.session_id)
        own = next((e for e in family if e["session_id"] == session.session_id), None)
        typed = agent_history.typed(own) if own else None
        refs = [_ref(url) for e in family for url in e.get("prs") or []]
        refs += [(p["repo"], p["number"]) for p in worked]
        prs = became(list(dict.fromkeys(r for r in refs if r)))
        return {"session_id": session.session_id, "left": _left(files[-1], typed or []),
                "prs": prs,
                # The first message is the request itself, so it is not stepping in.
                "stepped_in": max(0, len(typed) - 1) if typed is not None else None,
                "started": own and own.get("started")}


def _ref(url: str) -> tuple[str, int] | None:
    """owner/name and number of a GitHub PR link."""
    parts = str(url).removeprefix("https://github.com/").split("/")
    return (f"{parts[0]}/{parts[1]}", int(parts[3])) if len(parts) == 4 \
        and parts[2] == "pull" and parts[3].isdecimal() else None


def _ask(sid: str, prompt: str, text: str, *needs: str) -> dict | None:
    """The model's answer about `sid`, kept with the stale verdicts until the prompt or what
    it reads changes; None when the call fails or lacks one of `needs`, which the next look
    asks again."""
    system = _load_prompt(prompt)
    key = hashlib.sha256(f"{system}\0{text}".encode()).hexdigest()
    out = stale.recall(sid, key)
    if out is None:
        out = llm.classify_text(system, text, kind="report")
        if isinstance(out, list) and len(out) == 1:
            out = out[0]  # the one object asked for, in a list: seen about once in ninety
        if not isinstance(out, dict) or any(out.get(k) in (None, "") for k in needs):
            return None
        stale.remember(sid, key, out)
    return out


def evidence(path: Path, typed: list[str]) -> str:
    """What the model reads: the person's messages, spread evenly over the session and always
    the first, and its last turns. Other agents' messages are in neither: a run of them
    buried the ending in a trial."""
    step = max(1, (len(typed) - 1) / (SAMPLE - 1))
    sample = [typed[round(i * step)] for i in range(min(SAMPLE, len(typed)))]
    asked = "\n".join(f"- {' '.join(t.split())[:CHARS]}" for t in sample) or "- none on record"
    turns = "\n\n".join(f"{who.upper()}: {text}" for who, text in
                        transcript.turns(path, TURNS, reader=True))
    return f"WHAT THE PERSON TYPED ({len(typed)} messages):\n{asked}\n\nLAST TURNS:\n{turns}"


def _left(path: Path, typed: list[str]) -> dict | None:
    out = _ask(f"report:{path}", "report_prompt.txt", evidence(path, typed), "asked", "left")
    if not out:
        return None
    state = out.get("state") if out.get("state") in stale.VERDICTS else "unclear"
    return {"asked": str(out["asked"])[:240], "left": str(out["left"])[:280], "state": state}


def became(refs: list[tuple[str, int]]) -> list[dict]:
    """Each PR with its state on GitHub now (None when GitHub didn't say), and the one that
    took over a closed one's work as its `by`. What still needs someone comes first."""
    read = read_prs([r for r in refs if r not in _merged], FIELDS)
    _merged.update({r: pr for r, pr in read.items() if pr["state"] == "MERGED"})
    found = {**_merged, **read}
    closed = [r for r in refs if found.get(r, {}).get("state") == "CLOSED"][-CLOSED:]
    by = replaced(closed) if closed else {}
    prs = [{**_shown(r, found.get(r, {})), **({"by": by[r]} if r in by else {})} for r in refs]
    return sorted(prs, key=lambda p: ("OPEN", None, "CLOSED", "MERGED").index(p["state"]))


def _shown(ref: tuple[str, int], pr: dict) -> dict:
    return {"repo": ref[0], "number": ref[1], "title": pr.get("title"),
            "state": pr.get("state"), "draft": pr.get("isDraft") is True}


def _named(pr: dict) -> list[tuple[str, int]]:
    """The PRs of its own repository a PR's last comments name as "#12"."""
    words = [w.strip("().,:;*`") for c in pr["comments"]["nodes"] for w in c["bodyText"].split()]
    return [(pr["repository"]["nameWithOwner"], int(w[1:])) for w in words
            if w.startswith("#") and w[1:].isascii() and w[1:].isdecimal()]


def replaced(closed: list[tuple[str, int]]) -> dict[tuple[str, int], dict]:
    """The PR that took over each closed one's work, where the model finds one among the live
    or merged PRs that mention it or that its last comments name. A mention alone says
    nothing: lists and follow-ups mention PRs too."""
    read = read_prs(closed, MENTIONS)
    named = read_prs(list(dict.fromkeys(n for pr in read.values() for n in _named(pr))), CANDIDATE)
    asked, candidates = [], {}
    for at, (ref, pr) in enumerate(read.items(), 1):
        sources = [n.get("source") or {} for n in pr["timelineItems"]["nodes"]]
        sources += [named.get(n, {}) for n in _named(pr)]
        given = {f"{s['repository']['nameWithOwner']}#{s['number']}": s for s in sources
                 if s.get("state") in ("OPEN", "MERGED")}
        if not given:
            continue
        comments = [c["bodyText"][-600:] for c in pr["comments"]["nodes"]]
        says = {k: [x[:400] for x in s["bodyText"].splitlines() if f"#{ref[1]}" in x][:3]
                for k, s in given.items()}
        candidates[at] = ref, given, [*comments, *(x for lines in says.values() for x in lines)]
        asked.append(json.dumps({
            "id": at, "closed": f"#{ref[1]}", "title": pr["title"], "comments": comments,
            "candidates": [{"ref": k, "state": s["state"], "title": s["title"], "says": says[k]}
                           for k, s in given.items()]}, ensure_ascii=False))
    if not asked:
        return {}
    out = _ask(f"replaced:{closed}", "replaced_prompt.txt", "\n".join(asked),
               "replaced") or {}
    found = {}
    for row in out.get("replaced") or []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), int) \
                or row["id"] not in candidates:
            continue
        ref, given, said = candidates[row["id"]]
        quote, s = str(row.get("quote") or ""), given.get(str(row.get("by")))
        # Held to the text: the words it goes by are there, and name one of the two PRs.
        if s and any(f"#{n}" in quote for n in (ref[1], s["number"])) \
                and any(quote in text for text in said):
            found[ref] = _shown((s["repository"]["nameWithOwner"], s["number"]), s)
    return found
