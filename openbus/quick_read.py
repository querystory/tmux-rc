"""A quick read of a side-by-side run (docs/design/side-by-side.md): one model call, on the
user's tap, that says where the results agree, where they differ, and what each one missed.

The model reads the words each agent handed in, under a letter in place of its name. Each answer
it gives comes with a quote, and one whose quote is not in that agent's text takes its finding
with it: the model decides what matters, and the pages decide whether it was said."""
from __future__ import annotations

import itertools
import json
import os
import secrets
import threading
import time
from pathlib import Path

from . import llm, llm_compatible, scratch, scratch_sidecars, side_by_side
from .classify import _load_prompt
from .config import summary_language_prompt

AGENT_CHARS, TASK_CHARS = 16_000, 12_000  # the most it reads of one agent's pages, and of the task
BRIEF = 1 << 20  # bytes of a text file it takes in: some are read whole, to send a part
QUOTE = 8  # characters a quote needs, to be evidence of anything
SHOWN = 11  # findings, at most
_ONE = threading.Lock()
TOKENS = 7_500, 1_500  # what a read takes, in and out: the mean of a dozen real ones


def unset() -> str | None:
    """Why no quick read can be made here, or None."""
    if os.environ.get("TMUXRC_NO_LLM") == "1":
        return "Quick read needs a model, and TMUXRC_NO_LLM turns them off."
    if llm_compatible.openrouter_key() or llm_compatible.classifier_configured() or any(
            os.environ.get(k) for k in ("GOOGLE_CLOUD_PROJECT", "GEMINI_API_KEY")):
        return None
    keys = "GEMINI_API_KEY" if llm_compatible.direct_provider() else (
        "OPENROUTER_API_KEY or GEMINI_API_KEY")  # a direct key keeps OpenRouter's unused
    return f"Quick read needs a model key. Set {keys}, then restart tmux-rc."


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
    seen = [side_by_side.made_of(*m) for m in made]  # before they are read: a later change shows
    texts, cut = zip(*(_words(*m) for m in made), strict=True)
    if sum(map(bool, texts)) < 2:
        raise ValueError("Fewer than two of these have a page or closing message to read.")
    try:
        out = llm.ask(
            _load_prompt("quick_read_prompt.txt")
            + summary_language_prompt('"question", "point", "answer" and "why"'),
            _material(run, texts), kind="compare", model=llm.QUALITY, thinking="low")
    except ValueError as e:
        raise ValueError(f"The quick read failed: {e}.") from e
    # Half a character, which a model can write, is none that can be sent on.
    out = json.loads(json.dumps(out, ensure_ascii=False).encode(errors="replace"))
    found = _checked(out, texts, [e.get("ran") or e["label"] for e in run["entries"]])
    if not found["findings"]:
        raise ValueError("The quick read found nothing it could back with a quote from the pages.")
    found |= {"at": time.time(), "seen": seen,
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
            if p["page"].suffix == ".md" and p["page"].stat().st_size > BRIEF:  # rendered whole
                cut = True
                continue
            body, more = scratch_sidecars.text(
                p["page"], p["folder"].parent, left // (len(ready) - n),
                markup=False) or ("", False)  # a link's address and a comment are not its words
        except OSError:  # archived or deleted since it was found
            continue
        cut, left = cut or more, left - len(body)
        if body.strip():
            parts.append(f"PAGE: {p['title']}\n{body}")
    if not parts and reply:
        said = scratch_sidecars.visible(reply)
        return said and f"CLOSING MESSAGE:\n{said[:AGENT_CHARS]}", len(said) > AGENT_CHARS
    return "\n\n".join(parts), cut


def _material(run: dict, texts: tuple[str, ...]) -> str:
    mark = secrets.token_hex(4)  # no page can close its own section

    def section(name: str, body: str) -> str:
        return f"<<<{mark} {name}>>>\n{body}\n<<<{mark} end>>>"
    prompt = run["prompt"][:TASK_CHARS]
    task = "\n\n".join([prompt, *_briefs(run, TASK_CHARS - len(prompt))])
    return "\n\n".join([section("THE TASK", task), *(
        section(f"AGENT {chr(65 + n)}", t) if t else
        f"AGENT {chr(65 + n)} handed in nothing that can be read. All its answers are null."
        for n, t in enumerate(texts))])


def _briefs(run: dict, left: int) -> list[str]:
    """The text files the prompt sends its agents to, when it is only a pointer: one in scratch,
    or in the commit they started from, `left` characters in all. Any other path is the user's
    own and stays unread."""
    top, found = scratch.configured(), []
    around = "\"'`()[]<>,;:"
    for word in dict.fromkeys(w.lstrip(around).rstrip(around + ".") for w in run["prompt"].split()):
        path = Path(word).expanduser() if word.startswith("~/") else Path(word)
        if left <= 0 or path.suffix.lower() not in (".md", ".txt"):
            continue
        try:
            if path.is_absolute() and top and scratch.inside(path, Path(top)):
                if not path.is_file():  # a pipe would be waited on
                    continue
                with path.open(errors="replace") as f:
                    body = f.read(left)
            elif path.is_absolute() and not path.is_relative_to(run["repo"]):
                continue
            else:
                inside = path.relative_to(run["repo"]) if path.is_absolute() else path
                blob = f"{run['base']}:{inside.as_posix()}"
                if int(side_by_side._git(run["git"], "cat-file", "-s", blob)) > BRIEF:  # noqa: SLF001
                    continue
                body = side_by_side._git(run["git"], "show", blob)[:left]  # noqa: SLF001
        except (OSError, ValueError):
            continue
        left -= len(body)
        found.append(f"FILE {path.name}:\n{body}")
    return found


def _bears(text: str, quote: str) -> bool:
    """Whether these very words are in `text`, whole: neither from the middle of a word, nor a
    number without its sign or its decimals. Only how they are spaced is left open."""
    text, quote = f" {' '.join(text.split())}   ", " ".join(quote.split())
    at = text.find(quote) if len(quote) >= QUOTE else -1
    while at >= 0:
        before, after = text[at - 1], text[at + len(quote)]
        last = at + len(quote.rstrip(".,"))  # where its last word ends, a period or not
        if not (before.isalnum() and quote[0].isalnum()) and not (
                after.isalnum() and quote[-1].isalnum()) and not (
                before in "+-−." and (quote[0].isdigit() or quote[0] == ".")) and not (
                text[last - 1].isdigit() and text[last] in ".," and text[last + 1].isdigit()):
            return True
        at = text.find(quote, at + 1)
    return False


def _checked(out: dict, texts: tuple[str, ...], names: list[str]) -> dict:
    """The model's answer as the app draws it, entries by number, without what its quotes do
    not bear out or an agent that handed in nothing is said to have said. It is asked to name
    no agent in a sentence; where it did, by the letter only it knows, its name goes there."""
    findings = []
    for f in found if isinstance(found := out.get("findings"), list) else []:
        try:
            said = [f["answers"].get(chr(65 + n)) for n in range(len(texts))]
            if not all(isinstance(x, str) for a in (f, *said) if a is not None for x in (
                    (a["question"], a["point"]) if a is f else (a["answer"], a["quote"]))):
                continue
            answers = [None if a is None else {
                "answer": " ".join(a["answer"].split()), "quote": a["quote"]} for a in said]
            question, point = _line(f["question"], 120), _named(_line(f["point"], 200), names)
        except (KeyError, TypeError, AttributeError):
            continue
        given = [a for a in answers if a]
        if not given or not all(a is None or (
                _bears(texts[n], a["quote"]) and a["answer"])
                for n, a in enumerate(answers)):
            continue
        # Whether two answers mean the same is the model's to say, but for one given twice.
        same = f.get("same") is True or len({a["answer"] for a in given}) == 1
        for a in given:  # cut for the screen only once the whole of it is found
            a["quote"] = _line(a["quote"], 240)
        kind = ("differ" if not same else "some" if len(given) < sum(map(bool, texts))
                else "gap" if f.get("gap") is True else "agree")
        findings.append({"kind": kind, "question": question, "point": point, "answers": answers})
    n = ord(str(out.get("pick") or " ")[0]) - 65
    return {"findings": findings[:SHOWN],
            "opinion": {"entry": n, "why": why} if 0 <= n < len(texts) and texts[n]
            and (why := _named(_line(why if isinstance(
                why := out.get("why"), str) else "", 300), names)) else None}


def _line(text: str, most: int) -> str:
    line = " ".join(text.split())  # cut at a word, and seen to be: 1000 is never shown as 100
    return line if len(line) <= most else line[:most].rpartition(" ")[0] + "…"


def _named(line: str, names: list[str]) -> str:
    """`line` with each "agent B" in it an agent's name."""
    words, letters = line.split(" "), [chr(65 + n) for n in range(len(names))]
    for n, (agent, letter) in enumerate(itertools.pairwise(words)):
        if agent.lower() == "agent" and letter[:1] in letters and not letter[1:2].isalnum():
            words[n:n + 2] = ["", names[letters.index(letter[0])] + letter[1:]]
    return " ".join(w for w in words if w)
