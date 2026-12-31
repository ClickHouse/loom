"""Removal records: what a privacy removal of a document, a pending change's candidate or
a legal hold's deferral leaves in `loom.document_removals`, and the one predicate every
reader applies to them (docs/architecture/decision-lineage.md, "Purge"). Pure: no I/O.

A record moves `candidate` -> `removed` -> `purged`, `candidate` -> `cancelled`, and from
an open state or `removed` to `deferred` while a legal hold covers its document. Only a
privacy record in state `removed` or `purged` makes a privacy removal: a `deferred` one
leaves its document restorable until the hold's release decides.

Every record also names how its removal was decided (`Decided`): the mechanism, for a
listing its size and digest, and the reader profile the source runs under."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol, get_args

from server.core.datetimes import UNIX_EPOCH, as_aware_utc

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
    "rolling_expired",
    "excluded_author",
)
# The privacy causes a provider's terms decide. The terms bound everything the source's
# text produced, so a decision deleted for one also takes, one hop, the rows any writer
# derived from it (docs/architecture/decision-lineage.md, "Terms causes").
TERMS_CAUSES: Final = ("rolling_expired",)
RESTORABLE_CAUSES: Final = ("source_retired", "store_retired", "copy_expired")
# The change_id of a deferral the retirement queue owns: the queue deletes the copy once
# nothing holds it, so a hold's release cancels the record.
RETIREMENT_QUEUE: Final = "retirement_queue"
OPEN_STATES: Final = ("candidate", "deferred")  # at most one per address and cause
PURGE_ACTOR: Final = "worker:knowledge-document-purge"
MAX_CANDIDATES: Final = 10_000  # not a setting: the addresses one candidate count takes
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
# A record's time against a document version, which is nanoseconds since the epoch.
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND: Final = timedelta(microseconds=1)
# The audit row that says no live copy of a source is left after a purge its credential's
# revocation decided: the receipt of the purge.
COPIES_PURGED: Final = "knowledge.source.copies_purged"
# A source removed with its documents: every copy removed for good.
SOURCE_REMOVED: Final = "source_removed"
# Why a person removed documents: the closed set a removal for good, a rule and a
# restorable exclusion record. A bounded set, so the removals metric can count by it.
Reason = Literal["privacy", "legal", "quality", "other"]
REASONS: tuple[Reason, ...] = get_args(Reason)
# The migration that adds a removal's reason and requester; tests/unit/test_removal_request.py
# ties it to the file. A rule with a requester, a change of cause `source_removed` and a
# removal record of that cause are written only once every live process runs it.
PRIVACY_REMOVAL_MIGRATION: Final = 289

# How a removal was decided: absence from a complete listing, the item's own lookup, a
# feed's or worker's report, the item leaving the source's scope, retention, a rule, an
# exclusion list, a person's opt-out, the source's removal, a revoked or expired
# credential, or a person erasure. The cause stays in its own column; a rolling source's
# copy removed at its window's end (`rolling_expired`) was decided by retention.
Mechanism = Literal[
    "listing",
    "lookup",
    "feed",
    "scope_change",
    "retention",
    "rule",
    "privacy_exclusion",
    "opt_out",
    "source_removed",
    "revocation",
    "erasure",
]
MECHANISMS: Final[tuple[Mechanism, ...]] = get_args(Mechanism)
# The mechanism a cause implies when the writer has no finer one: what a chat source's
# privacy removal, a control change's candidates and a hold release's removals and audit
# rows name, and what a rewrite gives a record that names none (one written before records
# named their mechanism).
MECHANISM_OF_CAUSE: Final[Mapping[str, Mechanism]] = {
    "retention": "retention",
    "store_deleted": "lookup",
    "rule": "rule",
    "channel_change": "scope_change",
    "optout": "opt_out",
    "erasure": "erasure",
    "credential_revoked": "revocation",
    "source_removed": "source_removed",
    "rolling_expired": "retention",
    "excluded_author": "privacy_exclusion",
    "source_retired": "source_removed",
    "store_retired": "lookup",
    "copy_expired": "revocation",
}
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")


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


@dataclass(frozen=True, slots=True)
class Decided:
    """How a removal was decided. `listing_count` and `listing_digest` belong to a
    `listing` decision alone; `profile_digest` is the reader profile's, '' for none. A
    value that breaks either is a programming error: it raises, and no record is written."""

    mechanism: Mechanism
    listing_count: int = 0
    listing_digest: str = ""
    profile_digest: str = ""

    def __post_init__(self) -> None:
        if self.mechanism not in MECHANISMS:
            raise ValueError(f"unknown removal mechanism {self.mechanism!r}")
        if self.mechanism != "listing" and (self.listing_count or self.listing_digest):
            raise ValueError("a listing count and digest belong to a listing decision")
        if self.listing_count < 0:
            raise ValueError("a listing count is not negative")
        for digest in (self.listing_digest, self.profile_digest):
            if digest and not _SHA256_HEX.fullmatch(digest):
                raise ValueError("a digest is 64 lower-case hex characters")

    def columns(self) -> dict[str, Any]:
        """The record columns that carry it."""
        return {
            "mechanism": self.mechanism,
            "listing_count": self.listing_count,
            "listing_digest": self.listing_digest,
            "profile_digest": self.profile_digest,
        }

    def subject(self) -> dict[str, Any]:
        """Its audit subject keys (`decision_subject`)."""
        return decision_subject(**self.columns())


def decision_subject(
    *, mechanism: str, listing_count: int, listing_digest: str, profile_digest: str
) -> dict[str, Any]:
    """The audit subject keys of how a removal was decided, each only where set: the
    mechanism, a listing's count and digest (a listing that recorded neither names
    neither), the profile digest."""
    subject: dict[str, Any] = {"mechanism": mechanism} if mechanism else {}
    if listing_digest:
        subject.update(listing_count=listing_count, listing_digest=listing_digest)
    if profile_digest:
        subject["profile_digest"] = profile_digest
    return subject


def listing_digest(item_ids: Iterable[str]) -> str:
    """sha256 over the distinct item ids, sorted, each followed by a newline: the same
    listing gives the same digest in any order."""
    h = hashlib.sha256()
    for item_id in sorted(set(item_ids)):
        h.update(item_id.encode("utf-8") + b"\n")
    return h.hexdigest()


def removal_id_for(scope: str, source_uri: str) -> str:
    """The same id on every retry of one change or pass (`scope`: the change id, else the
    pass id) for one address."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"loom-removal:{scope}\x1f{source_uri}"))


