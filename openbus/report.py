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
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from . import agent_history, expunge, llm, pr_export, stale, transcript
from .classify import _load_prompt
from .pr_titles import read_prs

TURNS = 6  # the last turns the model reads, as stale.py's verdict does
TITLE = 60  # its longest suggested title; the prompt asks for less
SAMPLE, CHARS = 10, 400  # what it reads of the person's messages: how many, how much of each
GITHUB = 5  # seconds a report gives GitHub; what it hasn't said by then reads "Can't tell"
LATE = 20  # seconds after which the model isn't asked a second thing: the relay allows a minute
CLOSED = 40  # the most recent closed PRs whose replacement is looked for
FIELDS = "title state isDraft"
CANDIDATE = "number title state isDraft bodyText repository { nameWithOwner }"
MENTIONS = f"""title repository {{ nameWithOwner }} comments(last: 3) {{ nodes {{ bodyText }} }}
timelineItems(last: 15, itemTypes: [CROSS_REFERENCED_EVENT]) {{ nodes {{
... on CrossReferencedEvent {{ source {{ ... on PullRequest {{ {CANDIDATE} }} }} }} }} }}"""
# One report at a time of each session: two taps on it share its model call.
_one: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
_merged: dict[tuple[str, int], dict] = {}  # merged is final: never asked about again


def build(session: expunge.Session, files: list[Path], worked: list[dict]) -> dict:
    """The report on a pane's session. `files` are its transcript's, oldest first; `worked`
    the PRs the watcher saw it work on, beside those the index says it opened."""
    # What it reads may be expunged before the model is asked.
    with _one[session.session_id], llm.dated():
        sid, index = session.session_id, session.index.parents[1]  # the one Expunge clears
        with expunge.lock:  # an entry written while its session is deleted would outlive it,
            # Claude's Stop hook already indexes each turn, and indexing re-reads the whole
            # transcript: a minute for one of 800 MB. Codex has no hook, so it is read here.
            if session.harness != "claude" or not (session.index / f"{sid}.md").exists():
                agent_history.refresh(session.harness, sid, files[-1], session.root, index)
            family = agent_history.family(sid, index)  # and one read then could vanish
            own = family[0] if family and family[0]["session_id"] == sid else None
            typed = agent_history.typed(own) if own else None
        refs = [_ref(url) for e in family for url in e.get("prs") or []]
        refs += [(p["repo"].lower(), p["number"]) for p in worked]
        prs = became(list(dict.fromkeys(r for r in refs if r)), sid)  # GitHub is asked meanwhile
        return {"session_id": sid, "left": _left(files, typed or [], sid),
                "prs": prs(),
                # The first message is the request itself, so it is not stepping in.
                "stepped_in": max(0, len(typed) - 1) if typed is not None else None,
                "started": own and own.get("started")}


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


def _ask(sid: str, prompt: str, text: str, *needs: str, late: bool = False) -> dict | None:
    """The model's answer about `sid`, kept with the stale verdicts until the prompt or what
    it reads changes; None when the call fails or lacks one of `needs`, which the next look
    asks again, or it is too `late` for one."""
    system = _load_prompt(prompt)
    key = hashlib.sha256(f"{system}\0{text}".encode()).hexdigest()
    out = stale.recall(sid, key)
    if out is None and not late:
        out = llm.classify_text(system, text, kind="report")
        if isinstance(out, list) and len(out) == 1:
            out = out[0]  # the one object asked for, in a list: seen about once in ninety
        if not isinstance(out, dict) or any(out.get(k) in (None, "") for k in needs):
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
    return {"asked": str(out["asked"])[:240], "left": str(out["left"])[:280], "state": state,
            "title": _title(out.get("title"))}


def _title(said: object) -> str | None:
    """The suggested title as one printable line, since the page types it into the agent
    after /rename. Without "@" and "$", which open Codex's completions: the Enter would pick
    a file or skill instead of sending."""
    kept = (c for c in (said if isinstance(said, str) else "")
            if c.isspace() or (c.isprintable() and c not in "@$"))
    return " ".join("".join(kept).split())[:TITLE].strip() or None


