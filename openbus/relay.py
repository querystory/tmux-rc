"""The user's own spoken words, passed on to an agent. A model says where they start and never
retypes them: asked to quote, models tidy, reorder and shorten, and then say it was verbatim.
Both voices, Live and Dive, write such a message here."""
from collections.abc import Sequence


class RelayError(ValueError):
    """Why the words can't be passed on, for the model to read."""


def mark(number: int) -> str:
    """What the model knows one of the user's lines by, from 1. A letter keeps it apart from the
    numbers providers give the turns of a call themselves."""
    return f"u{number}"


def message(lines: Sequence[str], said: object, sees: object = (), shown: str = "") -> str:
    """The message for an agent. `lines` is all the user said in this call, a caption line each,
    oldest first; `said` the mark of the one it starts from. All from there to the newest goes, as
    a limit often comes last and a model that also picked the end left it out. `sees` is what those
    words point at, kept outside the quotes: names only, so one that `shown` (what the app shows of
    that agent) does not have is left out."""
    marks = [mark(n) for n in range(1, len(lines) + 1)]
    if said not in marks:
        raise RelayError("said is the mark of the user's line to start from: "
                         + (f"{marks[0]} to {marks[-1]}" if marks else "they have said nothing"))
    if not (isinstance(sees, list | tuple) and all(isinstance(name, str) for name in sees)):
        raise RelayError("sees is a list of names")
    shown = _flat(shown).casefold()
    names = [name for name in map(_flat, sees) if name and name.casefold() in shown]
    words = "\n".join(map(_flat, lines[marks.index(said):]))
    return f'From the user, by voice: "{words}"' + (
        f" [the assistant sees: {', '.join(names)}]" if names else "")


def _flat(text: str) -> str:
    return " ".join(text.split())