def retirement_id(pass_id: str, source_uri: str) -> str:
    """The id of a pass's retirement record of one address, apart from the privacy
    record the same pass gives it (`removal_id_for`): a retirement never writes over a
    privacy removal, which the purge must still read."""
    return removal_id_for(f"retire:{pass_id}", source_uri)


def deferral_id(cause: str) -> str:
    """One restorable deferral per address and cause: a second deferral rewrites it."""
    return f"hold:{cause}"


def record_doc_id(doc_id: str) -> str:
    """'' for the zero UUID, which a row written before documents carried ids holds."""
    return "" if doc_id == NIL_DOC_ID else doc_id


def of_purged_document(
    doc_id: str, version: int, purged: Iterable[tuple[str, int, datetime]]
) -> bool:
    """Whether a stored row, by its document id ('' for none) and its version (its
    writer's clock in nanoseconds), is of a document a privacy removal record in state
    `purged` at its address stands for. `purged`: each such record's document id, the
    version of the head its removal read (0 for a record that holds none) and when it
    entered the state. A record names the row's id (the zero UUID for a row with none),
    or entered the state after the version was written and holds no version or one at or
    above the row's: each text write of a document stored another id, and a row above
    the version a record holds was written after the removal's read. A record's time is
    counted in whole nanoseconds since the epoch, as a version is: a float of seconds
    cannot hold one."""
    own = doc_id or NIL_DOC_ID
    return any(
        named == own
        or (version < (at - _EPOCH) // _MICROSECOND * 1000 and (below == 0 or version <= below))
        for named, below, at in purged
    )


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
    mechanism: str = ""  # '' for a record written before records named one
    listing_count: int = 0
    listing_digest: str = ""
    profile_digest: str = ""


def deferred_ns(r: Removal) -> int:
    """The first nanosecond of the millisecond the record was deferred in: a head written
    in that millisecond counts as newer. The release leg runs a deferral only while the
    address's head is older than this."""
    if r.changed_at is None:
        return 0
    return (as_aware_utc(r.changed_at) - UNIX_EPOCH) // timedelta(milliseconds=1) * 1_000_000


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
    mirrored: bool,
    learned_at: str = "",
    due_by: str = "",
    late: bool | None = None,
    purged: int | None = None,
    hold_ids: Sequence[int] = (),
) -> dict[str, Any]:
    """The subject of every `COPIES_PURGED` row: the source, its kind, the cause and how it
    was decided, the records removed and deferred, when no live copy was left, and whether
    the purge could reach a copy in the namespace's mirror (`mirrored`), always; each of
    the other keys only when given, so every purge's row has one shape and an unset key
    never reads as null. Ids, names, counts and times only. The counts and the holds take
    every copy the purge reached, so a reader whose labels may hide one of them is answered
    neither (`uncounted`), and neither is anyone but an admin of the namespace where one
    could be in the mirror, under its own access list (`counts_mirror_copies`).
    `mirrored`, which every reader is answered, says where the purge could find a copy,
    never whether it found one."""
    subject: dict[str, Any] = {
        "source": source,
        "source_id": source_id,
        "kind": kind,
        "cause": cause,
        "mechanism": mechanism,
        "removed": removed,
        "deferred": deferred,
        "done_at": done_at,
        RECEIPT_MIRRORED: mirrored,
    }
    optional: dict[str, Any] = {
        "learned_at": learned_at,
        "due_by": due_by,
        "late": late,
        "purged": purged,
        "hold_ids": [int(h) for h in hold_ids],
    }
    subject.update((k, v) for k, v in optional.items() if v not in ("", None, []))
    return subject


