"""Eval for the session report's two prompts (openbus/report_prompt.txt, replaced_prompt.txt)
through the report's own code: python -m research.eval.report. Exits 1 when a case fails.
Every case is invented."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from .. import use_daemon_google

if __name__ == "__main__":  # before openbus.llm reads the daemon's model and price, once
    use_daemon_google()

from openbus import llm, report, stale

CASES = json.loads(Path(__file__).with_name("cases.json").read_text())
REPO = {"nameWithOwner": "example-org/garden"}


def left(case: dict) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl") as f:
        for who, text in case["turns"]:
            f.write(json.dumps({"type": who, "origin": {"kind": "human"},
                                "message": {"content": text}}) + "\n")
        f.flush()
        out = report._left([Path(f.name)], [t for who, t in case["turns"] if who == "user"],
                           "eval") or {}
    ok = out.get("state") in case["state"] \
        and all(w in out["asked"].lower() for w in case.get("asked_has", [])) \
        and not any(w in out["left"].lower() for w in case.get("left_lacks", [])) \
        and bool(out["title"]) and len(out["title"]) <= 40 \
        and all(w in out["title"].lower() for w in case.get("title_has", []))
    return "" if ok else f"{out}"


def replaced(case: dict) -> str:
    given = {}
    for number, state, title, body, *other in case["candidates"]:  # another repository's last
        repo = other[0] if other else REPO["nameWithOwner"]
        given[repo, number] = {"number": number, "state": state, "title": title, "isDraft": False,
                               "bodyText": body, "repository": {"nameWithOwner": repo}}
    closed = {"title": "Planting dates", "repository": REPO,
              "comments": {"nodes": [{"bodyText": c} for c in case["comments"]]},
              "timelineItems": {"nodes": [{"source": s} for s in given.values()]}}
    ref = ("example-org/garden", 7)
    with patch.object(report, "read_prs", lambda refs, *_: {
            r: closed if r == ref else given[r] for r in refs if r == ref or r in given}):
        got = report.replaced(report.candidates([ref]), "eval").get(ref, {}).get("number")
    return "" if got == case["by"] else f"picked {got}, not {case['by']}"


def main() -> int:
    failed = 0
    ask = llm.classify_text  # its calls are this eval's, not the daemon's reports
    with patch.object(stale, "recall", lambda *_: None), \
            patch.object(stale, "remember", lambda *_: None), \
            patch.object(llm, "classify_text", lambda *a, **k: ask(*a, **{**k, "kind": "eval"})):
        for kind, judge in (("left", left), ("replaced", replaced)):
            for case in CASES[kind]:
                wrong = judge(case)
                failed += bool(wrong)
                print(f"{'FAIL' if wrong else 'ok  '} {kind}: {case['name']} {wrong}")
    if failed and llm.last_error["msg"]:
        print(llm.last_error["msg"])
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
