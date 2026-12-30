"""The re-derivation of a decision version a privacy removal stripped while another source
still supports it (docs/architecture/decision-lineage.md, "Re-derivation"): its states, the
reasons a try fails or a version is purged, when a failed try is tried again, and how the
remaining sources' addresses are stored. Pure: no I/O."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any, Final

from server.memory.domain.decision_people import without_fields
from server.memory.domain.decision_removal import DocRef
from server.memory.domain.decision_schema import SCRUBBED_FIELDS

# The migration that adds `loom.decision_rederivations`: a removal queues a version and the
# worker runs only once every live process runs it.
DECISION_REDERIVE_MIGRATION: Final = 496
# The worker, as `loom.worker_status`, the ledger's operation and the spend table read it.
WORKER: Final = "decision_rederive"
OPERATION: Final = f"worker.{WORKER}"

# A row's states: waiting for its re-derivation, written again from its remaining sources,
# or purged on a failure, at its deadline, by the removal's cap or for want of a notice;
# `moved` ends a narrowing's row as `purged` ends a removal's, the version's copy being in
# the mirror already.
PENDING: Final = "pending"
DONE: Final = "done"
PURGED: Final = "purged"
MOVED: Final = "moved"
# What a version not written again by its deadline becomes: purged, or for a narrowing,
# whose copy the mirror holds, purged from the collection and its row `moved`.
ON_FAIL_PURGE: Final = "purge"
ON_FAIL_MOVE: Final = "move"

# Why a try failed or waited, and why a version was purged: the provider failed or its
# reply did not read; the namespace's daily cost cap or an org hold stopped the call; the
# reply's quotes are not in the remaining sources' words; the restated texts could not be
# written back (the record or the row moved, or the write failed); the blacklist or a lock
# refuses the restated texts, which brings the deadline to the try; no remaining source's
# people were told that a model reads it; the removal reached its cap of re-derived
# versions; the removal's pass deleted the decision whole before it queued the version;
# the deadline passed with no try failed.
PROVIDER: Final = "provider"
CAP: Final = "cap"
SUPPORT: Final = "support"
WRITE: Final = "write"
REFUSED: Final = "refused"
NOTICE: Final = "notice"
REMOVAL_CAP: Final = "removal_cap"
DELETED: Final = "deleted"
DEADLINE: Final = "deadline"
# Why the removal's pass purged a version it never queued.
NEVER_QUEUED: Final = (NOTICE, REMOVAL_CAP, DELETED)

# not a setting: a privacy removal's bound, past which nothing it took may remain anywhere
REDERIVE_BOUND: Final = timedelta(hours=24)
# not a setting: the first retry's wait after a failed try, doubled each failed try
RETRY_FIRST: Final = timedelta(seconds=60)
# not a setting: the longest wait between tries, so a provider outage costs one try an hour
RETRY_MAX: Final = timedelta(hours=1)


def retry_after(tries: int) -> timedelta:
    """The wait after a failed try when `tries` failed before it: 60 s, 120 s, 240 s, ...
    at most an hour."""
    if tries >= 6:  # 60 s × 2^6 is past the hour already
        return RETRY_MAX
    return min(RETRY_FIRST * (1 << tries), RETRY_MAX)


def due_at(removed_at: datetime) -> datetime:
    """The deadline of a version a removal at `removed_at` stripped."""
    return removed_at + REDERIVE_BOUND


def within_cap(queued: int, cap: int) -> int:
    """How many more versions a removal that queued `queued` may re-derive under `cap`
    (`memory_decision_rederive_max_per_removal`): none at 0."""
    return max(cap - queued, 0)


def was_queued(state: str, reason: str) -> bool:
    """Whether a row in `state` for `reason` is of a version the removal queued, which its
    cap counts: pending, done, or purged or moved after it was queued."""
    return state not in (PURGED, MOVED) or reason not in NEVER_QUEUED


def ended_state(on_fail: str) -> str:
    """The state a row that ends without its version written again takes: `moved` for a
    narrowing's, whose copy the mirror holds, else `purged`."""
    return MOVED if on_fail == ON_FAIL_MOVE else PURGED


def stripped(record: Mapping[str, Any], cleared: Collection[str]) -> dict[str, Any]:
    """`record` once a removal stripped it: its texts empty (`SCRUBBED_FIELDS`, as a person
    erasure's scrub empties them) and the people fields `cleared`, those the removed
    author's source gave it, gone. Its category, scope, item, review keys and other people
    fields stay; a due date a person gave or confirmed stays without its wording
    (`due_text`), which may be the removed source's, since a review keeps the wording of a
    due it confirms. The re-derivation writes the four statement texts again, never that
    wording, so a version stated again has no due text."""
    return {**without_fields(record, cleared), **dict.fromkeys(SCRUBBED_FIELDS, "")}


def states_nothing(record: Mapping[str, Any]) -> bool:
    """Whether the version `record` states no outcome: a stripped one, which no statement
    is rendered over until its remaining sources state it again. Every other version
    holds its required outcome."""
    return not str(record.get("outcome") or "").strip()


def sources_text(refs: Collection[DocRef]) -> str:
    """A re-derived record's `rederived_from`: the addresses it was restated from, one a
    line."""
    return "\n".join(sorted(address_of(r) for r in refs))


def address_of(ref: DocRef) -> str:
    """A source's address as stored: `<doc namespace>/<address>`. A namespace name holds no
    slash, so the first one splits it again (`ref_of`)."""
    return f"{ref[0]}/{ref[1]}"


def ref_of(address: str) -> DocRef:
    """The (doc namespace, address) a stored source address names."""
    namespace, _, uri = address.partition("/")
    return namespace, uri


__all__ = [
    "CAP",
    "DEADLINE",
    "DECISION_REDERIVE_MIGRATION",
    "DELETED",
    "DONE",
    "MOVED",
    "NEVER_QUEUED",
    "NOTICE",
    "ON_FAIL_MOVE",
    "ON_FAIL_PURGE",
    "OPERATION",
    "PENDING",
    "PROVIDER",
    "PURGED",
    "REDERIVE_BOUND",
    "REFUSED",
    "REMOVAL_CAP",
    "RETRY_FIRST",
    "RETRY_MAX",
    "SUPPORT",
    "WORKER",
    "WRITE",
    "address_of",
    "due_at",
    "ended_state",
    "ref_of",
    "retry_after",
    "sources_text",
    "states_nothing",
    "stripped",
    "was_queued",
    "within_cap",
]
