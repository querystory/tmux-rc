"""Open PRs for GET /api/prs: whose turn each one is, and the agent session it belongs to.

A PR belongs to a session rather than a pane: most open PRs outlive the pane they were
opened in, and the index still says which conversation that was, so it can be resumed. Both
parts are facts (GitHub's fields, the index, a process's pane), never a model's reading."""
from __future__ import annotations

from collections import defaultdict
from functools import cache

from . import agent_history


def turn(f: dict, under: int | None = None) -> tuple[str, str]:
    """Whose move a PR (pr_titles.facts) is, and why: you, agent, reviewer, ci, or none for
    one held on purpose or waiting for `under`, the open PR it is stacked on. What an agent
    can fix comes first: no one else's move helps until then. Where the repository asks for
    no approval, a review round stands in for one, so a PR nobody reviewed never looks ready."""
    if f["draft"]:
        return "none", "draft"
    if f["queued"]:
        return "ci", "in the merge queue"
    fix = [why for why, on in (
        ("conflicts with its base", f["conflicts"]), ("checks failing", f["ci"] == "fail"),
        (f"{f['threads']} unresolved thread{'s' * (f['threads'] != 1)}", f["threads"]),
        (f"changes requested by {', '.join(f['refused_by'])}", f["refused"])) if on]
    if fix:
        return "agent", ", ".join(fix)
    if f["ci"] == "running":
        return "ci", "checks running"
    if f["merge"] == "UNKNOWN":
        return "ci", "GitHub is still testing the merge"
    if f["refused_by"]:
        return "reviewer", f"changes made, {', '.join(f['refused_by'])} to look again"
    if f["needs_approval"]:
        return "reviewer", "approval missing" + ("" if f["asked"] else ", nobody asked")
    if not (f["approved"] or f["rounds"]):
        return "agent", "not reviewed yet"
    if under:  # GitHub asks no approval to merge into a feature branch, so it looks ready
        return "none", f"waits for #{under} to merge"
    if f["merge"] == "BLOCKED":
        return "you", "a branch rule blocks the merge"
    return "you", "approved and green" if f["approved"] else "reviewed and green"


def report(read: dict, states: list[dict], pane_of) -> dict:
    """What GET /api/prs answers: `read` (PRTitles.open_prs) with each PR's turn and session,
    last updated first. `pane_of` says which pane an agent-history entry is running in."""
    panes = {s["pane_id"]: s for s in states}
    worked = defaultdict(list)  # PR -> (pane, the session seen on it there, None if unknown)
    for s in states:
        for q in s.get("prs") or []:
            worked[q["repo"].lower(), q["number"]].append((s["pane_id"], q.get("session")))
    refs = {(f["repo"].lower(), f["number"]): f for f in read["prs"]}
    opened = agent_history.openers({f["url"].lower() for f in refs.values()})
    entries = {e["session_id"]: e for es in opened.values() for e in es}
    ids = entries.keys() | {sid for ref in refs for _, sid in worked[ref] if sid}
    entries |= agent_history.get_many(sorted(ids)) or {}  # and which are running, and where

    @cache  # asks tmux: once a session
    def open_in(sid):
        return pane_of(entries[sid])

    def link(ref, url):
        found = []
        for pane, sid in worked[ref]:
            # The pane it was seen in stands where nobody can say what that session runs in.
            e = entries.get(sid) or {"running_unknown": True}
            found.append(("pane", pane if e.get("running_unknown") else open_in(sid), sid))
        found += [("opened", open_in(e["session_id"]), e["session_id"])
                  for e in opened.get(url, [])]
        if not found:
            return {"state": "unknown"}

        def rank(candidate):  # open, then worked on it, then at work, then the latest
            via, pane, sid = candidate
            return (pane in panes, via == "pane",
                    pane in panes and panes[pane].get("activity") == "running",
                    str(entries.get(sid, {}).get("last_active") or ""))
        via, pane, sid = max(found, key=rank)
        e, live = entries.get(sid, {}), pane in panes
        return {"state": "live" if live else "ended", "via": via, "pane": pane if live else None,
                "session_id": sid, **{k: e.get(k) for k in ("harness", "title", "last_active")}}

    heads = {(f["repo"], f["branch"]): f["number"] for f in refs.values()}
    out = []
    for ref, f in refs.items():
        whose, why = turn(f, heads.get((f["repo"], f["base"])))
        out.append({**{k: f[k] for k in ("repo", "number", "title", "url", "author", "mine",
                                         "draft", "updated_at", "ci", "threads", "rounds")},
                    "turn": whose, "reason": why, "session": link(ref, f["url"].lower())})
    return {**read, "prs": sorted(out, key=lambda p: p["updated_at"], reverse=True)}
