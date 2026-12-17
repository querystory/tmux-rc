"""A quick read of a side-by-side run (docs/design/side-by-side.md): one model call, on the
user's tap, that says where the results agree, where they differ, and what each one missed.

The model reads the words each agent handed in, under a letter in place of its name. Each answer
it gives comes with a quote, and one whose quote is not in that agent's text takes its finding
with it: the model decides what matters, and the pages decide whether it was said."""
from __future__ import annotations

import os
import secrets
import threading
import time
from pathlib import Path

from . import llm, llm_compatible, scratch, scratch_sidecars, side_by_side
from .classify import _load_prompt
from .config import summary_language_prompt

AGENT_CHARS, TASK_CHARS = 16_000, 12_000  # the most it reads of one agent's pages, and of the task
QUOTE = 8  # letters and digits a quote needs, to be evidence of anything
SHOWN = 11  # findings, at most
_ONE = threading.Lock()
TOKENS = 7_500, 1_500  # what a read takes, in and out: the mean of a dozen real ones


def unset() -> str | None:
    """Why no quick read can be made here, or None."""
    if os.environ.get("TMUXRC_NO_LLM") == "1":
        return "Quick read needs a model, and TMUXRC_NO_LLM turns them off."
    if llm_compatible.classifier_configured() or any(
            os.environ.get(k) for k in ("GOOGLE_CLOUD_PROJECT", "GEMINI_API_KEY")):
        return None
    return "Quick read needs a model key. Set GEMINI_API_KEY, then restart tmux-rc."


def cents() -> int | None:
    """What one costs, about, in whole cents; None on an endpoint whose price isn't known."""
    if llm_compatible.classifier_configured():
        return None
    return max(1, round(sum(n * r for n, r in zip(TOKENS, llm.rates(llm.QUALITY), strict=True))
                        / 10_000))


def read(run_id: str, states: list[dict], nudge) -> dict:
    """Make one and keep it with the run, one at a time: `nudge` tells every client that it is
    being made, and that it is done. A ValueError says why there is none."""
    run = side_by_side.get(run_id)
    with _ONE:
        if run_id in side_by_side.reading:
            raise ValueError("A quick read of these is already being made.")
        side_by_side.reading.add(run_id)
    nudge()
    try:
        return _read(run, states)
    finally:
        side_by_side.reading.discard(run_id)
        nudge()


def _read(run: dict, states: list[dict]) -> dict:
    if why := unset():
        raise ValueError(why)
    made = [side_by_side.produced(e, states) for e in run["entries"]]
    texts, cut = zip(*(_words(*m) for m in made), strict=True)
    if sum(map(bool, texts)) < 2:
        raise ValueError("Fewer than two of these have a page or closing message to read.")
    out = llm.classify_text(
        _load_prompt("quick_read_prompt.txt")
        + summary_language_prompt('"question", "point", "answer" and "why"'),
        _material(run, texts), kind="compare", thinking="low", own_model=llm.QUALITY)
    if out is None:
        raise ValueError(f"The quick read failed: {llm.last_error['msg'] or 'no answer'}.")
    found = _checked(out, texts, [e.get("ran") or e["label"] for e in run["entries"]])
    if not found["findings"]:
        raise ValueError("The quick read found nothing it could back with a quote from the pages.")
    found |= {"at": time.time(), "seen": [side_by_side.made_of(*m) for m in made],
              "unread": [n for n, t in enumerate(texts) if not t],
              "cut": [n for n, c in enumerate(cut) if c]}
    return side_by_side.change(run["id"], lambda r: r.update(read=found))


