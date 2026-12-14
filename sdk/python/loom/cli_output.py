"""The lines a command prints on standard error about an op's answer: the fields the
server did not apply (`ignored_args`) and what the answer is missing (`degraded`); and
why a call failed, which every command reports alike.

The first two read the answer as the op returned it. Every name, entry and error text is
shown with its characters that are not printable escaped, so text a server stored never
drives the terminal.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Mapping
from typing import Any

import httpx

from loom.cli_declaration import WITHHELD_HINT, refusal_hint
from loom.cli_docs import _escaped
from loom.errors import LoomError
from loom.session_protection import SessionProtectionUnavailable

# What a request that fails raises, a declared command's withheld answer included.
FAILURES = (LoomError, httpx.HTTPError, ValueError, OSError, SessionProtectionUnavailable)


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


def print_note_lines(lines: Iterable[str]) -> None:
    """After a command's output, on standard error: each of `lines` once, in order. A
    command that keeps nothing of a page keeps the page's `notes` and prints them with
    this."""
    # A script reads standard output alone, and reads it whole before these lines.
    sys.stdout.flush()
    for note in dict.fromkeys(lines):
        print(note, file=sys.stderr)


def print_notes(*answers: object) -> None:
    """After a command's output, on standard error: the lines of `notes` for each of
    `answers`, in order, each line once. An answer that is `None` or holds neither key
    prints nothing."""
    print_note_lines(line for answer in answers for line in notes(answer))


def report(cmd: str, e: Exception) -> None:
    """Why `loom <cmd>` failed, on standard error: one line, then what the refusal's
    detail adds, then the hint of an answer withheld or of a call refused for want of a
    declaration."""
    print(f"loom {cmd}: {_escaped(e)}", file=sys.stderr)
    if isinstance(e, SessionProtectionUnavailable):
        print(WITHHELD_HINT, file=sys.stderr)
    detail = getattr(e, "detail", None) or {}
    reason = detail.get("reason")
    if isinstance(reason, str) and reason:
        # The detail's `reason`: on a refused resolve the code a script reads.
        print(f"  reason: {_escaped(reason)}", file=sys.stderr)
    for err in detail.get("errors") or []:
        where = ".".join(str(part) for part in err.get("loc", []))
        print(f"  {_escaped(where)}: {_escaped(err.get('msg', err))}", file=sys.stderr)
    if hint := refusal_hint(str(getattr(e, "code", ""))):
        print(hint, file=sys.stderr)
