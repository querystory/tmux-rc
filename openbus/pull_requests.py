"""The Pull requests page's data (GET /api/prs): each open PR's
state, whose move it is and why, and the agent session that touched it last.

A PR belongs to a session rather than a pane: most outlive the pane they were opened in, and
the index still says which conversation that was, so it can be resumed. All of it is facts:
GitHub's fields, the index, a process's pane. No model is asked."""
from __future__ import annotations

import time
from collections import defaultdict
from functools import cache

from . import agent_history

PARKED = 21 * 86400  # untouched this long, a PR folds away
# The page's groups, in order, and the states each holds. One word per state, everywhere.
STATES = {"call": "Your call", "ready": "Ready", "fix": "Needs a fix", "wait": "Waiting",
          "merged": "Merged"}


def _names(found: dict[str, int]) -> str:
    return ", ".join(f"{n} from {who}" for who, n in found.items())


def status(f: dict, under: int | None = None) -> tuple[str, str, str, str]:
    """(state, why, whose move it is, group) of a PR (pr_titles.facts); `under` is the open PR
    it is stacked on. What its session can fix comes first: no one else's move helps until
    then. A PR whose only next step is to ask for a review is no decision, so it waits in a
    group of its own: counted as the user's call, it buried the real ones."""
    def fix(why): return "fix", why, "session", "fix"
    def wait(why, who, group="wait"): return "wait", why, who, group
    people, base = f["people"], f["base"]
    approved = [who for who, said in people.items() if said == "APPROVED"]
    blocked = [who for who, said in people.items()
               if said == "CHANGES_REQUESTED" and who not in f["asked"]]
    if f["draft"]:
        return wait("draft: its session is still building it", "session", "drafts")
    if f["conflicts"]:
        return fix(f"conflicts with {base}: merge {base} in")
    if f["ci"] == "red":
        return fix(f"CI red: {', '.join(f['failed'][:2]) or 'see GitHub'}")
    if f["open"] is None:  # GitHub didn't say whose they are
        return fix(f"{f['threads']} unresolved thread{'s' * (f['threads'] != 1)}")
    if found := f["open"]["people"] or f["open"]["bots"]:
        return fix(f"unanswered findings: {_names(found)}")
    if blocked:
        return fix(f"changes requested by {', '.join(blocked)}")
    if f["ci"] == "running":
        return wait("CI running", "CI")
    if f["copilot_asked"]:
        return wait("Copilot reviewing", "Copilot")
    if f["queued"]:
        return wait("in the merge queue", "GitHub")
    if f["merge"] == "UNKNOWN":
        return wait("GitHub is testing the merge", "GitHub")
    if under:  # GitHub asks no approval to merge into a feature branch, so it looks ready
        return wait(f"stacked on #{under}: that one merges first", f"#{under}")
    behind = f" (behind {base}: update it first)" * (f["merge"] == "BEHIND")
    # GitHub's own decision settles whether an approval still stands; where it makes none,
    # one given before the latest commits does not.
    standing = [who for who in approved if who in f["stands"]]
    if f["decision"] == "APPROVED" or (f["decision"] is None and standing and not f["asked"]):
        if f["merge"] == "BLOCKED":
            return "call", "approved, but a branch rule blocks the merge", "you", "call"
        return ("ready", f"approved by {', '.join(approved) or 'review'}: merge on your word"
                + behind, "you", "ready")
    if f["asked"]:
        who = ", ".join(f["asked"])
        return wait(f"review by {who}", who)
    reviewed = f["rounds_stand"] or f["copilot_stands"]
    if f["decision"] is None and reviewed and not approved:
        return ("ready", "reviewed and clean, no approval needed: merge on your word" + behind,
                "you", "ready")
    if people:
        who = ", ".join(approved or people)
        did = "approved" if approved else "reviewed"
        return ("call", f"{did} by {who} in an earlier round, no request out: re-request review?",
                "you", "call")
    if f["decision"] is None and (f["rounds"] or f["copilot"]):
        return wait("new commits have not been reviewed", "session")
    return ("wait", "not sent for human review" if f["rounds"] or f["copilot"]
            else "no review yet", "you", "unsent")


def _cells(f: dict) -> dict:
    """The card's columns, in the words each uses: CI, Copilot, qs-review and human review."""
    found = f["open"] or {"bots": {}, "people": {}}
    n, q = found["bots"].get("Copilot"), found["bots"].get("qs-review")
    asked, people = f["asked"], f["people"]
    blocked = any(said == "CHANGES_REQUESTED" and who not in asked for who, said in people.items())
    approved = f["decision"] == "APPROVED" or (not asked and any(
        said == "APPROVED" and who in f["stands"] for who, said in people.items()))
    review = "changes requested" if blocked else "approved" if approved \
        else "to be reviewed" if asked else "none"
    return {
        "ci": f["ci"],
        "copilot": f"{n} open" if n else "waiting" if f["copilot_asked"]
        else "clean" if f["copilot_stands"] else "none",
        "qs": f"{q} open" if q else "clean" if f["rounds_stand"] else "none",
        "round": f["rounds"],
        "stale": [bot for bot, stands in (("copilot", "copilot_stands"), ("qs", "rounds_stand"))
                  if f["copilot" if bot == "copilot" else "rounds"] and not f[stands]],
        "review": review, "reviewers": [] if review == "none" else asked or list(people)}