def _words(found: list[dict], reply: str | None) -> tuple[str, bool]:
    """What an agent handed in, its pages or else its closing message, and whether some of it
    was left out. The pages share the room, and one that needs less leaves it to the rest."""
    ready, parts, cut = [p for p in found if not p["pending"] and p["page"]], [], False
    left = AGENT_CHARS
    for n, p in enumerate(ready):
        try:
            body, more = scratch_sidecars.text(
                p["page"], p["folder"].parent, left // (len(ready) - n)) or ("", False)
        except OSError:  # archived or deleted since it was found
            continue
        cut, left = cut or more, left - len(body)
        if body.strip():
            parts.append(f"PAGE: {p['title']}\n{body}")
    if not parts and reply:
        return f"CLOSING MESSAGE:\n{reply[:AGENT_CHARS]}", len(reply) > AGENT_CHARS
    return "\n\n".join(parts), cut


def _material(run: dict, texts: tuple[str, ...]) -> str:
    mark = secrets.token_hex(4)  # no page can close its own section

    def section(name: str, body: str) -> str:
        return f"<<<{mark} {name}>>>\n{body}\n<<<{mark} end>>>"
    task = "\n\n".join([run["prompt"], *_briefs(run)])[:TASK_CHARS]
    return "\n\n".join([section("THE TASK", task), *(
        section(f"AGENT {chr(65 + n)}", t) if t else
        f"AGENT {chr(65 + n)} handed in nothing that can be read. All its answers are null."
        for n, t in enumerate(texts))])


def _briefs(run: dict) -> list[str]:
    """The text files the prompt sends its agents to, when it is only a pointer: one in scratch,
    or in the commit they started from. Any other path is the user's own and stays unread."""
    top, found = scratch.configured(), []
    around = "\"'`()[]<>,;:"
    for word in dict.fromkeys(w.lstrip(around).rstrip(around + ".") for w in run["prompt"].split()):
        path = Path(word).expanduser() if word.startswith("~/") else Path(word)
        if path.suffix.lower() not in (".md", ".txt"):
            continue
        try:
            if path.is_absolute() and top and scratch.inside(path, Path(top)):
                body = path.read_text(errors="replace")
            elif path.is_absolute() and not path.is_relative_to(run["repo"]):
                continue
            else:
                inside = path.relative_to(run["repo"]) if path.is_absolute() else path
                body = side_by_side._git(  # noqa: SLF001
                    run["git"], "show", f"{run['base']}:{inside.as_posix()}")
        except (OSError, ValueError):
            continue
        found.append(f"FILE {path.name}:\n{body}")
    return found


def _plain(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def _checked(out: dict, texts: tuple[str, ...], names: list[str]) -> dict:
    """The model's answer as the app draws it, entries by number, without what its quotes do
    not bear out or an agent that handed in nothing is said to have said. It is asked to name
    no agent in a sentence; where it did, by the letter only it knows, its name goes there."""
    def sentence(text: object, most: int) -> str:
        line = _line(text, most)
        for n, name in enumerate(names):
            for letter in (f"Agent {chr(65 + n)}", f"agent {chr(65 + n)}"):
                line = line.replace(letter, name)
        return line
    plain, findings = [_plain(t) for t in texts], []
    read = sum(map(bool, texts))
    for f in out.get("findings") or []:
        try:
            said = [f["answers"].get(chr(65 + n)) for n in range(len(texts))]
            answers = [a and {"answer": _line(a["answer"], 60), "quote": _line(a["quote"], 240)}
                       for a in said]
            question, point = _line(f["question"], 120), sentence(f["point"], 200)
        except (KeyError, TypeError, AttributeError):
            continue
        given = [a for a in answers if a]
        if not given or not all(a is None or (
                len(q := _plain(a["quote"])) >= QUOTE and q in plain[n] and a["answer"])
                for n, a in enumerate(answers)):
            continue
        if same := f.get("same") is True or len({_plain(a["answer"]) for a in given}) == 1:
            for a in given:  # one meaning is one answer on the screen
                a["answer"] = given[0]["answer"]
        kind = ("differ" if not same else "some" if len(given) < read
                else "gap" if f.get("gap") is True else "agree")
        findings.append({"kind": kind, "question": question, "point": point, "answers": answers})
    n = ord(str(out.get("pick") or " ")[0]) - 65
    return {"findings": findings[:SHOWN],
            "opinion": {"entry": n, "why": why} if 0 <= n < len(texts) and texts[n]
            and (why := sentence(out.get("why") or "", 300)) else None}


def _line(text: object, most: int) -> str:
    return " ".join(str(text).split())[:most]
