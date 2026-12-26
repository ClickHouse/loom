"""The `ontology_notes` a memory write answers: what the namespace's vocabulary makes of the
verbs a write states (`server.identity.domain.ontology_notes`), read from the cached
ontology snapshot before anything is written. Notes depend on the request and the
snapshot alone, so a projection that runs after the answer, or fails, changes none. A
write answers and counts them only once it stored the facts they are about (`answered`):
a note says what was stored."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import asdict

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


async def for_writes(
    org: str, namespace: str, writes: Sequence[Sequence[Sequence[str]]]
) -> list[list[ontology_notes.Note]]:
    """`ontology_notes.for_write` of each of `writes`, the (subject, verb, object) triples
    of one write or bulk entry each, in order, sharing one `Suggested`. A call stating no
    triple reads nothing; an unread snapshot answers no notes (`snapshot_or_none` notes
    it)."""
    snap = None
    if any(writes):
        snap = await namespace_ontology.snapshot_or_none(org, namespace)
    if snap is None:
        return [[] for _ in writes]
    suggested: ontology_notes.Suggested = {}
    return [
        ontology_notes.for_write(
            snap, relations=triples, given=None, entities=(), suggested=suggested
        ).notes
        for triples in writes
    ]
