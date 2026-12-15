"""The lines a command prints on standard error about an op's answer: the fields the
server did not apply (`ignored_args`) and what the answer is missing (`degraded`); why a
call failed, which every command reports alike; and a command line printed for the
person to run next.

The first two read the answer as the op returned it. Every name, entry and error text is
shown with its characters that are not printable escaped, so text a server stored never
drives the terminal.

A printed command is one line a POSIX shell splits into the words of a command the
parser takes, and it carries each of `--org`, `--server` and `--profile` the printing run
was given: run as printed, it acts on the server and org that run acted on. What the run
read from the environment or the stored session is not printed: the next command in the
same shell reads the same.

`--org` is printed where the printed command sends it as the org of its call. A printed
`loom login`, where `--org` selects the cell to sign in at, and `loom call --list`,
`loom call <op> --help` and `loom call /path`, which send no org, carry `--server` and
`--profile` alone (`server_words`). The server address is printed without any
`user:password@`.
"""

from __future__ import annotations

import argparse
import shlex
import sys
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import httpx

from loom.cli_declaration import WITHHELD_HINT, refusal_hint
from loom.cli_docs import _escaped
from loom.errors import LoomError
from loom.session_protection import SessionProtectionUnavailable
from loom.transport import _sendable, _without_userinfo

# What a request that fails raises, a declared command's withheld answer included.
FAILURES = (LoomError, httpx.HTTPError, ValueError, OSError, SessionProtectionUnavailable)


# The options that select a server, an org and a stored session, with the name each has
# on the parsed arguments.
_SESSION_OPTIONS = (("--org", "org"), ("--server", "server"), ("--profile", "profile"))


def option(flag: str, value: str) -> list[str]:
    """An option and its value as a printed command carries them: one word when the
    value begins with `-`, which as a word of its own a parser reads as an option."""
    return [f"{flag}={value}"] if value.startswith("-") else [flag, value]


def _server_shown(server: str) -> str | None:
    """The `--server` a printed command repeats: the address without `user:password@`.
    None for a value that holds `@` and is no `http` or `https` address with a host: the
    client reaches no such address, and what stands before the `@` is not printed."""
    if "@" not in server:
        return server
    return _without_userinfo(server) if _sendable(server) else None


def session_words(args: argparse.Namespace, *, org: str | None = None) -> list[str]:
    """The `--org`, `--server` and `--profile` the run was given, as a printed command
    repeats them; `org`, when given, in place of the run's own."""
    given = {name: getattr(args, name, None) for _, name in _SESSION_OPTIONS}
    if org is not None:
        given["org"] = org
    if given["server"]:
        given["server"] = _server_shown(str(given["server"]))
    return [
        word
        for flag, name in _SESSION_OPTIONS
        if given[name]
        for word in option(flag, str(given[name]))
    ]


def server_words(args: argparse.Namespace) -> list[str]:
    """The `--server` and `--profile` the run was given, for a printed command that does
    not send `--org` as the org of a call: `loom login`, where it selects a cell, and
    `loom call --list`, `loom call <op> --help` and `loom call /path`, which send none."""
    return session_words(args, org="")


def shell_command(words: Sequence[str], session: Sequence[str], after: Sequence[str] = ()) -> str:
    """`words`, the session options, then `after`, as one line a POSIX shell splits back
    into the same words. The exact text: for a field of a `--json` object, and for a
    caller that escapes the line itself."""
    return shlex.join([*words, *session, *after])


def printed_command(words: Sequence[str], session: Sequence[str], after: Sequence[str] = ()) -> str:
    """`shell_command` on one terminal line: every character that is not printable is
    written as its escape, whatever a stored key or id holds."""
    return _escaped(shell_command(words, session, after))


def session_tail(session: Sequence[str]) -> str:
    """The session options as the end of a command printed as text: a space, then the
    word quoted for a shell and escaped, for each. For a line that holds a placeholder a
    shell quote would change (`<namespace>`), or that is built on the program as run."""
    return "".join(f" {_escaped(shlex.quote(word))}" for word in session)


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
