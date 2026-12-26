"""The `ontology_notes` a memory write answers: what the namespace's vocabulary makes of the
verbs and entity types a write states (`server.identity.domain.ontology_notes`), read from
the cached ontology snapshot before anything is written, with the types that resolved,
which the write stores. Notes depend on the request and the snapshot alone, so a
projection that runs after the answer, or fails, changes none. A write answers and counts
them only once it stored the facts they are about (`answered`): a note says what was
stored."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from typing import NamedTuple

from server.identity.app import namespace_ontology
from server.identity.domain import ontology_notes
from server.memory.api.models_crud import OntologyNote
from server.observability import metrics


def wire(notes: Iterable[ontology_notes.Note]) -> list[OntologyNote]:
    """`notes` as a write's answer carries them."""
    return [OntologyNote(**asdict(n)) for n in notes]


def warning_texts(notes: Iterable[ontology_notes.Note]) -> list[str]:
    """`memory.set_from_messages`'s `ontology_warnings`: the text of each note but an
    alias's, whose fact was stored under its verb, so its writer has nothing to fix."""
    return [n.text for n in notes if n.reason != "alias"]


def answered(notes: Sequence[ontology_notes.Note]) -> list[OntologyNote]:
    """The answer of a write that stored the facts `notes` are about, counted by reason
    (`loom.ontology.notes`)."""
    for reason, n in Counter(note.reason for note in notes).items():
        metrics.record_ontology_notes(reason, n)
    return wire(notes)


class Stated(NamedTuple):
    """What one write or bulk entry states: its (subject, verb, object) triples, its
    `entity_types` as sent (None for none) and the entities it names."""

    relations: Sequence[Sequence[str]]
    types: Mapping[str, str] | None = None
    entities: Sequence[str] = ()


class Noted(NamedTuple):
    """One write's notes, and the types it stores by canonical entity (those of its
    `entity_types` that name an accepted type); None when it stores no type row: it sent
    no `entity_types`, or the vocabulary is unread or accepts no type."""

    notes: list[ontology_notes.Note]
    types: dict[str, str] | None


async def for_writes(org: str, namespace: str, writes: Sequence[Stated]) -> list[Noted]:
    """`ontology_notes.for_write` of each of `writes`, in order, sharing one `Suggested`. A
    call that states no triple and sends no `entity_types` reads nothing; an unread
    snapshot answers no notes and stores no type (`snapshot_or_none` notes it), so it
    clears none either."""
    snap = None
    if any(w.relations or w.types is not None for w in writes):
        snap = await namespace_ontology.snapshot_or_none(org, namespace)
    if snap is None:
        return [Noted([], None) for _ in writes]
    suggested: ontology_notes.Suggested = {}
    out: list[Noted] = []
    for w in writes:
        notes, types = ontology_notes.for_write(
            snap, relations=w.relations, given=w.types, entities=w.entities, suggested=suggested
        )
        out.append(Noted(notes, None if w.types is None or snap.types.empty else types))
    return out
