"""The team vocabulary fields of an ontology entry: usage notes, code refs and the
transitive flag of a relation verb, their bounds, and the pure rules of a register
(docs/architecture/team-vocabulary.md)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

# The number of schemas/migrations/315_ontology_vocabulary.sql: a vocabulary field is
# stored only once every live replica runs it. tests/unit/test_schema_baseline.py ties
# the constant to the file, so a renumber that misses it fails.
VOCABULARY_MIGRATION: Final = 315
# The number of schemas/migrations/316_ontology_code_refs.sql: a code ref is stored only
# once every live replica runs it, since only a build with the refs table writes the rows
# that follow the ref. Tied to the file by the same test.
CODE_REFS_MIGRATION: Final = 316
USAGE_NOTES_MAX: Final = 300  # not a setting: the wire's bound on an entry's usage notes
CODE_REFS_MAX: Final = 8  # not a setting: the wire's bound on an entry's code refs
# A new or changed description, checked against the stored row: one stored before the
# bound is accepted back unchanged, so a status write that re-sends it never fails.
DESCRIPTION_WIRE_MAX: Final = 4_000  # not a setting: the wire's bound on a description
# The characters of an entity type's description extraction is shown, and the most a
# drafted definition keeps. Not a setting: it bounds the prompt.
DESCRIPTION_CHARS: Final = 160
NAMES_FILTER_MAX: Final = 50  # not a setting: the wire's bound on a names filter
# The register fields an older build ignores, beside an entity type's aliases.
VOCABULARY_FIELDS: Final = ("usage_notes", "code_refs", "transitive")


def deliverable(status: str, usage_notes: str, code_refs: Sequence[str]) -> bool:
    """Whether agents may be told the entry: accepted, with usage notes or code refs. An
    entry registered for extraction alone holds neither, so it never adds agent context."""
    return status == "accepted" and bool(usage_notes or code_refs)


def kept[T](sent: T | None, stored: T | None, default: T) -> T:
    """A field not sent keeps the stored value; a new entry takes the default."""
    if sent is not None:
        return sent
    return default if stored is None else stored