def _sessions(prs: dict, states: list[dict], noise: frozenset[str], pane_of) -> dict:
    """{PR: {"touched_at", "session", "opener"}} for each with a session: the one that touched
    it last, by a push to its branch, a link to it or a pane now working on it, and the one
    that opened it when that is another."""
    panes = {s["pane_id"]: s for s in states}
    index = agent_history.on_prs({f["url"].lower(): f["branch"] for f in prs.values()}, noise)
    worked = defaultdict(list)  # PR -> (when, pane, the session seen on it there, if known)
    for s in states:
        current = {(q["repo"].lower(), q["number"]) for q in s.get("working_prs") or []}
        for q in s.get("prs") or []:
            ref = (q["repo"].lower(), q["number"])
            # Only what its last read works on has a time; the rest it worked on at some point.
            at = float(s.get("last_activity_at") or 0) if ref in current else 0.0
            if ref in prs:
                worked[ref].append((at, s["pane_id"], q.get("session")))
    entries = {e["session_id"]: e for found in index.values()
               for e in [*(e for _, e in found["touched"]), found["opener"]] if e}
    ids = entries.keys() | {sid for on in worked.values() for _, _, sid in on if sid}
    entries |= agent_history.get_many(sorted(ids)) or {}  # and which are running, and where

    @cache  # asks tmux: once a session
    def open_in(sid: str) -> str | None:
        pane = pane_of(entries[sid])
        return pane if pane in panes else None

    def named(sid: str | None, pane: str | None) -> dict:
        e = entries.get(sid) or {}
        return {"pane": pane, "session_id": sid, "title": e.get("title"),
                "harness": e.get("harness"),
                "resumable": bool(e.get("resume_argv")) and not e.get("source_missing")}

    out = {}
    for ref, f in prs.items():
        found = index.get(f["url"].lower()) or {"touched": [], "opener": None}
        # The pane it was seen in stands where nobody can say what that session runs in.
        seen = [(at, sid, open_in(sid) if sid in entries
                 and not entries[sid].get("running_unknown") else pane)
                for at, pane, sid in worked[ref]]
        seen += [(at, e["session_id"], open_in(e["session_id"])) for at, e in found["touched"]]
        opener = found["opener"]
        if not seen and opener:
            seen = [(0.0, opener["session_id"], open_in(opener["session_id"]))]
        if not seen:
            continue
        # The newest; with no times to go by, one still open.
        at, sid, pane = max(seen, key=lambda c: (c[0], bool(c[2])))
        other = opener and opener["session_id"] != sid and named(
            opener["session_id"], open_in(opener["session_id"]))
        out[ref] = {"at": at, "session": named(sid, pane), "opener": other or None}
    return out


def report(read: dict, states: list[dict], pane_of, noise=frozenset(), notes=None) -> dict:
    """What GET /api/prs answers, from `read` (PRTitles.open_prs): a card for each PR, last
    touched first, but the Ready ones by how long they have waited, longest first. `pane_of`
    says which pane an agent-history entry runs in, `noise` the (repository, branch) pairs
    checked out where sessions start, `notes` what pr_notes.py knows of a PR."""
    now = time.time()
    prs = {(f["repo"].lower(), f["number"]): f for f in read["prs"] + read["landed"]}
    heads = {(f["repo"], f["branch"]): f["number"] for f in read["prs"]}
    roots = frozenset(f["url"].lower() for f in prs.values()
                      if (f["repo"].rpartition("/")[2], f["branch"]) in noise)
    sessions = _sessions(prs, states, roots, pane_of)
    out = []
    for ref, f in prs.items():
        by = sessions.get(ref) or {"at": 0, "session": None, "opener": None}
        touched = max(f["touched_at"], by["at"])
        card = {k: f[k] for k in ("repo", "number", "title", "url", "author", "mine", "branch")}
        card |= {"session": by["session"], "touched_at": touched}
        if f["merged_at"]:
            card |= {"state": "merged", "group": "landed", "merged_at": f["merged_at"]}
        else:
            state, why, who, group = status(f, heads.get((f["repo"], f["base"]))) \
                if ref not in read["reviews"] \
                else ("call", f"review asked by {f['author']}", "you", "reviews")
            card |= {"state": state, "why": why, "who": who, "opened_at": f["opened_at"],
                     # Ready is the user's to act on, however long it has waited.
                     "group": group if touched > now - PARKED or group == "ready" else "parked",
                     "opener": by["opener"], **{k: f[k] for k in (
                         "size", "files", "counted", "areas", "flags")}, **_cells(f),
                     # Irreversible changes, and effects on cost and speed: no path proves
                     # one, so a reviewer's word on them goes here. Nothing writes it yet.
                     "effects": None}
        out.append(card)
    if notes:
        notes.add(out, prs)
    def order(p):  # since GitHub last saw anything happen to it: a session's look is no news
        ready = p["group"] == "ready"
        return not ready, prs[p["repo"].lower(), p["number"]]["touched_at"] if ready \
            else -p["touched_at"]
    return {"prs": sorted(out, key=order), "states": STATES,
            **{k: read[k] for k in ("read_at", "complete", "failed")}}
