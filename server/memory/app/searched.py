"""`searched`: where an answer that found nothing looked, in one sentence, on `memory.search`,
`memory.get` and `loom_search`.

The sentence comes from the caller, the request and how far the read got: the namespaces it
read, those it ended before on a close match and those whose read failed, and, for a caller
who can have any, their private notes. It never says that a row the caller may not read
exists."""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial
from typing import Final, NamedTuple

from server.memory.app import private_notes
from server.memory.domain.search_types import NotesRead

NAMED: Final = 5  # not a setting: the namespaces the sentence names; it counts the others
_NOTES: Final = "your private notes"


class Told(NamedTuple):
    """The sentence as the caller reads it, and as the team's call ledger counts it: that of
    a search that read its whole scope and the notes, so that no row of the ledger tells
    whether a note of the caller's answered, ended the search or was not read."""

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
    private notes. `unread` and `private_unread` are what it did not read to the end, less
    the namespaces another of its reads answered for."""
    read = list(dict.fromkeys(namespaces))
    missed = [ns for ns in dict.fromkeys(unread) if ns not in read]
    said = ["Nothing found."]
    if where := _listed(read, private):
        said.append(f"Searched: {where}, nothing else.")
    if rest := _listed(missed, private_unread):
        said.append(f"Not searched in time: {rest}.")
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
    namespaces: Sequence[str],
    *,
    whole: Sequence[str] = (),
    unread: Sequence[str] = (),
    notes: NotesRead,
) -> Told:
    """What `op`, addressed to `team`, says when it found nothing in `namespaces`. `whole`:
    those and the ones it ended before, when it can end before any. `unread`: the namespaces
    of its reads that failed. `notes`: what became of its read of the caller's private notes
    about `team`; notes an `entity_type` left unread (`untyped`) are not named to the caller,
    whose `type_check` says why, and the team's sentence names them as read."""
    # Whether the read looks for this caller's notes; None when that is not known. After a
    # failed read of the notes the question would wait as long again.
    theirs = None if notes == "failed" else bool(notes)
    if theirs:
        theirs = await private_notes.beside(op, partial(private_notes.searched, org, team), None)
    named, cut = theirs is not False, notes == "cut"
    missed = named and (cut or theirs is None)
    return Told(
        sentence(
            namespaces,
            private=named and not missed and notes != "untyped",
            unread=unread,
            private_unread=missed,
        ),
        sentence(
            whole or namespaces,
            private=named and not cut,
            unread=unread,
            private_unread=named and cut,
        ),
    )