def became(refs: list[tuple[str, int]], sid: str) -> Callable[[], list[dict]]:
    """Each PR with its state on GitHub now (None when GitHub didn't say), and the one that
    took over a closed one's work as its `by`, what still needs someone first. GitHub is asked
    in a thread of its own; the call returned waits for what is left of its time, has the
    model judge what it said, and lists them."""
    found, rivals = {r: pr for r in refs if (pr := _merged.get(r))}, {}
    until = time.monotonic() + GITHUB

    def ask() -> None:
        left = [r for r in refs if r not in found]
        read = {}
        if pr_export.configured():  # as fetch_pr: GitHub is asked only of what it doesn't cover
            export = pr_export.shared()
            read = {r: {**pr, "isDraft": pr["draft"]} for r in left if (pr := export.title(*r))}
            left = [r for r in left if r not in read and not export.covers(r[0])]
            if export.failed:  # a copy from before: only merged is sure to stand
                read = {r: pr for r, pr in read.items() if pr["state"] == "MERGED"}
            found.update(read)  # shown even if GitHub, asked next, never answers
        read |= read_prs(left, FIELDS, until)
        _merged.update({r: pr for r, pr in read.items() if pr["state"] == "MERGED"})
        found.update(read)
        if closed := [r for r in refs if found.get(r, {}).get("state") == "CLOSED"][-CLOSED:]:
            rivals.update(candidates(closed, until))

    thread = threading.Thread(target=ask, daemon=True)
    thread.start()

    def listed() -> list[dict]:
        thread.join(max(0, until + .5 - time.monotonic()))  # a gh stopped at `until` has ended
        late = time.monotonic() > until - GITHUB + LATE
        states, by = dict(found), replaced(dict(rivals), sid, late=late)
        prs = [{**_shown(r, states.get(r, {})), **({"by": by[r]} if r in by else {})}
               for r in refs]
        return sorted(prs, key=lambda p: ("OPEN", None, "CLOSED", "MERGED").index(p["state"]))
    return listed


def _shown(ref: tuple[str, int], pr: dict) -> dict:
    return {"repo": ref[0], "number": ref[1], "title": pr.get("title"),
            "state": pr.get("state"), "draft": pr.get("isDraft") is True}


def candidates(closed: list[tuple[str, int]], until: float = float("inf")) -> dict[int, tuple]:
    """What GitHub has on who took over each closed PR's work, by a number for the model to
    name it by: the live or merged PRs that mention it or that its last comments name."""
    read = read_prs(closed, MENTIONS, until)
    said = {ref: [c["bodyText"][-600:] for c in pr["comments"]["nodes"]]
            for ref, pr in read.items()}
    names = {ref: [n for c in said[ref] for n in _refs(c, ref[0])] for ref in read}
    named = read_prs(list(dict.fromkeys(n for ns in names.values() for n in ns)), CANDIDATE, until)
    found = {}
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
        found[at] = ref, given, says, said[ref], json.dumps({
            "id": at, "closed": f"{ref[0]}#{ref[1]}", "title": pr["title"],
            "comments": said[ref],
            "candidates": [{"ref": k, "state": s["state"], "title": s["title"], "says": says[k]}
                           for k, s in given.items()]}, ensure_ascii=False)
    return found


def replaced(rivals: dict[int, tuple], sid: str, *,
             late: bool = False) -> dict[tuple[str, int], dict]:
    """The PR that took over each closed one's work, where the model finds one among its
    `candidates`. A mention alone says nothing: lists and follow-ups mention PRs too."""
    if not rivals:
        return {}
    asked = "\n".join(r[-1] for r in rivals.values())
    rows = (_ask(f"replaced:{sid}", "replaced_prompt.txt", asked, "replaced", late=late)
            or {}).get("replaced")
    found = {}
    for row in rows if isinstance(rows, list) else []:  # a kept answer of another shape too
        if not isinstance(row, dict) or not isinstance(row.get("id"), int) \
                or row["id"] not in rivals:
            continue
        ref, given, says, said, _ = rivals[row["id"]]
        quote, by = str(row.get("quote") or ""), str(row.get("by"))
        if not (s := given.get(by)):
            continue
        # Held to the text: a comment on the closed PR that names the new one, or the new
        # one's own words naming the closed, each read in its own repository. The source
        # must name it too, so a quote cut short ("#8" of "#80") proves nothing.
        if (_ref(by) in _refs(quote, ref[0])
                and any(quote in c and _ref(by) in _refs(c, ref[0]) for c in said)) or (
                ref in _refs(quote, s["repository"]["nameWithOwner"])
                and any(quote in x for x in says[by])):
            found[ref] = _shown((s["repository"]["nameWithOwner"], s["number"]), s)
    return found
