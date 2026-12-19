"""Removal records: what a privacy removal of a document, a pending change's candidate or
a legal hold's deferral leaves in `loom.document_removals`, and the one predicate every
reader applies to them (docs/architecture/decision-lineage.md, "Purge"). Pure: no I/O.

A record moves `candidate` -> `removed` -> `purged`, `candidate` -> `cancelled`, and from
an open state or `removed` to `deferred` while a legal hold covers its document. Only a
privacy record in state `removed` or `purged` makes a privacy removal: a `deferred` one
leaves its document restorable until the hold's release decides."""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal, Protocol

KINDS: Final = ("privacy", "restorable")
STATES: Final = ("candidate", "deferred", "removed", "purged", "cancelled")
PRIVACY_CAUSES: Final = (
    "retention",
    "store_deleted",
    "rule",
    "channel_change",
    "optout",
    "erasure",
    "credential_revoked",
    "source_removed",
)
RESTORABLE_CAUSES: Final = ("source_retired", "store_retired", "copy_expired")
# The change_id of a deferral the retirement queue owns: the queue deletes the copy once
# nothing holds it, so a hold's release cancels the record.
RETIREMENT_QUEUE: Final = "retirement_queue"
OPEN_STATES: Final = ("candidate", "deferred")  # at most one per address and cause
PURGE_ACTOR: Final = "worker:knowledge-document-purge"
# not a setting: the record's transitions; set_state refuses any other. A deferred record
# is deferred again with new hold numbers.
TRANSITIONS: Final[Mapping[str, frozenset[str]]] = {
    "candidate": frozenset({"removed", "cancelled", "deferred"}),
    "deferred": frozenset({"removed", "cancelled", "deferred"}),
    "removed": frozenset({"purged", "deferred"}),
    "purged": frozenset(),
    "cancelled": frozenset(),
}
NIL_DOC_ID: Final = "00000000-0000-0000-0000-000000000000"
# The audit row that says no live copy of a source is left after a purge its credential's
# revocation decided: the receipt of the purge.
COPIES_PURGED: Final = "knowledge.source.copies_purged"
# A source removed with its documents: every copy removed for good.
SOURCE_REMOVED: Final = "source_removed"
# Why a person removed documents: the closed set a removal for good, a rule and a
# restorable exclusion record. A bounded set, so the removals metric can count by it.
REASONS: Final = ("privacy", "legal", "quality", "other")
Reason = Literal["privacy", "legal", "quality", "other"]
# The migration that adds a removal's reason and requester; tests/unit/test_removal_request.py
# ties it to the file. A rule with a requester, a change of cause `source_removed` and a
# removal record of that cause are written only once every live process runs it.
PRIVACY_REMOVAL_MIGRATION: Final = 288


class HoldCheck(Protocol):
    """The legal holds of one namespace, as a removal asks them (`legal_holds.HeldSet`)."""

    def covers(
        self, source_names: str | Collection[str] | None, source_uri: str
    ) -> tuple[int, ...]:
        """The numbers of the holds covering the document, () when none: by one source
        name, every `source:` name of its head (a hold on any covers it), or none."""
        ...


class NoHolds:
    """A namespace no legal hold covers."""

    def covers(
        self, source_names: str | Collection[str] | None, source_uri: str
    ) -> tuple[int, ...]:
        return ()


def removal_id_for(scope: str, source_uri: str) -> str:
    """The same id on every retry of one change or pass (`scope`: the change id, else the
    pass id) for one address."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"loom-removal:{scope}\x1f{source_uri}"))


def deferral_id(cause: str) -> str:
    """One restorable deferral per address and cause: a second deferral rewrites it."""
    return f"hold:{cause}"


def record_doc_id(doc_id: str) -> str:
    """'' for the zero UUID, which a row written before documents carried ids holds."""
    return "" if doc_id == NIL_DOC_ID else doc_id


@dataclass(frozen=True, slots=True)
class Removal:
    removal_id: str
    kind: str
    cause: str
    state: str
    source_name: str
    item_type: str
    item_time: datetime | None
    hold_ids: tuple[int, ...]
    pass_id: str
    source_uri: str = ""
    address_sha256: str = ""
    change_id: str = ""
    rule_id: str = ""
    doc_id: str = ""  # '' for the zero UUID
    changed_at: datetime | None = None


def _newest(
    records: Sequence[Removal], doc_id: str | None, kind: str, states: Collection[str]
) -> Removal | None:
    return next(
        (
            r
            for r in records
            if r.kind == kind and r.state in states and (doc_id is None or r.doc_id == doc_id)
        ),
        None,
    )


def privacy_removal(records: Sequence[Removal], doc_id: str | None) -> Removal | None:
    """The newest of one address's records (newest first) that removed `doc_id` for
    privacy: kind `privacy`, state `removed` or `purged`; with `doc_id` None (no row left)
    any document's. Never `deferred`: a held document stays restorable. A record of another
    `doc_id` removed an earlier document at the address."""
    return _newest(records, doc_id, "privacy", ("removed", "purged"))


def restorable_removal(records: Sequence[Removal], doc_id: str | None) -> Removal | None:
    """The newest restorable record in state `removed` naming `doc_id` (any with None): a
    held document retired once its hold was released, with the finer cause."""
    return _newest(records, doc_id, "restorable", ("removed",))


def receipt_subject(
    *,
    source: str,
    source_id: str,
    kind: str,
    cause: str,
    mechanism: str,
    removed: int,
    deferred: int,
    done_at: str,
    learned_at: str = "",
    due_by: str = "",
    late: bool | None = None,
    purged: int | None = None,
    hold_ids: Sequence[int] = (),
    decisions_kept: int | None = None,
    copies_reached: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """The subject of every `COPIES_PURGED` row: the source, its kind, the cause and how it
    was decided, the records removed and deferred, and when no live copy was left, always;
    each of the other keys only when given, so every purge's row has one shape and an
    unset key never reads as null. Ids, names, counts and times only."""
    subject: dict[str, Any] = {
        "source": source,
        "source_id": source_id,
        "kind": kind,
        "cause": cause,
        "mechanism": mechanism,
        "removed": removed,
        "deferred": deferred,
        "done_at": done_at,
    }
    optional: dict[str, Any] = {
        "learned_at": learned_at,
        "due_by": due_by,
        "late": late,
        "purged": purged,
        "hold_ids": [int(h) for h in hold_ids],
        "decisions_kept": decisions_kept,
        "copies_reached": [dict(c) for c in copies_reached],
    }
    subject.update((k, v) for k, v in optional.items() if v not in ("", None, []))
    return subject
