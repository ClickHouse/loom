"""memory.import — memory items another memory system already distilled, written into
the caller's namespace through the bulk write path."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from server.core.datetimes import to_naive_utc_second
from server.memory.api.models_common import RecordTime, _Identity
from server.memory.api.models_labels import (
    DerivedFrom,
    LabelFields,
    LabelReply,
    PerItemApplied,
    PerItemOutcomeField,
    PerItemRow,
)
from server.memory.domain.delete_marks import caller_trace
from server.memory.domain.memory_import import Note, Outcome, Reason
from server.memory.domain.sensitivity import Sensitivity
from server.operations.base import LEDGER_WITHHELD

# The most entries one call takes; the bulk write conflict-checks every one of them,
# whatever LOOM_BULK_CONFLICT_CHECK_MAX_ENTRIES caps a memory.bulk_set at.
MAX_IMPORT_ENTRIES = 200  # not a setting: a wire bound the request schema publishes
# The longest item text, in characters, a bound on what one row stores. The row is
# embedded and indexed by the first 1,200 characters of its JSON, non-ASCII characters as
# themselves (`excerpt.EXCERPT_LIMIT`); a text whose stored JSON, which writes each
# non-ASCII character as a six-character escape, runs past that is also cut into verbatim
# chunks, as a long memory.set value is, up to `memory_set_chunk_max_chunks` of them.
MAX_IMPORT_VALUE_CHARS = 30_000  # not a setting: a wire bound
# The most tags one item carries, and the longest tag.
MAX_IMPORT_TAGS = 64  # not a setting: a wire bound
MAX_IMPORT_TAG_CHARS = 256  # not a setting: a wire bound
# The longest source pointer and category name an item names.
MAX_IMPORT_TRACE_CHARS = 512  # not a setting: a wire bound
MAX_IMPORT_CATEGORY_CHARS = 256  # not a setting: a wire bound


class _MemoryImportEntry(LabelFields):
    # The item's text, stored verbatim (at least one non-whitespace character).
    value: str = Field(..., max_length=MAX_IMPORT_VALUE_CHARS, pattern=r"\S")
    # Labels stored with the item, filterable at recall.
    tags: list[Annotated[str, Field(max_length=MAX_IMPORT_TAG_CHARS)]] = Field(
        default_factory=list, max_length=MAX_IMPORT_TAGS
    )
    # When the source system first knew the item, stored as `valid_at`, between 1970 and
    # 2106; None = unknown.
    valid_at: RecordTime | None = None
    # When the item stops being true, stored as `valid_to` as memory.set stores it: reads
    # drop the item past it. After `valid_at`, between 1970 and 2106; None = open.
    valid_to: RecordTime | None = None
    # The item's id or path in the source system; '' stores its key instead.
    source_trace: str = Field(default="", max_length=MAX_IMPORT_TRACE_CHARS)
    # A category the namespace registered to link the item's key to; '' = none (the
    # result's `note` says when it is not linked).
    category: str = Field(default="", max_length=MAX_IMPORT_CATEGORY_CHARS)
    # Sensitivity tier; '' = detect from the value, as memory.bulk_set does.
    sensitivity: Sensitivity = ""
    derived_from: DerivedFrom = None

    @field_validator("source_trace")
    @classmethod
    def _source_trace(cls, v: str) -> str:
        return caller_trace(v)

    @field_validator("valid_at", "valid_to")
    @classmethod
    def _as_stored(cls, v: datetime | None) -> datetime | None:
        # Naive UTC to the second, as the columns hold it, so times the store holds as one
        # compare equal however the client wrote the zone or the fraction.
        return None if v is None else to_naive_utc_second(v)

    @field_validator("valid_to")
    @classmethod
    def _ends_after_start(cls, v: datetime | None, info: ValidationInfo) -> datetime | None:
        # An interval empty once stored would be dropped by every read.
        start = info.data.get("valid_at")
        if v is not None and start is not None and v <= start:
            raise ValueError("must be after valid_at")
        return v


class MemoryImportInput(_Identity, PerItemOutcomeField):
    """Import items another memory system distilled, through every check a write makes.

    The checks are dedupe, conflict, blacklist, pin and lock, and the items land in the
    caller's namespace. Each item is stored under a key derived from its text (`import:`
    and 24 hex characters of its SHA-256), as `source_class=imported`, so a re-run of
    the same import writes nothing new. The entries share the caller's identity tuple. A
    dry run makes every check and answers the outcome each entry would have.
    """

    # The items to import, 1 to 200: each one's text, and optionally its tags, the time
    # the source first knew it, the time it stops being true, its source pointer, a
    # category, a sensitivity tier and what it was derived from. They are written through
    # `memory.bulk_set`, where an entry can keep a stored row's level, so the ledger row
    # keeps only their length. Validation stops at the first invalid entry.
    entries: Annotated[list[_MemoryImportEntry], LEDGER_WITHHELD] = Field(
        ..., min_length=1, max_length=MAX_IMPORT_ENTRIES, fail_fast=True
    )
    # Make every check and answer each entry's outcome; no memory, link or audit row is written.
    dry_run: bool = False

    @model_validator(mode="after")
    def _repeats_match(self) -> MemoryImportInput:
        # An entry repeating an earlier entry's text is not written again, so it may not
        # carry other labels that would be dropped.
        first: dict[str, int] = {}
        for i, entry in enumerate(self.entries):
            j = first.setdefault(entry.value, i)
            if self.entries[j] != entry:
                raise ValueError(f"entries {j} and {i} have the same value but different fields")
        return self


class _MemoryImportResult(LabelReply, PerItemRow):
    # The entry's position in the request's `entries`.
    index: int
    # The key the item is stored under, or would be.
    key: str
    # written | held (another memory holds the fact; nothing is written) | skipped
    # (the key is left as it is; `reason` says why) | refused (a check refused it).
    outcome: Outcome
    # Why the entry was not plainly written; the values are listed in
    # docs/features/memory/writing.md#importing-from-another-memory-system.
    reason: Reason = ""
    # The key holding the text, for an identity_duplicate entry; '' otherwise.
    held_by: str = ""
    # For an entry refused as `checks_required`: the hash an administrator of the
    # namespace records passing results under with knowledge.suites.submit_results,
    # after which the same entry is written; '' otherwise.
    content_sha256: str = ""
    # Why a refused entry was refused, as its write words it: the label refusal's text,
    # or for `write_refused` the code and why (an invalid field named first, as `field:
    # message`); '' for any other outcome.
    message: str = ""
    # Why the entry's category is not linked to its key, listed in the same section;
    # '' when it is linked.
    note: Note = ""


class _MemoryImportTotals(BaseModel):
    # Entries whose key got a new version.
    written: int = 0
    # Entries another memory already held.
    held: int = 0
    # Entries whose key was left as it is, or that repeated an entry written earlier.
    skipped: int = 0
    # Entries a check refused.
    refused: int = 0


class MemoryImportOutput(PerItemApplied):
    # How many entries ended each way.
    totals: _MemoryImportTotals
    # One result per entry, in request order.
    results: list[_MemoryImportResult]
    # True for a dry run: each outcome is what the import would do; no memory, link or audit
    # row was written.
    dry_run: bool = False
    # Entries written with a `valid_to` (on a dry run, that would be). Null from a server
    # that does not read `valid_to`.
    valid_to_written: int | None = None
    # The keys of the entries refused with reason `memory_protected`: a person pinned or
    # verified the memory they would change, and the namespace's `memory_protection` lets
    # only a person change one.
    skipped_protected: list[str] = Field(default_factory=list)
    # How many entries sent `labels` and had their label computed from them, on a dry run
    # too; a server that does not take per-entry labels answers none.
    labels_applied: int = 0
    # Entries written whose stored JSON, where a non-ASCII character takes six, runs past
    # 1,200 characters and whose verbatim chunks, which search reads, were stored, as a
    # long memory.set value's are; on a dry run, those whose chunks would be. A `high`
    # entry, never embedded, and one written as a `duplicate`, whose canonical answers for
    # it, are not chunked, nor is an entry whose chunks failed to embed, nor one whose
    # agent and user hold a `high` memory of its key under any session, which a dry run
    # still counts.
    chunked: int = 0
    # Of the `chunked` entries, those whose text runs past the chunk cap
    # (LOOM_MEMORY_SET_CHUNK_MAX_CHUNKS): no search finds a passage past it.
    clipped: int = 0
