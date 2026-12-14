"""The lines a command prints on standard error about an op's answer: the fields the
server did not apply (`ignored_args`) and what the answer is missing (`degraded`).

Both read the answer as the op returned it. Every name and entry is shown with its
characters that are not printable escaped, so text a server stored never drives the
terminal.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from loom.cli_docs import _escaped


def _entries(answer: object, key: str) -> list[Any]:
    value = answer.get(key) if isinstance(answer, Mapping) else None
    return value if isinstance(value, list) else []


def ignored_line(answer: object) -> str:
    """`not applied by the server: <name>, <name>` for the answer's `ignored_args`, each
    name with the field the server guessed for it (`did_you_mean`); "" when it names none."""
    names = _entries(answer, "ignored_args")
    if not names:
        return ""
    guesses = answer.get("did_you_mean") if isinstance(answer, Mapping) else None
    if not isinstance(guesses, Mapping):
        guesses = {}
    shown = []
    for name in names:
        guess = guesses.get(name) if isinstance(name, str) else None
        shown.append(_escaped(name) + (f" (did you mean {_escaped(guess)}?)" if guess else ""))
    return f"not applied by the server: {', '.join(shown)}"


def notes(answer: object) -> list[str]:
    """What a text command prints on standard error after its output: the line of ignored
    fields when there is one, then `degraded: <entry>` for each entry of the answer's
    `degraded`, in the answer's order."""
    ignored = ignored_line(answer)
    return [
        *([ignored] if ignored else []),
        *(f"degraded: {_escaped(entry)}" for entry in _entries(answer, "degraded")),
    ]
