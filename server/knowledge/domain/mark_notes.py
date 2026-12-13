"""The sentences a guarded knowledge write answers an agent when it stores nothing, worded
once.

`REFUSALS` holds each conflict sentence under its key and `TEMPLATES` the parts they name
a writer and a write time with; `conflict_note` picks the sentence of the case. Pure: no
I/O."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from server.knowledge.domain.sources import SOURCE_METADATA_OWNERS
from server.memory.domain import review_policy, trust

if TYPE_CHECKING:
    from server.knowledge.domain.write_outcome import DocumentCurrent

# The parts of a note: how it names a writer (`actor_label`) and when it wrote
# (`written_when`).
TEMPLATES: dict[str, str] = {
    "actor.person": "{name} (person)",
    "actor.agent": "{name} (agent)",
    "actor.worker": "Loom ({name})",
    "written_when": "{at:%Y-%m-%d %H:%M} UTC",
}

REFUSALS: dict[str, str] = {
    # `expected_revision: 0` (create only) at an address that holds a live document.
    "conflict_create_only": "Not written: a document already exists at {uri} (revision {r}).",
    # `expected_revision: N` with another revision live.
    "conflict": (
        "Not written: {uri} is at revision {r} (by {actor_label}, {written_when}); you read "
        "{expected}. Read it again (knowledge.get) and redo your edit on it."
    ),
    # As `conflict`, for a live revision whose row records no writer (a server without
    # sign-in records none).
    "conflict_no_actor": (
        "Not written: {uri} is at revision {r} (written {written_when}); you read {expected}. "
        "Read it again (knowledge.get) and redo your edit on it."
    ),
    # `expected_revision: N` at an address where nothing is live.
    "conflict_nothing_live": (
        "Not written: no document is live at {uri}; you read revision {expected}. Read it "
        "again (knowledge.get) before you write it."
    ),
    # Any `expected_revision` at a live document no write numbered (revision 0, a row older
    # than revision numbers): no value names it; a text write without one numbers it.
    "conflict_unnumbered": (
        "Not written: {uri} has no revision number yet, so expected_revision cannot name "
        "it. Read it again (knowledge.get), redo your edit on it and send it without "
        "expected_revision."
    ),
}

_WORKER_PREFIX = "worker:"


def actor_label(actor: str) -> str:
    """How a note names a writer (`server.memory.app.provenance.writer_actor`): `dana
    (person)` for `human:dana`, `ci-bot (agent)` for `process:ci-bot` and any other
    token's actor, what a source's refusal calls a Loom worker that owns its documents'
    source fields, `Loom (<name>)` for another worker; '' for none."""
    if not actor:
        return ""
    if actor in SOURCE_METADATA_OWNERS:
        return SOURCE_METADATA_OWNERS[actor]
    if actor.startswith(_WORKER_PREFIX):
        return TEMPLATES["actor.worker"].format(name=actor.removeprefix(_WORKER_PREFIX))
    if review_policy.is_person(actor):
        return TEMPLATES["actor.person"].format(name=actor.removeprefix(trust.HUMAN_PREFIX))
    return TEMPLATES["actor.agent"].format(name=actor.removeprefix(trust.PROCESS_PREFIX))


def written_when(at: datetime | None) -> str:
    """`2026-12-12 10:04 UTC` for a time stored in UTC (naive) or with an offset; '' for
    none."""
    if at is None:
        return ""
    utc = at.astimezone(UTC) if at.tzinfo is not None else at
    return TEMPLATES["written_when"].format(at=utc)


def conflict_note(source_uri: str, current: DocumentCurrent, *, expected: int) -> str:
    """The sentence of a write that stored nothing because `current`, the live document,
    is not the revision it named (`expected`, 0 for create only)."""
    label = actor_label(current.actor)
    if current.written_at is None:  # nothing live: a live revision has its write time
        key = "conflict_nothing_live"
    elif current.revision == 0:
        key = "conflict_unnumbered"
    elif expected == 0:
        key = "conflict_create_only"
    else:
        key = "conflict" if label else "conflict_no_actor"
    return REFUSALS[key].format(
        uri=source_uri,
        r=current.revision,
        actor_label=label,
        written_when=written_when(current.written_at),
        expected=expected,
    )