# The audit rows whose subject counts or names documents of a namespace, which may carry
# a removal entry a reader of the namespace does not hold: a `knowledge.delete` row that
# names its addresses in a list (a retirement page's and a released hold's delete,
# `address_hmacs` and an earlier build's `address_sha256s`), a removal's row, which
# counts the documents left (`documents_pending`) and those a legal hold keeps
# (`documents_on_hold`), and a purge's receipt, which counts the copies it removed,
# purged and saw a hold defer and names those holds (`RECEIPT_COUNTS`). A person's delete
# and a sync's retirement of one document name one `source_uri` and count nothing.
COUNTING_EVENTS: Final = frozenset({"knowledge.delete", "knowledge.source.remove", COPIES_PURGED})
LISTED_ADDRESSES: Final = ("address_hmacs", "address_sha256s")
REMOVAL_COUNTS: Final = ("documents_pending", "documents_on_hold")
RECEIPT_COUNTS: Final = ("removed", "deferred", "purged")
RECEIPT_HOLDS: Final = "hold_ids"
# The receipt's key that says whether its purge could reach a copy in the namespace's mirror.
RECEIPT_MIRRORED: Final = "mirrored"
# The audit rows that each name one document of their namespace by the keyed hash of its
# address (`address_hmac`, an earlier build's `address_sha256`), which a document check
# matches: the row a removal writes for one copy it removed, saw a legal hold defer or
# purged, a speaker erasure's rewrite of one, and the end of an erasure's wait on a hold
# over one. A copy can carry a removal entry a reader of the namespace does not hold, and
# the row names no label, so the row itself is about a copy such a reader is not served.
ONE_DOCUMENT_EVENTS: Final = frozenset(
    {
        "knowledge.document.removed",
        "knowledge.document.deferred",
        "knowledge.document.purged",
        "knowledge.document.rewritten",
        "erasure.hold_wait.finished",
    }
)


def counts_mirror_copies(event_type: str, subject: str) -> bool:
    """Whether an audit row's stored subject is a purge's receipt that may count a copy in
    the namespace's mirror, whose access list is the copy's own: one that says it could
    reach the mirror, and one that does not say `mirrored: false`, as an earlier build
    wrote every receipt. False for any other row."""
    if event_type != COPIES_PURGED:
        return False
    try:
        parsed = json.loads(subject)
    except ValueError:
        return True
    return not isinstance(parsed, dict) or parsed.get(RECEIPT_MIRRORED) is not False


def uncounted(event_type: str, subject: Mapping[str, Any]) -> dict[str, Any]:
    """`subject`, a parsed row of one of COUNTING_EVENTS, with nothing that counts or names
    its documents: a `knowledge.delete` row that names its addresses in a list
    (`LISTED_ADDRESSES`) with `documents` null and neither list, as a retirement writes one
    wherever the org may hold a labelled row; a removal's counts null; a receipt's counts
    null and no holds, since a hold that deferred only a hidden copy would name it. Any
    other subject as given."""
    if event_type == "knowledge.delete" and any(f in subject for f in LISTED_ADDRESSES):
        kept = {k: v for k, v in subject.items() if k not in LISTED_ADDRESSES}
        return {**kept, "documents": None}
    if event_type == "knowledge.source.remove":
        return {**subject, **{k: None for k in REMOVAL_COUNTS if k in subject}}
    if event_type == COPIES_PURGED:
        kept = {k: v for k, v in subject.items() if k != RECEIPT_HOLDS}
        return {**kept, **{k: None for k in RECEIPT_COUNTS if k in subject}}
    return dict(subject)
