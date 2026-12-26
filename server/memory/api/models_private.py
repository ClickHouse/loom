"""memory.move_to_team — give a team a private note the caller kept about it.

A private note is a memory in the person's own namespace, saved by `memory.set` with
`private: true`. The move writes its text to the team's namespace with its author and its
dates, and retires the note in the same write, so one live copy exists before and after."""

from __future__ import annotations

from pydantic import BaseModel, Field


class MemoryMoveToTeamInput(BaseModel):
    """Move the caller's own private note about `namespace` into that namespace, where
    everyone who can read it sees the note with its author and its date. A note kept for one
    session, branch or person applies everywhere there. Earlier versions stay private. The
    caller needs WRITER there and in their own namespace. A note that does not exist and a
    token whose private notes are not read answer alike (404 RESOURCE_NOT_FOUND). When the
    team already holds the key with another text, or with the same text for another repository
    or for one session, branch or person, nothing moves and the 409 KEY_TAKEN shows both; a
    pinned memory that contradicts the note refuses the move too (409 PINNED_CONFLICT).
    A note written from reads of other namespaces, or one that carries a removal, is refused
    (422 LABELLED_COPY_REFUSED): the team would serve it to every reader there. A removal of
    the team itself is refused too: no reader of the team needs it, and the team's row would
    stop its snapshot and export. Sending the same move again answers `already_there`."""

    org: str
    # The team's namespace, which the note was saved about.
    namespace: str
    # The note's key in the person's own namespace.
    memory_key: str = Field(min_length=1)
    # The key the team's memory takes; empty = the note's own.
    new_key: str = ""


class MemoryMoveToTeamOutput(BaseModel):
    # True when the team's namespace holds the text and the private note is retired.
    moved: bool
    # True when the team held that text before this call, which then wrote nothing there: an
    # earlier send of the same move, or a memory of the team's own.
    already_there: bool = False
    # The version of the team's memory.
    version: int
    # The key of the team's memory: another than the one asked for when the team held the
    # text under it.
    memory_key: str
