"""`searched`: where an answer that found nothing looked, in one sentence, on `memory.search`,
`memory.get` and `loom_search`.

The sentence comes from the caller, the request and how far the read got: the namespaces it
read, those it ended before on a close match and those whose read failed, and, for a caller
who can have any, their private notes. It never says that a row the caller may not read
exists."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from functools import partial
from typing import Final, NamedTuple

from server.memory.app import private_notes
from server.memory.domain.search_types import NotesRead

NAMED: Final = 5  # not a setting: the namespaces the sentence names; it counts the others
_NOTES: Final = "your private notes"


class Told(NamedTuple):
    """The sentence as the caller reads it, and as the team's call ledger counts it: the
    same, but where the caller's notes answered or were not read, which the ledger does not
    say."""

    own: str = ""
    team: str = ""


def sentence(
    namespaces: Sequence[str],
    *,
    private: bool,
    unread: Sequence[str] = (),
    private_unread: bool = False,
) -> str:
    """The sentence for a read over `namespaces` and, with `private`, over the caller's
    private notes. `unread` and `private_unread` are what it did not read to the end."""
    said = ["Nothing found."]
    if where := _listed(namespaces, private):
        said.append(f"Searched: {where}, nothing else.")
    if missed := _listed(unread, private_unread):
        said.append(f"Not searched in time: {missed}.")
    return " ".join(said)


def _listed(namespaces: Sequence[str], private: bool) -> str:
    parts = [", ".join(namespaces[:NAMED])] if namespaces else []
    if more := len(namespaces[NAMED:]):
        parts.append(f"{more} more namespace{'' if more == 1 else 's'} you can read")
    if private:
        parts.append(_NOTES)
    return " and ".join(parts)


async def told(
    op: str,
    org: str,
    team: str,
    namespaces: Iterable[str],
    *,
    unread: Iterable[str] = (),
    notes: NotesRead,
) -> Told:
    """What `op`, addressed to `team`, says when it found nothing in `namespaces`. `unread`:
    the namespaces of its reads that failed, less those another of its reads answered for.
    `notes`: what became of its read of the caller's private notes about `team`."""
    read = list(dict.fromkeys(namespaces))
    missed = [ns for ns in dict.fromkeys(unread) if ns not in read]
    # Whether the read looks for this caller's notes; None when that is not known. After a
    # failed read of the notes the question would wait as long again.
    theirs = None if notes == "failed" else bool(notes)
    if theirs:
        theirs = await private_notes.beside(op, partial(private_notes.searched, org, team), None)
    named, cut = theirs is not False, notes == "cut"
    whole = sentence(read, private=named and not cut, unread=missed, private_unread=named and cut)
    if theirs is None:
        return Told(sentence(read, private=False, unread=missed, private_unread=True), whole)
    return Told(whole, whole)
