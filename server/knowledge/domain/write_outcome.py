"""What a document write answers it did.

Every document write answers `outcome` (what the call did), `revision` (the live revision
after it) and `written` (whether it stored anything), so one retry helper serves every
write route. Pure: no I/O."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from datetime import datetime

# What one document write did: a new revision is live (`published`), the call stored
# nothing because the document already held it (`unchanged`), a live document was
# deleted (`deleted`), or its title, description or tags changed or it was re-indexed
# (`updated`).
Outcome = Literal["published", "unchanged", "deleted", "updated"]
# What one `knowledge.bulk_add` entry did: as `Outcome`, or `refused`, an entry another
# check kept from being written while the others were.
BulkOutcome = Literal["published", "unchanged", "refused"]
WRITTEN: frozenset[str] = frozenset({"published", "deleted", "updated"})


def written(outcome: str) -> bool:
    """Whether a call that answers `outcome` stored something, as skill.save's `written`."""
    return outcome in WRITTEN


class Head(Protocol):
    """What these checks read of a document row (`documents.DocumentRow` is one)."""

    doc_id: str
    revision: int
    content_sha256: str
    actor: str
    ingested_at: datetime
    superseded_at: datetime | None


@dataclass(frozen=True)
class Live:
    """The live document at a write's address, as the write read it."""

    exists: bool
    revision: int
    content_sha256: str
    actor: str
    # When the live revision's text was written: a metadata edit carries it.
    written_at: datetime | None
    doc_id: str


NOTHING_LIVE = Live(False, 0, "", "", None, "")


def live_of(prior: Head | None) -> Live:
    """The live document a write would replace; a tombstone or no row is NOTHING_LIVE."""
    if prior is None or prior.superseded_at is not None:
        return NOTHING_LIVE
    return Live(
        True, prior.revision, prior.content_sha256, prior.actor, prior.ingested_at, prior.doc_id
    )
