"""Every Postgres statement of the memory authority (the Postgres storage profile).

`loom.memory_current` holds the head of each key, the row `loom.memory FINAL` would
serve, stored without its typed columns' fields and the fields at their default
(`slim_row`): a row replaces the head only when its version is not older, as
ReplacingMergeTree(version) decides. Each commit also appends the rows to
`loom.memory_journal`, numbered per namespace by the namespace's generation, stages their
search documents' vectors in `loom.memory_vector_stage`, and records what they owe
ClickHouse in `loom.memory_deliveries`, which the publication lanes send. The transaction
is short and does no other I/O.

Lock order inside a commit: the namespaces' refusal locks and the users' `user_erasure`
locks, tried in one statement, then the users' refusal locks, sorted (shared, except a
forget's user scope, which it takes exclusively), then the policy scopes' advisory locks
(sorted, shared), then heads by key, then the namespaces' generation rows by (org,
scope), then deliveries by seq, then the idempotency key's row, then the orgs'
loom.org_usage_counts rows by org. The generation rows, which every commit of a
namespace takes, are taken by the commit's one write statement (`_WRITE`) and held
through the COMMIT after it. A write that misses keeps what it locked: a commit of one
namespace judges again holding its row and heads, taking no head another transaction
holds (NOWAIT); otherwise, or when one does, it rolls back to its savepoint, letting go
of them, before it judges again. The first commit that judges a namespace inserts its
row one statement earlier (`_NEW_SCOPES`). A redaction and an erasure page lock their heads
before the generation rows too.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final, Literal, NamedTuple
from uuid import UUID

import numpy as np

from server.core import (
    content_keys,
    election_fence,
    governance_journal,
    jobs,
    label_scope,
    org_quota,
    org_registry,
    pg,
    unconfirmed,
    usage_counts,
)
from server.core.datetimes import to_naive_utc, to_naive_utc_second
from server.core.error_summary import error_summary
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    ValidationError,
)
from server.core.hashing import hash_text, served_row_value
from server.core.label_scope import LabelScope, kept_entry
from server.core.naming import key_names, named, other_key_name, shadow_of, target_of
from server.core.numbers import FLOAT32_MAX, float32
from server.core.per_item_scope import OwnKept
from server.core.pg_lease import lease_deadline
from server.core.seal import SEALED
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    pg_scope_and,
    row_in_read_scope,
)
from server.memory.domain import lock as _lock
from server.memory.domain.admission import admit, other_names
from server.memory.domain.delete_marks import CASCADE_PRIVACY_TRACE
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, redacted_reason
from server.memory.domain.head_row import TYPED_HEAD_FIELDS, head_row, typed_over
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.memory_types import KIND_TYPES, is_embedded, is_namespace_definition
from server.memory.domain.pg_followers import (
    DELETE_CONTENT_KEYS_SQL,
    delete_deliveries_sql,
    delete_followers_sql,
    evidence_cte,
    fence_deliveries_sql,
    lock_late_sql,
    lock_markers_sql,
)
from server.memory.domain.protection import Protection
from server.memory.domain.record_kinds import SET_ASIDE_NOTE
from server.memory.domain.redaction_lineage import (
    REDACTED_VALUE,
    Version,
    is_content_hash,
    later_copies,
)
from server.memory.domain.review_policy import Rules
from server.memory.domain.sealed_memory import (
    SCRUBBED,
    VALUE_LEN,
    fields_sql,
    key_ref,
    key_sql,
    open_row,
    seal_row,
    sealed_rows,
)
from server.memory.domain.search_types import RowKey
from server.memory.domain.temporal_sql import LIVE_STATUSES, SERVED_STATUSES
from server.memory.store import dedup, suite_gate
from server.memory.store.rows import (
    FIRST_VERSION_DEFAULTS,
    LIVE_HEADS_IDS_MAX,
    IdentityKey,
    IdHead,
    KeyInNamespace,
    MemoryRow,
    _hydrate,
    compared_value,
    identity_key,
    key_in_namespace,
    memory_head_state,
    parse_memory_value,
)
from server.memory.store.sql import own_kept_read
from server.observability import pg_pipeline
from server.settings import settings

log = logging.getLogger(__name__)

# Bits of memory_deliveries.targets.
MEMORY_ROW = 1
SEARCH_DOC = 2
AUDIT_ROW = 4
DECISION_RECORD = 8  # a deleted kind row's record to retire, once its delete is visible
OLD_VECTORS = 16  # the vectors of the version a revision that is not embedded replaced
SEARCHED = MEMORY_ROW | SEARCH_DOC  # the targets a search reads

# A delivery still owed and not parked, on alias `d`: the predicate of the partial index
# memory_deliveries_owed, which a read can use only when it spells this out.
_OWED_DELIVERY = "NOT d.settled AND d.lease_until <> 'infinity'"
# A parked delivery, on alias `d`: the predicate of memory_deliveries_parked.
_PARKED_DELIVERY = "NOT d.settled AND d.lease_until = 'infinity'"
# Which parked deliveries a search names (`barrier`, `parked_in`). "heads": those of a
# revision still its key's live head, the rows a search of current memories misses; an
# older revision's or a delete's rows are dropped by the head check anyway. "history":
# any revision's, but one parked with PAYLOAD_CLEARED, which ClickHouse's history holds.
Parked = Literal["heads", "history"]

# The lease token a commit writes its deliveries with: no sender has held them, so nothing
# of theirs can be in flight. Each claim adds one.
UNSENT_TOKEN = 0
# The token of a delivery's first claim: no earlier holder can still be sending, so a
# completion under it deletes the delivery at once, unless a send of it was refused (`renew`).
FIRST_TOKEN = UNSENT_TOKEN + 1
# No former holder of delivery `d` can still be sending: each up to `quiet_token` handed it
# back with none of its inserts out (`hold_back`), and a commit's delivery starts with none.
# False for good once `renew` set it to -1.
_NO_FORMER_SENDER = "d.lease_token <= d.quiet_token + 1"
# How long after the start of its commit's transaction a delivery is due, unless its writer
# holds it for follow-ups (`commit_versions`): the publication lanes send it from then.
# not a setting: a commit's batching delay, well under one lane pass
DUE_AFTER_S = 0.05
# A claim with no staged vectors for a version younger than this is held back rather than
# sent as a stub: a crash or a failover can lose a commit's stage row, and a memory.set
# answered before its embed stages none and inserts its own document (`set_after_answer`),
# which replaces a stub sent before it.
# not a setting: how long a barrier waits for a document whose stage row a crash lost
STAGE_MISS_AFTER_S = 2.0

# loom.memory's DateTime and Nullable(DateTime) columns; a stored row keeps them as
# ISO text, whole seconds, naive UTC: what ClickHouse stores and reads back.
DATETIME_COLS = frozenset(
    {
        "tombstoned_at",
        "created_at",
        "expires_at",
        "redacted_at",
        "last_recalled_at",
        "temporal_anchor",
        "updated_at",
        "valid_at",
        "valid_to",
        "invalid_at",
        "last_reinforced_at",
        "mentioned_at",
        "verified_at",
        "confirmed_at",
        "lock_until",
        "locked_at",
    }
)
# Float32 columns, rounded as ClickHouse stores them.
_FLOAT32_COLS = frozenset({"confidence", "temporal_confidence"})


def encode_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A loom.memory row as JSON, at ClickHouse's precision. Postgres text and jsonb
    hold no NUL character, so a row carrying one is refused here, before the commit."""
    pg.refuse_unstorable(row)
    out: dict[str, Any] = {}
    for col, val in row.items():
        if isinstance(val, datetime):
            val = to_naive_utc_second(val).isoformat()
        elif isinstance(val, UUID):
            val = str(val)
        elif col in _FLOAT32_COLS and val is not None:
            if not math.isfinite(val) or abs(val) > FLOAT32_MAX:
                raise ValidationError(f"{col} is not a finite Float32 value")
            val = float32(val)
        out[col] = val
    return out


# The only fields a stored row may leave out, each at its loom.memory DDL default: those a
# first version may leave unset (`rows.FIRST_VERSION_DEFAULTS`). Every other field is
# always stored, a default-valued one included.
SPARSE_DEFAULTS: Mapping[str, Any] = FIRST_VERSION_DEFAULTS


def sparse_row(encoded: Mapping[str, Any]) -> dict[str, Any]:
    """An encoded row as it is stored: without the fields at their default
    (`SPARSE_DEFAULTS`). Review provenance stays explicit, including false, so a
    missing legacy flag cannot turn a rejected proposal into an established fact."""
    return {
        c: v
        for c, v in encoded.items()
        if c == "requires_review" or c not in SPARSE_DEFAULTS or v != SPARSE_DEFAULTS[c]
    }


def slim_row(encoded: Mapping[str, Any]) -> dict[str, Any]:
    """An encoded row as a head or a journal row stores it: its `sparse_row` without the
    fields its table keeps in typed columns (`TYPED_HEAD_FIELDS`), which every reader lays
    over it (`head_row`), and always with `tags`, which `memory_current.consolidated`
    reads, so an untagged head's flag is false and not NULL."""
    slim = {c: v for c, v in sparse_row(encoded).items() if c not in TYPED_HEAD_FIELDS}
    slim["tags"] = encoded.get("tags") or []
    return slim


def bfloat16_bytes(values: Sequence[float]) -> bytes:
    """Floats as little-endian BFloat16, as the stage stores them: each the upper half of
    its float32, as ClickHouse converts one (`bfloat16_floats` reads them back)."""
    return (np.asarray(values, dtype="<f4").view("<u4") >> 16).astype("<u2").tobytes()


def decode_row(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The insertable loom.memory row back from its JSON (`encode_row`, or a stored row
    opened), each field it leaves out at its default (`SPARSE_DEFAULTS`), as ClickHouse
    fills it."""
    out = {c: list(v) if isinstance(v, list) else v for c, v in SPARSE_DEFAULTS.items()}
    out.update(stored)
    if "requires_review" not in stored:
        out["requires_review"] = int(out.get("status") in {"proposed", "rejected"})
    for col in DATETIME_COLS:
        val = out.get(col)
        if isinstance(val, str):
            out[col] = datetime.fromisoformat(val)
    return out


def decode_stored(stored: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """A stored row (a head's, a journal payload's or a shared head's `row`) opened with
    `key`, its memory's content key (`open_row`), and decoded."""
    return decode_row(open_row(stored, key))


# `_HEAD_TYPED`: the typed columns of head `c`; `HEAD_COLUMNS`: those plus `c.row` and its
# content key, the select list `decode_head` reads.
_HEAD_TYPED = ", ".join(f"c.{col}" for col in TYPED_HEAD_FIELDS)
HEAD_COLUMNS = f"{_HEAD_TYPED}, c.row, {key_sql('c')} AS content_key"
# The same for journal row `j`: its typed columns, its payload's row and its content key,
# which `decode_head` reads as it reads a head's.
_JOURNAL = (
    ", ".join(f"j.{col}" for col in TYPED_HEAD_FIELDS)
    + f", j.payload->'row' AS row, {key_sql('j')} AS content_key"
)
# A journal row's columns, in a copy's insert and select (the carry-forward).
JOURNAL_COLUMNS = (
    "org, namespace, seq, committed_at, user_id, agent, session_id, memory_key, memory_id, "
    "version, content_sha256, actor, source_class, request_id, payload"
)
# `loom.memory_journal`'s payload's row: its typed columns hold the rest.
_PAYLOAD_ROW = "(payload->'row')"
# The journal row `j` that delivery `d` points at: a commit and a carry-forward write the
# delivery and the row in one statement, at one time.
_POINTED = (
    "(j.org, j.namespace, j.seq, j.committed_at) = (d.org, d.namespace, d.seq, d.committed_at)"
)
# A delivery, on alias `d`, owing only its search document, which its commit owed with no
# vectors staged and left to the lanes: a memory.set that answered before its embed inserts
# that document itself (`set_after_answer`). Until then ClickHouse holds at most a stub of
# it, which no search ranks, and a peer check measures its row out of reach, so no wait
# waits for it.
_VECTORS_FOLLOW = f"(d.vectors_follow AND d.targets & {SEARCHED} = {SEARCH_DOC})"
# An owed delivery a check reading ClickHouse waits for.
_OWED_SEARCHABLE = f"{_OWED_DELIVERY} AND NOT {_VECTORS_FOLLOW}"
# The same, and a parked delivery, for `own_unpublished`: the predicates of
# memory_deliveries_owed_writer and memory_deliveries_parked_writer, the lease read through
# isfinite, from which neither memory_deliveries_owed's predicate nor
# memory_deliveries_parked's follows, so each plan reads the writer's range and never a
# namespace's range holding another writer's rows. A lease is never '-infinity'.
_OWN_OWED = f"NOT d.settled AND isfinite(d.lease_until) AND NOT {_VECTORS_FOLLOW}"
_OWN_PARKED = "NOT d.settled AND NOT isfinite(d.lease_until)"


def _floor(org: str, namespace: str) -> str:
    """The highest seq of the namespace (`org`, `namespace`: SQL) the journal may lack
    (`memory_journal_floor`): a dropped partition's, the upgrade's that started the journal,
    migration 137's, the highest of the revisions an older build wrote, or an authority
    migration's, the highest of the heads it copied; 0 for none. Every revision above it is
    in the journal."""
    return (
        "coalesce((SELECT f.through_seq FROM loom.memory_journal_floor f "
        f"WHERE f.org = {org} AND f.namespace = {namespace}), 0)"
    )


def _dropped_through(alias: str, memory_key: str, ids: str, *, namespace: str = "$2") -> str:
    """The newest version under the key of row `alias` (its agent, user_id and session_id,
    and `memory_key`; SQL) that the journal of namespace $1, `namespace` (SQL) may lack,
    because a drop took it or it was written before the namespace's authority migration,
    which wrote no journal row: at or below the key's head, and below every revision of the
    key the journal holds above the namespace's floor. A key's versions rise one commit at a
    time under its head's lock, a write over a deleted memory's included, which takes a new
    id, so the journal holds every version above such a revision. A version above this one
    that the journal lacks is a commit a failover lost. The journal is read by memory id,
    which its index leads with: only the revisions of `ids` (SQL, a uuid[]) count."""
    return (
        "least(coalesce((SELECT c.version FROM loom.memory_current c "
        f"WHERE c.org = $1 AND c.namespace = {namespace} "
        "AND (c.agent, c.user_id, c.session_id, c.memory_key) = "
        f"({alias}.agent, {alias}.user_id, {alias}.session_id, {memory_key})), 0), "
        f"(SELECT min(j.version) FROM loom.memory_journal j WHERE j.org = $1 "
        f"AND j.memory_id = ANY({ids}) AND j.namespace = {namespace} "
        "AND (j.agent, j.user_id, j.session_id, j.memory_key) = "
        f"({alias}.agent, {alias}.user_id, {alias}.session_id, {memory_key}) "
        f"AND j.seq > {_floor('$1', namespace)}))"
    )


# The journal's rows of namespace $1, $2 with seqs above $3 through $4, one copy each (a
# carry-forward copies a row to a later hour), in seq order, beside whether the namespace's
# floor is above $3: a partition holding part of the range was dropped. One statement, so a
# drop cannot fall between the floor's read and the rows'.
_GAP = (
    f"SELECT f.below, j.* FROM (SELECT {_floor('$1', '$2')} > $3 AS below) f "
    f"LEFT JOIN LATERAL (SELECT DISTINCT ON (j.seq) j.seq, {_JOURNAL} "
    "FROM loom.memory_journal j WHERE j.org = $1 AND j.namespace = $2 "
    "AND j.seq > $3 AND j.seq <= $4 ORDER BY j.seq, j.committed_at DESC) j ON NOT f.below "
    "ORDER BY j.seq"
)


async def _gap_rows(
    fetch: Callable[..., Awaitable[list[Any]]], org: str, namespace: str, after: int, through: int
) -> list[dict[str, Any]] | None:
    """The journal's revisions of seqs `after` (excluded) through `through`, each decoded
    with its `seq`, or None when the namespace's journal floor is above `after`."""
    found = await fetch(_GAP, org, namespace, after, through)
    if found[0]["below"]:
        log.warning(
            "pg_memory: a gap of %s/%s from seq %d reaches below its journal floor, so its "
            "verdict is read again",
            org,
            namespace,
            after,
        )
        return None
    return [{"seq": int(r["seq"]), **decode_head(r)} for r in found if r["seq"] is not None]


def decode_head(record: Mapping[str, Any]) -> dict[str, Any]:
    """A head read's row (`HEAD_COLUMNS`) decoded, with the head's typed columns laid over
    it (`head_row`), whether or not the stored row repeats them."""
    return decode_row(head_row(record))


def encode_audit(row: Mapping[str, Any]) -> dict[str, Any]:
    """An audit row as JSON at full precision: its hash covers `ts` to the millisecond."""
    return {k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()}


def decode_audit(stored: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(stored)
    if isinstance(out.get("ts"), str):
        out["ts"] = datetime.fromisoformat(out["ts"])
    return out


class IdempotencyFenced(LoomServerError):
    """503 — this request's idempotency claim is no longer its own: a retry with the key
    took it over, or an erasure in the org fenced it. This commit was not made.
    Retry after `retry_after_s`: the retry reads the answer of the one that took over,
    or runs the request again."""

    code = "IDEMPOTENT_TAKEN_OVER"
    status_code = 503

    def __init__(self) -> None:
        super().__init__(
            "this request's idempotency claim was taken over by a retry or fenced by an "
            "erasure; this commit was not made, retry to read the answer or run it again",
            retry_after_s=1,
        )


class HeadMoved(Exception):
    """A key's head changed after the write read it: the write starts over."""


def protection(row: Any) -> tuple[Any, ...] | None:
    """What a write built from `row` must not overwrite unseen: whether it is live, its
    pin, lock, lifecycle status, redaction and pending capture timer. None for no live row. Takes a
    stored row (dict) or a MemoryRow."""
    if row is None or _field(row, "tombstoned_at") is not None:
        return None
    lock_until = _field(row, "lock_until")
    return (
        bool(_field(row, "pinned")),
        str(_field(row, "lock_mode") or ""),
        to_naive_utc_second(lock_until) if isinstance(lock_until, datetime) else None,
        str(_field(row, "status") or "active"),
        _field(row, "redacted_at") is not None,
        _field(row, "capture_demote_days"),
    )


def _field(row: Any, col: str) -> Any:
    # Tolerates a column an older build did not store; `row_field` would raise.
    return row.get(col) if isinstance(row, dict) else getattr(row, col, None)


def heads_unchanged(
    read: Mapping[IdentityKey, Any],
) -> Callable[[IdentityKey, dict[str, Any] | None], None]:
    """An `Admission.recheck` holding each written key to the very head the write read
    (`read[key]`), even when versions tie; a key with no head read (None) is held only to
    having no live head. Raises HeadMoved."""

    def recheck(key: IdentityKey, head: dict[str, Any] | None) -> None:
        then = read.get(key)
        if then is None:
            moved = protection(head) is not None
        else:
            moved = not unchanged(then, head)
        if moved:
            raise HeadMoved()

    return recheck


def _refuse_deleted_copies(
    admission: Admission | None, current: Mapping[IdentityKey, dict[str, Any]]
) -> None:
    """Raise SourceDeletedError for a copy (`Admission.copies`) whose memory was deleted
    since it was read: a batch then reads its heads again and leaves that row out."""
    for key, read in admission.copies.items() if admission is not None else ():
        if _deleted_since(read, current.get(key)):
            raise SourceDeletedError("the memory was deleted while it was read")


def _recheck_first(
    admission: Admission | None,
    keys: Sequence[IdentityKey],
    current: Mapping[IdentityKey, dict[str, Any]],
) -> None:
    """With `Admission.heads_first`, hold each checked key to the head its write read
    before the admission judges the batch: a moved head refuses the commit whatever the
    review rule, a protection or a required suite would make of it."""
    if admission is None or admission.recheck is None or not admission.heads_first:
        return
    for k in keys:
        admission.recheck(k, current.get(k))


def write_recheck(
    read: Any, row: Mapping[str, Any], *, compare: bool = False, restates: bool = False
) -> Callable[[dict[str, Any] | None], None]:
    """The commit's check of a `memory.set` or `memory.bulk_set` row against the head it
    read, a tombstone included (None: no row). `restates`: the caller found the row's
    value the same as the one read. A compare-and-set, and a pin that changes the value or
    adds the pin, need that very head when one was read. So does an edit of a timed capture.
    A pin restating a pinned row needs
    its value and protection, so restatements do not refuse each other; any other write
    needs its protection. A tombstone other than `read` refuses each one, and so does a
    copy of the live row read, above the row's version, under a write that changes
    its value (`_copy_above`). Raises HeadMoved."""
    pins = bool(row["pinned"])
    restates_pin = (
        restates and pins and protection(read) is not None and bool(_field(read, "pinned"))
    )
    # A repeated observation can start a new interval of exactly the old
    # length. Only the head that supplied the timer has its start time too.
    exact = read is not None and (
        compare
        or (pins and not restates_pin)
        or _field(read, "capture_demote_days") is not None
        or row.get("capture_demote_days") is not None
    )
    replaces = read is not None and not restates and _field(read, "tombstoned_at") is None

    def recheck(head: dict[str, Any] | None) -> None:
        if exact:
            moved = not unchanged(read, head)
        else:
            moved = (
                protection(head) != protection(read)
                or (restates_pin and _value(read) != _value(head))
                or _deleted_since(read, head)
            )
        if moved or (replaces and _copy_above(read, head, row)):
            raise HeadMoved()

    return recheck


def _copy_above(read: Any, head: Any, row: Mapping[str, Any]) -> bool:
    """Whether `head` is a live version above `row`'s that keeps the content_sha256 `read`
    held: a copy of the row the write replaces (memory.apply's label or demotion, a pin),
    drawn after the write's version, that would leave the write under it serving the
    value it replaced. A head with another value is a concurrent write, and the
    later-drawn one wins."""
    version = row.get("version")
    sha = hash_text(_field(read, "content_sha256"))
    return (
        head is not None
        and version is not None
        and len(sha) == 64
        and _field(head, "tombstoned_at") is None
        and int(_field(head, "version")) > int(version)
        and hash_text(_field(head, "content_sha256")) == sha
    )


def _deleted_since(read: Any, head: Any) -> bool:
    """Whether `head` is a tombstone other than the row `read` (None: no row)."""
    if head is None or _field(head, "tombstoned_at") is None:
        return False
    return read is None or _field(read, "version") != _field(head, "version")


def unchanged(read: Any, head: Any) -> bool:
    """Whether `head` is still the very row `read`."""
    return memory_head_state(_row(read)) == memory_head_state(_row(head))


def _value(row: Any) -> str | None:
    return None if row is None else compared_value(_row(row))


def _row(row: Any) -> Any:
    return _hydrate(row) if isinstance(row, dict) else row


class AdmissionContendedError(LoomServerError):
    """503 — commits kept landing in this write's scope faster than it could
    re-check against them, or a hypothesis's status kept changing while
    `hypothesis.record` set it. Retry after `retry_after_s`."""

    code = "ADMISSION_CONTENDED"
    status_code = 503

    def __init__(self, message: str = "") -> None:
        super().__init__(message, retry_after_s=1)


class SourceDeletedError(AdmissionContendedError):
    """503 — a copy of a memory deleted since the copy read it (a status mark, a touch, an
    unpin). Nothing was written; one that reads its heads again finds none
    there."""


class HeadChangedError(AdmissionContendedError):
    """503 — a head the write read changed before its commit: the Postgres commit's head
    recheck (`heads_unchanged`) or its check of a copied revision redacted since the copy
    read it (`_refuse_moved_sources`), or `write_fence.checked_write`'s compare of a
    checked head on ClickHouse. Nothing was written; one that reads its heads again finds
    the new head or the redacted revision."""


class ContendedBeforeCommitError(AdmissionContendedError):
    """503 — a write that stored no version: a `memory.set` that gave up before its
    commit, at its rounds or its verdict deadline, a `memory.set` or `memory.bulk_set`
    whose ClickHouse write fence found the row it replaces changed in place
    (`write_fence.lift_before_insert`), or a revision (`memory.update`,
    `memory.update_by_id`) refused because the head it read, or under Postgres a policy
    its guard ran at, changed before its write. An op that wrote nothing before it can
    mark the error retryable."""


class MemoryErased(NotFoundError):
    """404 — an erasure removed this memory after the write read it: the write is not
    committed, and the memory stays erased."""

    def __init__(self) -> None:
        super().__init__("the memory was erased while this write ran")


class AdmissionMoved(Exception):
    """A commit in an admission's scope landed after the admission captured it."""

    def __init__(self, generations: dict[tuple[str, str], int]) -> None:
        super().__init__("scope generation moved")
        self.generations = generations


class BelowJournalFloor(AdmissionMoved):
    """The gap a commit judges reaches below its namespace's journal floor: a partition
    holding part of it was dropped, so the verdict is read again."""


class PeerErased(AdmissionMoved):
    """The verdict links a row to a memory an erasure removed since: its peers are read
    anew. An erasure leaves no revision in the gap to show it."""

    def __init__(self) -> None:
        super().__init__({})


@dataclass
class Admission:
    """What a semantic write checked against, rechecked inside its commit.

    `generations`: each scope's generation the verdict was reached at, the policy scopes'
    and each namespace's whose rows it read, which the commit judges as it judges a
    namespace it writes (`_judged_scopes`). `recheck` is called with each written or guard
    key and its current head (a decoded row, or None) under the head's row lock, and raises
    to refuse or restart the write."""

    generations: dict[tuple[str, str], int] = field(default_factory=dict)
    recheck: Callable[[IdentityKey, dict[str, Any] | None], None] | None = None
    # Heads read only to authorize another row's write, checked under the same row locks.
    head_keys: Sequence[IdentityKey] = ()
    # The keys of `head_keys` read with no head: nothing holds such a key, so the commit
    # judges its namespace's generation, and a head created there since makes it miss.
    absent_keys: Sequence[IdentityKey] = ()
    # Called inside the commit with the rows committed after the captured generation,
    # through the generation the commit judged: True when none can change the verdict,
    # so the commit goes ahead at that generation. It does no I/O.
    gap_check: Callable[[list[dict[str, Any]]], bool] | None = None
    # Revisions a copy brings back from its own namespace, (memory_id, version),
    # unredacted when it read them: one a redaction scrubbed since refuses the commit
    # (HeadMoved). A redaction advances the namespace's generation, so one that lands
    # after the commit judged makes its guarded write judge again.
    sources: Sequence[tuple[str, int]] = ()
    # A merge needs each source to match what it read, even if two versions tie.
    live_source_matches: Callable[[MemoryRow], bool] | None = None
    # The head each live copy among the rows was read from. One deleted since is told before
    # the review rule and before a refused value: the rule would judge the copy as a new
    # row, and its deletion may refuse the copied value too (`memory.delete`), and either
    # would fail the rest of the batch.
    copies: Mapping[IdentityKey, Any] = field(default_factory=dict)
    # `recheck` runs before the admission too, after the copies' check: a moved head then
    # refuses the commit whatever the review rule, a protection or a required suite would
    # make of it, and none of them judges it (`namespace.rollback`'s exact batches).
    heads_first: bool = False


@dataclass
class Committed:
    """The rows as stored and their place in the journal: (org, namespace, seq)."""

    rows: list[dict[str, Any]]
    audits: list[dict[str, Any]]
    seqs: list[tuple[str, str, int]]
    # What each delivery owes, as committed.
    targets: list[int]
    # time.monotonic() past which this holder's lease may have run out: it sends
    # nothing more (an erasure waits out only the leases it removed).
    deadline: float = 0.0
    # time.monotonic() by which its deliveries are due, DUE_AFTER_S after its transaction
    # began. A writer with follow-ups holds them instead: they come due at `hand_over`,
    # before or after this time.
    due: float = 0.0


# The scope names of the policy generations, which no namespace may take.
POLICY_SCOPE_NAMES = frozenset({"*", ""})


def policy_scopes(org: str) -> list[tuple[str, str]]:
    """The policy generations every write in `org` is admitted against."""
    return [("", "*"), (org, "*")]


async def capture(org: str, namespace: str) -> tuple[dict[tuple[str, str], int], int]:
    """The generations an admission in (org, namespace) is judged at, and the
    namespace's current generation from the same read. The generations are the policy
    scopes' current ones and the namespace's published watermark, the last seq below which
    every revision's memory row and search document are in ClickHouse, a parked revision's
    left out, a stub's document counted as in and a document whose vectors follow
    (`_VECTORS_FOLLOW`) not waited for. What committed after it is the gap the commit checks
    (`pg_admission`)."""
    if pg.unstorable([org, namespace]):
        # Refused as the commit's `encode_row` would refuse it, before Postgres does.
        raise ValidationError(
            "the org or namespace holds a NUL character or a lone surrogate, which Postgres "
            "cannot store"
        )
    scopes = [*policy_scopes(org), (org, namespace)]
    rows = await pg.fetch(
        "SELECT g.org, g.scope, g.generation, "
        "(SELECT min(d.seq) - 1 FROM loom.memory_deliveries d "
        " WHERE d.org = g.org AND d.namespace = g.scope "
        f" AND {_OWED_SEARCHABLE} AND d.targets & {SEARCHED} <> 0) "
        "AS published "
        "FROM loom.scope_generations g "
        "WHERE (g.org, g.scope) IN (SELECT * FROM unnest($1::text[], $2::text[]))",
        [s[0] for s in scopes],
        [s[1] for s in scopes],
    )
    generations = dict.fromkeys(scopes, 0)
    current = 0
    for r in rows:
        scope = (r["org"], r["scope"])
        seq = int(r["generation"])
        published = r["published"]
        generations[scope] = seq if published is None else min(int(published), seq)
        if scope == (org, namespace):
            current = seq
    return generations, current


def policy_part(generations: Mapping[tuple[str, str], int], org: str) -> dict[tuple[str, str], int]:
    """The policy scopes' entries of an admission's generations."""
    scopes = set(policy_scopes(org))
    return {s: g for s, g in generations.items() if s in scopes}


async def policy_generations(org: str) -> dict[tuple[str, str], int]:
    """The policy generations a write in `org` is guarded at, alone (`capture` reads the
    namespace's watermark too)."""
    scopes = policy_scopes(org)
    rows = await pg.fetch(
        "SELECT org, scope, generation FROM loom.scope_generations "
        "WHERE (org, scope) IN (SELECT * FROM unnest($1::text[], $2::text[]))",
        [s[0] for s in scopes],
        [s[1] for s in scopes],
    )
    got = {(r["org"], r["scope"]): int(r["generation"]) for r in rows}
    return {s: got.get(s, 0) for s in scopes}


async def generation(org: str, scope: str) -> int:
    row = await pg.fetchrow(
        "SELECT generation FROM loom.scope_generations WHERE org = $1 AND scope = $2", org, scope
    )
    return int(row["generation"]) if row else 0


async def search_backlog(
    org: str,
    namespace: str,
    through: int,
    owed: int = SEARCHED,
    *,
    seqs: Sequence[int] | None = None,
    include_parked_history: bool = False,
) -> bool:
    """Whether a revision at or below `through` (of `seqs` alone when given) owes
    ClickHouse one of the `owed` targets: its memory row (MEMORY_ROW), its search document
    (SEARCH_DOC) or either (SEARCHED), what a check reading ClickHouse would miss; a
    document whose vectors follow its answer (`_VECTORS_FOLLOW`) is not. With
    `include_parked_history`, check parked deliveries that still owe history too."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return False  # Postgres holds no such scope, so nothing of it is owed
    args: list[Any] = [org, namespace, through, owed]
    of_seqs = ""
    if seqs is not None:
        args.append(list(seqs))
        of_seqs = f" AND d.seq = ANY(${len(args)}::bigint[])"
    due = _OWED_SEARCHABLE
    if include_parked_history:
        due = f"(({due}) OR ({_PARKED_DELIVERY} AND d.last_error <> '{PAYLOAD_CLEARED}'))"
    return bool(
        await pg.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.memory_deliveries d "
            "WHERE d.org = $1 AND d.namespace = $2 AND d.seq <= $3 "
            f"AND {due} AND d.targets & $4 <> 0{of_seqs})",
            *args,
        )
    )


async def owing(seqs: Sequence[tuple[str, str, int]], owed: int) -> bool:
    """Whether one of these deliveries, (org, namespace, seq), still owes one of the
    `owed` targets: what a writer waiting for its commit's publication reads."""
    if not seqs:
        return False
    return bool(
        await pg.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.memory_deliveries d "
            "JOIN unnest($1::text[], $2::text[], $3::bigint[]) AS k(org, namespace, seq) "
            "ON (d.org, d.namespace, d.seq) = (k.org, k.namespace, k.seq) "
            "WHERE NOT d.settled AND d.targets & $4 <> 0)",
            [q[0] for q in seqs],
            [q[1] for q in seqs],
            [q[2] for q in seqs],
            owed,
        )
    )


async def owed_seqs(
    org: str,
    namespace: str,
    through: int,
    owed: int,
    key: KeyInNamespace,
    *,
    except_version: int | None = None,
) -> list[int]:
    """The revisions of `key` at or below `through`, other than those at `except_version`,
    that owe ClickHouse one of the `owed` targets. One pass over the namespace's owed
    deliveries: the revisions at or below a generation read are all committed, so a wait
    reads these seqs back by primary key instead of passing over the backlog again."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return []
    args: list[Any] = [org, namespace, through, owed, *key]
    skip = ""
    if except_version is not None:
        args.append(except_version)
        skip = f" AND j.version <> ${len(args)}"
    rows = await pg.fetch(
        f"SELECT d.seq FROM loom.memory_deliveries d JOIN loom.memory_journal j ON {_POINTED} "
        "WHERE d.org = $1 AND d.namespace = $2 AND d.seq <= $3 "
        f"AND {_OWED_DELIVERY} AND d.targets & $4 <> 0 "
        "AND j.agent = $5 AND j.user_id = $6 AND j.session_id = $7 AND j.memory_key = $8"
        f"{skip} ORDER BY d.seq",
        *args,
    )
    return [int(r["seq"]) for r in rows]


@dataclass(frozen=True)
class Barrier:
    """What a barrier saw: each namespace holding a revision that still owes ClickHouse a
    target, with its current generation, whether one holds a parked delivery, and the
    newest unconfirmed marker one holds (`server.core.unconfirmed`), 0 for none."""

    behind: dict[str, int]
    parked: bool = False
    marked: int = 0


def _parked_kind(kind: Parked | None) -> tuple[str, str]:
    """The joins and the condition, on alias `d`, that keep the parked deliveries of the
    kind `kind` names (`Parked`; None: any)."""
    if kind is None:
        return "", ""
    if kind == "heads":
        joins = (
            f" JOIN loom.memory_journal j ON {_POINTED}"
            " JOIN loom.memory_current c ON c.org = j.org AND c.memory_id = j.memory_id"
            " AND c.namespace = j.namespace AND c.seq = j.seq"
        )
        return joins, " AND c.row->>'tombstoned_at' IS NULL"
    return "", f" AND d.last_error <> '{PAYLOAD_CLEARED}'"


def _parked_exists(kind: Parked | None, *, scoped: bool) -> str:
    """EXISTS over the parked deliveries of org $1 owing one of the targets $2 (`kind` as
    `Parked` says; None: any), in the namespaces $3 when `scoped`, read through
    memory_deliveries_parked, which holds only parked rows."""
    joins, which = _parked_kind(kind)
    in_namespaces = " AND d.namespace = ANY($3::text[])" if scoped else ""
    return (
        f"EXISTS (SELECT 1 FROM loom.memory_deliveries d{joins} WHERE d.org = $1"
        f"{in_namespaces} AND {_PARKED_DELIVERY} AND d.targets & $2 <> 0{which})"
    )


async def barrier(
    org: str,
    namespaces: Sequence[str] | None,
    owed: int,
    *,
    parked: Parked | None = None,
    marked: bool = False,
) -> Barrier:
    """One statement, so one snapshot: the namespaces (any of the org's when None) holding a
    revision that owes ClickHouse one of the `owed` targets, but a document whose vectors
    follow (`_VECTORS_FOLLOW`), each with its current generation (a later commit numbers its
    revision above it). With `parked`, also whether one of them holds a parked delivery
    owing one of `owed` (`Parked`), which no watermark covers; with `marked`, the id of the
    newest unconfirmed marker they hold, which bounds the markers a wait confirms. Whether a
    parked delivery's revision is still its key's head is read from the journal, every
    partition of which a statement on it plans: a second statement, sent only once the first
    found a parked delivery."""
    if pg.unstorable(org):
        return Barrier({})  # Postgres holds no such org, so nothing of it is owed
    args: list[Any] = [org, owed]
    scoped = ""
    if namespaces is not None:
        args.append([n for n in namespaces if not pg.unstorable(n)])
        scoped = " AND g.scope = ANY($3::text[])"
    # The namespace list filters scope_generations, so each listed namespace is one probe
    # of memory_deliveries_owed that stops at its first counted row owing one of `owed`.
    sql = (
        "SELECT 'behind' AS kind, g.scope, g.generation FROM loom.scope_generations g "
        f"WHERE g.org = $1{scoped} AND EXISTS ("
        "  SELECT 1 FROM loom.memory_deliveries d "
        "  WHERE d.org = g.org AND d.namespace = g.scope "
        f"  AND {_OWED_SEARCHABLE} AND d.targets & $2 <> 0)"
    )
    if parked is not None:
        exists = _parked_exists(
            None if parked == "heads" else parked, scoped=namespaces is not None
        )
        sql += f" UNION ALL SELECT 'parked', NULL, NULL WHERE {exists}"
    if marked:
        # The newest marker of each listed namespace is one probe of the primary key, and
        # the org's newest one probe of memory_unconfirmed_newest.
        newest = f"SELECT u.id FROM {unconfirmed.TABLE} u WHERE u.org = $1"
        if namespaces is not None:
            newest = (
                "SELECT m.id FROM unnest($3::text[]) AS n(namespace) CROSS JOIN LATERAL "
                f"({newest} AND u.namespace = n.namespace ORDER BY u.id DESC LIMIT 1) m"
            )
        sql += (
            f" UNION ALL SELECT 'marked', NULL, max(id) FROM ({newest}) k "
            "HAVING max(id) IS NOT NULL"
        )
    rows = await pg.fetch(sql, *args)
    behind = {r["scope"]: int(r["generation"]) for r in rows if r["kind"] == "behind"}
    kinds = {r["kind"]: r["generation"] for r in rows}
    held = "parked" in kinds
    if held and parked == "heads":
        exists = _parked_exists("heads", scoped=namespaces is not None)
        held = bool(await pg.fetchval(f"SELECT {exists}", *args))
    return Barrier(behind, parked=held, marked=int(kinds.get("marked") or 0))


class Unpublished(NamedTuple):
    """A revision a read of ClickHouse waits for (`unpublished`): one whose delivery owes
    ClickHouse a target (`marker` 0), or, on a replicated ClickHouse, one whose publication
    left a marker (`marker`, its id)."""

    namespace: str
    seq: int
    marker: int


class Pending(NamedTuple):
    """What `unpublished` found: the revisions a read waits for, and whether one of the
    revisions it follows holds a parked delivery."""

    revisions: list[Unpublished]
    parked: bool


# not a setting: the most owed deliveries, and the most markers, of each name that one wait
# over chosen revisions reads (`unpublished`), whoever reads them, and the most of those its
# caller reads in all; a wait that finds more reads again until its deadline, then refuses,
# as one past its deadline does. It reads as many parked deliveries of each name, and one
# that finds more counts one as its caller's
UNPUBLISHED_MAX: Final = 1000


async def unpublished_any(
    org: str, namespaces: Sequence[str], owed: int, *, marked: bool, parked: bool
) -> bool:
    """Whether `namespaces` hold anything `unpublished` could find, whoever reads it: a
    delivery owing ClickHouse one of the `owed` targets, but a document whose vectors
    follow, with `marked` a delivery marker of a revision, and with `parked` a parked
    delivery owing one of `owed`. One statement, each name one probe of
    memory_deliveries_owed and of memory_deliveries_parked that stops at its first row, and
    the markers' primary key, so a wait over the revisions its caller reads sends
    `unpublished` only when there is something to judge. Its answer turns on rows the caller
    may not read, so that caller runs it as private work."""
    held = sorted({n for n in namespaces if not pg.unstorable(n)})
    if pg.unstorable(org) or not held:
        return False  # Postgres holds no such scope, so nothing of it is owed
    args: list[Any] = [org, owed, held]
    found = (
        "SELECT 1 FROM loom.memory_deliveries d WHERE d.org = g.org AND d.namespace = g.scope "
        "AND d.targets & $2 <> 0 AND "
    )
    each = f"EXISTS ({found}{_OWED_SEARCHABLE})"
    if parked:
        each = f"({each} OR EXISTS ({found}{_PARKED_DELIVERY}))"
    sql = (
        "SELECT EXISTS (SELECT 1 FROM loom.scope_generations g "
        f"WHERE g.org = $1 AND g.scope = ANY($3::text[]) AND {each})"
    )
    if marked:
        args.append(list(unconfirmed.DELIVERED))
        sql += (
            f" OR EXISTS (SELECT 1 FROM {unconfirmed.TABLE} u WHERE u.org = $1 "
            "AND u.namespace = ANY($3::text[]) "
            f"AND u.tbl = ANY(${len(args)}::text[]) AND u.seq IS NOT NULL)"
        )
    return bool(await pg.fetchval(sql, *args))


async def unpublished(
    org: str,
    namespaces: Sequence[str],
    owed: int,
    *,
    marked: bool,
    scope: LabelScope,
    parked: Parked | None = None,
    read: ReadFilters = WHOLE_NAMESPACE,
) -> Pending | None:
    """The revisions of `namespaces` whose journal row `scope` admits, as
    `label_scope.admits` judges the row a delivery publishes, and lies inside the read scope
    `read` (`_in_read`), that a read at their barrier waits for: each whose delivery owes
    ClickHouse one of the `owed` targets, but a document whose vectors follow (`barrier`,
    `search_backlog`), and with `marked` (a replicated ClickHouse) each delivery marker of
    them (`unconfirmed.DELIVERED`; a direct write's names no revision). A revision whose
    journal row is not found is read too. With `parked`, also whether such a revision holds
    a parked delivery owing one of `owed`, of the kind `Parked` names; a "heads" revision is
    judged by its journal row, so one whose row is not found is not, and a delivery parked
    with PAYLOAD_CLEARED, which never sends, does not count. One statement, for a wait over
    the revisions its caller reads (`pg_validation.admit_readable`), sent once
    `unpublished_any` found something. It reads the deliveries and markers name by name:
    each name is one range of memory_deliveries_owed, of memory_deliveries_parked and of the
    markers' primary key, each read no further than `UNPUBLISHED_MAX` rows whoever reads
    them (the parked ones in no order, as their index holds them, so none is sorted, and
    past those parked with PAYLOAD_CLEARED, which that index does not tell apart), and each
    row read one probe of the journal's. So no plan scans the deployment's unsettled
    deliveries through memory_deliveries_due, and a backlog the caller does not read costs
    at most that many probes a name. None when a name holds more than that many owed
    deliveries or markers, whoever reads them, or the names hold more than `UNPUBLISHED_MAX`
    the caller reads in all; a name holding more parked deliveries than that holds a parked
    one of either kind, whoever reads them. Its condition passes over rows the caller does
    not read, so that caller runs it as private work. The read scope's condition reads the
    journal row's own columns, on the probe of the journal each row already makes."""
    # Each name once: the statement reads the deliveries once for each name listed.
    held = sorted({n for n in namespaces if not pg.unstorable(n)})
    if pg.unstorable(org) or not held:
        return Pending([], False)  # Postgres holds no such scope, so nothing of it is owed
    args: list[Any] = [org, owed]
    bind = label_scope.binder(args)
    names = f"unnest({bind(held)}::text[]) AS n(namespace)"
    admitted = label_scope.pg_namespaces(
        scope, bind, alias="j", row="payload->'row'", table="loom.memory"
    )
    if read.narrowed:
        admitted = f"({admitted}) AND {_in_read(read, bind)}"
    sql = _unpublished_sql(bind, names, marked=marked, parked=parked, admitted=admitted)
    return _pending(await pg.fetch(sql, *args))


def _in_read(read: ReadFilters, bind: Callable[[Any], str]) -> str:
    """The condition on journal row `j` that keeps a revision inside the narrowed read
    scope `read`: its row's user, and under `own_session` its session, by the journal's own
    columns, bound by `bind`."""
    sql = f"j.user_id = {bind(read.user_id)}"
    if read.scope == "own_session":
        sql += f" AND j.session_id = {bind(read.session_id)}"
    return sql


def _journal_probe(where: str) -> str:
    """The journal row `where` names, as `j`, or none: a lateral subquery with `LIMIT 1`,
    which the planner cannot flatten into a join, so each row it follows is one probe of
    the journal's primary key in the partition its commit time names. As a join, a
    condition on the row's user could make the planner hash every partition instead."""
    return (
        f"LEFT JOIN LATERAL (SELECT * FROM loom.memory_journal j WHERE {where} LIMIT 1) j ON true"
    )


def _unpublished_sql(
    bind: Callable[[Any], str],
    names: str,
    *,
    marked: bool,
    parked: Parked | None,
    admitted: str = "",
    writer: str = "",
) -> str:
    """The statement of `unpublished` and `own_unpublished` over `names` (SQL, a row
    `n.namespace` a name), the org bound as $1, the targets as $2 and the rest by `bind`:
    each name's owed deliveries by seq, with `marked` its delivery markers by id, and with
    `parked` its parked deliveries, each read no further than `UNPUBLISHED_MAX` + 1 rows,
    numbered, so a row past the bound says the name holds more, and the limit inside
    keeps the planner from merging the names back into one scan. With `writer` (SQL, the
    writer bound), only the rows naming it, under the predicates of its indexes
    (`_OWN_OWED`, `_OWN_PARKED`), the parked ones by seq too; with none, the parked ones in
    no order, as their index holds them. With `admitted` (SQL on the journal row, alias
    `j`), a revision whose journal row is not found or that `admitted` holds of is kept,
    a parked "heads" one only when that row is found; with none, each is kept and the
    journal is read for a parked "heads" one alone. The rows `_pending` reads, one past the
    bound and the parked row besides."""
    most = bind(UNPUBLISHED_MAX)
    scanned = bind(UNPUBLISHED_MAX + 1)
    read = f"(j.seq IS NULL OR {admitted})" if admitted else ""
    journal = _journal_probe(_POINTED)

    def first(table: str, alias: str, where: str, columns: str, order: str) -> str:
        # The name's first rows, in `order`, or with '' in the index's own order.
        ordered = f"ORDER BY {alias}.{order}" if order else ""
        named = f" AND {alias}.actor = {writer}" if writer else ""
        return (
            f"(SELECT {columns}, row_number() OVER ({ordered}) AS nth "
            f"FROM {table} {alias} WHERE {alias}.org = $1 AND {alias}.namespace = n.namespace"
            f"{named} AND {where} {ordered} LIMIT {scanned}) {alias}"
        )

    def kept(rows: str, columns: str = "o.namespace, o.seq, o.marker, o.kind") -> str:
        # The rows `rows` reads of each name that are kept or say the name holds more.
        return (
            f"SELECT {columns} FROM {names} CROSS JOIN LATERAL ({rows}) o WHERE o.kind IS NOT NULL"
        )

    def kind(alias: str, name: str) -> str:
        # Past the bound, else `name` when the revision is kept.
        kept_one = f"WHEN {read} THEN" if read else "ELSE"
        return f"CASE WHEN {alias}.nth > {most} THEN 'past' {kept_one} '{name}' END AS kind"

    deliveries = first(
        "loom.memory_deliveries",
        "d",
        f"{_OWN_OWED if writer else _OWED_SEARCHABLE} AND d.targets & $2 <> 0",
        "d.org, d.namespace, d.seq, d.committed_at",
        "seq",
    )
    sql = kept(
        f"SELECT d.namespace, d.seq, 0::bigint AS marker, {kind('d', 'owed')} "
        f"FROM {deliveries}{f' {journal}' if read else ''}"
    )
    if marked:
        markers = first(
            unconfirmed.TABLE,
            "u",
            f"u.tbl = ANY({bind(list(unconfirmed.DELIVERED))}::text[]) AND u.seq IS NOT NULL",
            "u.org, u.namespace, u.seq, u.id, u.committed_at",
            "id",
        )
        joined = " " + _journal_probe(
            "(j.org, j.namespace, j.seq, j.committed_at) = "
            "(u.org, u.namespace, u.seq, u.committed_at)"
        )
        sql += " UNION ALL " + kept(
            f"SELECT u.namespace, u.seq, u.id AS marker, {kind('u', 'marker')} "
            f"FROM {markers}{joined if read else ''}"
        )
    if parked is not None:
        joins, which = (f" {journal}", read) if read else ("", "TRUE")
        if parked == "heads":
            joins = (
                f" {journal} LEFT JOIN loom.memory_current c ON c.org = j.org "
                "AND c.memory_id = j.memory_id AND c.namespace = j.namespace AND c.seq = j.seq"
            )
            which = "(c.seq IS NOT NULL AND c.row->>'tombstoned_at' IS NULL"
            which += f" AND {admitted})" if admitted else ")"
        held_parked = first(
            "loom.memory_deliveries",
            "d",
            f"{_OWN_PARKED if writer else _PARKED_DELIVERY} AND d.targets & $2 <> 0 "
            f"AND d.last_error <> '{PAYLOAD_CLEARED}'",
            "d.org, d.namespace, d.seq, d.committed_at",
            "seq" if writer else "",
        )
        # One row, for the first name holding a parked revision it follows or more parked
        # deliveries than it reads, which nothing drains: a parked one of either kind.
        sql += (
            " UNION ALL ("
            + kept(
                f"SELECT CASE WHEN d.nth > {most} OR {which} THEN 'parked' END AS kind "
                f"FROM {held_parked}{joins}",
                "NULL::text, NULL::bigint, NULL::bigint, o.kind",
            )
            + " LIMIT 1)"
        )
    # One row past the bound, and the parked row, which does not count toward it.
    return f"{sql} LIMIT {bind(UNPUBLISHED_MAX + 2)}"


def _pending(rows: Sequence[Mapping[str, Any]]) -> Pending | None:
    """What `unpublished` and `own_unpublished` answer of the rows they read (`kind`
    'owed', 'marker', 'past' for a row past the bound, 'parked'): None past the bound."""
    counted = [r for r in rows if r["kind"] != "parked"]
    if len(counted) > UNPUBLISHED_MAX or any(r["kind"] == "past" for r in counted):
        return None
    return Pending(
        [
            Unpublished(r["namespace"], int(r["seq"]), int(r["marker"]))
            for r in rows
            if r["kind"] in ("owed", "marker")
        ],
        any(r["kind"] == "parked" for r in rows),
    )


async def own_unpublished(
    org: str,
    namespaces: Sequence[str],
    owed: int,
    *,
    actor: str,
    marked: bool,
    parked: Parked | None = None,
) -> Pending | None:
    """The revisions `actor` wrote in `namespaces` that a read at their barrier waits for,
    found as `unpublished` finds them but by the writer each delivery and each delivery
    marker carries (`memory_deliveries.actor`, `memory_unconfirmed.actor`) in place of a
    label scope: for a read that serves a derived shadow it does not list, which waits
    there for its caller's own writes alone (`pg_validation.admit`). Each delivery owing
    one of the `owed` targets but a document whose vectors follow, with `marked` each
    delivery marker (`unconfirmed.DELIVERED`), and with `parked` whether one of them holds
    a parked delivery owing one of `owed` of the kind `Parked` names (a "heads" revision
    judged by its journal row and its key's head, one parked with PAYLOAD_CLEARED not
    counted). Each name is one range of memory_deliveries_owed_writer, of
    memory_deliveries_parked_writer and of memory_unconfirmed_writer, each read no further
    than `UNPUBLISHED_MAX` + 1 rows, so the statement reads `actor`'s rows alone, and
    neither its cost nor its answer turns on another writer's. None when a name holds more
    than `UNPUBLISHED_MAX` owed deliveries or markers of `actor`, or the names hold more in
    all; a name holding more parked ones of `actor` holds a parked one. A row that names no
    writer, as an older build leaves it, is no one's."""
    held = sorted({n for n in namespaces if not pg.unstorable(n)})
    if not actor or pg.unstorable(org) or pg.unstorable(actor) or not held:
        return Pending([], False)  # no writer, or nothing Postgres holds of these names
    args: list[Any] = [org, owed]
    bind = label_scope.binder(args)
    names = f"unnest({bind(held)}::text[]) AS n(namespace)"
    sql = _unpublished_sql(bind, names, marked=marked, parked=parked, writer=bind(actor))
    return _pending(await pg.fetch(sql, *args))


async def other_sets_unpublished(
    org: str, shadow: str, sets: Iterable[int], tables: Collection[str]
) -> bool:
    """Whether `shadow` holds rows ClickHouse may not show yet that may be of a label set
    other than `sets` (`shadows_with_other_sets_unpublished` of the one shadow)."""
    return shadow in await shadows_with_other_sets_unpublished(org, {shadow: sets}, tables)


async def shadows_with_other_sets_unpublished(
    org: str, sets_by_shadow: Mapping[str, Iterable[int]], tables: Collection[str]
) -> set[str]:
    """Those of the shadows of `sets_by_shadow` holding rows ClickHouse may not show yet,
    on every replica, that may be of a label set other than the shadow's own sets: a
    revision of another set or whose journal row is not found, whose delivery still owes
    its memory row, is parked owing it (but with PAYLOAD_CLEARED, which never sends), or
    left a memory row's marker no confirm has seen on every replica; and any unconfirmed
    marker of a direct write to one of `tables` (the ClickHouse tables the read judges,
    values of `reads.SHADOW_ROW_TABLES`), which names no revision and so no set. No
    shadow, with no statement, when `tables` leaves out loom.memory: a delivery publishes there
    alone, entity summaries leave no marker, and a chunk is judged with its parent's
    memory rows (`key_holders._judged_tables`). For a read that judges the shadows' rows
    in `tables` against every set stored now (`key_holders.trace_hits_read`, which judges
    a run's stored keys too, `key_holders.names_served` and `key_holders.reads_every_memory_set_in`)
    after a wait that leaves out the revisions its caller does not read, waits for no
    parked delivery and confirms no direct write's marker: a user's erasure deletes sets
    without waiting for the rows that carry them, so such a row can still be in flight.
    One statement whatever it finds, each kind read in each shadow as one range of its
    index: memory_deliveries_owed and the markers' primary key each read no further than
    `UNPUBLISHED_MAX` + 1 rows, whatever target or table a row names;
    memory_deliveries_parked, in no order, as far as `UNPUBLISHED_MAX` + 1 parked
    deliveries owing the memory row and past those parked with PAYLOAD_CLEARED or owing
    no memory row, which that index does not tell apart. Each row read is one probe of
    the journal's and is tested against its own shadow's sets alone, each shadow's literal
    cast to an array once, in a materialized CTE, not for each row. A shadow holding more
    than `UNPUBLISHED_MAX` such rows of a kind is among those answered, since the rows past
    the bound are not judged. It reads set ids alone, and its condition passes over rows
    the caller does not read, so that caller runs it as private work."""
    held = {
        shadow: sorted(set(sets))
        for shadow, sets in sets_by_shadow.items()
        if not pg.unstorable(shadow)
    }
    if pg.unstorable(org) or not held:
        return set()  # Postgres holds no such scope, so nothing of it is owed
    if "loom.memory" not in tables:
        return set()  # nothing Postgres holds bears on the rows judged
    args: list[Any] = [org, MEMORY_ROW]
    bind = label_scope.binder(args)
    most, scanned = bind(UNPUBLISHED_MAX), bind(UNPUBLISHED_MAX + 1)
    shadows = bind(sorted(held))
    # One array literal of each shadow's own sets, beside it.
    sets = bind(["{" + ",".join(map(str, held[shadow])) + "}" for shadow in sorted(held)])
    # A marker names its table without the schema; entity summaries leave none.
    named = {t.removeprefix("loom.") for t in tables}
    marked = bind(sorted(named & set(unconfirmed.TABLES)))
    outside = (
        "j.seq IS NULL OR NOT coalesce((j.payload->'row'->>'label_set_id')::numeric "
        "= ANY(s.sets), false)"
    )

    def judged(table: str, alias: str, where: str, counts: str, order: str = "") -> str:
        # The first rows of the kind in the shadow's range of its index, numbered, so a row
        # past the bound answers; each pointed at its journal row as the wait's read points
        # it (`unpublished`), a direct write's marker at none; only those `counts` keeps
        # are judged.
        ordered = f"ORDER BY {alias}.{order}" if order else ""
        rows = (
            f"SELECT {alias}.org, {alias}.namespace, {alias}.seq, {alias}.committed_at, "
            f"{counts} AS counts, row_number() OVER ({ordered}) AS nth FROM {table} {alias} "
            f"WHERE {alias}.org = $1 AND {alias}.namespace = s.namespace{where} {ordered} "
            f"LIMIT {scanned}"
        )
        return (
            f"EXISTS (SELECT 1 FROM ({rows}) d LEFT JOIN loom.memory_journal j ON {_POINTED} "
            f"WHERE d.nth > {most} OR (d.counts AND ({outside})))"
        )

    owing = "d.targets & $2 <> 0"
    kinds = (
        judged("loom.memory_deliveries", "d", f" AND {_OWED_DELIVERY}", owing, "seq"),
        judged(
            "loom.memory_deliveries",
            "d",
            f" AND {_PARKED_DELIVERY} AND {owing} AND d.last_error <> '{PAYLOAD_CLEARED}'",
            "true",
        ),
        judged(unconfirmed.TABLE, "u", "", f"u.tbl = ANY({marked}::text[])", "id"),
    )
    rows = await pg.fetch(
        "WITH s AS MATERIALIZED (SELECT t.namespace, t.sets::numeric[] AS sets "
        f"FROM unnest({shadows}::text[], {sets}::text[]) AS t(namespace, sets)) "
        f"SELECT s.namespace FROM s WHERE {' OR '.join(kinds)}",
        *args,
    )
    return {str(r["namespace"]) for r in rows}


async def parked_among(
    org: str, namespace: str, seqs: Sequence[int], owed: int, kind: Parked
) -> bool:
    """Whether one of the revisions `seqs` of `namespace` holds a parked delivery owing one
    of `owed`, of the kind `Parked` names: `parked_in` for the revisions a wait over chosen
    revisions waited for, one of which may have parked while it ran."""
    if not seqs or pg.unstorable(org) or pg.unstorable(namespace):
        return False  # Postgres holds no such scope, so nothing of it is parked
    joins, which = _parked_kind(kind)
    return bool(
        await pg.fetchval(
            f"SELECT EXISTS (SELECT 1 FROM loom.memory_deliveries d{joins} WHERE d.org = $1 "
            f"AND d.namespace = $2 AND d.seq = ANY($3::bigint[]) AND {_PARKED_DELIVERY} "
            f"AND d.targets & $4 <> 0{which})",
            org,
            namespace,
            list(seqs),
            owed,
        )
    )


async def parked_in(org: str, namespaces: Sequence[str], owed: int, kind: Parked) -> bool:
    """Whether one of `namespaces` holds a parked delivery owing one of `owed` (`Parked`):
    the barrier's probe again, for a wait that ended because what it waited for parked."""
    held = [n for n in namespaces if not pg.unstorable(n)]
    if pg.unstorable(org) or not held:
        return False  # Postgres holds no such scope, so nothing of it is parked
    exists = _parked_exists(kind, scoped=True)
    return bool(await pg.fetchval(f"SELECT {exists}", org, owed, held))


# Evidence expires by age, so a refusal never waits on the sweep, which only reclaims it.
_ERASED = """
SELECT EXISTS (SELECT 1 FROM loom.erased_memories e
JOIN unnest($1::text[], $2::text[], $3::uuid[]) AS w(org, namespace, memory_id)
USING (org, namespace, memory_id)
WHERE e.erased_at > now() - make_interval(hours => $4))
"""

# `reads.WILDCARD_KEY_ORDER` over the heads: the head a read under the wildcard agent
# answers a key with, a live served head before any other, then the newest.
WILDCARD_KEY_ORDER = (
    "(row->>'tombstoned_at' IS NULL AND coalesce(row->>'status', 'active') IN "
    f"({', '.join(map(repr, SERVED_STATUSES))})) DESC, "
    "version DESC, row->>'created_at' DESC"
)

# A head `c` (`HEAD_COLUMNS`) with the usage fold's counters beside it as columns
# (`fold_usage`), which `_counted` lays over the decoded row, so the stored row is sent
# through unchanged.
_COUNTED_ROW = f"{HEAD_COLUMNS}, uc.folded_evidence, uc.folded_recall, uc.folded_recalled_at"
# A subquery, so the heads' unqualified columns stay unambiguous.
_COUNTERS = """
LEFT JOIN LATERAL (
    SELECT u.evidence_count AS folded_evidence, u.recall_count AS folded_recall,
           u.last_recalled_at AS folded_recalled_at
    FROM loom.memory_usage_counters u
    WHERE u.org = c.org AND u.namespace = c.namespace AND u.memory_id = c.memory_id
) uc ON true
"""


def _counted_pick(pick: str) -> str:
    """The counted head (`_COUNTED_ROW`) of each head that `pick`, a `SELECT *` of
    `loom.memory_current`, keeps: joined after the pick, the counter table is probed once
    per head served, not once for every copy of a key the pick passes over."""
    return f"SELECT {_COUNTED_ROW} FROM ({pick}) c {_COUNTERS}"


def _counted(record: Mapping[str, Any]) -> dict[str, Any]:
    """A head read's row (`_COUNTED_ROW`) decoded (`decode_head`), each usage counter the
    greater of the row's own and its counter row's."""
    row = decode_head(record)
    if record["folded_recall"] is None:
        return row  # no counter row
    row["evidence_count"] = max(row["evidence_count"], record["folded_evidence"])
    row["recall_count"] = max(row["recall_count"], record["folded_recall"])
    recalled = record["folded_recalled_at"]
    if recalled is not None and (
        row["last_recalled_at"] is None or recalled > row["last_recalled_at"]
    ):
        row["last_recalled_at"] = recalled
    return row


# The heads of exact keys, bound as six arrays ($1..$6, `_key_arrays`).
_EXACT_KEYS = """
FROM loom.memory_current c
JOIN unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[])
  AS k(org, namespace, agent, user_id, session_id, memory_key)
  USING (org, namespace, agent, user_id, session_id, memory_key)
"""


def _key_arrays(keys: Sequence[IdentityKey]) -> list[list[str]]:
    """The six identity columns of `keys`, one array each, for `_EXACT_KEYS`."""
    return [[k[i] for k in keys] for i in range(6)]


# Every locker of heads takes them in this order, so no two of them deadlock (the
# erasure step, which cannot import this module, repeats it as `steps_pg._KEY_ORDER`).
_KEY_ORDER = "ORDER BY c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key"

_HEAD_VERSIONS = f"""
SELECT c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, c.version
{_EXACT_KEYS}"""

_SETTLED_HEAD_VERSIONS = f"""{_HEAD_VERSIONS}
{_KEY_ORDER}
FOR SHARE OF c
"""

_HEADS_BY_KEYS = f"SELECT {_COUNTED_ROW} {_EXACT_KEYS} {_COUNTERS}"

# A head whose value fits `max_value_chars`, bound as $7: its plain `value_len`.
_VALUE_WITHIN = f"(c.row->>'{VALUE_LEN}')::int <= $7"

_HEADS_OWING = f"""
SELECT {_COUNTED_ROW}, coalesce(d.targets, 0) AS owed {_EXACT_KEYS} {_COUNTERS}
LEFT JOIN loom.memory_deliveries d
  ON d.org = c.org AND d.namespace = c.namespace AND d.seq = c.seq
"""

# The exact keys whose head a publisher still owes its search document: the head's own
# delivery, or that of a revision below it of the same memory and content, whose document
# is built onto the head (`newer_copy`). A parked delivery is sent by nobody.
_KEYS_OWED_DOCUMENT = f"""
SELECT c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key,
       j.version = c.version AS own,
       CASE WHEN j.version < c.version THEN c.row END AS head,
       CASE WHEN j.version < c.version THEN j.payload->'row' END AS revision,
       CASE WHEN j.version < c.version THEN {key_sql("c")} END AS content_key
{_EXACT_KEYS}
JOIN loom.memory_journal j
  ON j.org = c.org AND j.memory_id = c.memory_id AND j.namespace = c.namespace
 AND j.version <= c.version AND j.content_sha256 = c.content_sha256
JOIN loom.memory_deliveries d ON {_POINTED}
WHERE d.targets & {SEARCH_DOC} <> 0 AND d.lease_until <> 'infinity'
"""

# Lock each exact head only after its six-column key has been sorted.
# FOR UPDATE keeps the lateral probe separate from the batch's join planning.
_LOCK_HEADS = f"""
SELECT c.*
FROM (
    SELECT *
    FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[])
      AS k(org, namespace, agent, user_id, session_id, memory_key)
    ORDER BY k.org COLLATE "C", k.namespace COLLATE "C", k.agent COLLATE "C",
             k.user_id COLLATE "C", k.session_id COLLATE "C", k.memory_key COLLATE "C"
) k
CROSS JOIN LATERAL (
    SELECT {HEAD_COLUMNS}, c.seq
    FROM loom.memory_current c
    WHERE c.org = k.org AND c.namespace = k.namespace AND c.agent = k.agent
      AND c.user_id = k.user_id AND c.session_id = k.session_id
      AND c.memory_key = k.memory_key
    FOR UPDATE OF c
) c
{_KEY_ORDER}
"""


async def _with_keys(conn: Any, heads: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Locked heads (`HEAD_COLUMNS`), with the key of each one that came back without it.

    A row lock that waited on a commit returns the row that commit wrote, but the key
    subquery still reads the statement's snapshot, taken before the commit inserted the
    key. A new statement, under the lock, sees it."""
    out = list(heads)
    missing = [i for i, h in enumerate(out) if h["content_key"] is None]
    if not missing:
        return out
    found = await conn.fetch(
        f"SELECT {key_sql('m')} AS content_key FROM unnest($1::text[], $2::text[], $3::uuid[]) "
        "WITH ORDINALITY AS m(org, namespace, memory_id, n) ORDER BY n",
        [out[i]["org"] for i in missing],
        [out[i]["namespace"] for i in missing],
        [out[i]["memory_id"] for i in missing],
    )
    for i, f in zip(missing, found, strict=True):
        out[i] = {**dict(out[i]), "content_key": f["content_key"]}
    return out


def _generations_sql(p: int) -> str:
    """Each namespace's generation, NULL for one with no generation row, read with no row
    lock: one array in the order of the namespaces, whose orgs and scopes are parameters
    `$p` and `$p+1`."""
    return f"""
    SELECT coalesce(array_agg(g.generation ORDER BY s.n), '{{}}') AS generations
    FROM unnest(${p}::text[], ${p + 1}::text[]) WITH ORDINALITY AS s(org, scope, n)
    LEFT JOIN loom.scope_generations g ON g.org = s.org AND g.scope = s.scope
    """


# A commit's judgement, one statement: each judged namespace's generation ($7, $8), read
# at the statement's snapshot, and each key's head, locked in key order (`_LOCK_HEADS`),
# with its seq. It returns one row for each locked head, each carrying the generations
# array, or a single row with NULL head columns when no key has a head. A lock returns
# the head's newest version: one a commit wrote after the snapshot, which a lock that
# waited for that commit always finds, has a seq past the snapshot's generation. The
# commit then reads the generations again (`_GENERATIONS`) and takes that of a namespace
# whose every key has a head; a key with no head has no lock, and a commit that created it
# since the snapshot must make the write miss.
_JUDGE = f"""
SELECT g.generations, h.*
FROM ({_generations_sql(7)}) g
LEFT JOIN ({_LOCK_HEADS}) h ON true
"""
# The same, refusing a head another transaction holds (55P03) instead of waiting for it.
_JUDGE_NOWAIT = _JUDGE.replace("FOR UPDATE OF c", "FOR UPDATE OF c NOWAIT")
# The generations again, read after `_JUDGE` locked the heads.
_GENERATIONS = _generations_sql(1)

# A namespace's generation row at 0, before the first commit that judges it: `_WRITE` locks
# it, and advances it when the commit writes there.
_NEW_SCOPES = """
INSERT INTO loom.scope_generations (org, scope, generation)
SELECT org, scope, 0 FROM unnest($1::text[], $2::text[]) AS s(org, scope)
ORDER BY org COLLATE "C", scope COLLATE "C"
ON CONFLICT (org, scope) DO NOTHING
"""


class _WriteArgs(NamedTuple):
    """`_WRITE`'s parameters $1-$41, in their order."""

    # $1-$4, `judged`: each namespace, the generation judged and its rows in the batch.
    scope_orgs: list[str]
    scopes: list[str]
    judged: list[int]
    advances: list[int]
    # $5-$15, `heads`: each key's head.
    head_orgs: list[str]
    head_namespaces: list[str]
    head_agents: list[str]
    head_user_ids: list[str]
    head_session_ids: list[str]
    head_keys: list[str]
    head_memory_ids: list[UUID]
    head_versions: list[int]
    head_seqs: list[int]
    head_hashes: list[str]
    head_rows: list[dict[str, Any]]
    # $16-$26, `journal`: each row.
    orgs: list[str]
    namespaces: list[str]
    seqs: list[int]
    user_ids: list[str]
    memory_ids: list[UUID]
    versions: list[int]
    hashes: list[str]
    actors: list[str]
    source_classes: list[str]
    request_ids: list[str]
    audits: list[Any]
    # $27-$28, `deliveries`: each row's targets, with $16-$18, $37, $41 and $42, and the
    # seconds after the commit it is due.
    targets: list[int]
    due_s: float
    # $29-$32, `idempotency`: the key, its lease token and the revisions it commits.
    idempotency_org: str | None
    key_hash: str | None
    lease_token: int | None
    committed: list[list[Any]]
    # $33-$36, `journal`: each row's key columns and its slim row (`slim_row`), with
    # $16-$26.
    agents: list[str]
    session_ids: list[str]
    memory_keys: list[str]
    journal_rows: list[dict[str, Any]]
    # $37-$40, `stage`: each row's search document vectors, with $16-$22, $33 and $34; NULL
    # in $37 for a row with no document, which marks a delivery `vectors_follow` when it
    # owes a search document and $41 leaves it to the lanes.
    stage_models: list[str | None]
    stage_embeddings: list[bytes | None]
    stage_key_embeddings: list[bytes | None]
    stage_marks: list[datetime | None]
    # $41: the deliveries' lease token.
    delivery_token: int
    # $42: the commit's writer (`commit_versions`' `writer`), whom each delivery names: a
    # copy's row keeps its earlier writer's `actor`, the revision is the committer's.
    writer: str


# A commit's writes, one statement: the namespaces' generation rows that still hold the
# generation the commit judged, locked in (org, scope) order (a row another commit holds
# is waited for and compared again at its newest version); then, only if every one does
# (`held`), each advanced past the commit's revisions, the heads upserted, the revisions'
# journal rows, their search documents' vectors (the stage), their deliveries (unsent, due
# `due_s` later, stamped with the commit's time, which names the journal row's partition,
# and with the commit's writer, and marked `vectors_follow` when left to the lanes owing a
# document with no vectors), the idempotency key's committed state and the usage deltas
# written. Otherwise it writes nothing, but keeps the rows it locked, a row found moved
# after a wait among them; the loop in `commit_versions` says when it lets go of them. Its
# parameters are `_WriteArgs`, then `usage_counts.apply_args`. It answers a row for each
# org whose live heads it changes (`usage_counts.USAGE_ANSWER`), or one with no org when it
# changes none.
_WRITE = f"""
WITH judged AS (
    SELECT * FROM unnest($1::text[], $2::text[], $3::bigint[], $4::bigint[])
      AS j(org, scope, generation, n)
), locked AS (
    SELECT g.org FROM loom.scope_generations g
    JOIN judged j ON j.org = g.org AND j.scope = g.scope AND j.generation = g.generation
    ORDER BY g.org, g.scope
    FOR UPDATE OF g
), held AS (
    SELECT (SELECT count(*) FROM locked) = (SELECT count(*) FROM judged) AS ok
), advanced AS (
    UPDATE loom.scope_generations g SET generation = j.generation + j.n
    FROM judged j
    WHERE (SELECT ok FROM held) AND g.org = j.org AND g.scope = j.scope
), heads AS (
    INSERT INTO loom.memory_current AS c
        (org, namespace, agent, user_id, session_id, memory_key,
         memory_id, version, seq, content_sha256, row)
    SELECT * FROM unnest($5::text[], $6::text[], $7::text[], $8::text[], $9::text[],
                         $10::text[], $11::uuid[], $12::bigint[], $13::bigint[],
                         $14::text[], $15::jsonb[])
    WHERE (SELECT ok FROM held)
    ON CONFLICT (org, namespace, agent, user_id, session_id, memory_key) DO UPDATE
    SET memory_id = EXCLUDED.memory_id, version = EXCLUDED.version, seq = EXCLUDED.seq,
        content_sha256 = EXCLUDED.content_sha256, row = EXCLUDED.row
    WHERE EXCLUDED.version >= c.version
), journal AS (
    INSERT INTO loom.memory_journal
        (org, namespace, seq, committed_at, user_id, agent, session_id, memory_key, memory_id,
         version, content_sha256, actor, source_class, request_id, payload)
    SELECT j.org, j.namespace, j.seq, now(), j.user_id, j.agent, j.session_id, j.memory_key,
           j.memory_id, j.version, j.content_sha256, j.actor, j.source_class, j.request_id,
           jsonb_build_object('row', j.row, 'audit', j.audit)
    FROM unnest($16::text[], $17::text[], $18::bigint[], $19::text[], $33::text[], $34::text[],
                $35::text[], $20::uuid[], $21::bigint[], $22::text[], $23::text[], $24::text[],
                $25::text[], $36::jsonb[], $26::jsonb[])
      AS j(org, namespace, seq, user_id, agent, session_id, memory_key, memory_id, version,
           content_sha256, actor, source_class, request_id, row, audit)
    WHERE (SELECT ok FROM held)
), stage AS (
    INSERT INTO loom.memory_vector_stage
        (org, namespace, agent, user_id, session_id, memory_id, version, content_sha256,
         embedding_model, embedding, key_embedding, conflict_checked_at)
    SELECT * FROM unnest($16::text[], $17::text[], $33::text[], $19::text[], $34::text[],
                         $20::uuid[], $21::bigint[], $22::text[], $37::text[], $38::bytea[],
                         $39::bytea[], $40::timestamptz[])
      AS v(org, namespace, agent, user_id, session_id, memory_id, version, content_sha256,
           embedding_model, embedding, key_embedding, conflict_checked_at)
    WHERE (SELECT ok FROM held) AND v.embedding_model IS NOT NULL
    ON CONFLICT (org, namespace, memory_id, version) DO NOTHING
), deliveries AS (
    INSERT INTO loom.memory_deliveries
        (org, namespace, seq, committed_at, targets, lease_token, lease_until, vectors_follow,
         actor)
    SELECT org, namespace, seq, now(), targets, $41::bigint, now() + make_interval(secs => $28),
           targets & {SEARCH_DOC} <> 0 AND model IS NULL AND $41::bigint = {UNSENT_TOKEN},
           $42::text
    FROM unnest($16::text[], $17::text[], $18::bigint[], $27::smallint[], $37::text[])
      AS d(org, namespace, seq, targets, model)
    WHERE (SELECT ok FROM held)
), idempotency AS (
    UPDATE loom.idempotency SET state = 'committed', revisions = revisions || $32
    WHERE org = $29 AND key_hash = $30 AND lease_token = $31
      AND state IN ('running', 'committed') AND (SELECT ok FROM held)
    RETURNING 1
), {usage_counts.apply_ctes(len(_WriteArgs._fields) + 1, "(SELECT ok FROM held)")}
SELECT h.ok AS written, EXISTS (SELECT 1 FROM idempotency) AS idempotency_held, u.*
FROM held h LEFT JOIN ({usage_counts.USAGE_ANSWER}) u ON true
"""


# A commit's point before its judgement, and the way back to it, letting go of what a
# try locked.
_SAVEPOINT, _RETRY = "SAVEPOINT judged", "ROLLBACK TO SAVEPOINT judged"


async def _gap_cleared(conn: Any, admission: Admission, moved: dict[tuple[str, str], int]) -> bool:
    """Whether the admission's `gap_check` clears every row committed in `moved`'s
    scopes since it captured them, through the generations the commit judged: a commit
    that joins the gap later moves a generation, and the commit's guarded write
    (`_WRITE`) judges again. A seq missing from the gap was erased, or was an erasure's
    or a redaction's own advance (`pg_admission._gap`)."""
    if admission.gap_check is None:
        return False
    rows: list[dict[str, Any]] = []
    for (org, ns), through in moved.items():
        after = admission.generations[(org, ns)]
        if through - after > settings.pg_admission_gap_rows:
            return False
        gap = await _gap_rows(conn.fetch, org, ns, after, through)
        if gap is None:
            raise BelowJournalFloor(moved)
        rows += gap
    return admission.gap_check(rows)


async def _refuse_moved_sources(
    conn: Any, scopes: Sequence[tuple[str, str]], admission: Admission | None
) -> None:
    """Refuse a copy of a revision a redaction scrubbed after the copy read it, or, with
    `live_source_matches`, one that no longer matches its key's live head. It
    reads after the commit judged its generation, which a redaction and a commit advance,
    so one that commits later makes the commit's guarded write judge again."""
    if admission is None or not admission.sources:
        return
    sources = admission.sources
    [(org, namespace)] = scopes  # a copy commits within its one namespace
    # A redaction writes a `memory_redactions` row for each version it scrubs, kept for
    # the journal's horizon, which the copy's read is well within.
    ids = [UUID(mid) for mid, _v in sources]
    versions = [int(v) for _mid, v in sources]
    requested = "unnest($3::uuid[], $4::bigint[]) AS s(memory_id, version)"
    redacted = (
        "EXISTS (SELECT 1 FROM loom.memory_redactions x "
        "WHERE x.org = $1 AND x.namespace = $2 "
        "AND x.memory_id = s.memory_id AND x.version = s.version)"
    )
    matches = admission.live_source_matches
    if matches is None:
        if await conn.fetchval(
            f"SELECT EXISTS (SELECT 1 FROM {requested} WHERE {redacted})",
            org,
            namespace,
            ids,
            versions,
        ):
            raise HeadMoved()
        return

    # Two writes can share a version. Check the live row that this commit sees
    # against the same source the merge read, even at a key it won't replace.
    heads = await conn.fetch(
        f"SELECT {HEAD_COLUMNS} FROM {requested} "
        "JOIN loom.memory_current c ON c.memory_id = s.memory_id AND c.version = s.version "
        "WHERE c.org = $1 AND c.namespace = $2 AND c.row->>'tombstoned_at' IS NULL "
        f"AND NOT {redacted}",
        org,
        namespace,
        ids,
        versions,
    )
    if {(r["memory_id"], r["version"]) for r in heads} != set(zip(ids, versions, strict=True)):
        raise HeadMoved()
    if any(not matches(_hydrate(decode_head(r))) for r in heads):
        raise HeadMoved()


async def _refuse_stale_rows(
    conn: Any, stored: list[dict[str, Any]], admission: Admission | None
) -> None:
    """Inside the commit, refuse rows built from what an erasure removed since their
    read: MemoryErased for a memory of the rows; PeerErased for a verdict linking one."""
    if await conn.fetchval(
        _ERASED,
        [r["org"] for r in stored],
        [r["namespace"] for r in stored],
        [UUID(str(r["memory_id"])) for r in stored],
        settings.pg_erasure_evidence_hours,
    ):
        raise MemoryErased()
    if admission is not None and admission.gap_check is not None:
        linked = [(r["org"], r["namespace"], mid) for r in stored for mid in _links(r)]
        if linked and await conn.fetchval(
            _ERASED,
            [org for org, _, _ in linked],
            [ns for _, ns, _ in linked],
            [mid for _, _, mid in linked],
            settings.pg_erasure_evidence_hours,
        ):
            raise PeerErased()


async def _held_refusal(conn: Any, stored: list[dict[str, Any]]) -> LoomServerError | None:
    """What the refused-value check answers `stored`, returned and not raised: an
    unfinished erasure's 503 or a refused value's 422. The commit raises it once it has
    admitted the rows over their locked heads, so a writer the review rule turns away
    is told that, and nothing of what the namespace refuses."""
    from server.memory.store import refusals

    try:
        await refusals.check_postgres(conn, stored)
    except LoomServerError as refusal:
        return refusal
    return None


def _links(row: Mapping[str, Any]) -> list[UUID]:
    """The memories a verdict linked the row to: its canonical and its conflicts."""
    ids = [str(row.get("duplicate_of") or ""), *(str(i) for i in row.get("conflict_with") or [])]
    return [UUID(i) for i in ids if i]


async def check_policy(conn: Any, generations: Mapping[tuple[str, str], int]) -> None:
    """Hold the admission's policy scopes shared to the commit, and refuse it
    (AdmissionMoved) when one moved since its capture."""
    policy = sorted(generations)
    if policy:
        # Shared with every writer of the scope; `pg.bump_policy_in` takes it exclusively.
        # The read is its own statement, after the wait.
        await conn.execute(
            f"SELECT pg_advisory_xact_lock_shared({pg.POLICY_LOCK_KEY}) "
            "FROM unnest($1::text[], $2::text[]) WITH ORDINALITY AS k(org, scope, n) "
            "ORDER BY k.n",
            [s[0] for s in policy],
            [s[1] for s in policy],
        )
        got = await conn.fetch(
            "SELECT org, scope, generation FROM loom.scope_generations "
            "WHERE (org, scope) IN (SELECT * FROM unnest($1::text[], $2::text[]))",
            [s[0] for s in policy],
            [s[1] for s in policy],
        )
        now = {(g["org"], g["scope"]): int(g["generation"]) for g in got}
        moved = {s: now.get(s, 0) for s in policy if now.get(s, 0) != generations[s]}
        if moved:
            raise AdmissionMoved(moved)


def deleted_kind_record(row: Mapping[str, Any]) -> bool:
    """The tombstone of a requirement, hypothesis, experiment or decision row, whose record
    goes once it is visible."""
    return row.get("memory_type") in KIND_TYPES and row.get("tombstoned_at") is not None


def _batch_indexes(
    stored: list[dict[str, Any]], admission: Admission | None
) -> tuple[
    dict[tuple[str, str], int], list[tuple[str, str]], dict[IdentityKey, int], list[IdentityKey]
]:
    per_scope: dict[tuple[str, str], int] = {}
    for r in stored:
        s = (r["org"], r["namespace"])
        per_scope[s] = per_scope.get(s, 0) + 1
    scopes = _judged_scopes(per_scope, admission)
    # The newest version of each key is its head; a batch may carry a key twice.
    # Each key's head, as its index in `stored`.
    heads: dict[IdentityKey, int] = {}
    for i, r in enumerate(stored):
        k = identity_key(r)
        if k not in heads or int(r["version"]) >= int(stored[heads[k]]["version"]):
            heads[k] = i
    keys = sorted(heads)
    return per_scope, scopes, heads, keys


def _version_delivery_targets(
    rows: Sequence[Mapping[str, Any]], targets: int | Sequence[int]
) -> list[int]:
    per_row = [targets] * len(rows) if isinstance(targets, int) else list(targets)
    return [
        target | (DECISION_RECORD if deleted_kind_record(row) else 0)
        for target, row in zip(per_row, rows, strict=True)
    ]


# A commit's judgement: each judged scope's generation, None for one with no generation row,
# and each locked head by key.
_Judgement = tuple[dict[tuple[str, str], int | None], dict[IdentityKey, dict[str, Any]]]


async def _judge(
    conn: Any,
    scopes: list[tuple[str, str]],
    keys: list[IdentityKey],
    beside: Sequence[IdentityKey] = (),
    *,
    wait: bool = True,
) -> _Judgement:
    """`_JUDGE`: each scope's generation, and the head of each of `keys` and `beside` that
    has one, decoded, locked in key order by the commit's transaction `conn`. `beside`: the
    other names `admit` compares the rows with. Where one has no head nothing holds it, so
    its namespace is judged with `scopes`, and a head created there since makes the write
    miss. Without `wait`, a head another transaction holds raises LockNotAvailableError
    (`_JUDGE_NOWAIT`)."""
    asked = sorted({*scopes, *(k[:2] for k in beside)})
    locking = sorted({*keys, *beside})
    orgs, names = [s[0] for s in asked], [s[1] for s in asked]
    got = await conn.fetch(_JUDGE if wait else _JUDGE_NOWAIT, *_key_arrays(locking), orgs, names)
    read = dict(zip(asked, got[0]["generations"], strict=True))
    heads = [h for h in got if h["row"] is not None]
    found = {identity_key(h) for h in heads}
    unheld = {k[:2] for k in locking if k not in found}
    if any(
        h["seq"] > (read[scope] or 0)
        for h in heads
        if (scope := (h["org"], h["namespace"])) in read and scope not in unheld
    ):
        # A head written after the statement's snapshot: read the generations as they
        # are now, under the heads' locks, or the write would miss for it. Not that of a
        # scope where a key has no head: a newer one could hide the key's creation.
        now = zip(asked, await conn.fetchval(_GENERATIONS, orgs, names), strict=True)
        read |= {scope: generation for scope, generation in now if scope not in unheld}
    judged = {s: g for s, g in read.items() if s in scopes or s in unheld}
    locked = await _with_keys(conn, heads)
    return judged, {identity_key(h): decode_head(h) for h in locked}


async def _judge_again(
    conn: Any,
    scopes: list[tuple[str, str]],
    keys: list[IdentityKey],
    beside: Sequence[IdentityKey],
) -> tuple[_Judgement, bool]:
    """`_judge` after a write that missed, and whether the try still holds what that write
    locked. It judges holding them, taking no head another transaction holds; when one
    does, it rolls back to the savepoint (`_RETRY`) and waits for that head holding no
    generation row."""
    import asyncpg

    try:
        return await _judge(conn, scopes, keys, beside, wait=False), True
    except asyncpg.exceptions.LockNotAvailableError:
        await conn.execute(_RETRY)
        return await _judge(conn, scopes, keys, beside), False


async def _add_scopes(conn: Any, first: list[tuple[str, str]]) -> None:
    """`_NEW_SCOPES`: the generation rows of the judged scopes that have none."""
    if first:
        await conn.execute(_NEW_SCOPES, [s[0] for s in first], [s[1] for s in first])


async def _judge_gap(
    conn: Any,
    scopes: list[tuple[str, str]],
    judged: dict[tuple[str, str], int],
    admission: Admission | None,
) -> None:
    """Refuse a copy whose source moved (HeadMoved), and a commit whose captured
    generation moved over rows its gap check does not clear, through the generations
    judged (AdmissionMoved)."""
    await _refuse_moved_sources(conn, scopes, admission)
    if admission is None:
        return
    moved = {
        s: judged[s]
        for s in scopes
        if s in admission.generations and judged[s] != admission.generations[s]
    }
    if moved and not await _gap_cleared(conn, admission, moved):
        raise AdmissionMoved(moved)


def _numbered(
    stored: list[dict[str, Any]], judged: dict[tuple[str, str], int]
) -> list[tuple[str, str, int]]:
    """Each row's (org, namespace, seq): the next in its namespace after the generation
    judged, in the batch's order."""
    last = dict(judged)
    seqs: list[tuple[str, str, int]] = []
    for r in stored:
        s = (r["org"], r["namespace"])
        last[s] += 1
        seqs.append((s[0], s[1], last[s]))
    return seqs


class _Staging(NamedTuple):
    """A row's search document vectors, as the stage keeps them."""

    model: str
    embedding: bytes
    key_embedding: bytes
    mark: datetime | None  # the document's conflict resolver mark


def _staging(
    stored: list[dict[str, Any]], documents: Sequence[Mapping[str, Any]]
) -> list[_Staging | None]:
    """Each row's staged vectors: its writer's search document at the row's identity and
    version, None for a row with none. A document with no vector (a stub) stages empty
    vectors, which the lanes send as a stub."""
    ident = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
    by_key = {(*(str(d[c]) for c in ident), int(d["version"])): d for d in documents}
    staged: list[_Staging | None] = []
    for r in stored:
        d = by_key.get((*(str(r[c]) for c in ident), int(r["version"])))
        if d is None:
            staged.append(None)
            continue
        mark = d.get("conflict_checked_at")
        if mark is not None and mark.tzinfo is None:
            mark = mark.replace(tzinfo=UTC)
        staged.append(
            _Staging(
                str(d.get("embedding_model") or ""),
                bfloat16_bytes(d.get("embedding") or []),
                bfloat16_bytes(d.get("memory_key_embedding") or []),
                mark,
            )
        )
    return staged


async def _write(
    conn: Any,
    *,
    judged: dict[tuple[str, str], int],
    per_scope: dict[tuple[str, str], int],
    stored: list[dict[str, Any]],
    slim: list[dict[str, Any]],
    audits: Sequence[Mapping[str, Any]],
    heads: dict[IdentityKey, int],
    keys: list[IdentityKey],
    seqs: list[tuple[str, str, int]],
    owed: list[int],
    live_change: dict[str, tuple[int, IdentityKey]],
    request_id: str,
    due_s: float,
    token: int,
    idempotency: tuple[str, str, int] | None,
    staged: list[_Staging | None],
    writer: str,
) -> bool:
    """`_WRITE`: whether it wrote, every generation still the one judged. `slim[i]` is
    `stored[i]` as the head and the journal store it (`slim_row`), sealed. `writer`: the
    commit's, whom its deliveries name. Raises
    IdempotencyFenced when the idempotency key moved to another request, and
    QUOTA_EXCEEDED for an org it would take past its limit (`usage_counts.settle`)."""
    scopes = list(judged)
    head_rows = [stored[heads[k]] for k in keys]
    org, key_hash, key_token = idempotency if idempotency is not None else (None, None, None)
    args = _WriteArgs(
        scope_orgs=[s[0] for s in scopes],
        scopes=[s[1] for s in scopes],
        judged=[judged[s] for s in scopes],
        advances=[per_scope.get(s, 0) for s in scopes],
        head_orgs=[r["org"] for r in head_rows],
        head_namespaces=[r["namespace"] for r in head_rows],
        head_agents=[r["agent"] for r in head_rows],
        head_user_ids=[r["user_id"] for r in head_rows],
        head_session_ids=[r["session_id"] for r in head_rows],
        head_keys=[r["memory_key"] for r in head_rows],
        head_memory_ids=[UUID(str(r["memory_id"])) for r in head_rows],
        head_versions=[int(r["version"]) for r in head_rows],
        head_seqs=[seqs[heads[k]][2] for k in keys],
        head_hashes=[str(r.get("content_sha256") or "") for r in head_rows],
        head_rows=[slim[heads[k]] for k in keys],
        orgs=[q[0] for q in seqs],
        namespaces=[q[1] for q in seqs],
        seqs=[q[2] for q in seqs],
        user_ids=[str(r["user_id"]) for r in stored],
        memory_ids=[UUID(str(r["memory_id"])) for r in stored],
        versions=[int(r["version"]) for r in stored],
        hashes=[str(r.get("content_sha256") or "") for r in stored],
        actors=[str(r.get("actor") or "") for r in stored],
        source_classes=[str(r.get("source_class") or "") for r in stored],
        request_ids=[request_id] * len(stored),
        audits=[encode_audit(a) for a in audits],
        targets=owed,
        due_s=due_s,
        idempotency_org=org,
        key_hash=key_hash,
        lease_token=key_token,
        committed=[[q[0], q[1], q[2]] for q in seqs],
        agents=[str(r["agent"]) for r in stored],
        session_ids=[str(r["session_id"]) for r in stored],
        memory_keys=[str(r["memory_key"]) for r in stored],
        journal_rows=slim,
        stage_models=[s.model if s else None for s in staged],
        stage_embeddings=[s.embedding if s else None for s in staged],
        stage_key_embeddings=[s.key_embedding if s else None for s in staged],
        stage_marks=[s.mark if s else None for s in staged],
        delivery_token=token,
        writer=writer,
    )
    usage = usage_counts.apply_args(
        org_quota.MEMORIES,
        {o: (delta, "/".join(first)) for o, (delta, first) in live_change.items()},
    )
    answers = await conn.fetch(_WRITE, *args, *usage)
    if not answers[0]["written"]:
        return False
    if idempotency is not None and not answers[0]["idempotency_held"]:
        raise IdempotencyFenced()
    usage_counts.settle(org_quota.MEMORIES, [a for a in answers if a["org"] is not None])
    return True


def _checked_keys(keys: list[IdentityKey], admission: Admission | None) -> list[IdentityKey]:
    """The written keys and the admission's guard heads, each head locked once."""
    if admission is None or not admission.head_keys:
        return keys
    return sorted(set(keys) | set(admission.head_keys))


def _judged_scopes(
    per_scope: Mapping[tuple[str, str], int], admission: Admission | None
) -> list[tuple[str, str]]:
    """The namespaces whose generations the commit judges, in order: each it writes rows
    of, each whose rows the admission's verdict read, and that of each guard key read with
    no head (`Admission.absent_keys`). `_WRITE` advances a namespace it writes no row of by
    none, so a commit there since the capture is checked as one in a written namespace is,
    and one since the judgement makes the write miss. A guard key read with a head is held
    by its row lock alone, and a policy scope by `check_policy`. The judgement adds the
    namespace of a key's other name that has no head (`_judge`)."""
    if admission is None:
        return sorted(per_scope)
    read = (s for s in admission.generations if s[1] not in POLICY_SCOPE_NAMES)
    absent = ((k[0], k[1]) for k in admission.absent_keys)
    return sorted({*per_scope, *read, *absent})


async def _commit_followers(conn: Any, caused: Sequence[jobs.Spec]) -> None:
    """The rows a commit writes after its heads, in its transaction: a removal's governance
    record (`governance_journal.commit_pending`), so the removal and its record commit
    together, then the jobs the commit caused."""
    await governance_journal.commit_pending(conn)
    await jobs.enqueue_all(caused, conn=conn)


async def _prepare_commit_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    from server.memory.store.inserts import require_cue_support

    # Check before committing any head or delivery, not when a publisher sends it.
    await require_cue_support(rows)
    stored = [encode_row(r) for r in rows]
    if any(r["namespace"] in POLICY_SCOPE_NAMES for r in stored):
        # A namespace's generation shares its key with the policy generations.
        raise ValidationError("'*' and '' are not namespace names")
    return stored


async def commit_versions(
    rows: Sequence[Mapping[str, Any]],
    audits: Sequence[Mapping[str, Any]],
    *,
    writer: str,
    rules: Rules,
    protection: Protection,
    targets: int | Sequence[int] = MEMORY_ROW | AUDIT_ROW,
    admission: Admission | None = None,
    request_id: str = "",
    idempotency: tuple[str, str, int] | None = None,
    documents: Sequence[Mapping[str, Any]] = (),
    follow_ups: bool = False,
    refuse_values: bool = False,
    caused: Sequence[jobs.Spec] = (),
) -> Committed:
    """Commit `rows` (full loom.memory version rows): heads, journal rows with
    `audits[i]` (row i's hash-only loom.audit_log row), the vectors of their writer's
    search `documents` (the stage), deliveries (`targets`: one for every row, or row
    i's; a deleted kind row's also owes DECISION_RECORD), the idempotency key's
    committed state and the jobs the rows cause (`caused`, enqueued after the heads,
    the lock order), in one transaction.

    The deliveries are unsent (`UNSENT_TOKEN`) and due `DUE_AFTER_S` after the transaction
    began (`Committed.due`), for the publication lanes. With `follow_ups` the writer makes
    ClickHouse writes of its own under the commit's lease (`Committed.deadline`): it holds
    the deliveries for LOOM_PG_PUBLISH_LEASE_SECONDS as their first holder (`FIRST_TOKEN`),
    and hands them over when it is done (`hand_over`). Raises AdmissionMoved when a
    generation the admission captured has moved over rows its gap check does not clear, and
    AdmissionContendedError when commits keep landing in the rows' namespaces between its
    judgement and its write past LOOM_PG_ADMISSION_DEADLINE_MS; the admission's `recheck`
    raises whatever refusal the head at commit calls for. `writer`, `rules` and
    `protection`: who the request writes as and the rules read for the rows' namespaces
    before this call, which the admission judges under each head's lock
    (`review_policy.enforce_policy`, `protection.enforce_protection`); each delivery names
    `writer`, whose reads wait for it (`own_unpublished`). What the
    refused-value check answers is raised after the admission (`_held_refusal`), and a
    copy's deleted memory before both (`_refuse_deleted_copies`), followed, with
    `Admission.heads_first`, by the heads' recheck."""
    started = time.monotonic()
    stored = await _prepare_commit_rows(rows)
    per_row = _version_delivery_targets(stored, targets)
    per_scope, scopes, heads, keys = _batch_indexes(stored, admission)
    check_keys = _checked_keys(keys, admission)
    # Before the transaction: no row lock is held across the read of the suites. The
    # commit takes no client, so the process's own reads them.
    required = await suite_gate.read(stored, None)
    beside = other_names(stored, rules, protection, required)
    async with pg.transaction() as conn:
        # After the BEGIN returned: no earlier than the `now()` the deliveries count from.
        opened = time.monotonic()
        from server.memory.store import refusals

        # It also bounds this transaction's later lock waits.
        await refusals.lock_postgres(conn, stored, forgetting=refuse_values)
        if admission is not None:
            await check_policy(
                conn, {s: g for s, g in admission.generations.items() if s not in scopes}
            )
        # The refusal locks taken above order these reads (storage-authority.md, "The
        # write path"); no generation row is locked yet.
        await _refuse_stale_rows(conn, stored, admission)
        refused = await _held_refusal(conn, stored)
        recheck = admission.recheck if admission is not None else None
        staged = _staging(stored, documents)
        # What a try rolls back to (`_RETRY`) to let go of every head and generation row
        # it locked, so that the next takes them in the lock order, heads first.
        await conn.execute(_SAVEPOINT)
        kept = False  # whether this try holds what the last try's write locked
        while True:
            # Judge: the generations, read with no row lock, and each checked key's head,
            # locked, without waiting while the commit holds its locks (`_judge_again`):
            # checked against what the write read, and a row not embedded over one that
            # was owes its vectors' retirement (`_replaces_vectors`).
            if kept:
                (read, current), kept = await _judge_again(conn, scopes, check_keys, beside)
            else:
                read, current = await _judge(conn, scopes, check_keys, beside)
            judged = {s: generation or 0 for s, generation in read.items()}
            # First: the admission would judge the copy over a head its writer reads again.
            _refuse_deleted_copies(admission, current)
            _recheck_first(admission, check_keys, current)
            admit(
                stored,
                current,
                writer=writer,
                rules=rules,
                protection=protection,
                suite=required,
            )
            if refused is not None:
                # After the admission, as `checked_write` orders them: the review rule
                # first. A commit that holds a refusal writes nothing.
                raise refused
            owed = list(per_row)
            for k in check_keys:
                head = current.get(k)
                if recheck is not None:
                    recheck(k, head)
                if k in heads and _replaces_vectors(stored[heads[k]], head):
                    owed[heads[k]] |= OLD_VECTORS
            if refuse_values and not kept:  # a kept try holds the last one's records
                await refusals.record_postgres(conn, stored)
            await _judge_gap(conn, scopes, judged, admission)
            seqs = _numbered(stored, judged)
            await _add_scopes(conn, [s for s, generation in read.items() if generation is None])
            # `slim`, after the head locks: Postgres makes each memory's key, and the rows
            # are stored sealed under it. A try rolled back to the savepoint makes them again.
            if await _write(
                conn,
                judged=judged,
                per_scope=per_scope,
                stored=stored,
                slim=sealed_rows(
                    stored,
                    [slim_row(r) for r in stored],
                    await content_keys.keys_for(conn, map(key_ref, stored)),
                ),
                audits=audits,
                heads=heads,
                keys=keys,
                seqs=seqs,
                owed=owed,
                live_change=_live_change(stored, heads, keys, current),
                request_id=request_id,
                due_s=float(settings.pg_publish_lease_seconds) if follow_ups else DUE_AFTER_S,
                token=FIRST_TOKEN if follow_ups else UNSENT_TOKEN,
                idempotency=idempotency,
                staged=staged,
                writer=writer,
            ):
                break
            # A commit landed in a namespace since the judgement: judge again, within the
            # admission deadline.
            if time.monotonic() - started >= settings.pg_admission_deadline_ms / 1000:
                raise AdmissionContendedError(
                    "commits to this namespace kept landing during this commit"
                )
            # A write that missed keeps what it locked, the generation row too when it
            # waited for it, so a commit of one namespace judges again holding them,
            # taking no head another transaction holds: its next write then lands. One
            # that judges several lets go, since holding one row while waiting for another
            # could deadlock.
            kept = len(judged) == 1
            if not kept:
                await conn.execute(_RETRY)
        await _commit_followers(conn, caused)
    return Committed(
        rows=[decode_row(r) for r in stored],
        audits=[dict(a) for a in audits],
        seqs=seqs,
        targets=owed,
        deadline=lease_deadline(settings.pg_publish_lease_seconds, started),
        due=opened + DUE_AFTER_S,
    )


def _live_change(
    stored: list[dict[str, Any]],
    heads: dict[IdentityKey, int],
    keys: list[IdentityKey],
    current: dict[IdentityKey, dict[str, Any]],
) -> dict[str, tuple[int, IdentityKey]]:
    """org → (how many more live heads `_WRITE` leaves it, its first key): a row
    written live over no head or a tombstone adds one, a tombstone over a live head takes
    one away, and a row below its head's version writes nothing."""
    change: dict[str, tuple[int, IdentityKey]] = {}
    for k in keys:
        row, head = stored[heads[k]], current.get(k)
        if head is not None and int(row["version"]) < int(head["version"]):
            continue
        was_live = head is not None and head.get("tombstoned_at") is None
        delta = int(row.get("tombstoned_at") is None) - int(was_live)
        if delta:
            total, first = change.get(k[0], (0, k))
            change[k[0]] = (total + delta, first)
    return change


def _replaces_vectors(row: dict[str, Any], head: dict[str, Any] | None) -> bool:
    """Whether `row`, not embedded, replaces a live head that was: its commit owes the
    retirement of that head's vectors, whatever version the write read."""
    if head is None or head.get("tombstoned_at") is not None:
        return False
    return not embedded(row) and embedded(head)


def embedded(row: Mapping[str, Any]) -> bool:
    """Whether a stored row gets a search document (`is_embedded`): a redacted one serves
    none, so one written over an embedded head owes its vectors' retirement too."""
    if row.get("redacted_at") is not None:
        return False
    return is_embedded(str(row.get("memory_type")), str(row.get("sensitivity") or ""))


def newer_copy(head: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """Whether `head` is a newer copy of `row` (a pin, a touch, a status): live, embedded
    (`embedded`, which a redacted row is not: a redaction keeps the hash) and of the same
    content by hash and cues, so `row`'s search document serves it. A
    publisher reads this separate commit again durably before sending it."""
    return (
        int(head["version"]) > int(row["version"])
        and head.get("tombstoned_at") is None
        and embedded(head)
        and is_content_hash(str(head.get("content_sha256") or ""))
        and head.get("content_sha256") == row.get("content_sha256")
        and head.get("applies_when", []) == row.get("applies_when", [])
    )


async def complete(
    seqs: Sequence[tuple[str, str, int]], done: int, *, tokens: Sequence[int] | int
) -> None:
    """Clear `done` from these deliveries, each held under its token (one for all, or
    one per seq); a delivery whose last target clears is deleted. A delivery a newer
    holder took (another token) is left to it. On a replicated ClickHouse each searched
    target cleared leaves its unconfirmed marker in the same transaction
    (`server.core.unconfirmed`); a search document's names the model it was built with,
    so its clear goes through `complete_each`.

    A delivery its holder took over from another sender, or sent again after a refused send
    (`_NO_FORMER_SENDER` is false), is not deleted at once: the holder it replaced, or the
    refused send, may still have an insert in flight. It stays settled, its lease ending
    now, and the retention worker sweeps it once that sender is waited out
    (`sweep_settled`)."""
    if not seqs:
        return
    mark = done & await _marked()
    async with pg.transaction() as conn:
        searchable = await _complete_in(conn, seqs, done, tokens, mark=mark)
    _record_lags(searchable)


async def complete_in(
    conn: Any, seqs: Sequence[tuple[str, str, int]], done: int, *, tokens: Sequence[int] | int
) -> None:
    """`complete` of an unsearched target (`DECISION_RECORD`) in the caller's transaction,
    the one that commits its effect: no clear of it leaves a marker."""
    if seqs:
        await _complete_in(conn, seqs, done, tokens)


class Clear(NamedTuple):
    """Targets `done` cleared from one delivery held under `token` (a writer's own lease,
    `FIRST_TOKEN`, unless named); `confirmed`, the targets of them whose clear leaves no
    marker (`complete`); `model`, the embedding model of the search document it clears,
    which that document's marker names."""

    seq: tuple[str, str, int]
    done: int
    token: int = FIRST_TOKEN
    confirmed: int = 0
    model: str = ""


async def complete_each(clears: Sequence[Clear]) -> None:
    """`complete` for deliveries that each clear their own targets, in one transaction:
    all locked first, in seq order, as every holder locks them, then each group of the
    same targets cleared."""
    if not clears:
        return
    marked = await _marked()
    groups: dict[tuple[int, int], list[Clear]] = {}
    for c in clears:
        groups.setdefault((c.done, c.done & marked & ~c.confirmed), []).append(c)
    searchable: list[tuple[float, bool]] = []
    async with pg.transaction() as conn:
        await _lock_held(conn, _held_keys([c.seq for c in clears], [c.token for c in clears]))
        for (done, mark), group in groups.items():
            searchable += await _complete_in(
                conn,
                [c.seq for c in group],
                done,
                [c.token for c in group],
                mark=mark,
                models=[c.model for c in group],
            )
    _record_lags(searchable)


async def _marked() -> int:
    """The targets whose clear leaves an unconfirmed marker: the searched ones on a
    replicated ClickHouse, none on one server."""
    return SEARCHED if await unconfirmed.listing() is not None else 0


async def hand_over(seqs: Sequence[tuple[str, str, int]], *, returned: bool) -> None:
    """End the lease a writer with follow-ups holds (`FIRST_TOKEN`) on these deliveries
    once its follow-ups are done: the lanes, or an admission waiting on them, take them
    at once. The writer sends none of their memory or audit rows. `returned`: every
    follow-up returned, so no insert of the writer's can still land, and the lease ends
    the insert bound ago: the lane that takes them sends their audit rows at once
    (`pg_delivery._publish`), and a redaction waits nothing for the writer. Otherwise it
    ends now, and the writer's inserts that may still land are waited out."""
    if not seqs:
        return
    await pg.execute(
        "UPDATE loom.memory_deliveries d "
        "SET lease_until = LEAST(d.lease_until, now() - make_interval(secs => $5)) "
        f"FROM {_HELD_LIST} WHERE {_HELD_MATCH} AND NOT d.settled",
        *_held_keys(seqs, FIRST_TOKEN),
        pg.insert_bound_s() if returned else 0.0,
    )


# The claims ($1..$4: org, namespace, seq, token) and the delivery each holds under its
# token.
_HELD_LIST = (
    "unnest($1::text[], $2::text[], $3::bigint[], $4::bigint[]) AS k(org, namespace, seq, token)"
)
_HELD_MATCH = "(d.org, d.namespace, d.seq, d.lease_token) = (k.org, k.namespace, k.seq, k.token)"


# A completion that delivers a revision more than this long after its commit stamps its
# journal row's `delivered_at`; one within it leaves the journal untouched, and a
# republication after a ClickHouse restore reads such a revision by its commit, this long
# before the point (`restore_backlog`).
# not a setting: unstamped revisions are judged by it, so a change breaks the stored bound
LATE_DELIVERY_S = 15 * 60.0
# The `last_error` of a delivery parked because it points at no journal row: its revision's
# payload was cleared before the upgrade that started the journal, and the revision was no
# longer its key's head then (migration 137).
PAYLOAD_CLEARED = "payload cleared, nothing to send"
# The journal row a claimed delivery `due` points at: the row it sends, its typed columns
# and payload's row as one object for `decode_head`, and its audit row.
_SENT = (
    "SELECT jsonb_build_object("
    + ", ".join(f"'{col}', j.{col}" for col in TYPED_HEAD_FIELDS)
    + ", 'row', j.payload->'row') AS sent, j.payload->'audit' AS audit, "
    f"{key_sql('j')} AS content_key, j.memory_id, j.version, j.content_sha256 "
    "FROM loom.memory_journal j WHERE (j.org, j.namespace, j.seq, j.committed_at) = "
    "(due.org, due.namespace, due.seq, due.committed_at)"
)
# The staged vectors of the revisions `emptied` (org, namespace, seq, committed_at: the
# journal row each delivery pointed at), published with them, but for those whose search
# document's marker stands, this clear's or an earlier one's (memory_unconfirmed_documents):
# a search scores those from the stage until the marker goes (`delete_markers`). Then the
# journal rows of those delivered late ($6: LATE_DELIVERY_S) stamped at this statement's
# time: a republication after a ClickHouse restore finds such a row by its stamp
# (`restore_backlog`), and a drop carries it forward while the stamp is within the horizon.
_STAMP_LATE = (
    ", unstaged AS (DELETE FROM loom.memory_vector_stage v USING emptied d "
    f"JOIN loom.memory_journal j ON {_POINTED} "
    "WHERE (v.org, v.namespace, v.memory_id, v.version) = "
    "(j.org, j.namespace, j.memory_id, j.version) "
    f"AND NOT EXISTS (SELECT FROM {unconfirmed.TABLE} u WHERE (u.org, u.namespace, u.seq) "
    "= (d.org, d.namespace, d.seq) AND u.tbl = 'memory_embeddings')) "
    "UPDATE loom.memory_journal j SET delivered_at = statement_timestamp() "
    f"FROM emptied d WHERE {_POINTED} "
    "AND d.committed_at < statement_timestamp() - make_interval(secs => $6)"
)


async def _lock_held(conn: Any, keys: tuple[list[Any], ...]) -> None:
    """Lock the deliveries these claims still hold, in seq order: a second completer of
    one (a row and its search document landing apart) waits, then reads what is left."""
    await conn.execute(
        f"SELECT 1 FROM loom.memory_deliveries d, {_HELD_LIST} WHERE {_HELD_MATCH} "
        "ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d",
        *keys,
    )


def _held_keys(
    seqs: Sequence[tuple[str, str, int]], tokens: Sequence[int] | int
) -> tuple[list[Any], ...]:
    held = [tokens] * len(seqs) if isinstance(tokens, int) else list(tokens)
    return [q[0] for q in seqs], [q[1] for q in seqs], [q[2] for q in seqs], held


async def _complete_in(
    conn: Any,
    seqs: Sequence[tuple[str, str, int]],
    done: int,
    tokens: Sequence[int] | int,
    *,
    mark: int = 0,
    models: Sequence[str] = (),
) -> list[tuple[float, bool]]:
    """`complete` in the caller's transaction, the deliveries locked first (a lock the
    transaction already holds is taken again at no cost), each target of `mark` a
    delivery still owed leaving its unconfirmed marker; a search document's names its
    model, one per seq in `models`. Returns, for each revision whose last search target
    this cleared, its projection lag and whether it was redelivered: the caller records
    them once the transaction commits. For a revision whose search document follows its
    answer, that target is its memory row: the document is its step's."""
    keys = _held_keys(seqs, tokens)
    # `_lock_held`'s lock, with what is left of each delivery and the milliseconds since
    # its revision's commit on Postgres's clock.
    locked = await conn.fetch(
        "SELECT d.org, d.namespace, d.seq, d.committed_at, d.targets, d.lease_token, "
        "d.vectors_follow, d.actor, "
        "extract(epoch FROM clock_timestamp() - d.committed_at) * 1000 AS lag_ms "
        f"FROM loom.memory_deliveries d, {_HELD_LIST} "
        f"WHERE {_HELD_MATCH} ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d",
        *keys,
    )
    marked = [r for r in locked if int(r["targets"]) & mark]
    if marked:  # first, so the clear below keeps the staged vectors a marker keeps
        model_of = dict(zip(seqs, models, strict=True)) if models else {}
        named = [model_of.get((r["org"], r["namespace"], r["seq"]), "") for r in marked]
        unnamed = [r for r, m in zip(marked, named, strict=True) if not m]
        if any(int(r["targets"]) & mark & SEARCH_DOC for r in unnamed):
            raise ValueError("a search document's marker names no embedding model")
        await conn.execute(
            _mark_sql(),
            [r["org"] for r in marked],
            [r["namespace"] for r in marked],
            [r["seq"] for r in marked],
            [r["committed_at"] for r in marked],
            [int(r["targets"]) & mark for r in marked],
            named,
            [r["actor"] for r in marked],
        )
    # Deleted when nothing is left, else updated: one dead row per delivery, not two. A
    # delivery cleared takes its staged vectors with it, unless its search document's marker
    # keeps them, and the journal row a completion delivers late gets its `delivered_at`
    # (`_STAMP_LATE`).
    with governance_journal.not_journalled("store.settled"):
        await conn.execute(
            "WITH emptied AS ("
            f"DELETE FROM loom.memory_deliveries d USING {_HELD_LIST} WHERE {_HELD_MATCH} "
            f"AND d.targets & ~$5::smallint = 0 AND {_NO_FORMER_SENDER} "
            f"RETURNING d.org, d.namespace, d.seq, d.committed_at) {_STAMP_LATE}",
            *keys,
            done,
            LATE_DELIVERY_S,
        )
        await conn.execute(
            "WITH settled AS ("
            "UPDATE loom.memory_deliveries d SET targets = d.targets & ~$5::smallint, "
            "lease_until = CASE WHEN d.targets & ~$5::smallint = 0 THEN now() "
            f"ELSE d.lease_until END FROM {_HELD_LIST} WHERE {_HELD_MATCH} "
            # No dead row for a delivery that owed none of them.
            "AND d.targets & $5::smallint <> 0 "
            "RETURNING d.org, d.namespace, d.seq, d.committed_at, d.targets), "
            "emptied AS (SELECT org, namespace, seq, committed_at FROM settled WHERE targets = 0) "
            f"{_STAMP_LATE}",
            *keys,
            done,
            LATE_DELIVERY_S,
        )
    searchable = []
    for r in locked:  # a revision whose last search target this cleared
        timed = int(r["targets"]) & (MEMORY_ROW if r["vectors_follow"] else SEARCHED)
        if timed and not timed & ~done:
            searchable.append((float(r["lag_ms"]), int(r["lease_token"]) > FIRST_TOKEN))
    return searchable


def _record_lags(searchable: Sequence[tuple[float, bool]]) -> None:
    for lag_ms, redelivered in searchable:
        pg_pipeline.record_projection_lag(lag_ms, redelivered=redelivered)


@dataclass(frozen=True)
class Staged:
    """The vectors a writer staged for a version (`loom.memory_vector_stage`)."""

    embedding_model: str
    embedding: list[float]  # empty: the writer's document was a stub
    key_embedding: list[float]
    mark: datetime | None = None  # the document's conflict resolver mark


def bfloat16_floats(raw: bytes) -> list[float]:
    """Little-endian BFloat16 values, as the stage stores them, as floats: each is the
    upper half of a float32."""
    halves = np.frombuffer(raw, dtype="<u2").astype("<u4") << 16
    return list(halves.view("<f4").tolist())


@dataclass(frozen=True)
class Claimed:
    org: str
    namespace: str
    seq: int
    targets: int
    lease_token: int
    attempts: int
    row: dict[str, Any]
    audit: dict[str, Any]
    deadline: float
    # Taken over from a publish that stopped the process: published on its own.
    taken_over: bool = False
    # Seconds from the claim to the last moment the holder it replaced may send (its
    # lease, or its fence when later; negative: passed).
    replaced_lease_s: float = -math.inf
    # A send of it had no outcome, or an attempt was counted: sent apart from the rest.
    suspect: bool = False
    # A suspect that had no outcome again while other inserts landed: sent alone.
    isolate: bool = False
    # Its sends as a suspect that had no outcome while other inserts landed.
    silent_sends: int = 0
    # The vectors its writer staged for its version, when it did.
    staged: Staged | None = None
    # Seconds since its revision's commit, at the claim.
    age_s: float = 0.0
    # Why its stored revision, audit row or staged vectors do not decode: nothing of it is
    # sent.
    undecoded: Exception | None = None


async def claim_due(
    limit: int,
    *,
    refused: Sequence[str],
    scope: tuple[str, str] | None = None,
    seqs: Sequence[int] | None = None,
    alone: int | None = None,
) -> list[Claimed]:
    """Take up to `limit` deliveries to send together whose lease ran out and, on top, up
    to `alone` to send alone (isolated, or taken over from a publish that stopped) among
    the oldest `limit` due; `alone` None takes all of those, up to twice `limit` in all.
    Oldest first, under a new lease token each, skipping locked and parked ones and those
    of the `refused` orgs and of deleted ones (`org_registry.work_refused`); one out of
    attempts is parked here or comes back for its stub, and one whose revision's payload
    was cleared sends its head's row, or is parked here when the revision is no longer
    the head (storage-authority.md, "Delivery"). One whose revision does not decode comes
    back `undecoded`, for its publisher to count. `scope`: only those of one (org,
    namespace), in journal order, and of `seqs` alone when given (`seqs` needs a
    `scope`)."""
    started = time.monotonic()
    args: list[Any] = [
        limit,
        float(settings.pg_publish_lease_seconds),
        settings.pg_delivery_max_attempts,
        list(refused),
    ]
    taken = org_registry.pg_refused_sql("d.org", 4)
    if scope is None:
        # Any delivery still owing a target; one out of attempts is parked here or comes
        # back for its stub (`pg_delivery._last_attempt`).
        where = f"d.lease_until < now() AND NOT d.settled AND {taken}"
        order = "lease_until"
    else:
        # `lease_until < now()` already leaves parked rows out, but only the spelled-out
        # predicate lets the planner read the namespace through memory_deliveries_owed.
        where = (
            f"d.lease_until < now() AND {_OWED_DELIVERY} AND d.org = $5 AND d.namespace = $6 "
            f"AND {taken}"
        )
        order = "seq"
        args += list(scope)
        if seqs is not None:
            args.append(list(seqs))
            where += f" AND d.seq = ANY(${len(args)}::bigint[])"
    args.append(alone)
    # An unsent delivery replaces no sender: its commit sends nothing.
    replaced = (
        f"CASE WHEN lease_token = {UNSENT_TOKEN} THEN '-Infinity'::float8 "
        f"ELSE {pg.LEASE_LEFT_S} END"
    )
    columns = (
        f"org, namespace, seq, committed_at, held, {order} AS claim_order, "
        f"{replaced} AS replaced_lease_s, attempts + held::int >= $3 "
        f"AND (targets & {SEARCHED} <> {SEARCH_DOC} OR (held AND attempts >= $3)) AS parks"
    )
    # The alone ones are looked for only up to the newest of the oldest `limit` due, so a
    # backlog with none of them is not read to its end.
    rows = await pg.fetch(
        f"""
        WITH together AS (
            SELECT {columns} FROM loom.memory_deliveries d
            WHERE {where} AND NOT d.isolate AND NOT d.held
            ORDER BY {order}
            LIMIT $1
            FOR UPDATE SKIP LOCKED
        ), alone AS (
            SELECT {columns} FROM loom.memory_deliveries d
            WHERE {where} AND (d.isolate OR d.held)
              AND d.{order} <= (SELECT max(w.{order}) FROM (
                  SELECT d.{order} FROM loom.memory_deliveries d
                  WHERE {where} ORDER BY d.{order} LIMIT $1) w)
            ORDER BY {order}
            LIMIT ${len(args)}
            FOR UPDATE SKIP LOCKED
        ), due AS (SELECT * FROM together UNION ALL SELECT * FROM alone)
        , claimed AS (
        UPDATE loom.memory_deliveries d
        SET lease_token = d.lease_token + 1,
            attempts = d.attempts + d.held::int,
            held = false,
            -- Parked: the last holder's send may still land within its lease. A delivery
            -- that points at no journal row has nothing to send: parked, with that reason.
            fenced_until = CASE WHEN due.parks OR s.sent IS NULL
                                THEN GREATEST(d.fenced_until, d.lease_until)
                                ELSE d.fenced_until END,
            lease_until = CASE WHEN due.parks OR s.sent IS NULL
                               THEN 'infinity'::timestamptz
                               ELSE now() + make_interval(secs => $2) END,
            last_error = CASE WHEN s.sent IS NULL THEN '{PAYLOAD_CLEARED}'
                              WHEN d.held THEN 'stopped mid-publish' ELSE d.last_error END
        FROM due LEFT JOIN LATERAL ({_SENT}) s ON true
        LEFT JOIN LATERAL ({_STAGED}) st ON true
        WHERE (d.org, d.namespace, d.seq) = (due.org, due.namespace, due.seq)
        RETURNING d.org, d.namespace, d.seq, d.targets, d.lease_token, d.attempts,
                  due.parks OR s.sent IS NULL AS parked, due.held AS taken_over,
                  s.sent AS row, s.content_key, s.audit,
                  due.claim_order, due.replaced_lease_s,
                  d.fenced_until IS NOT NULL OR d.attempts > 0 AS suspect, d.isolate,
                  d.silent_sends, st.agent AS staged_agent, st.user_id AS staged_user_id,
                  st.session_id AS staged_session_id, st.embedding_model, st.embedding,
                  st.key_embedding, st.conflict_checked_at,
                  extract(epoch FROM now() - d.committed_at) AS age_s
        )
        -- An UPDATE returns its rows in no order: the claims come back in the order taken.
        SELECT * FROM claimed ORDER BY claim_order, org, namespace, seq
        """,
        *args,
    )
    for r in rows:
        if r["parked"] and r["row"] is None:
            log.error(
                "pg_delivery: %s/%s seq %s parked: %s",
                r["org"],
                r["namespace"],
                r["seq"],
                PAYLOAD_CLEARED,
            )
        elif r["parked"]:
            log.error(
                "pg_delivery: %s/%s seq %s parked after %s attempts%s",
                r["org"],
                r["namespace"],
                r["seq"],
                r["attempts"],
                ", the last a publish that stopped the worker" if r["taken_over"] else "",
            )
    deadline = lease_deadline(settings.pg_publish_lease_seconds, started)
    return [_claimed(r, deadline) for r in rows if not r["parked"]]


def _claimed(r: Mapping[str, Any], deadline: float) -> Claimed:
    """One claim of `claim_due` from its returned row, `undecoded` when that does not
    decode."""
    row: dict[str, Any] = {}
    audit: dict[str, Any] = {}
    staged, undecoded = None, None
    try:
        # `_SENT`: the journal row's typed columns and payload row in one object.
        row = decode_head({**r["row"], "content_key": r["content_key"]})
        audit = decode_audit(r["audit"])
        staged = _staged(r, row)
    except Exception as e:  # noqa: BLE001 — the other claims are held and must be sent
        undecoded = e
    return Claimed(
        org=r["org"],
        namespace=r["namespace"],
        seq=int(r["seq"]),
        targets=int(r["targets"]),
        lease_token=int(r["lease_token"]),
        attempts=int(r["attempts"]),
        row=row,
        audit=audit,
        deadline=deadline,
        taken_over=bool(r["taken_over"]),
        replaced_lease_s=float(r["replaced_lease_s"]),
        suspect=bool(r["suspect"]),
        isolate=bool(r["isolate"]),
        silent_sends=int(r["silent_sends"]),
        staged=staged,
        age_s=float(r["age_s"]),
        undecoded=undecoded,
    )


# A claimed delivery's staged vectors: the stage row of the version and content of the
# journal row it sends (`_SENT`, aliased `s`).
_STAGED = (
    "SELECT v.agent, v.user_id, v.session_id, v.embedding_model, v.embedding, v.key_embedding, "
    "v.conflict_checked_at "
    "FROM loom.memory_vector_stage v WHERE (v.org, v.namespace, v.memory_id, v.version) = "
    "(due.org, due.namespace, s.memory_id, s.version) AND v.content_sha256 = s.content_sha256"
)


def _staged(r: Mapping[str, Any], row: Mapping[str, Any]) -> Staged | None:
    """The claim's staged vectors, unless it has none or they were staged under another
    identity than its row's; never for a redacted row, whose staged vectors were built
    from the text the redaction removed."""
    if r["embedding"] is None or row.get("redacted_at") is not None:
        return None
    staged_as = (r["staged_agent"], r["staged_user_id"], r["staged_session_id"])
    if staged_as != (row.get("agent"), row.get("user_id"), row.get("session_id")):
        return None
    return Staged(
        str(r["embedding_model"]),
        bfloat16_floats(bytes(r["embedding"])),
        bfloat16_floats(bytes(r["key_embedding"])),
        r["conflict_checked_at"],
    )


@dataclass(frozen=True)
class GapRow:
    """A revision ClickHouse may not hold yet, or may not show on every replica yet: its
    targets, owed or marked; whether it is parked; the row a lane would send for it; the
    vectors its writer staged; its key's head (`row` while the revision is the head, the
    newer head's row otherwise, None when the key has none); and the targets whose clear
    left a marker."""

    seq: int
    targets: int
    parked: bool
    row: dict[str, Any]
    staged: Staged | None
    head: dict[str, Any] | None
    marked: int


@dataclass(frozen=True)
class Gap:
    """What a search's gap read saw (`gap`): each namespace's gap rows, oldest first; the
    namespaces past the cap holding an owed delivery, with the generation to wait for; those
    past the cap whose deliveries are all parked; the newest marker read of each namespace;
    and the namespaces whose markers the rows do not stand for, which a search on
    self-managed replicas confirms."""

    rows: dict[str, list[GapRow]]
    over: dict[str, int]
    parked: list[str]
    markers: dict[str, int] = field(default_factory=dict)
    unread: frozenset[str] = frozenset()


def _gap_leg(which: str) -> str:
    """The deliveries of namespace `g` through its generation owing a target of $3, oldest
    first, at most $4, of one kind (`which`: `_OWED_SEARCHABLE` or `_PARKED_DELIVERY`), so
    the planner reads them through that kind's partial index."""
    return (
        "SELECT d.seq, d.committed_at, d.targets, d.lease_until = 'infinity' AS parked "
        "FROM loom.memory_deliveries d "
        f"WHERE d.org = $1 AND d.namespace = g.scope AND d.seq <= g.generation AND {which} "
        "AND d.targets & $3 <> 0 ORDER BY d.seq LIMIT $4"
    )


# Head `c`'s typed columns and row as one object, for `decode_head`.
_HEAD_OBJECT = (
    "jsonb_build_object("
    + ", ".join(f"'{col}', c.{col}" for col in (*TYPED_HEAD_FIELDS, "row"))
    + ")"
)
# Each namespace's gap: the owed deliveries (memory_deliveries_owed) but those owing only a
# search document whose vectors follow their answer, and the parked ones
# (memory_deliveries_parked), merged by seq. `owing`, the barrier's test of the namespace:
# whether the owed leg found a row, read before the merge's bound cuts it. On a replicated
# ClickHouse its markers follow (`_GAP_MARKERS`), each with its id in `marker`. The journal
# is left to `_GAP_SENT`: a statement on it plans and locks every partition, so it would
# cost every search, most of which find no gap.
_SEARCH_GAP = f"""
SELECT n.namespace, g.generation, due.seq, due.committed_at, due.targets, due.parked,
    due.owing, NULL::bigint AS marker
FROM unnest($2::text[]) AS n(namespace)
LEFT JOIN loom.scope_generations g ON g.org = $1 AND g.scope = n.namespace
LEFT JOIN LATERAL (
    SELECT u.seq, u.committed_at, u.targets, u.parked, bool_or(NOT u.parked) OVER () AS owing
    FROM (({_gap_leg(_OWED_SEARCHABLE)}) UNION ALL ({_gap_leg(_PARKED_DELIVERY)})) u
    ORDER BY u.seq LIMIT $4
) due ON true
{{markers}}ORDER BY namespace, seq
"""
# Each namespace's newest unconfirmed markers, at most $5, one backward probe of the primary
# key each, as the barrier reads them: the target each marks, and the seq and commit time of
# the revision it names, which name its journal row (none for a direct write's).
_GAP_MARKERS = f"""UNION ALL
SELECT n.namespace, NULL, m.seq, m.committed_at,
    CASE m.tbl WHEN 'memory' THEN {MEMORY_ROW} WHEN 'memory_embeddings' THEN {SEARCH_DOC}
    ELSE 0 END, false, NULL, m.id
FROM (SELECT DISTINCT unnest($2::text[])) AS n(namespace)
CROSS JOIN LATERAL (
    SELECT u.id, u.seq, u.committed_at, u.tbl FROM {unconfirmed.TABLE} u
    WHERE u.org = $1 AND u.namespace = n.namespace ORDER BY u.id DESC LIMIT $5
) m
"""


def _read_gap_leg(which: str, in_read: str, *, ordered: bool) -> str:
    """`_gap_leg` for a read scope (`gap`'s `read`): the first `UNPUBLISHED_MAX` + 1
    deliveries of the kind through its partial index, whoever's, by seq when `ordered`, else
    in the index's own order, as `unpublished` reads the parked ones, each one probe of the
    journal row it points at. Those `in_read` (SQL on `j`) holds of, or whose journal row is
    not found, are kept, by seq, at most $4, beside the row past `UNPUBLISHED_MAX`
    (`past`), which says the namespace holds more of the kind than the read takes. A cap
    ($4) above `UNPUBLISHED_MAX` reads no further, so past that many deliveries of a kind,
    the caller's own included, the namespace is waited for (`pg_validation.admit_readable`)
    and never overlaid."""
    order = "ORDER BY d.seq" if ordered else ""
    return (
        "SELECT d.seq, d.committed_at, d.targets, d.parked, d.past FROM ("
        "SELECT d.org, d.namespace, d.seq, d.committed_at, d.targets, "
        "d.lease_until = 'infinity' AS parked, "
        f"row_number() OVER ({order}) > {UNPUBLISHED_MAX} AS past "
        "FROM loom.memory_deliveries d "
        f"WHERE d.org = $1 AND d.namespace = g.scope AND d.seq <= g.generation AND {which} "
        f"AND d.targets & $3 <> 0 {order} LIMIT {UNPUBLISHED_MAX + 1}) d "
        f"{_journal_probe(_POINTED)} "
        f"WHERE d.past OR j.seq IS NULL OR ({in_read}) ORDER BY d.seq LIMIT $4"
    )


def _read_gap_sql(in_read: str, *, markers: bool) -> str:
    """`_SEARCH_GAP` for a read scope (`gap`'s `read`), each delivery and marker of a
    revision judged by the journal row it points at (`in_read`, SQL on `j`): the caller's
    owed and parked deliveries (`_read_gap_leg`), but one parked with PAYLOAD_CLEARED, which
    names no row and never sends; with `markers`, each namespace's newest markers of the
    caller's revisions, and a direct write's, which names no revision, read as the owed
    deliveries are, the newest `UNPUBLISHED_MAX` + 1 by id, the row past that bound kept
    too. Every row says whether it is that row (`past`)."""
    parked = f"{_PARKED_DELIVERY} AND d.last_error <> '{PAYLOAD_CLEARED}'"
    legs = (
        f"({_read_gap_leg(_OWED_SEARCHABLE, in_read, ordered=True)}) UNION ALL "
        f"({_read_gap_leg(parked, in_read, ordered=False)})"
    )
    marker_leg = (
        "UNION ALL SELECT n.namespace, NULL, m.seq, m.committed_at, "
        f"CASE m.tbl WHEN 'memory' THEN {MEMORY_ROW} WHEN 'memory_embeddings' THEN {SEARCH_DOC} "
        "ELSE 0 END, false, NULL, m.id, m.past "
        "FROM (SELECT DISTINCT unnest($2::text[])) AS n(namespace) CROSS JOIN LATERAL ("
        "SELECT u.id, u.seq, u.committed_at, u.tbl, u.past FROM ("
        "SELECT u.org, u.namespace, u.id, u.seq, u.committed_at, u.tbl, "
        f"row_number() OVER (ORDER BY u.id DESC) > {UNPUBLISHED_MAX} AS past "
        f"FROM {unconfirmed.TABLE} u WHERE u.org = $1 AND u.namespace = n.namespace "
        f"ORDER BY u.id DESC LIMIT {UNPUBLISHED_MAX + 1}) u "
        + _journal_probe(
            "(j.org, j.namespace, j.seq, j.committed_at) = "
            "(u.org, u.namespace, u.seq, u.committed_at)"
        )
        + f" WHERE u.past OR j.seq IS NULL OR ({in_read}) ORDER BY u.id DESC LIMIT $5) m "
    )
    return (
        "SELECT n.namespace, g.generation, due.seq, due.committed_at, due.targets, "
        "due.parked, due.owing, NULL::bigint AS marker, due.past "
        "FROM unnest($2::text[]) AS n(namespace) "
        "LEFT JOIN loom.scope_generations g ON g.org = $1 AND g.scope = n.namespace "
        "LEFT JOIN LATERAL (SELECT u.seq, u.committed_at, u.targets, u.parked, u.past, "
        f"bool_or(NOT u.parked) OVER () AS owing FROM ({legs}) u "
        "ORDER BY u.seq LIMIT $4) due ON true "
        f"{marker_leg if markers else ''}ORDER BY namespace, seq"
    )


# The gap's revisions ($2..$4: namespace, seq, committed_at), each with where its delivery
# points now, the journal row a lane would send for it and its staged vectors, read as a
# claim reads them (`_SENT`, `_STAGED`), its key's head (one probe of the primary key),
# whole and with its own content key only when it is another revision, and, on a replicated
# ClickHouse, its search document's standing marker (`_DOC_MARKER`). Planned with the values
# bound, the commit times prune the journal to their partitions.
_GAP_SENT = f"""
SELECT due.namespace, due.seq, d.committed_at, s.sent AS row, s.content_key,
    h.seq AS head_seq,
    CASE WHEN h.seq <> due.seq THEN h.head END AS head,
    CASE WHEN h.seq <> due.seq THEN h.content_key END AS head_content_key,
    st.agent AS staged_agent, st.user_id AS staged_user_id, st.session_id AS staged_session_id,
    st.embedding_model, st.embedding, st.key_embedding, st.conflict_checked_at,
    {{doc_marker}} AS doc_marker
FROM (
    SELECT $1::text AS org, k.namespace, k.seq, k.committed_at
    FROM unnest($2::text[], $3::bigint[], $4::timestamptz[]) AS k(namespace, seq, committed_at)
) due
LEFT JOIN loom.memory_deliveries d
    ON (d.org, d.namespace, d.seq) = (due.org, due.namespace, due.seq)
LEFT JOIN LATERAL ({_SENT} AND j.committed_at = ANY($4::timestamptz[])) s ON true
LEFT JOIN LATERAL (
    SELECT c.seq, {_HEAD_OBJECT} AS head, {key_sql("c")} AS content_key
    FROM loom.memory_current c
    WHERE c.org = $1 AND c.namespace = due.namespace AND c.agent = s.sent->>'agent'
    AND c.user_id = s.sent->>'user_id' AND c.session_id = s.sent->>'session_id'
    AND c.memory_key = s.sent->>'memory_key'
) h ON true
LEFT JOIN LATERAL ({_STAGED}) st ON true
ORDER BY due.namespace, due.seq
"""
# The id of a standing search-document marker of the revision, one probe of
# memory_unconfirmed_documents: a clear between the gap's two statements may have left one.
# Any of them bounds a confirm that covers the revision's row.
_DOC_MARKER = (
    f"(SELECT u.id FROM {unconfirmed.TABLE} u WHERE (u.org, u.namespace, u.seq) = "
    "(due.org, due.namespace, due.seq) AND u.tbl = 'memory_embeddings' LIMIT 1)"
)


async def gap(
    org: str,
    namespaces: Sequence[str],
    cap: int,
    listing: unconfirmed.Listing | None = None,
    read: ReadFilters = WHOLE_NAMESPACE,
) -> Gap:
    """The gap of each of `namespaces`: every revision committed so far that still owes
    ClickHouse its memory row or search document, parked ones included, with what a lane
    would send for it and its key's head; one that points at no journal row
    (`PAYLOAD_CLEARED`), or an owed one that owes only a document whose vectors follow its
    answer, which the overlay could not score (`_VECTORS_FOLLOW`), is left out; a parked one
    is read, for a search to report (`writes_parked`). A namespace with more than `cap`
    deliveries is in `over` while one is owed and not parked (the barrier's test), else in
    `parked`. With `listing` (a replicated ClickHouse), also each namespace's newest
    markers, and on self-managed replicas the revisions they name, overlaid when they fit
    the cap with the deliveries. storage-authority.md, "Search".

    One statement reads the deliveries and the markers, in one snapshot; a second reads the
    journal, only for a namespace with a gap within the cap (`_gap_journal`).

    Under a narrowed read scope (`read`), every one of those is the caller's alone: the
    revisions whose journal row lies inside it, as `unpublished` judges one, or is not
    found, and a direct write's marker, which names no revision. The first statement is
    then a probe, and for the namespaces where it found a delivery or a marker a second
    reads them again, each judged by the journal row it points at (`_read_gap`), before
    the journal statement, whose rows outside the scope are dropped too. So below
    `UNPUBLISHED_MAX` deliveries of a kind and markers in a namespace, whoever's, neither
    the cap, `over`, `parked`, the markers nor the rows follow a revision outside it; past
    that bound the namespace is in `over` or `parked`, where a search waits for the
    revisions its caller reads (`pg_validation.admit_readable`), or its markers are
    confirmed up to the newest the first statement read, whoever's."""
    held = [n for n in namespaces if not pg.unstorable(n)]
    if pg.unstorable(org) or not held:
        return Gap({}, {}, [])  # Postgres holds no such scope, so none of it is owed
    args: list[Any] = [org, held, SEARCHED, cap + 1]
    marker_leg = ""
    self_managed = listing is not None and not listing.shared
    # On SharedMergeTree a marker only makes the read sequential, so its newest is read;
    # elsewhere those of up to `cap` revisions, each of which leaves at most two.
    markers_read = 2 * cap + 1 if self_managed else 1
    if listing is not None:
        marker_leg = _GAP_MARKERS
        args.append(markers_read)
    records = probed = await pg.fetch(_SEARCH_GAP.format(markers=marker_leg), *args)
    if read.narrowed:
        records = await _read_gap(records, args, read, markers=listing is not None)
    deliveries_of: dict[str, list[Mapping[str, Any]]] = {}
    markers_of: dict[str, list[Mapping[str, Any]]] = {}
    for r in records:
        if r["marker"] is not None:
            markers_of.setdefault(r["namespace"], []).append(r)
        elif r["seq"] is not None:
            deliveries_of.setdefault(r["namespace"], []).append(r)
    within: list[dict[str, Any]] = []
    over: dict[str, int] = {}
    parked: list[str] = []
    unread: set[str] = set()
    for namespace in dict.fromkeys(r["namespace"] for r in records):
        deliveries = deliveries_of.get(namespace, [])
        markers = markers_of.get(namespace, [])
        unsettled = {int(d["seq"]): {**d, "marked": 0} for d in deliveries}
        # Its marked revisions join its deliveries when every marker was read, each names a
        # revision, and together they fit the cap; else its markers are confirmed. Under a
        # read scope, a row past the bound (`_read_gap`) says more were not read.
        overlaid = (
            self_managed
            and len(markers) < markers_read
            and all(m["seq"] is not None and not m.get("past") for m in markers)
            and len(unsettled.keys() | {int(m["seq"]) for m in markers}) <= cap
        )
        if overlaid:
            for m in markers:
                g = unsettled.setdefault(int(m["seq"]), {**m, "targets": 0, "marked": 0})
                g["targets"] |= int(m["targets"])
                g["marked"] |= int(m["targets"])
        elif markers:
            unread.add(namespace)
        if len(unsettled) <= cap and not any(d.get("past") for d in deliveries):
            within += sorted(unsettled.values(), key=lambda d: int(d["seq"]))
        elif deliveries[0]["owing"]:
            over[namespace] = int(deliveries[0]["generation"])
        else:
            parked.append(namespace)
    newest = {n: max(int(m["marker"]) for m in found) for n, found in markers_of.items()}
    # Markers read past the bound (`_read_gap`) are confirmed up to the newest the probe
    # read, whoever's: up to the newest kept, the confirm could leave as many as the wait
    # over the caller's revisions reads (`unpublished`), and one marker more would hold it.
    past = {n for n, found in markers_of.items() if any(m.get("past") for m in found)}
    for r in probed:
        if r["namespace"] in past and r["marker"] is not None:
            newest[r["namespace"]] = max(newest[r["namespace"]], int(r["marker"]))
    if not within:
        return Gap({}, over, parked, newest, frozenset(unread))
    rows, doc_markers, missing = await _gap_journal(org, within, probe=listing is not None)
    for namespace, marker in doc_markers.items():
        newest[namespace] = max(newest.get(namespace, 0), marker)
    if read.narrowed:
        # A revision `_read_gap` kept because it found no journal row, which the journal
        # statement then found, is judged by that row.
        rows = {
            namespace: kept
            for namespace, found in rows.items()
            if (
                kept := [
                    g
                    for g in found
                    if row_in_read_scope(read, g.row.get("user_id"), g.row.get("session_id"))
                ]
            )
        }
    return Gap(rows, over, parked, newest, frozenset(unread | missing))


async def _read_gap(
    records: Sequence[Mapping[str, Any]],
    args: Sequence[Any],
    read: ReadFilters,
    *,
    markers: bool,
) -> list[Mapping[str, Any]]:
    """The rows of `gap`'s first statement (`records`, sent with `args`) under the narrowed
    read scope `read`: for the namespaces where that statement found a delivery or a
    marker, one statement reads them again as the caller's alone (`_read_gap_sql`), each
    judged by the journal row it points at, whose every partition it plans; the rest have
    none. Each kind of row is read no further than `UNPUBLISHED_MAX` + 1 rows a namespace,
    whoever's, each one probe of the journal's primary key."""
    found = sorted(
        {r["namespace"] for r in records if r["seq"] is not None or r["marker"] is not None}
    )
    if not found:
        return list(records)
    again: list[Any] = [args[0], found, *args[2:]]
    in_read = _in_read(read, label_scope.binder(again))
    return list(await pg.fetch(_read_gap_sql(in_read, markers=markers), *again))


async def _gap_journal(
    org: str, due: Sequence[Mapping[str, Any]], *, probe: bool
) -> tuple[dict[str, list[GapRow]], dict[str, int], set[str]]:
    """The gap rows of the revisions `due`, each namespace's oldest first; with `probe` (a
    replicated ClickHouse), the newest search-document marker it found on them in each
    namespace; and the namespaces of a marked revision whose journal row was not found.

    It reads a later snapshot than `gap`'s first statement, which costs the search nothing
    it must serve. A journal row changes only by a redaction and leaves only by an erasure
    or the drop of its partition, and validation judges every hit by a head read later
    still. A delivery cleared in between with no marker took its staged vectors with it, and
    every replica shows the row ClickHouse serves. One whose clear left a marker is marked
    here, so the search confirms it when its stage is gone. One the drop carried forward in
    between points at a copy of its row in the current hour, which no drop reaches, and is
    read once more there. A marked revision has no delivery to point at a copy: one whose
    marker outlived the journal's horizon is not found at its commit time."""
    rows: dict[str, list[GapRow]] = {}
    doc_marker_ids: dict[str, int] = {}
    found: set[tuple[str, int]] = set()
    marked = {(d["namespace"], d["seq"]) for d in due if d["marked"]}
    sql = _GAP_SENT.format(doc_marker=_DOC_MARKER if probe else "NULL::bigint")
    for _ in range(2):  # the second pass only for deliveries carried forward
        records = await pg.fetch(
            sql,
            org,
            [d["namespace"] for d in due],
            [d["seq"] for d in due],
            [d["committed_at"] for d in due],
        )
        by_seq = {(d["namespace"], d["seq"]): d for d in due}
        moved: list[dict[str, Any]] = []
        for r in records:
            namespace, seq = r["namespace"], r["seq"]
            d = by_seq[namespace, seq]
            marked_targets = int(d["marked"])
            if r["doc_marker"] is not None:
                doc_marker = int(r["doc_marker"])
                doc_marker_ids[namespace] = max(doc_marker_ids.get(namespace, 0), doc_marker)
                marked.add((namespace, seq))
                marked_targets |= SEARCH_DOC
            if r["row"] is not None:
                rows.setdefault(namespace, []).append(_gap_row(d, r, marked_targets))
                found.add((namespace, seq))
            elif r["committed_at"] not in (None, d["committed_at"]):
                moved.append({**d, "committed_at": r["committed_at"]})
        if not moved:
            break
        due = moved
    for unsettled in rows.values():
        unsettled.sort(key=lambda g: g.seq)
    return rows, doc_marker_ids, {namespace for namespace, _ in marked - found}


def _gap_row(due: Mapping[str, Any], sent: Mapping[str, Any], marked: int) -> GapRow:
    """A gap row of revision `due`, from what `_GAP_SENT` read for it; `marked` holds the
    targets whose clear left a marker."""
    row = decode_head({**sent["row"], "content_key": sent["content_key"]})
    head = row if sent["head_seq"] is not None else None
    if sent["head"] is not None:
        head = decode_head({**sent["head"], "content_key": sent["head_content_key"]})
    staged = _staged(sent, row)
    return GapRow(
        int(due["seq"]), int(due["targets"]), bool(due["parked"]), row, staged, head, marked
    )


async def defer_audits(claims: Sequence[Claimed], bound_s: float) -> None:
    """Move these claims' audit rows to the outbox, each due `bound_s` past the lease its
    claim replaced (until then the replaced holder's own insert of it may still land, which
    the outbox's read then finds), and clear their AUDIT_ROW, in one transaction."""
    seqs = [(c.org, c.namespace, c.seq) for c in claims]
    keys = _held_keys(seqs, [c.lease_token for c in claims])
    async with pg.transaction() as conn:
        # Locked before they are read, so a fence (a new token) cannot fall between the
        # move and the clear: only a delivery the claim still holds moves.
        await _lock_held(conn, keys)
        await conn.execute(
            "INSERT INTO loom.audit_outbox (org, namespace, row_hash, audit, due_at) "
            "SELECT j.org, j.namespace, j.payload->'audit'->>'row_hash', j.payload->'audit', "
            "  now() + make_interval(secs => greatest(k.wait, 0)) "
            "FROM unnest($1::text[], $2::text[], $3::bigint[], $4::bigint[], $5::float8[]) "
            "  AS k(org, namespace, seq, token, wait) "
            f"JOIN loom.memory_deliveries d ON {_HELD_MATCH} "
            f"JOIN loom.memory_journal j ON {_POINTED} "
            "ON CONFLICT DO NOTHING",
            *keys,
            [c.replaced_lease_s + bound_s for c in claims],
        )
        await _complete_in(conn, seqs, AUDIT_ROW, [c.lease_token for c in claims])


# The deliveries ($1..$4: org, namespace, seq, lease token) a claimer still holds under
# their tokens, locked by seq as a commit, a redaction and an erasure lock them.
_MINE = (
    "WITH mine AS ("
    "  SELECT d.org, d.namespace, d.seq, d.targets FROM loom.memory_deliveries d "
    "  JOIN unnest($1::text[], $2::text[], $3::bigint[], $4::bigint[]) "
    "    AS k(org, namespace, seq, token) "
    "    ON (d.org, d.namespace, d.seq, d.lease_token) = (k.org, k.namespace, k.seq, k.token) "
    "  WHERE {where} "
    "  ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d) "
)


async def release(claims: Sequence[Claimed]) -> None:
    """Forget that these claims' publishes started (a pass that stopped, or one cut
    short): taken over again, they count no attempt. Their leases run out as they are,
    since an insert may still be in flight. A settled or taken-over one is left alone."""
    if not claims:
        return
    await pg.execute(
        _MINE.format(where="d.held AND NOT d.settled")
        + "UPDATE loom.memory_deliveries d SET held = false "
        "FROM mine WHERE (d.org, d.namespace, d.seq) = (mine.org, mine.namespace, mine.seq)",
        [c.org for c in claims],
        [c.namespace for c in claims],
        [c.seq for c in claims],
        [c.lease_token for c in claims],
    )


# The `last_error` of an attempt counted on a send of the row alone that had no outcome
# while other inserts landed (`release_unanswered`).
UNANSWERED_ALONE = "no answer to a send of this row alone while other inserts landed"


async def hold_back(claims: Sequence[Claimed], *, started: bool = False) -> None:
    """Hand back claims a pass has no send out for, due again in 0.2 s, uncounted: ones
    with no insert still out, or with `started` ones whose publish started and is still
    `held`, as a refused send's claims waiting for their split, with no outcome recorded. A
    settled or taken-over one is left alone, and with `started` one no longer held: its
    outcome recorded, or handed back after a silent send (`release_unanswered`).

    One not `started` has no insert of this claim out, unless a send of it was refused
    before (`renew`). When no holder before it can have one either, the next claim replaces
    no sender (`quiet_token`): its completion deletes the delivery, so an erasure after it
    has nobody to wait out. An erasure before it still waits, by the delivery's lease."""
    if not claims:
        return
    where = "d.held AND NOT d.settled" if started else "NOT d.settled"
    quiet = (
        ""
        if started
        else f"quiet_token = CASE WHEN {_NO_FORMER_SENDER} THEN d.lease_token "
        "ELSE d.quiet_token END, "
    )
    await pg.execute(
        _MINE.format(where=where) + "UPDATE loom.memory_deliveries d SET held = false, "
        f"{quiet}lease_until = now() + make_interval(secs => 0.2) "
        "FROM mine WHERE (d.org, d.namespace, d.seq) = (mine.org, mine.namespace, mine.seq)",
        [c.org for c in claims],
        [c.namespace for c in claims],
        [c.seq for c in claims],
        [c.lease_token for c in claims],
    )


async def release_unanswered(
    claims: Sequence[Claimed],
    *,
    isolate: Sequence[bool],
    silent: Sequence[bool],
    counted: Sequence[bool],
) -> None:
    """Hand these claims back after a send with no outcome. Each may still land until its
    claim's lease ends, which becomes its fence (`fenced_until`, what an erasure, a
    redaction and the next claim's audit deferral wait out), and is due again a quarter
    of its age later, 0.2 s to 5 s, or in 0.2 s when its attempt is `counted`. `isolate`:
    sent alone from now on; `silent`: one more of its `silent_sends`. A settled or
    taken-over one is left alone."""
    if not claims:
        return
    await pg.execute(
        "WITH mine AS ("
        "  SELECT d.org, d.namespace, d.seq, k.isolate, k.silent, k.counted, "
        "    extract(epoch FROM now() - d.committed_at) AS age "
        "  FROM loom.memory_deliveries d "
        "  JOIN unnest($1::text[], $2::text[], $3::bigint[], $4::bigint[], $5::bool[], "
        "    $6::bool[], $7::bool[]) AS k(org, namespace, seq, token, isolate, silent, counted) "
        "    ON (d.org, d.namespace, d.seq, d.lease_token) = (k.org, k.namespace, k.seq, k.token) "
        "  WHERE NOT d.settled "
        "  ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d) "
        "UPDATE loom.memory_deliveries d SET held = false, "
        "fenced_until = GREATEST(d.fenced_until, d.lease_until), "
        "lease_until = now() + make_interval(secs => CASE WHEN mine.counted "
        "  THEN 0.2 ELSE LEAST(5, GREATEST(0.2, 0.25 * mine.age)) END), "
        "isolate = d.isolate OR mine.isolate, silent_sends = d.silent_sends + mine.silent::int, "
        "attempts = d.attempts + mine.counted::int, "
        "last_error = CASE WHEN mine.counted THEN $8 ELSE d.last_error END "
        "FROM mine WHERE (d.org, d.namespace, d.seq) = (mine.org, mine.namespace, mine.seq)",
        [c.org for c in claims],
        [c.namespace for c in claims],
        [c.seq for c in claims],
        [c.lease_token for c in claims],
        list(isolate),
        list(silent),
        list(counted),
        UNANSWERED_ALONE,
    )


async def renew(claims: Sequence[Claimed]) -> list[Claimed]:
    """These claims with a full lease again, under their own tokens, just before their
    publish, and with what they still owe: the ones still owing a target (another holder
    may have taken one over, an erasure deleted it, or a redaction fenced it). Marks their
    publishes started (`held`) until an outcome is recorded or they are released. Locked
    by seq, as a commit, a redaction and an erasure lock them.

    One still `held` was sent under this claim and refused. The client may have sent that
    insert twice, and the refusal says nothing of the first, so the delivery stays settled
    once complete, for an erasure to wait out (`quiet_token` -1)."""
    if not claims:
        return []
    started = time.monotonic()
    rows = await pg.fetch(
        _MINE.format(where="NOT d.settled") + "UPDATE loom.memory_deliveries d "
        "SET lease_until = now() + make_interval(secs => $5), held = true, "
        "quiet_token = CASE WHEN d.held THEN -1 ELSE d.quiet_token END "
        "FROM mine WHERE (d.org, d.namespace, d.seq) = (mine.org, mine.namespace, mine.seq) "
        "RETURNING d.org, d.namespace, d.seq, d.targets",
        [c.org for c in claims],
        [c.namespace for c in claims],
        [c.seq for c in claims],
        [c.lease_token for c in claims],
        float(settings.pg_publish_lease_seconds),
    )
    owed = {(r["org"], r["namespace"], int(r["seq"])): int(r["targets"]) for r in rows}
    deadline = lease_deadline(settings.pg_publish_lease_seconds, started)
    return [
        replace(c, targets=owed[c.org, c.namespace, c.seq], deadline=deadline)
        for c in claims
        if (c.org, c.namespace, c.seq) in owed
    ]


async def backlog(cap: int) -> pg_pipeline.Backlog:
    """The memory deliveries owed, for the pipeline gauges: those owing a searched target (a
    memory row or a search document, not parked), counted up to `cap`; the parked ones; the
    age of the oldest of the first; and the owed ones sent alone (isolated), up to `cap`.
    One that owes only its search document is aged from `STAGE_MISS_AFTER_S` after its
    commit, when the lanes stop waiting for its vectors: a write that embeds after its
    answer owes it until then (`set_after_answer`)."""
    row = await pg.fetchrow(
        "SELECT (SELECT count(*) FROM (SELECT 1 FROM loom.memory_deliveries "
        f"  WHERE NOT settled AND lease_until < 'infinity' AND targets & {SEARCHED} <> 0 "
        "  LIMIT $1) p) AS pending, "
        "(SELECT count(*) FROM (SELECT 1 FROM loom.memory_deliveries "
        "  WHERE lease_until = 'infinity' AND NOT settled LIMIT $1) k) AS parked, "
        "(SELECT count(*) FROM (SELECT 1 FROM loom.memory_deliveries "
        "  WHERE NOT settled AND lease_until < 'infinity' AND isolate LIMIT $1) i) AS isolated, "
        "(SELECT max(greatest(0, extract(epoch FROM clock_timestamp() - due))) "
        "  FROM (SELECT committed_at + make_interval(secs => "
        f"    CASE WHEN targets & {SEARCHED} = {SEARCH_DOC} THEN $2::float8 ELSE 0 END) AS due "
        "    FROM loom.memory_deliveries "
        f"    WHERE NOT settled AND lease_until < 'infinity' AND targets & {SEARCHED} <> 0 "
        "    ORDER BY lease_until LIMIT $1) d) AS oldest",
        cap + 1,  # one past the cap says the count stopped
        STAGE_MISS_AFTER_S,
    )
    return replace(pg_pipeline.backlog_from(row, cap), isolated=min(int(row["isolated"]), cap))


async def outbox_backlog(cap: int) -> pg_pipeline.Backlog:
    """The audit outbox's rows, for the pipeline gauges: due or waiting (up to `cap`),
    parked, and how long the oldest one past due has been."""
    row = await pg.fetchrow(
        "SELECT (SELECT count(*) FROM (SELECT 1 FROM loom.audit_outbox "
        "  WHERE due_at < 'infinity' LIMIT $1) p) AS pending, "
        "(SELECT count(*) FROM (SELECT 1 FROM loom.audit_outbox "
        "  WHERE due_at = 'infinity' LIMIT $1) k) AS parked, "
        "(SELECT extract(epoch FROM clock_timestamp() - min(due_at)) FROM loom.audit_outbox "
        "  WHERE due_at <= now()) AS oldest",
        cap + 1,  # one past the cap says the count stopped
    )
    return pg_pipeline.backlog_from(row, cap)


async def parked_count() -> int:
    """Parked deliveries, every one with an endless lease: those past
    LOOM_PG_DELIVERY_MAX_ATTEMPTS (revisions ClickHouse keeps refusing, revisions that do
    not decode, or, owing only DECISION_RECORD or OLD_VECTORS, a retirement), and those
    parked at their claim with PAYLOAD_CLEARED; left out of claims and watermarks; an
    operator reads `last_error`."""
    return int(
        await pg.fetchval(
            # Parked is an endless lease (`claim_due`, `record_failure`) on a delivery still
            # owing a target, on the claims' index.
            "SELECT count(*) FROM loom.memory_deliveries "
            "WHERE lease_until = 'infinity' AND NOT settled"
        )
    )


# A settled delivery whose lease and fence (`fenced_until`) are both older than the insert
# bound ($1): no publisher it replaced can still land a row. From the cursor ($2) on.
_SETTLED = (
    "lease_until < now() - make_interval(secs => $1) AND settled "
    "AND (fenced_until IS NULL OR fenced_until < now() - make_interval(secs => $1)) "
    "AND lease_until >= coalesce($2::timestamptz, '-infinity') "
    f"AND {org_registry.pg_unfenced_sql('memory_deliveries.org')}"
)


async def sweep_settled(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` settled deliveries (`complete`) past the insert bound, oldest
    lease first from `after` (the retention worker's cursor). Returns how many, and the
    latest lease deleted. Leader-only: fenced by the workers election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.memory_deliveries WHERE ctid IN ("
        f"  SELECT ctid FROM loom.memory_deliveries WHERE {_SETTLED} "
        f"  AND {election_fence.fence(4, 5)} "
        "  ORDER BY lease_until LIMIT $3 FOR UPDATE SKIP LOCKED) RETURNING lease_until) "
        "SELECT count(*), max(lease_until) FROM gone",
        pg.insert_bound_s(),
        after,
        limit,
        *election_fence.fence_args(),
    )
    return int(row[0]), row[1]


async def settled_age(after: datetime | None = None) -> float:
    """Seconds since the first delivery `sweep_settled` would delete from `after` became
    deletable (its lease and fence past the insert bound); 0 for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - greatest(lease_until, "
        "  coalesce(fenced_until, lease_until)) - make_interval(secs => $1)) "
        f"FROM loom.memory_deliveries WHERE {_SETTLED} ORDER BY lease_until LIMIT 1",
        pg.insert_bound_s(),
        after,
    )
    return float(age or 0)


# The sweep (`sweep_staged`) deletes a stage row staged at least this many seconds ago, owed
# by no delivery and kept by no marker; a completion deletes the stage rows of the
# deliveries it clears at once, and a marker's deletion those it kept.
# not a setting: only bounds what a clear that did not delete them leaves behind
STAGE_GRACE_S = 10.0
# Stage rows `v` staged past the grace ($1) from the cursor ($2) whose version no delivery
# still owes and whose search document's marker no longer stands: a probe of the journal by
# id, then of the revision's deliveries and of its document markers by seq
# (memory_unconfirmed_documents), which a replica that stays down piles up.
_STAGE_LEFT = (
    "v.staged_at < now() - make_interval(secs => $1) "
    "AND v.staged_at >= coalesce($2::timestamptz, '-infinity') "
    "AND NOT EXISTS (SELECT FROM loom.memory_journal j JOIN loom.memory_deliveries d "
    f"  ON {_POINTED} WHERE (j.org, j.memory_id, j.namespace, j.version) = "
    "  (v.org, v.memory_id, v.namespace, v.version) AND NOT d.settled) "
    "AND NOT EXISTS (SELECT FROM loom.memory_journal j "
    f"  JOIN {unconfirmed.TABLE} u ON (u.org, u.namespace, u.seq) = (j.org, j.namespace, j.seq) "
    "  WHERE (j.org, j.memory_id, j.namespace, j.version) = "
    "  (v.org, v.memory_id, v.namespace, v.version) AND u.tbl = 'memory_embeddings')"
)


async def sweep_staged(limit: int, after: datetime | None = None) -> tuple[int, datetime | None]:
    """Delete up to `limit` staged vectors no delivery owes any more, staged at least
    `STAGE_GRACE_S` ago, oldest first from `after` (the retention worker's cursor).
    Returns how many, and the latest `staged_at` deleted. Leader-only: fenced by the
    workers election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.memory_vector_stage WHERE ctid IN ("
        f"  SELECT v.ctid FROM loom.memory_vector_stage v WHERE {_STAGE_LEFT} "
        f"  AND {election_fence.fence(4, 5)} "
        "  ORDER BY v.staged_at LIMIT $3 FOR UPDATE SKIP LOCKED) RETURNING staged_at) "
        "SELECT count(*), max(staged_at) FROM gone",
        STAGE_GRACE_S,
        after,
        limit,
        *election_fence.fence_args(),
    )
    return int(row[0]), row[1]


async def staged_age(after: datetime | None = None) -> float:
    """Seconds since the first stage row `sweep_staged` would delete from `after` became
    deletable (past the grace); 0 for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - v.staged_at - make_interval(secs => $1)) "
        f"FROM loom.memory_vector_stage v WHERE {_STAGE_LEFT} ORDER BY v.staged_at LIMIT 1",
        STAGE_GRACE_S,
        after,
    )
    return float(age or 0)


async def delete_markers(stored: Sequence[unconfirmed.Stored]) -> None:
    """Delete these unconfirmed markers and, in the same statement, the staged vectors a
    search document's marker kept for its revision (`_STAMP_LATE`), found through the
    journal row the marker names. One whose journal row moved or left keeps them for the
    sweep, which `_STAGE_LEFT` lets take them once no marker stands."""
    if stored:
        with governance_journal.not_journalled("store.settled"):
            await pg.execute(
                f"WITH gone AS (DELETE FROM {unconfirmed.TABLE} u USING unnest($1::text[], "
                "$2::text[], $3::bigint[]) AS k(org, namespace, id) "
                "WHERE (u.org, u.namespace, u.id) = (k.org, k.namespace, k.id) "
                "RETURNING u.org, u.namespace, u.seq, u.committed_at, u.tbl) "
                "DELETE FROM loom.memory_vector_stage v USING gone m JOIN loom.memory_journal j "
                "ON (j.org, j.namespace, j.seq, j.committed_at) = "
                "(m.org, m.namespace, m.seq, m.committed_at) "
                "WHERE m.tbl = 'memory_embeddings' "
                "AND (v.org, v.namespace, v.memory_id, v.version) "
                "= (j.org, j.namespace, j.memory_id, j.version)",
                [s.marker.org for s in stored],
                [s.marker.namespace for s in stored],
                [s.id for s in stored],
            )


async def parked_audits_count() -> int:
    """Outbox audit rows parked past LOOM_PG_DELIVERY_MAX_ATTEMPTS (`claim_outbox`); an
    operator reads `last_error`."""
    return int(
        await pg.fetchval("SELECT count(*) FROM loom.audit_outbox WHERE due_at = 'infinity'")
    )


async def oldest_owed_audit_ts() -> datetime | None:
    """The oldest `ts` of an audit row Postgres owes ClickHouse and will publish, or
    None: those waiting in the outbox, and those of a delivery owing AUDIT_ROW that is
    leased, or parked while its last send may still land (the insert bound). One
    statement, so a row `defer_audits` moves from a delivery to the outbox is read in one
    place or the other."""
    value = await pg.fetchval(
        "SELECT min((audit->>'ts')::timestamptz) FROM ("
        "  SELECT o.audit FROM loom.audit_outbox o WHERE o.due_at < 'infinity' AND o.audit ? 'ts' "
        "  UNION ALL "
        "  SELECT j.payload->'audit' FROM loom.memory_deliveries d "
        f"  JOIN loom.memory_journal j ON {_POINTED} "
        f"  WHERE NOT d.settled AND d.targets & {AUDIT_ROW} <> 0 AND j.payload->'audit' ? 'ts' "
        "    AND (d.lease_until < 'infinity' "
        "      OR d.fenced_until > now() - make_interval(secs => $1))) owed",
        pg.insert_bound_s(),
    )
    return value if isinstance(value, datetime) else None


async def oldest_owed_row_commit(refused: Sequence[str]) -> datetime | None:
    """The commit time (naive UTC) of the oldest revision whose memory row Postgres still
    owes ClickHouse, or None. Every unsettled delivery owing MEMORY_ROW counts, parked ones
    too (an operator's retry sends them), except one parked with PAYLOAD_CLEARED, which
    never sends, and those of the `refused` and deleted orgs, which no claim takes. A row
    lands dated near its commit, so a ClickHouse reader that filters on `updated_at` must
    start no later than this. A carry-forward stamps a delivery later than its commit, so
    each counts the earlier of its stamp and its row's `updated_at`."""
    value = await pg.fetchval(
        "SELECT min(least(d.committed_at, "
        "(j.payload->'row'->>'updated_at')::timestamp AT TIME ZONE 'UTC')) "
        f"FROM loom.memory_deliveries d LEFT JOIN loom.memory_journal j ON {_POINTED} "
        f"WHERE NOT d.settled AND d.targets & {MEMORY_ROW} <> 0 AND d.last_error <> $1 "
        f"AND {org_registry.pg_refused_sql('d.org', 2)}",
        PAYLOAD_CLEARED,
        list(refused),
    )
    return to_naive_utc(value) if isinstance(value, datetime) else None


async def claim_outbox(
    limit: int, *, refused: Sequence[str], org: str | None = None
) -> tuple[list[dict[str, Any]], int, float]:
    """Take up to `limit` audit rows of the outbox past their `due_at`, of the namespace
    whose unclaimed row is due first, leaving out the `refused` orgs and deleted ones
    (`org_registry.work_refused`), each pushed out by the claim's bound: its dedup read, then
    an insert that lands within the insert bound. Returns them, how many rows it parked
    (below), and the monotonic time their read and insert must start by, so no later
    claimer finds them unpublished. A row refused LOOM_PG_DELIVERY_MAX_ATTEMPTS times is
    parked here (`due_at` infinity) instead, once its last claim's bound passed: until
    then its last send may still land, and the audit verifier waits for it. With `org`,
    only that org's rows, whatever its state: the org_delete job publishes an org being
    deleted, which every other pass refuses."""
    started = time.monotonic()
    which = "audit_outbox.org = $4" if org else org_registry.pg_refused_sql("audit_outbox.org", 4)
    # 0 is no bound on a read: the claim allows it the insert bound.
    read_s = float(settings.ch_timeout_read_s) or pg.insert_bound_s()
    rows = await pg.fetch(
        "WITH first AS (SELECT org, namespace FROM loom.audit_outbox "
        f"  WHERE due_at <= now() AND {which} "
        "  ORDER BY due_at LIMIT 1 FOR UPDATE SKIP LOCKED), "
        "due AS (SELECT o.org, o.namespace, o.row_hash, o.attempts >= $3 AS parks "
        "  FROM loom.audit_outbox o "
        "  JOIN first USING (org, namespace) WHERE o.due_at <= now() "
        "  ORDER BY o.due_at LIMIT $1 FOR UPDATE OF o SKIP LOCKED) "
        "UPDATE loom.audit_outbox o SET due_at = CASE WHEN due.parks "
        "  THEN 'infinity'::timestamptz ELSE now() + make_interval(secs => $2) END FROM due "
        "WHERE (o.org, o.namespace, o.row_hash) = (due.org, due.namespace, due.row_hash) "
        "RETURNING o.audit, due.parks",
        limit,
        read_s + pg.insert_bound_s(),
        settings.pg_delivery_max_attempts,
        org if org else list(refused),
    )
    for r in rows:
        if r["parks"]:
            audit = decode_audit(r["audit"])
            log.error(
                "pg_delivery: audit outbox row %s/%s parked after %s attempts",
                audit.get("org"),
                audit.get("namespace"),
                settings.pg_delivery_max_attempts,
            )
    claimed = [decode_audit(r["audit"]) for r in rows if not r["parks"]]
    return claimed, len(rows) - len(claimed), started + read_s


def _outbox_keys(audits: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    return [
        [str(a["org"]) for a in audits],
        [str(a["namespace"]) for a in audits],
        [str(a["row_hash"]) for a in audits],
    ]


async def drop_outbox(audits: Sequence[Mapping[str, Any]]) -> None:
    """Delete these published audit rows from the outbox."""
    await pg.execute(
        "DELETE FROM loom.audit_outbox o "
        "USING unnest($1::text[], $2::text[], $3::text[]) AS k(org, namespace, row_hash) "
        "WHERE (o.org, o.namespace, o.row_hash) = (k.org, k.namespace, k.row_hash)",
        *_outbox_keys(audits),
    )


async def fail_outbox(audits: Sequence[Mapping[str, Any]], error: BaseException) -> None:
    """Count a refused publish on these outbox rows, stored as the error's type and code
    (`error_summary`). Each keeps its claim's `due_at`, past which no send of the claim
    can land: one out of LOOM_PG_DELIVERY_MAX_ATTEMPTS is parked by the claim after it
    (`claim_outbox`)."""
    await pg.execute(
        "UPDATE loom.audit_outbox o SET attempts = o.attempts + 1, last_error = $4 "
        "FROM unnest($1::text[], $2::text[], $3::text[]) AS k(org, namespace, row_hash) "
        "WHERE (o.org, o.namespace, o.row_hash) = (k.org, k.namespace, k.row_hash)",
        *_outbox_keys(audits),
        error_summary(error),
    )


_EVIDENCE_UNFENCED = org_registry.pg_unfenced_sql("erased_memories.org")


async def sweep_erasure_evidence(
    limit: int, after: datetime | None = None
) -> tuple[int, datetime | None]:
    """Delete up to `limit` erased memories' ids older than LOOM_PG_ERASURE_EVIDENCE_HOURS,
    oldest first from `after` (the retention worker's cursor), with the counter row of
    each that no head holds: a usage fold that raced the erasure can add one after it.
    Returns how many ids, and the latest erasure time deleted. Leader-only: fenced by the
    workers election's term."""
    row = await pg.fetchrow(
        "WITH gone AS (DELETE FROM loom.erased_memories WHERE ctid IN ("
        "  SELECT ctid FROM loom.erased_memories "
        "  WHERE erased_at < now() - make_interval(hours => $1) "
        "  AND erased_at >= coalesce($3::timestamptz, '-infinity') "
        f"  AND {_EVIDENCE_UNFENCED} AND {election_fence.fence(4, 5)} "
        "  ORDER BY erased_at LIMIT $2 FOR UPDATE SKIP LOCKED) "
        "  RETURNING org, namespace, memory_id, erased_at), "
        "counters AS (DELETE FROM loom.memory_usage_counters u USING gone g "
        "  WHERE (u.org, u.namespace, u.memory_id) = (g.org, g.namespace, g.memory_id) "
        "  AND NOT EXISTS (SELECT 1 FROM loom.memory_current c WHERE c.org = u.org "
        "    AND c.memory_id = u.memory_id AND c.namespace = u.namespace)) "
        "SELECT count(*), max(erased_at) FROM gone",
        settings.pg_erasure_evidence_hours,
        limit,
        after,
        *election_fence.fence_args(),
    )
    return int(row[0]), row[1]


async def erasure_evidence_age(after: datetime | None = None) -> float:
    """Seconds since the first id `sweep_erasure_evidence` would delete from `after`
    passed its hours; 0 for none."""
    age = await pg.fetchval(
        "SELECT extract(epoch FROM now() - erased_at - make_interval(hours => $1)) "
        "FROM loom.erased_memories WHERE erased_at < now() - make_interval(hours => $1) "
        "AND erased_at >= coalesce($2::timestamptz, '-infinity') "
        f"AND {_EVIDENCE_UNFENCED} ORDER BY erased_at LIMIT 1",
        settings.pg_erasure_evidence_hours,
        after,
    )
    return float(age or 0)


async def record_failure(
    claims: Sequence[Claimed], error: BaseException, *, park: bool = False
) -> int:
    """Count a failed attempt on the deliveries these claims still owe a target, with
    the error's type and code (`error_summary`), never its text, and return how many.
    `park`: no claim takes it again; the failure's time moves to `fenced_until`, which
    a wait still covers (`pg.LEASE_LEFT_S`)."""
    if not claims:
        return 0
    done = await pg.execute(
        # A settled delivery is never parked out of its sweep.
        _MINE.format(where="NOT d.settled")
        + "UPDATE loom.memory_deliveries d SET attempts = d.attempts + 1, held = false, "
        "last_error = $5, "
        # Parked: the send that failed started before now, so the insert bound from now
        # covers it.
        "fenced_until = CASE WHEN $6 THEN GREATEST(d.fenced_until, LEAST(d.lease_until, now())) "
        "ELSE d.fenced_until END, "
        "lease_until = CASE WHEN $6 THEN 'infinity'::timestamptz ELSE d.lease_until END "
        "FROM mine WHERE (d.org, d.namespace, d.seq) = (mine.org, mine.namespace, mine.seq)",
        [c.org for c in claims],
        [c.namespace for c in claims],
        [c.seq for c in claims],
        [c.lease_token for c in claims],
        error_summary(error),
        park,
    )
    return int(done.split()[-1])


# ---- reads -------------------------------------------------------------------


async def _read(sql: str, *args: Any, durable: bool) -> list[Any]:
    """`pg.fetch`, or with `durable` inside `pg.durable_transaction`, for rows that go
    to ClickHouse when another session may have committed them: returned once the
    synchronous standbys hold every row read."""
    if not durable:
        return await pg.fetch(sql, *args)
    async with pg.durable_transaction() as conn:
        return list(await conn.fetch(sql, *args))


# A head past its `expires_at`; false for one with none.
_EXPIRED = "coalesce((row->>'expires_at')::timestamp <= (now() AT TIME ZONE 'UTC'), false)"
# A head inside its validity; true for one with no `valid_to`.
_VALID = "coalesce((row->>'valid_to')::timestamp > (now() AT TIME ZONE 'UTC'), true)"
# `sql.FILE_LISTING_VISIBLE` over a head's `row`: not deleted, unexpired, inside its
# validity and not of `high` sensitivity.
_FILE_LISTING_VISIBLE = (
    f" AND row->>'tombstoned_at' IS NULL AND NOT {_EXPIRED} AND {_VALID}"
    " AND row->>'sensitivity' IS DISTINCT FROM 'high'"
)


def _label_fields(prefix: str) -> str:
    """A head's label columns, each named with `prefix`, which its `row` holds when they
    are not the defaults: what `label_scope.admits` tests a fetched head by."""
    return (
        f"row->'input_namespaces' AS {prefix}input_namespaces, "
        f"row->'reach_removed' AS {prefix}reach_removed, "
        f"(row->>'label_set_id')::numeric AS {prefix}label_set_id"
    )


_LABEL_FIELDS = _label_fields("")


def _own_kept_sql(namespace: str, own_kept: OwnKept, args: list[Any]) -> str:
    """`sql.own_kept_sql` for a head of `namespace`, its values on the end of `args`: the
    caller's own kept heads, whatever user they are filed under."""
    args += [shadow_of(target_of(namespace)), kept_entry(own_kept.person), own_kept.actor]
    shadow, entry, actor = len(args) - 2, len(args) - 1, len(args)
    return (
        f"(namespace = ${shadow} AND (row->'input_namespaces') ? ${entry}"
        f" AND row->>'actor' = ${actor})"
    )


def _user_sql(
    user_id: str, namespace: str, own_kept: OwnKept | None, args: list[Any]
) -> tuple[str, str]:
    """`sql.user_sql` for a head of `namespace` read under `user_id`, its values on the end
    of `args`: with `own_kept`, the caller's own kept heads beside the user's
    (`_own_kept_sql`). Beside it, the ORDER BY term that puts the user's head before such a
    kept head, over the same argument; '' without `own_kept`."""
    args.append(user_id)
    term = f"user_id = ${len(args)}"
    if own_kept is None:
        return term, ""
    return f"({term} OR {_own_kept_sql(namespace, own_kept, args)})", f"({term}) DESC, "


def _live_sql(include_tombstoned: bool, include_expired: bool) -> str:
    sql = ""
    if not include_tombstoned:
        sql += " AND row->>'tombstoned_at' IS NULL"
    if not include_expired:
        sql += f" AND NOT {_EXPIRED}"
    return sql


async def key_heads_across_sessions(
    org: str, namespace: str, agent: str, user_id: str, memory_keys: Sequence[str], *, scope: Any
) -> list[dict[str, Any]]:
    """`reads.key_heads_across_sessions` from the authority: the newest head of each key
    across the identity's sessions in `scope`, tombstones and every status included, with
    its version, writer and label fields (`head_version`, `head_actor`,
    `head_input_namespaces`, `head_label_set_id`, `head_reach_removed`)."""
    keys = sorted({k for k in memory_keys if not pg.unstorable(k)})
    if (
        not keys
        or pg.unstorable(org)
        or pg.unstorable(namespace)
        or pg.unstorable([agent, user_id])
    ):
        return []
    args: list[Any] = [org, namespace, agent, user_id, keys]
    rows = await pg.fetch(
        "SELECT DISTINCT ON (memory_key) memory_key, "
        "row->>'tombstoned_at' IS NOT NULL AS deleted, "
        "coalesce(row->>'status', 'active') AS head_status, content_sha256 AS head_sha256, "
        "coalesce(row->>'sensitivity', '') AS head_sensitivity, "
        "(row->>'valid_to')::timestamp AS head_valid_to, "
        "version AS head_version, coalesce(row->>'actor', '') AS head_actor, "
        f"{_label_fields('head_')} "
        "FROM loom.memory_current WHERE org = $1 AND namespace = $2 AND agent = $3 "
        f"AND user_id = $4 AND memory_key = ANY($5::text[]){pg_scope_and(scope, args)} "
        "ORDER BY memory_key, version DESC",
        *args,
    )
    return [dict(r) for r in rows]


async def head_versions_at_keys(
    org: str, namespace: str, memory_keys: Sequence[str], *, scope: Any, label: LabelScope
) -> list[dict[str, Any]]:
    """The identity, `memory_id`, version, writer and label fields of every head at
    `memory_keys` inside `scope`, deleted heads included: what the history must hold for a
    reader of the keys' versions to be caught up. The namespace is read by `label`'s names
    alone (`label_scope.pg_key`), so a head `label` hides is read too, for the caller to
    judge (`upstream_reads.pg_head_versions`)."""
    keys = sorted({k for k in memory_keys if not pg.unstorable(k)})
    if not keys or pg.unstorable(org) or pg.unstorable(namespace):
        return []
    args: list[Any] = [org, keys]
    names = label_scope.pg_key(label, label_scope.binder(args), table="loom.memory")
    rows = await pg.fetch(
        "SELECT namespace, agent, user_id, session_id, memory_key, "
        f"memory_id::text AS memory_id, version, row->>'actor' AS actor, {_LABEL_FIELDS} "
        "FROM loom.memory_current WHERE org = $1 AND memory_key = ANY($2::text[]) "
        f"AND {names}{pg_scope_and(scope, args)}",
        *args,
    )
    return [dict(r) for r in rows]


# not a setting: the asked keys one kept heads statement reads, so that its journal read is
# at most this many index descents into each journal partition it reads. A request asking
# more sends one statement per this many keys, a count its asked keys alone decide.
KEPT_KEYS_MAX: Final = 512

# The journal partitions a kept heads statement reads: those whose hour starts before an
# hour past the statement's transaction start. A commit and a carry-forward stamp a row
# with their own transaction's start, so a row the statement sees is stamped before it, and
# the partitions starting an hour or more past the statement's start are left out when the
# plan starts, as a link page leaves them out (`_STAMPED`). No lower bound is both sound
# and independent of other people's deliveries: an owed or parked delivery's row stays in
# its commit's hour until a drop at the horizon carries it into the current one, so any
# partition of the horizon may hold one, and the one bound narrower than that, the commit
# time of the namespace's oldest unsettled delivery, would make the partitions read depend
# on other people's pending deliveries.
_KEPT_JOURNAL_HOURS: Final = "j.committed_at < now() + interval '1 hour'"


async def kept_heads_at_keys(
    org: str,
    shadow: str,
    memory_keys: Sequence[str],
    kept_sets: Sequence[int],
    *,
    scope: ReadFilters,
) -> list[dict[str, Any]]:
    """The heads of the shadow `shadow` at `memory_keys` inside `scope` under one of
    `kept_sets`, the kept sets a request does not read (`label_scope.kept_unread`), each
    with its identity, `memory_id`, version and `undelivered`: the revisions of its row key
    whose memory row ClickHouse's history lacks (`_kept_with_undelivered`), which
    `upstream_reads.heads_beside` weighs against the history's newest version. One
    statement for each `KEPT_KEYS_MAX` of the distinct asked keys, so one snapshot of a
    key's heads and their deliveries, sent for every request that reads a set of the
    shadow, whatever the shadow holds. It names the journal, which alone holds those
    revisions' rows, so Postgres plans, and locks, every journal partition for it whatever
    it finds, and reads those whose hour starts before an hour past its start. Whenever
    `kept_sets` is not empty it reads the journal rows of its keys inside `scope` and the
    delivery of each, whatever heads the asked keys hold, and nothing of the deliveries or
    the journal otherwise."""
    keys = sorted({k for k in memory_keys if not pg.unstorable(k)})
    if not keys or pg.unstorable(org) or pg.unstorable(shadow):
        return []
    found: list[dict[str, Any]] = []
    for at in range(0, len(keys), KEPT_KEYS_MAX):
        args: list[Any] = [org, shadow, keys[at : at + KEPT_KEYS_MAX], list(kept_sets)]
        scoped = pg_scope_and(scope, args)
        heads = (
            "FROM loom.memory_current c WHERE c.org = $1 AND c.namespace = $2 "
            f"AND c.memory_key = ANY($3::text[]){scoped}"
        )
        journal = (
            "(SELECT j.* FROM loom.memory_journal j WHERE j.org = $1 AND j.namespace = $2 "
            f"AND j.memory_key = ANY($3::text[]) AND {_KEPT_JOURNAL_HOURS}{scoped}) j"
        )
        found += [dict(r) for r in await _kept_with_undelivered(heads, journal, "$4", args)]
    return found


async def head_by_key(
    key: IdentityKey,
    *,
    scope: Any,
    for_write: bool = False,
    include_tombstoned: bool = False,
    include_expired: bool = True,
    own_kept: OwnKept | None = None,
    own_kept_only: bool = False,
) -> dict[str, Any] | None:
    """The head of one key, or None. An agent of '*' reads the key under any agent, of a
    named user and session, a served head first and then the newest
    (`WILDCARD_KEY_ORDER`), as `memory_repo.get_by_key` does. A head the request's label
    scope of the key's namespace leaves out is not read; `for_write` reads it whatever
    the caller may read, as `memory_repo.get_by_key_for_write` does. `own_kept`: the
    caller's own kept heads beside a user the read names (`_user_sql`), that user's head
    first; with `own_kept_only`, those heads alone (`_own_kept_sql`)."""
    org, ns, agent, uid, sid, memory_key = key
    if pg.unstorable(key):
        return None  # Postgres holds no such text, so no such key
    label = label_scope.every_row(ns) if for_write else await label_scope.scope(org, [ns])
    own_kept = own_kept_read(own_kept, label, ns)
    if own_kept_only and own_kept is None:
        return None
    args: list[Any] = [org, memory_key]
    where = "org = $1 AND memory_key = $2"
    first = ""
    wildcard = agent == "*"
    if not wildcard:
        args.append(agent)
        where += " AND agent = $3"
    if own_kept_only and own_kept is not None:
        where += f" AND {_own_kept_sql(ns, own_kept, args)}"
    elif not wildcard or named(uid, wildcard=True):
        user, first = _user_sql(uid, ns, own_kept, args)
        where += f" AND {user}"
    if not wildcard or named(sid, wildcard=True):
        args.append(sid)
        where += f" AND session_id = ${len(args)}"
    where += " AND " + label_scope.pg_namespaces(
        label, label_scope.binder(args), table="loom.memory"
    )
    where += pg_scope_and(scope, args) + _live_sql(include_tombstoned, include_expired)
    row = await pg.fetchrow(
        _counted_pick(
            f"SELECT * FROM loom.memory_current WHERE {where} "
            f"ORDER BY {first}{WILDCARD_KEY_ORDER} LIMIT 1"
        ),
        *args,
    )
    return _counted(row) if row else None


async def live_heads_of_key(
    key: IdentityKey, *, scope: Any, include_tombstoned: bool = False, own_actor: str = ""
) -> list[dict[str, Any]]:
    """`reads.live_heads_of_key` from the authority: the key's live head (an expired one
    included, a deleted one with `include_tombstoned`) under the key's namespace and under
    its derived shadow, each the one `head_by_key` would read under that name, whatever
    the request's label scope admits; under the wildcard agent one the scope admits (with
    `own_actor`, a write's writer, its own shadow heads too) before any other."""
    if pg.unstorable(key):
        return []  # Postgres holds no such text, so no such key
    org, ns, agent, uid, sid, memory_key = key
    args: list[Any] = [org, memory_key, key_names(ns)]
    where = "org = $1 AND memory_key = $2 AND namespace = ANY($3::text[])"
    order = "namespace"
    if agent != "*":
        args += [agent, uid, sid]
        where += " AND agent = $4 AND user_id = $5 AND session_id = $6"
    else:
        for column, value in (("user_id", uid), ("session_id", sid)):
            if named(value, wildcard=True):
                args.append(value)
                where += f" AND {column} = ${len(args)}"
        admitted = await label_scope.where_pg(
            args, org=org, targets=[ns], own_actor=own_actor, table="loom.memory"
        )
        order += f", ({admitted}) IS TRUE DESC"
    where += pg_scope_and(scope, args) + _live_sql(include_tombstoned, include_expired=True)
    rows = await pg.fetch(
        _counted_pick(
            f"SELECT DISTINCT ON (namespace) * FROM loom.memory_current WHERE {where} "
            f"ORDER BY {order}, {WILDCARD_KEY_ORDER}"
        ),
        *args,
    )
    return [_counted(r) for r in rows]


async def heads_for_identity(
    identity: tuple[str, str, str, str, str],
    memory_keys: Sequence[str],
    *,
    scope: Any,
    exclude_high_sensitivity: bool = False,
    retained_only: bool = False,
    own_kept: OwnKept | None = None,
    requested: bool = True,
) -> dict[str, dict[str, Any]]:
    """The live head of each key, by memory_key, with the identity's axes opened as
    `memory_repo.get_many_by_keys` opens them: '*' opens an axis, and under the wildcard
    agent so does a user or session of '-'. Where several identities hold a key, a
    served head answers first, then the newest (`WILDCARD_KEY_ORDER`); `retained_only`
    leaves out a 'high' head past its retention window first, as ClickHouse's bulk read
    does. A head of a set read on the reader's own rows alone (`LabelScope.own_only`)
    answers only to the reader who wrote it, as `head_by_key` answers it. `own_kept`: the
    caller's own kept heads beside a user the read names (`_user_sql`), that user's head of
    a key first. `requested` False leaves out a version an open publication request lets in
    (`label_scope.without_requested`)."""
    memory_keys = [k for k in memory_keys if not pg.unstorable(k)]
    if not memory_keys or pg.unstorable(identity):
        return {}  # Postgres holds no such text, so no such key
    org, ns, agent, uid, sid = identity
    own_kept = own_kept_read(own_kept, await label_scope.scope(org, [ns]), ns)
    args: list[Any] = [org, memory_keys]
    where = "org = $1 AND memory_key = ANY($2::text[])"
    first = ""
    for column, value in (("agent", agent), ("user_id", uid), ("session_id", sid)):
        if value == "*" or (agent == "*" and value == "-"):
            continue
        if column == "user_id":
            user, first = _user_sql(value, ns, own_kept, args)
            where += f" AND {user}"
            continue
        args.append(value)
        where += f" AND {column} = ${len(args)}"
    where += " AND " + await label_scope.where_pg(
        args, org=org, targets=[ns], table="loom.memory", requested=requested
    )
    where += pg_scope_and(scope, args) + _live_sql(include_tombstoned=False, include_expired=True)
    if exclude_high_sensitivity:
        where += " AND row->>'sensitivity' IS DISTINCT FROM 'high'"
    if retained_only:
        where += f" AND NOT (row->>'sensitivity' IS NOT DISTINCT FROM 'high' AND {_EXPIRED})"
    rows = await pg.fetch(
        _counted_pick(
            f"SELECT DISTINCT ON (memory_key) * FROM loom.memory_current WHERE {where} "
            f"ORDER BY memory_key, {first}{WILDCARD_KEY_ORDER}"
        ),
        *args,
    )
    return {r["memory_key"]: _counted(r) for r in rows}


async def cited_label_rows(
    org: str, shadow: str, memory_keys: Sequence[str], *, scope: Any, cap: int
) -> list[dict[str, Any]]:
    """The distinct key, version and label columns of the live heads of `memory_keys` in
    the derived shadow `shadow`, under any identity `scope` reads and under any label
    (`reads.label_rows_by_keys`). Raises `RuntimeError` past `cap` rows."""
    memory_keys = [k for k in memory_keys if not pg.unstorable(k)]
    if not memory_keys or pg.unstorable(org) or pg.unstorable(shadow):
        return []  # Postgres holds no such text, so no such key
    args: list[Any] = [org, shadow, memory_keys]
    where = pg_scope_and(scope, args) + _live_sql(include_tombstoned=False, include_expired=True)
    args.append(cap + 1)
    rows = await pg.fetch(
        "SELECT DISTINCT namespace, memory_key, version, "
        "(row->>'label_set_id')::numeric AS label_set_id, "
        "row->'input_namespaces' AS input_namespaces, row->'reach_removed' AS reach_removed "
        "FROM loom.memory_current WHERE org = $1 AND namespace = $2 "
        "AND memory_key = ANY($3::text[]) AND (row->>'label_set_id')::numeric <> 0"
        f"{where} LIMIT ${len(args)}",
        *args,
    )
    if len(rows) > cap:
        raise RuntimeError(f"the cited keys hold more than {cap} heads in a shadow")
    return [
        {
            "namespace": str(r["namespace"]),
            "memory_key": str(r["memory_key"]),
            "version": int(r["version"]),
            "label_set_id": int(r["label_set_id"]),
            "input_namespaces": [str(e) for e in r["input_namespaces"] or ()],
            "reach_removed": [str(e) for e in r["reach_removed"] or ()],
        }
        for r in rows
    ]


async def head_versions(keys: Sequence[IdentityKey]) -> dict[IdentityKey, int]:
    """The head version of each exact key, a deleted head's too; a key with none (erased)
    is absent."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    rows = await pg.fetch(_HEAD_VERSIONS, *_key_arrays(keys))
    return {identity_key(r): int(r["version"]) for r in rows}


async def settled_head_versions(keys: Sequence[IdentityKey]) -> dict[IdentityKey, int]:
    """`head_versions` once no commit still holds a head's row: a COMMIT waiting on the
    synchronous standby keeps its rows locked and is not yet visible to a plain read. The
    heads are locked in the commit's order and the read rolled back. A key with no head is
    absent, a first write still in flight included. A head's lock wait past
    `pg_commit_lock_timeout_ms` raises."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    async with pg.rolled_back() as conn:
        await pg.bound_lock_waits(conn)
        rows = await conn.fetch(_SETTLED_HEAD_VERSIONS, *_key_arrays(keys))
    return {identity_key(r): int(r["version"]) for r in rows}


async def heads_by_keys(
    keys: Sequence[IdentityKey],
    *,
    include_tombstoned: bool = False,
    durable: bool = False,
    max_value_chars: int | None = None,
) -> dict[IdentityKey, dict[str, Any]]:
    """The heads, expired ones included, of exact keys (a deleted one too with
    `include_tombstoned`); a key with none is absent. `durable`: read for ClickHouse
    (`_read`)."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    where = []
    if not include_tombstoned:
        where.append("c.row->>'tombstoned_at' IS NULL")
    args: list[Any] = _key_arrays(keys)
    if max_value_chars is not None:
        where.append(_VALUE_WITHIN)
        args.append(max_value_chars)
    sql = _HEADS_BY_KEYS + (" WHERE " + " AND ".join(where) if where else "")
    rows = await _read(sql, *args, durable=durable)
    return {identity_key(r): _counted(r) for r in rows}


async def served_key_heads(
    org: str,
    ids: Sequence[KeyInNamespace],
    *,
    label: LabelScope,
    scope: ReadFilters,
    include_expired: bool = True,
) -> dict[KeyInNamespace, dict[str, Any]]:
    """The first live head of each exact key in the readable namespaces and shadows
    inside `scope`, in `WILDCARD_KEY_ORDER`. Filter deletion and expiry before choosing
    the head, as `head_by_key` does."""
    rows = await _key_heads(org, ids, label, scope, False, include_expired, "")
    return {key_in_namespace(r): _counted(r) for r in rows}


async def key_heads_by_name(
    org: str, ids: Sequence[KeyInNamespace], *, label: LabelScope, scope: ReadFilters
) -> dict[tuple[str, KeyInNamespace], dict[str, Any]]:
    """The head of each exact key under each readable namespace and shadow inside
    `scope`, deleted and expired heads included, by (namespace, key): what a read of the
    history decides under each name apart."""
    rows = await _key_heads(org, ids, label, scope, True, True, "namespace, ")
    return {(str(r["namespace"]), key_in_namespace(r)): _counted(r) for r in rows}


async def _key_heads(
    org: str,
    ids: Sequence[KeyInNamespace],
    label: LabelScope,
    scope: ReadFilters,
    include_tombstoned: bool,
    include_expired: bool,
    by: str,
) -> list[Any]:
    """The heads of `ids` the two reads above pick, one for each key after the columns of
    `by` ('' or `namespace, `), in `WILDCARD_KEY_ORDER`, under the condition rendered on
    `loom.memory` beside the names alone (`label_scope.pg_namespaces_with_key`)."""
    ids = [i for i in ids if not pg.unstorable(i)]
    if not ids or pg.unstorable((org, *(label.targets or ()))):
        return []  # no head holds what Postgres cannot store
    args: list[Any] = [org, *([i[n] for i in ids] for n in range(4))]
    where = "c.org = $1 AND " + label_scope.pg_namespaces_with_key(
        label, label_scope.binder(args), table="loom.memory"
    )
    where += _live_sql(include_tombstoned, include_expired=include_expired)
    pick = (
        f"SELECT DISTINCT ON ({by}agent, user_id, session_id, memory_key) c.* "
        "FROM loom.memory_current c "
        "JOIN unnest($2::text[], $3::text[], $4::text[], $5::text[]) "
        "AS k(agent, user_id, session_id, memory_key) "
        "USING (agent, user_id, session_id, memory_key) "
        f"WHERE {where}{pg_scope_and(scope, args)} "
        f"ORDER BY {by}agent, user_id, session_id, memory_key, {WILDCARD_KEY_ORDER}"
    )
    return list(await pg.fetch(_counted_pick(pick), *args))


async def label_heads_by_identity_keys(
    keys: Sequence[IdentityKey], *, include_tombstoned: bool = False
) -> dict[IdentityKey, dict[str, Any]]:
    """`reads.label_heads_by_identity_keys` from the authority: the live head of each exact
    key, expired ones included, with its identity, `version`, `input_namespaces`, label
    columns and writer alone, opening no sealed content; with `include_tombstoned` a
    deleted head too, with its `tombstoned_at`, its `source_trace` and expiry flag. A key
    with none is absent."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    tail = (
        f", row->>'tombstoned_at' AS tombstoned_at, "
        f"coalesce(row->>'source_trace', '') AS source_trace, {_EXPIRED} AS expired " + _EXACT_KEYS
        if include_tombstoned
        else f" {_EXACT_KEYS} WHERE row->>'tombstoned_at' IS NULL"
    )
    rows = await pg.fetch(
        "SELECT c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, "
        f"c.version, {_LABEL_FIELDS}, row->>'actor' AS actor{tail}",
        *_key_arrays(keys),
    )
    return {identity_key(r): dict(r) for r in rows}


def _kept_with_undelivered(
    heads: str, journal: str, kept_sets: str, args: list[Any]
) -> Awaitable[Any]:
    """The heads `heads` names (a `FROM loom.memory_current c` clause and its filter, on
    the parameters `$1` the org and `$2` the namespace) whose label set is one of the
    parameter `kept_sets`, each with `undelivered`, the revisions of its row key whose
    memory row ClickHouse's history lacks: an unsettled delivery owes it, owed or parked,
    but one parked with nothing to send (`PAYLOAD_CLEARED`), which the history holds. Each
    revision is its label columns, its writer (`actor`, which a set read on the reader's own
    rows alone admits by) and a head's fields (`memory_id`, `version`, `status`, and
    `created_at`, `tombstoned_at` and `expires_at` as the stored row's text), read from its
    journal row.

    The backlog is the journal rows `journal` names (a `FROM` item `j`, those of the asked
    memory keys inside the read scope, which the journal's row key index
    `memory_journal_by_key` reads, one index scan a partition whose hour starts before an
    hour past the statement's start (`_KEPT_JOURNAL_HOURS`), so at most `KEPT_KEYS_MAX`
    descents into each of those), each with its delivery read by primary key in a lateral
    sub-select that `OFFSET 0` keeps from becoming a join a plan could hash over the whole
    table. It is read whenever `kept_sets` is not empty, which the request's label scope
    alone decides, and never otherwise: the filter tests the parameter, which names no row.
    Neither read names the heads found, so both run for each asked key whether or not it
    holds a kept head, and neither grows with the shadow's other deliveries: the work is the
    asked keys' descents and their own revisions in the journal. The backlog keeps each
    journal row's payload as stored, unparsed, and each of its rows is then tested against
    the heads by a sub-select, which Postgres hashes and `IS TRUE` keeps from becoming a
    join that could skip the backlog when no head is found. A row that matches no row key
    stands in the hash table beside the heads, so it is never empty and every backlog row
    computes, hashes and looks up its row key whatever heads were found, where an empty
    table would answer each row without its key. That row's marker column is an integer:
    Postgres folds `true = x` to `x`, and a test that is not all operators is not hashed, so
    each row would scan every head. The last branch counts the revisions that test keeps
    under a filter no count meets: it returns no row, and the backlog is read and tested
    whole whatever heads the asked keys hold. What depends on those heads is the revisions
    of their row keys, whose payloads alone are parsed, once each (`OFFSET 0` keeps the
    parsed row out of each field's expression), and aggregated, the count over their row
    keys, and the hash table's build and the final join, each O(K) for K heads."""
    return pg.fetch(
        f"""WITH kept AS MATERIALIZED (
    SELECT c.agent, c.user_id, c.session_id, c.memory_key, c.memory_id::text AS memory_id,
        c.version, (c.row->>'label_set_id')::numeric AS label_set_id
    {heads} AND (c.row->>'label_set_id')::numeric = ANY({kept_sets}::numeric[])
), backlog AS MATERIALIZED (
    SELECT j.agent, j.user_id, j.session_id, j.memory_key, j.memory_id, j.version, j.payload
    FROM {journal}
    CROSS JOIN LATERAL (
        SELECT FROM loom.memory_deliveries d WHERE {_POINTED} AND NOT d.settled
            AND d.targets & {MEMORY_ROW} <> 0 AND d.last_error <> '{PAYLOAD_CLEARED}'
        OFFSET 0
    ) d
    WHERE cardinality({kept_sets}::numeric[]) > 0
), undelivered AS MATERIALIZED (
    SELECT r.agent, r.user_id, r.session_id, r.memory_key, jsonb_agg(jsonb_build_object(
            'label_set_id', coalesce((r.stored->>'label_set_id')::numeric, 0),
            'input_namespaces', r.stored->'input_namespaces',
            'reach_removed', r.stored->'reach_removed', 'actor', r.stored->>'actor',
            'memory_id', r.memory_id::text, 'version', r.version,
            'status', coalesce(r.stored->>'status', 'active'),
            'created_at', r.stored->>'created_at', 'tombstoned_at', r.stored->>'tombstoned_at',
            'expires_at', r.stored->>'expires_at')) AS revisions
    FROM (
        SELECT b.agent, b.user_id, b.session_id, b.memory_key, b.memory_id, b.version,
            b.payload->'row' AS stored
        FROM backlog b
        -- An integer marker: Postgres folds `true = x` to `x` and would not hash the test.
        WHERE ((b.agent, b.user_id, b.session_id, b.memory_key, 1) IN (
            SELECT agent, user_id, session_id, memory_key, 1 FROM kept
            UNION ALL SELECT '', '', '', '', 0)) IS TRUE
        OFFSET 0
    ) r
    GROUP BY r.agent, r.user_id, r.session_id, r.memory_key
)
SELECT k.*, coalesce(u.revisions, '[]'::jsonb) AS undelivered
FROM kept k LEFT JOIN undelivered u USING (agent, user_id, session_id, memory_key)
UNION ALL
SELECT k.*, NULL::jsonb FROM kept k WHERE (SELECT count(*) FROM undelivered) < 0""",
        *args,
    )


async def heads_with_undelivered(
    org: str,
    namespace: str,
    ids: Sequence[tuple[str, str, str, str]],
    kept_sets: Sequence[int],
    *,
    scope: ReadFilters,
) -> list[dict[str, Any]]:
    """The heads of `namespace` at the identities `ids` (agent, user, session, key) inside
    `scope` under one of `kept_sets`, deleted ones included, each with its version, its
    label set and `undelivered`: the revisions of its row key whose memory row ClickHouse's
    history lacks (`_kept_with_undelivered`). One statement for each `KEPT_KEYS_MAX` of
    the asked identities' distinct memory keys, which takes every asked identity of its
    keys, so each key is read once. The journal is read by those keys, as the ladder's
    statement reads it, and a revision is matched to its identity by the test against the
    heads."""
    if pg.unstorable(org) or pg.unstorable(namespace):
        return []
    by_key: dict[str, list[tuple[str, str, str, str]]] = {}
    for i in ids:
        if not pg.unstorable(i):
            by_key.setdefault(i[3], []).append(i)
    keys = sorted(by_key)
    found: list[dict[str, Any]] = []
    for at in range(0, len(keys), KEPT_KEYS_MAX):
        batch = [i for k in keys[at : at + KEPT_KEYS_MAX] for i in by_key[k]]
        args: list[Any] = [org, namespace, *([i[n] for i in batch] for n in range(4))]
        args.append(list(kept_sets))
        scoped = pg_scope_and(scope, args)
        heads = (
            "FROM loom.memory_current c JOIN unnest($3::text[], $4::text[], $5::text[], "
            "$6::text[]) AS i(agent, user_id, session_id, memory_key) "
            "USING (agent, user_id, session_id, memory_key) WHERE c.org = $1 "
            f"AND c.namespace = $2{scoped}"
        )
        journal = (
            "(SELECT j.* FROM loom.memory_journal j WHERE j.org = $1 AND j.namespace = $2 "
            f"AND j.memory_key = ANY($6::text[]) AND {_KEPT_JOURNAL_HOURS}{scoped}) j"
        )
        found += [dict(r) for r in await _kept_with_undelivered(heads, journal, "$7", args)]
    return found


async def live_ids_by_keys(keys: Sequence[IdentityKey]) -> dict[IdentityKey, str]:
    """`reads.live_ids_by_identity_keys` from the authority: the memory id of the live head
    of each exact key, expired ones included; a key with none is absent."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    rows = await pg.fetch(
        "SELECT c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, "
        f"c.memory_id::text AS mid {_EXACT_KEYS} WHERE row->>'tombstoned_at' IS NULL",
        *_key_arrays(keys),
    )
    return {identity_key(r): str(r["mid"]) for r in rows}


# Which heads a read at identities keeps: the served ones (not deleted, of a served status),
# those of them a file listing shows, or any head.
type _Kept = Literal["served", "listed", "any"]


async def _heads_at(
    select: str,
    org: str,
    idents: Sequence[tuple[str, str, str, str, str]],
    label: LabelScope,
    scope: ReadFilters,
    *,
    keep: _Kept = "served",
    holding: Sequence[str] | None = None,
) -> list[Any]:
    """`select` of the heads at these (namespace, agent, user_id, session_id, memory_key) of
    `org` (`_EXACT_KEYS`), each namespace the name its head is stored under, inside `label`
    (`label_scope.pg_namespaces`) and inside the read scope `scope`: the heads `label`
    serves, not deleted and of a served status (`SERVED_STATUSES`), expired ones included;
    with `keep` "listed" only those of them a file listing shows (`_FILE_LISTING_VISIBLE`),
    and with "any" a deleted head and one of any status too. With `holding`, memory ids,
    only the heads that hold one of them. Each identity holds one head at most (the primary
    key), so the read answers no more rows than `idents`. No statement is sent where no
    head can answer: a name Postgres cannot store holds no head, and a scope that names no
    target admits none here."""
    keys = [key for key in ((org, *i) for i in idents) if not pg.unstorable(key)]
    storable = tuple(ns for ns in label.targets or () if not pg.unstorable(ns))
    if not keys or not storable:
        return []
    args: list[Any] = _key_arrays(keys)
    kept = ""
    if keep != "any":
        args.append(list(SERVED_STATUSES))
        kept = (
            " AND row->>'tombstoned_at' IS NULL "
            "AND coalesce(row->>'status', 'active') = ANY($7::text[])"
        )
    names = label_scope.pg_namespaces(
        replace(label, targets=storable), label_scope.binder(args), table="loom.memory"
    )
    kept += pg_scope_and(scope, args)
    if holding is not None:
        args.append([UUID(mid) for mid in holding])
        kept += f" AND c.memory_id = ANY(${len(args)}::uuid[])"
    if keep == "listed":
        kept += _FILE_LISTING_VISIBLE
    return list(await pg.fetch(f"SELECT {select} {_EXACT_KEYS} WHERE {names}{kept}", *args))


async def served_ids_at(
    org: str, idents: Sequence[tuple[str, str, str, str, str]], label: LabelScope
) -> list[str]:
    """The memory ids of the heads `label` serves at these identities of `org`
    (`_heads_at`), whoever they are of: the ClickHouse read of the ids binds no read scope
    either, and the heads read beside it does (`served_heads_at`)."""
    select = "DISTINCT c.memory_id::text AS mid"
    rows = await _heads_at(select, org, idents, label, WHOLE_NAMESPACE)
    return sorted(str(r["mid"]) for r in rows)


async def served_heads_at(
    org: str,
    idents: Sequence[tuple[str, str, str, str, str]],
    *,
    label: LabelScope,
    scope: ReadFilters,
) -> list[dict[str, Any]]:
    """The heads `label` serves at these identities of `org` (`_heads_at`) that lie inside
    the read scope `scope`, decoded (`decode_row`) with their typed columns laid over them:
    each row without its ciphertext and with no content key, so it is not opened and none
    of a sealed row's content fields (`CONTENT_FIELDS`) holds content."""
    select = f"{_HEAD_TYPED}, c.row - '{SEALED}' AS row"
    rows = await _heads_at(select, org, idents, label, scope)
    return [decode_row(typed_over(r["row"], r)) for r in rows]


async def served_versions_at(
    org: str, idents: Sequence[tuple[str, str, str, str, str]], label: LabelScope
) -> dict[tuple[str, str, str, str, str], tuple[int, bool]]:
    """The version of the head `label` serves at each of these identities of `org`
    (`_heads_at`), whoever it is of, and whether that head is redacted; an identity it
    serves no head at is absent. What a report that read ClickHouse compares its rows
    with: a redaction keeps a head's version, so the version alone does not show one."""
    select = (
        "c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, c.version, "
        "c.row->>'redacted_at' IS NOT NULL AS redacted"
    )
    rows = await _heads_at(select, org, idents, label, WHOLE_NAMESPACE)
    return {
        (r["namespace"], r["agent"], r["user_id"], r["session_id"], r["memory_key"]): (
            int(r["version"]),
            bool(r["redacted"]),
        )
        for r in rows
    }


# A stored memory row as a link names it: its (namespace, agent, user_id, session_id,
# memory_key), then its memory id.
type _HeldAt = tuple[str, str, str, str, str, str]


async def _heads_holding_at(
    select: str,
    org: str,
    memories: Sequence[_HeldAt],
    label: LabelScope,
    scope: ReadFilters,
    *,
    keep: _Kept,
) -> list[Any]:
    """`select`, a head's typed columns among it, of the heads of `org` at `memories` that
    hold the id named with their identity, inside `label` and `scope`, those `keep` names
    (`_heads_at`). The statement keeps the heads at the identities that hold any of the
    ids; a head that holds an id named with another identity is dropped here."""
    asked = {(*m[:5], str(UUID(m[5]))) for m in memories}
    rows = await _heads_at(
        select,
        org,
        sorted({m[:5] for m in asked}),
        label,
        scope,
        keep=keep,
        holding=sorted({m[5] for m in asked}),
    )
    return [r for r in rows if (*identity_key(r)[1:], str(r["memory_id"])) in asked]


async def heads_holding_at(
    org: str, memories: Sequence[_HeldAt], *, label: LabelScope, scope: ReadFilters
) -> list[dict[str, Any]]:
    """The heads of `org` at these (namespace, agent, user_id, session_id, memory_key,
    memory_id) that hold the id named with their identity, opened and decoded
    (`decode_head`): a deleted head and one of any status too, inside `label` and the read
    scope `scope` (`_heads_holding_at`)."""
    rows = await _heads_holding_at(HEAD_COLUMNS, org, memories, label, scope, keep="any")
    return [decode_head(r) for r in rows]


async def listed_heads_holding_at(
    org: str, memories: Sequence[_HeldAt], *, label: LabelScope
) -> list[dict[str, Any]]:
    """The heads of `org` at these (namespace, agent, user_id, session_id, memory_key,
    memory_id) that hold the id named with their identity and that `label` serves where a
    file listing shows them, whoever they are of (`_heads_holding_at`): one at most for
    each of `memories`. Each is decoded as `served_heads_at` decodes a head: without its
    ciphertext and with no content key, so no sealed content is opened."""
    select = f"{_HEAD_TYPED}, c.row - '{SEALED}' AS row"
    rows = await _heads_holding_at(select, org, memories, label, WHOLE_NAMESPACE, keep="listed")
    return [decode_row(typed_over(r["row"], r)) for r in rows]


async def key_rows_left(keys: Sequence[IdentityKey]) -> dict[str, int]:
    """The rows of exact keys still in `memory_current` (a deleted head too) and
    `memory_journal`, by table; a table with none is absent."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    journal = (
        "SELECT count(*) FROM loom.memory_journal j JOIN unnest($1::text[], $2::text[], "
        "$3::text[], $4::text[], $5::text[], $6::text[]) "
        "AS k(org, namespace, agent, user_id, session_id, memory_key) "
        "USING (org, namespace, agent, user_id, session_id, memory_key)"
    )
    args = _key_arrays(keys)
    counts = {
        "memory_current": await pg.fetchval("SELECT count(*) " + _EXACT_KEYS, *args),
        "memory_journal": await pg.fetchval(journal, *args),
    }
    return {table: int(n) for table, n in counts.items() if n}


def _holds_text(row: str) -> str:
    """The predicate that the stored row `row` (a jsonb expression) still holds its text:
    it is not redacted. Every stored row holds its content sealed, and a redaction seals the
    cleared content in its place. A row an `anonymize` expiry stamped is redacted too and
    is not counted here."""
    return f"({row}->>'redacted_at' IS NULL)"


# The current heads and the journal revisions of exact keys, each at or below its bound,
# and the journal revisions of exact (key, memory_id, version) revisions.
_BOUND_KEYS = (
    "JOIN unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[], "
    "$7::bigint[]) AS k(org, namespace, agent, user_id, session_id, memory_key, bound) "
    "USING (org, namespace, agent, user_id, session_id, memory_key)"
)
_JOURNAL_REVISIONS = (
    "FROM loom.memory_journal j JOIN unnest($1::text[], $2::text[], $3::text[], $4::text[], "
    "$5::text[], $6::text[], $7::uuid[], $8::bigint[]) "
    "AS k(org, namespace, agent, user_id, session_id, memory_key, memory_id, version) "
    "USING (org, namespace, agent, user_id, session_id, memory_key, memory_id, version)"
)


async def text_left(
    ends: Sequence[tuple[IdentityKey, int]], versions: Sequence[tuple[IdentityKey, str, int]] = ()
) -> dict[str, int]:
    """What a redaction left on the authority, by table: of each key of `ends` (erased
    whole, with the version that ended its judged head), its head in `memory_current`
    while that is at or below the version and not deleted or holding its text, and each
    `memory_journal` revision of it at or below the version holding its text (a later
    write is not the erasure's); of `versions` ((key, memory_id, version) a scrub named),
    each of those revisions holding its text: one statement a table, however many keys.
    A table with none is absent."""
    ends = [e for e in ends if not pg.unstorable_key(e[0])]
    versions = [v for v in versions if not pg.unstorable_key(v[0])]
    holds = _holds_text(_PAYLOAD_ROW)
    counts: dict[str, int] = defaultdict(int)
    if ends:
        args = [*_key_arrays([k for k, _e in ends]), [int(e) for _k, e in ends]]
        counts["memory_current"] += await pg.fetchval(
            f"SELECT count(*) FROM loom.memory_current c {_BOUND_KEYS} "
            f"WHERE c.version <= k.bound "
            f"AND (c.row->>'tombstoned_at' IS NULL OR {_holds_text('c.row')})",
            *args,
        )
        counts["memory_journal"] += await pg.fetchval(
            f"SELECT count(*) FROM loom.memory_journal j {_BOUND_KEYS} "
            f"WHERE j.version <= k.bound AND {holds}",
            *args,
        )
    if versions:
        counts["memory_journal"] += await pg.fetchval(
            f"SELECT count(*) {_JOURNAL_REVISIONS} WHERE {holds}",
            *_key_arrays([k for k, _m, _v in versions]),
            [UUID(str(m)) for _k, m, _v in versions],
            [int(v) for _k, _m, v in versions],
        )
    return {table: int(n) for table, n in counts.items() if n}


async def tagged_left(org: str, namespace: str, keys: Sequence[str], tags: Sequence[str]) -> int:
    """The live heads of `keys` under either name of `namespace` (`naming.key_names`: a
    labelled write stores a head in the derived shadow), any writer's, whose tags still
    hold one of `tags`: what a tag clear left on the authority."""
    wanted = sorted({k for k in keys if not pg.unstorable(k)})
    tags = sorted({t for t in tags if not pg.unstorable(t)})
    names = [n for n in key_names(namespace) if not pg.unstorable((org, n))]
    if not wanted or not tags or not names:
        return 0  # Postgres holds no such head
    return int(
        await pg.fetchval(
            "SELECT count(*) FROM loom.memory_current WHERE org = $1 "
            "AND namespace = ANY($2::text[]) "
            "AND memory_key = ANY($3::text[]) AND row->>'tombstoned_at' IS NULL "
            "AND row->'tags' ?| $4::text[]",
            org,
            names,
            wanted,
            tags,
        )
    )


# Only a head holding one of the two texts can answer, so no other head's row is read.
_PAIR_HELD = (
    "SELECT 1 FROM loom.memory_current "
    "WHERE org = $1 AND namespace = $2 AND memory_key IN ($3, $4) "
    "AND content_sha256 IN ($5, $6) "
    "AND row->>'tombstoned_at' IS NULL "
    "AND coalesce(row->>'status', 'active') IN ('active', 'conflicted') "
    "GROUP BY agent, user_id, session_id "
    "HAVING bool_or(memory_key = $3 AND content_sha256 = $5) "
    "AND bool_or(memory_key = $4 AND content_sha256 = $6) LIMIT 1"
)


async def pair_still_held(
    org: str, namespace: str, key_a: str, sha256_a: str, key_b: str, sha256_b: str
) -> bool:
    """`conflicts.pair_still_held` from the authority: whether one writer identity's live
    heads under the two keys hold these two content hashes. Read durably, since the answer
    decides the hashes `conflicts.resolve` writes to ClickHouse."""
    if pg.unstorable([org, namespace, key_a, key_b, sha256_a, sha256_b]):
        return False  # Postgres holds no such text, so no head holds it
    args = (org, namespace, key_a, key_b, sha256_a, sha256_b)
    return bool(await _read(_PAIR_HELD, *args, durable=True))


# Whether head `c` is a procedure, from its memory type, which a row stores plain.
_PROCEDURAL = "c.row->>'memory_type' = 'procedural'"
# `guidance_heads`' read: a procedure's row whole with its content key, for its body; of
# another head, its row without the ciphertext and no key, so it is not opened.
_GUIDANCE_HEADS = (
    f"SELECT {_HEAD_TYPED}, {_PROCEDURAL} AS procedural, "
    f"CASE WHEN {_PROCEDURAL} THEN c.row ELSE c.row - '{SEALED}' END AS row, "
    f"CASE WHEN {_PROCEDURAL} THEN {key_sql('c')} END AS content_key {_EXACT_KEYS}"
)


async def guidance_heads(
    keys: Sequence[IdentityKey], columns: tuple[str, ...]
) -> dict[IdentityKey, dict[str, Any]]:
    """Current-head evidence and procedure lifecycle fields for authorized exact identities,
    whatever the request may read (`reads.judged_heads`): only a procedure's row is opened,
    so `columns` may hold no sealed field."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    return _guidance_evidence(await pg.fetch(_GUIDANCE_HEADS, *_key_arrays(keys)), columns)


async def guidance_heads_in(
    org: str, keys: Sequence[IdentityKey], columns: tuple[str, ...], *, requested: bool = False
) -> dict[IdentityKey, dict[str, Any]]:
    """`guidance_heads` of the heads of `keys`, each of `org`, the request may read, as
    `reads.guidance_heads` reads them from ClickHouse: under the request's label scope of
    the targets of the keys' namespaces (`naming.target_of`), on `loom.memory`'s rules,
    and with the versions an open publication request lets in only with `requested`."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    args: list[Any] = [*_key_arrays(keys)]
    where = await label_scope.where_pg(
        args,
        org=org,
        targets={target_of(k[1]) for k in keys},
        alias="c",
        table="loom.memory",
        requested=requested,
    )
    return _guidance_evidence(await pg.fetch(f"{_GUIDANCE_HEADS}WHERE {where}", *args), columns)


def _guidance_evidence(
    rows: Sequence[Mapping[str, Any]], columns: tuple[str, ...]
) -> dict[IdentityKey, dict[str, Any]]:
    """`columns` and the procedure fields of each head `_GUIDANCE_HEADS` read."""
    evidence = {}
    for row in rows:
        if row["procedural"]:
            decoded = decode_head(row)
        else:
            decoded = decode_row(typed_over(row["row"], row))
        metadata = {c: decoded[c] for c in columns if c in decoded}
        fields = _procedure_fields(decoded)
        if fields is not None:
            metadata["procedure_fields"] = fields
        evidence[identity_key(row)] = metadata
    return evidence


def _procedure_fields(row: Mapping[str, Any]) -> str | None:
    """`guidance_heads`' procedure fields of a head: a procedure's whole body, opened,
    which the classifier reads as it reads the capped fields ClickHouse selects
    (`sql.PROCEDURE_GUIDANCE_FIELDS`)."""
    if row.get("memory_type") != "procedural":
        return None
    body = served_row_value(row)
    return json.dumps(body) if isinstance(body, dict) else None


async def heads_on_connection(
    conn: Any,
    keys: Sequence[IdentityKey],
    *,
    lock: bool = False,
    max_value_chars: int | None = None,
) -> dict[IdentityKey, dict[str, Any]]:
    """Recheck heads while the caller holds scope locks on this connection."""
    if not keys:
        return {}
    sql = _HEADS_BY_KEYS
    args: list[Any] = _key_arrays(keys)
    if max_value_chars is not None:
        sql += " WHERE " + _VALUE_WITHIN
        args.append(max_value_chars)
    if lock:
        sql += " " + _KEY_ORDER + " FOR UPDATE OF c"
    rows = await conn.fetch(sql, *args)
    if lock:
        rows = await _with_keys(conn, rows)
    return {identity_key(r): _counted(r) for r in rows}


async def heads_owing(
    keys: Sequence[IdentityKey], *, durable: bool = False
) -> dict[IdentityKey, tuple[dict[str, Any], int]]:
    """The heads of exact keys, deleted ones included, each with the targets its own
    delivery still owes (0 once settled); a key with none is absent. `durable`: read for
    ClickHouse (`_read`)."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    rows = await _read(_HEADS_OWING, *_key_arrays(keys), durable=durable)
    return {identity_key(r): (_counted(r), int(r["owed"])) for r in rows}


async def keys_owed_document(keys: Sequence[IdentityKey]) -> set[IdentityKey]:
    """Which of these exact keys' heads a delivery still owes ClickHouse a search document
    (`_KEYS_OWED_DOCUMENT`), in one read for the batch: the document is its publisher's
    to store until that target is complete."""
    unique = list(dict.fromkeys(k for k in keys if not pg.unstorable(k)))
    if not unique:
        return set()
    owed: set[IdentityKey] = set()
    # One key can have many pending revisions, each carrying a full memory.
    async with pg.transaction() as conn:
        async for row in conn.cursor(_KEYS_OWED_DOCUMENT, *_key_arrays(unique), prefetch=32):
            key = identity_key(row)
            if key in owed:
                continue
            if row["own"] or (
                row["revision"] is not None
                and row["content_key"] is not None
                and open_row(row["head"], row["content_key"]).get("applies_when", [])
                == open_row(row["revision"], row["content_key"]).get("applies_when", [])
            ):
                owed.add(key)
                if len(owed) == len(unique):
                    break
    return owed


async def head_by_id(
    memory_id: str,
    *,
    scope: Any,
    org: str,
    namespace: str,
    include_tombstoned: bool = False,
    own_actor: str = "",
    at_key: KeyInNamespace | None = None,
) -> dict[str, Any] | None:
    """The head of (`org`, `namespace`) that carries `memory_id`, or None; None too for a
    head the request's label scope leaves out (`label_scope.where_pg`), unless
    `own_actor`, a write's writer, wrote it in the namespace's derived shadow. Of the
    namespace's head and its shadow's at one version, the namespace's own, whose name
    sorts first (the column compares bytes, `COLLATE "C"`), as ClickHouse's read answers
    that tie (`reads._row_by_id`)."""
    try:
        mid = UUID(memory_id)
    except ValueError:
        return None
    if pg.unstorable(org) or pg.unstorable(namespace):
        return None
    target = target_of(namespace) if at_key is not None else namespace
    args: list[Any] = [mid, org]
    where = "memory_id = $1 AND org = $2 AND " + await label_scope.where_pg(
        args, org=org, targets=[target], own_actor=own_actor, table="loom.memory"
    )
    if at_key is not None:
        if pg.unstorable(at_key):
            return None
        for column, value in zip(
            ("namespace", "agent", "user_id", "session_id", "memory_key"),
            (namespace, *at_key),
            strict=True,
        ):
            args.append(value)
            where += f" AND {column} = ${len(args)}"
    where += pg_scope_and(scope, args) + _live_sql(include_tombstoned, include_expired=True)
    row = await pg.fetchrow(
        _counted_pick(
            f"SELECT * FROM loom.memory_current WHERE {where} "
            "ORDER BY version DESC, namespace LIMIT 1"
        ),
        *args,
    )
    return _counted(row) if row else None


async def revision_heads(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    peer_id: str | None,
    scope: ReadFilters,
) -> list[dict[str, Any]]:
    """The target and the peers it names, in the same snapshot. A conflict can
    already be visible to its writer before its projection reaches the queue. Of the
    namespace's head of an id and its shadow's at one version, the namespace's own, whose
    name sorts first (the column compares bytes, `COLLATE "C"`), as `head_by_id` answers
    that tie."""
    try:
        mid = UUID(memory_id)
    except ValueError:
        return []
    if pg.unstorable(org) or pg.unstorable(namespace) or pg.unstorable(peer_id or ""):
        return []
    args: list[Any] = [mid, org, peer_id or ""]
    names = await label_scope.where_pg(args, org=org, targets=[namespace], table="loom.memory")
    visible = (
        f"org = $2 AND {names}"
        + pg_scope_and(scope, args)
        + _live_sql(include_tombstoned=False, include_expired=True)
        + " AND row->>'sensitivity' IS DISTINCT FROM 'high'"
    )
    found = await pg.fetch(
        f"""
        WITH target AS (
            SELECT memory_id, row->'conflict_with' AS peers
            FROM loom.memory_current
            WHERE memory_id = $1 AND {visible}
            ORDER BY version DESC, namespace LIMIT 1
        ), wanted AS (
            SELECT memory_id FROM target
            UNION ALL
            SELECT p.mid::uuid FROM target, jsonb_array_elements_text(peers) AS p(mid)
            WHERE $3::text = '' OR p.mid = $3
        )
        SELECT {HEAD_COLUMNS} FROM (
            SELECT DISTINCT ON (memory_id) * FROM loom.memory_current
            WHERE memory_id IN (SELECT memory_id FROM wanted) AND {visible}
            ORDER BY memory_id, version DESC, namespace
        ) c
        ORDER BY c.memory_id = $1 DESC, c.row->>'created_at' DESC, c.memory_id
        """,
        *args,
    )
    return [decode_head(r) for r in found]


# A head of a person's kept version: its label holds a kept entry (`label_scope.holds_kept`).
_KEPT_HEAD_SQL = (
    "EXISTS (SELECT 1 FROM jsonb_array_elements_text(row->'input_namespaces') AS e(entry) "
    "WHERE starts_with(e.entry, $4) AND right(e.entry, $6) = $5)"
)


async def heads_by_ids(
    org: str, namespace: str, memory_ids: Sequence[str], *, shared: bool = False
) -> dict[str, dict[str, Any]]:
    """`head_by_id` over the whole namespace for many canonical ids, in one statement:
    each live id's head, keyed by the id; with `shared`, its newest head that is no
    person's kept version (`_KEPT_HEAD_SQL`)."""
    if not memory_ids or pg.unstorable(org) or pg.unstorable(namespace):
        return {}
    args: list[Any] = [[UUID(mid) for mid in memory_ids], org, namespace]
    kept = ""
    if shared:
        kept = f" AND NOT {_KEPT_HEAD_SQL}"
        args += [
            label_scope.PERSON_ENTRY_PREFIX,
            label_scope.KEPT_SUFFIX,
            len(label_scope.KEPT_SUFFIX),
        ]
    rows = await pg.fetch(
        _counted_pick(
            "SELECT DISTINCT ON (memory_id) * FROM loom.memory_current "
            "WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND namespace = $3"
            + _live_sql(include_tombstoned=False, include_expired=True)
            + kept
            + " ORDER BY memory_id, version DESC"
        ),
        *args,
    )
    return {str(r["memory_id"]): _counted(r) for r in rows}


async def heads_of_ids(
    org: str, namespace: str, memory_ids: Sequence[str], *, include_tombstoned: bool = False
) -> list[dict[str, Any]]:
    """Every head that holds one of many canonical ids in the namespace, one per identity
    and key, in one statement: `heads_by_ids` keeps the newest of an id a restore wrote at
    another agent, or filed under its person, beside its version there. A deleted head is
    read too with `include_tombstoned`."""
    if not memory_ids or pg.unstorable(org) or pg.unstorable(namespace):
        return []
    rows = await pg.fetch(
        _counted_pick(
            "SELECT * FROM loom.memory_current "
            "WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND namespace = $3"
            + _live_sql(include_tombstoned=include_tombstoned, include_expired=True)
            + " ORDER BY memory_id, agent, user_id, session_id, memory_key"
        ),
        [UUID(mid) for mid in memory_ids],
        org,
        namespace,
    )
    return [_counted(r) for r in rows]


async def scoped_heads_by_ids(
    org: str, namespace: str, label: Any, memory_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """`heads_by_ids` under each name of `label`'s key (`label_scope.pg_key`), the scope of
    `namespace`: the live head of each key that holds one of the ids, in the namespace and
    in each derived shadow the scope reads, for the caller to judge by
    `label_scope.admits`, in one statement. Every key's head is returned, as the ClickHouse
    read returns them: a person's kept version keeps the memory's id beside the shared
    version, under another key of the same name."""
    if not memory_ids or pg.unstorable(org) or pg.unstorable(namespace):
        return []
    args: list[Any] = [[UUID(mid) for mid in memory_ids], org]
    names = label_scope.pg_key(label, label_scope.binder(args), table="loom.memory")
    rows = await pg.fetch(
        _counted_pick(
            "SELECT * FROM loom.memory_current "
            f"WHERE memory_id = ANY($1::uuid[]) AND org = $2 AND {names}"
            + _live_sql(include_tombstoned=False, include_expired=True)
        ),
        *args,
    )
    return [_counted(r) for r in rows]


async def head_keys_by_ids(
    org: str, namespace: str, memory_ids: Sequence[str]
) -> dict[str, set[str]]:
    """Every key at which the authority holds a head of each of `memory_ids` in
    `namespace`, a tombstoned or expired one too, keyed by the id: what a delete by
    (namespace, id) takes (`delete_pg_memory_keys`). One statement."""
    if not memory_ids or pg.unstorable(org) or pg.unstorable(namespace):
        return {}
    rows = await pg.fetch(
        "SELECT memory_id, memory_key FROM loom.memory_current "
        "WHERE org = $1 AND memory_id = ANY($2::uuid[]) AND namespace = $3",
        org,
        [UUID(mid) for mid in memory_ids],
        namespace,
    )
    out: dict[str, set[str]] = {}
    for r in rows:
        out.setdefault(str(r["memory_id"]), set()).add(str(r["memory_key"]))
    return out


async def live_versions_by_ids(
    org: str, namespace: str, memory_ids: Sequence[str], *, scope: Any
) -> dict[str, int]:
    """The version of the head `head_by_id` picks for each id inside `scope`, keyed by
    the id, in one statement. An id with no head, whose head is past its expiry, or
    whose head the request's label scope leaves out, is absent: a read by id serves none
    of them, and an older copy of the id under another key does not stand in for the
    expired head, nor does its shadow's head at the version of the namespace's own
    (`head_by_id`'s order)."""
    ids = [UUID(mid) for mid in memory_ids]
    if not ids or pg.unstorable(org) or pg.unstorable(namespace):
        return {}
    args: list[Any] = [ids, org]
    where = "memory_id = ANY($1::uuid[]) AND org = $2"
    where += " AND " + await label_scope.where_pg(
        args, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    where += pg_scope_and(scope, args) + _live_sql(include_tombstoned=False, include_expired=True)
    rows = await pg.fetch(
        f"SELECT DISTINCT ON (memory_id) memory_id, version, {_EXPIRED} AS expired "
        f"FROM loom.memory_current WHERE {where} ORDER BY memory_id, version DESC, namespace",
        *args,
    )
    return {str(r["memory_id"]): int(r["version"]) for r in rows if not r["expired"]}


async def _newest_in_scope(
    columns: str,
    org: str,
    namespaces: Sequence[str],
    memory_ids: Sequence[str],
    *,
    scope: Any,
    where: str = "",
    deleted: bool = False,
    requested: bool = True,
) -> list[Any]:
    """`columns` of the newest live head of each id in each namespace of `namespaces`'
    targets inside `scope` and the request's label scope (and `where`), the caller's own
    heads of a set read on those heads alone by `actor`: a namespace is scoped by its
    target (`naming.target_of`), as a read by id scopes its row. The filters run before the
    pick, as ClickHouse's `LIMIT 1 BY` reads do: a newer copy of the id under another key
    that fails them hides no older one. `deleted` reads a deleted head too, picked only
    when the id has no live head there. `requested` False leaves out the versions open
    publication requests let in (`label_scope.without_requested`)."""
    nss = {target_of(n) for n in namespaces if not pg.unstorable(n)}
    if not memory_ids or not nss or pg.unstorable(org):
        return []
    args: list[Any] = [[UUID(mid) for mid in memory_ids], org]
    filters = (
        "memory_id = ANY($1::uuid[]) AND org = $2 AND "
        + await label_scope.where_pg(
            args, org=org, targets=nss, table="loom.memory", requested=requested
        )
        + pg_scope_and(scope, args)
        + _live_sql(include_tombstoned=deleted, include_expired=True)
        + where
    )
    live_first = "row->>'tombstoned_at' IS NOT NULL, " if deleted else ""
    return await pg.fetch(
        f"SELECT DISTINCT ON (namespace, memory_id) {columns} FROM loom.memory_current c "
        f"WHERE {filters} ORDER BY namespace, memory_id, {live_first}version DESC",
        *args,
    )


async def successor_heads(
    org: str, namespaces: Sequence[str], memory_ids: Sequence[str], *, scope: Any
) -> dict[tuple[str, str], tuple[str, bool]]:
    """The key of the newest head of each id under each of `namespaces`' targets inside
    `scope` (`_newest_in_scope`), a deleted one too, and whether it is live, keyed by
    (namespace, id): a superseded row's successor, whose id a reply names only to a caller
    who may read it (`dedup.superseded_successors`, `dedup.read_ids_in_scope`). Of an id
    held under two keys, the live head is picked before a deleted one."""
    rows = await _newest_in_scope(
        "namespace, memory_id, memory_key, row->>'tombstoned_at' IS NULL AS live",
        org,
        namespaces,
        memory_ids,
        scope=scope,
        deleted=True,
    )
    return {(r["namespace"], str(r["memory_id"])): (r["memory_key"], bool(r["live"])) for r in rows}


async def successor_ids(
    org: str, namespaces: Sequence[str], memory_ids: Sequence[str], *, scope: Any
) -> dict[tuple[str, str], str]:
    """The `superseded_by` id of the newest live `superseded` head of each id under each of
    `namespaces`' targets inside `scope` (`_newest_in_scope`), keyed by (namespace, id)
    (`dedup.successor_ids`)."""
    rows = await _newest_in_scope(
        "namespace, memory_id, coalesce(row->>'superseded_by', '') AS superseded_by",
        org,
        namespaces,
        memory_ids,
        scope=scope,
        where=" AND row->>'status' = 'superseded'",
    )
    return {(r["namespace"], str(r["memory_id"])): r["superseded_by"] for r in rows}


async def active_heads_by_ids(
    org: str, namespaces: Sequence[str], memory_ids: Sequence[str], *, scope: Any
) -> list[dict[str, Any]]:
    """The newest live `active` head of each id under each of `namespaces`' targets inside
    `scope` (`_newest_in_scope`): the canonical that takes a hidden duplicate's slot
    (`dedup.canonical_rows_by_ids`)."""
    rows = await _newest_in_scope(
        HEAD_COLUMNS,
        org,
        namespaces,
        memory_ids,
        scope=scope,
        where=" AND coalesce(row->>'status', 'active') = 'active'",
    )
    return [decode_head(r) for r in rows]


async def source_heads_by_ids(
    org: str, namespace: str, memory_ids: Sequence[str], *, scope: Any
) -> list[dict[str, Any]]:
    """The newest live head of each id under `namespace` or its derived shadow inside
    `scope` and the request's label scope, whatever its expiry, with no version an open
    publication request lets in and no `high` head, both left out before the pick
    (`_newest_in_scope`): the source memories a derived row's links cite, which
    `memory.evidence` serves as ClickHouse's read of them selects them
    (`evidence_reads._source_heads`). An id held under both names answers with its newer
    head, the target's at one version, as there."""
    rows = await _newest_in_scope(
        HEAD_COLUMNS,
        org,
        [namespace],
        memory_ids,
        scope=scope,
        where=" AND row->>'sensitivity' IS DISTINCT FROM 'high'",
        requested=False,
    )
    # The newer head of an id first, and at one version the one under the lesser name, the
    # target's, as ClickHouse's read orders them.
    heads = sorted(map(decode_head, rows), key=lambda h: (-h["version"], h["namespace"]))
    newest: dict[str, dict[str, Any]] = {}
    for head in heads:
        newest.setdefault(head["memory_id"], head)
    return list(newest.values())


async def superseded_heads(org: str, rows: Sequence[RowKey], *, scope: Any) -> list[dict[str, Any]]:
    """The live `superseded` head of each row a search pooled in `scope` and the request's
    label scope: its identity, the `superseded_by` id and when it was retired
    (`invalid_at`, else `updated_at`, else `created_at`)."""
    keys = sorted({(org, *r) for r in rows if r.memory_key and not pg.unstorable((org, *r))})
    if not keys:
        return []
    args: list[Any] = _key_arrays(keys)
    targets = {target_of(ns) for _, ns, *_ in keys}
    in_label = await label_scope.where_pg(
        args, org=org, targets=targets, alias="c", table="loom.memory"
    )
    found = await pg.fetch(
        "SELECT c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, "
        "coalesce(c.row->>'superseded_by', '') AS superseded_by, "
        "coalesce(c.row->>'invalid_at', c.row->>'updated_at', c.row->>'created_at') "
        "AS superseded_at"
        + _EXACT_KEYS
        + "WHERE c.row->>'tombstoned_at' IS NULL AND c.row->>'status' = 'superseded'"
        + f" AND {in_label}"
        + pg_scope_and(scope, args),
        *args,
    )
    return [{**r, "superseded_at": datetime.fromisoformat(r["superseded_at"])} for r in found]


async def heads_holding_ids(org: str, memory_ids: Sequence[str]) -> list[dict[str, Any]]:
    """Every head of `org` that holds one of `memory_ids`, a deleted one included, through
    `memory_current_by_id`. Read durably (`_read`): the code-link worker writes ClickHouse
    links from it."""
    if not memory_ids or pg.unstorable(org):
        return []
    rows = await _read(
        f"SELECT {HEAD_COLUMNS} FROM loom.memory_current c "
        "WHERE c.org = $1 AND c.memory_id = ANY($2::uuid[])",
        org,
        sorted({UUID(mid) for mid in memory_ids}),
        durable=True,
    )
    return [decode_head(r) for r in rows]


_HEADS_HOLDING_IDS_IN = (
    f"SELECT {HEAD_COLUMNS} FROM unnest($1::text[], $2::text[], $3::uuid[]) "
    "AS k(org, namespace, memory_id) "
    # each triple's heads through `memory_current_by_id`; OFFSET 0 keeps the planner
    # from turning the probe into a join that may hash every head
    "CROSS JOIN LATERAL (SELECT * FROM loom.memory_current m WHERE m.org = k.org "
    "AND m.memory_id = k.memory_id AND m.namespace = k.namespace OFFSET 0) c"
)


def _id_triples(ids: Iterable[tuple[str, str, str]]) -> list[list[Any]]:
    """(org, namespace, memory_id) triples as the three arrays `_HEADS_HOLDING_IDS_IN`
    binds; [] when Postgres can hold none of them."""
    keys = sorted({(o, n, UUID(mid)) for o, n, mid in ids if not pg.unstorable([o, n])})
    return [[k[i] for k in keys] for i in range(3)] if keys else []


async def heads_holding_ids_in(ids: Sequence[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """`heads_holding_ids` for (org, namespace, memory_id) triples of any number of orgs,
    in one statement: every head of each triple's namespace that holds its id."""
    args = _id_triples(ids)
    if not args:
        return []
    rows = await _read(_HEADS_HOLDING_IDS_IN, *args, durable=True)
    return [decode_head(r) for r in rows]


async def linkable_ids(ids: Sequence[tuple[str, str]]) -> set[tuple[str, str]]:
    """Of these (org, memory_id) pairs, of any number of orgs, those a code link may name:
    a head holds the id that is not deleted and whose key does not start `obs:` (a raw
    tool observation). Read durably: ClickHouse deletes the links of the others."""
    keys = sorted({(o, UUID(mid)) for o, mid in ids if not pg.unstorable(o)})
    if not keys:
        return set()
    rows = await _read(
        "SELECT DISTINCT k.org, k.memory_id FROM unnest($1::text[], $2::uuid[]) "
        "AS k(org, memory_id) "
        # each pair's heads through `memory_current_by_id`, filtered outside the probe: an
        # EXISTS, or the filters inside it, lets the planner scan every live head instead
        "CROSS JOIN LATERAL (SELECT c.memory_key, c.row->>'tombstoned_at' AS gone "
        "FROM loom.memory_current c WHERE c.org = k.org AND c.memory_id = k.memory_id "
        "OFFSET 0) c WHERE c.gone IS NULL AND NOT starts_with(c.memory_key, 'obs:')",
        [k[0] for k in keys],
        [k[1] for k in keys],
        durable=True,
    )
    return {(str(r["org"]), str(r["memory_id"])) for r in rows}


# ---- the code-link worker's revisions (`server.memory.app.code_link_cursors`) ---------

# The namespaces whose revisions the link worker reads, on alias `g` of scope_generations:
# no policy scope ($1), and no deleted org (`org_registry.pg_refused_sql`, $2 empty).
_LINKED_SCOPES = "g.scope <> ALL($1::text[]) AND " + org_registry.pg_refused_sql("g.org", 2)


async def link_generations() -> tuple[dict[tuple[str, str], int], float]:
    """(org, namespace) -> generation of every namespace but a deleted org's, and Postgres's
    clock at the read (epoch seconds). Read durably: a link cursor set to a generation is
    never above what a failover keeps."""
    async with pg.durable_transaction() as conn:
        clock = await conn.fetchval("SELECT now()")
        rows = await conn.fetch(
            f"SELECT g.org, g.scope, g.generation FROM loom.scope_generations g "
            f"WHERE {_LINKED_SCOPES}",
            sorted(POLICY_SCOPE_NAMES),
            [],
        )
    return {(r["org"], r["scope"]): int(r["generation"]) for r in rows}, clock.timestamp()


@dataclass(frozen=True)
class LinkShare:
    """One namespace's share of a link page: the parked seqs its cursor lists, read first,
    then up to `share` revisions in all after the cursor's seq (`after`) and at or below
    its generation (`through`), from the journal rows stamped no earlier than an hour
    before the cursor's `at` (epoch seconds)."""

    org: str
    namespace: str
    after: int
    through: int
    share: int
    parked: tuple[int, ...] = ()
    at: float = 0.0


@dataclass(frozen=True)
class LinkRevision:
    org: str
    namespace: str
    seq: int
    memory_id: str
    committed_at: float  # epoch seconds
    parked: bool  # one of the cursor's listed parked seqs


@dataclass(frozen=True)
class LinkPage:
    """A link page: the revisions to link, the heads of their memories, the shares that
    left revisions unread (`full`), the commit time of each share's first revision after
    its cursor (`first_at`), and each share's journal floor (`floors`)."""

    revisions: list[LinkRevision]
    heads: list[dict[str, Any]]
    full: set[tuple[str, str]]
    first_at: dict[tuple[str, str], float]
    floors: dict[tuple[str, str], int]


# The journal rows a share reads (alias `x`): stamped no earlier than an hour before its
# cursor's `at`, since no transaction stays open an hour, and before an hour past this
# statement's start, so a copy a carry-forward stamped during the pass is read too. The
# partitions outside the bounds are left out of the read.
_STAMPED = (
    "j.committed_at >= to_timestamp(x.at) - interval '1 hour' "
    "AND j.committed_at < now() + interval '1 hour'"
)
# A revision's commit time. A carry-forward copies a row under its seq at its own time, and
# a seq is read from such a copy alone only at or below its namespace's floor, so there the
# row's `updated_at`, written with the commit, counts too.
_LINK_COMMITTED = (
    "least(j.committed_at, CASE WHEN j.seq <= x.floor "
    "THEN (j.payload->'row'->>'updated_at')::timestamp AT TIME ZONE 'UTC' END)"
)
_LINK_PAGE = (
    "SELECT x.org, x.namespace, x.floor, v.seq, v.memory_id, v.committed_at, "
    "false AS parked FROM (SELECT k.*, coalesce(f.through_seq, 0) AS floor "
    "FROM unnest($1::text[], $2::text[], $3::bigint[], $4::bigint[], $5::int[], "
    "$6::float8[]) AS k(org, namespace, after, through, n, at) "
    "LEFT JOIN loom.memory_journal_floor f "
    "ON (f.org, f.namespace) = (k.org, k.namespace)) x "
    # the oldest copy of each seq
    f"LEFT JOIN LATERAL (SELECT DISTINCT ON (j.seq) j.seq, j.memory_id, {_LINK_COMMITTED} "
    "AS committed_at FROM loom.memory_journal j WHERE j.org = x.org "
    "AND j.namespace = x.namespace AND j.seq > x.after AND j.seq <= x.through "
    f"AND {_STAMPED} ORDER BY j.seq, j.committed_at LIMIT x.n) v ON true "
    "UNION ALL "
    "SELECT x.org, x.namespace, NULL, v.seq, v.memory_id, v.committed_at, true "
    "FROM unnest($7::text[], $8::text[], $9::bigint[], $10::float8[]) "
    "AS x(org, namespace, seq, at) "
    "CROSS JOIN LATERAL (SELECT j.seq, j.memory_id, j.committed_at "
    "FROM loom.memory_journal j WHERE j.org = x.org AND j.namespace = x.namespace "
    f"AND j.seq = x.seq AND {_STAMPED} ORDER BY j.committed_at LIMIT 1) v"
)


async def link_page(shares: Sequence[LinkShare]) -> LinkPage:
    """A page of revisions of every namespace in `shares` and the heads of their memories,
    in one durable transaction: two statements, whatever the number of orgs. Each share
    reads its first `share` listed parked seqs, then its next revisions by seq, one more
    than it has room for: the share is full when that one came back, or when parked seqs
    are left. It also reads its namespace's journal floor, in the same statement as its
    rows, so a drop of the rows it misses has raised the floor it reads."""
    news: list[tuple[str, str, int, int, int, float]] = []
    parked: list[tuple[str, str, int, float]] = []
    room: dict[tuple[str, str], int] = {}
    full: set[tuple[str, str]] = set()
    for s in shares:
        pair = (s.org, s.namespace)
        parked += [(s.org, s.namespace, seq, s.at) for seq in s.parked[: s.share]]
        room[pair] = max(0, s.share - len(s.parked))
        if len(s.parked) > s.share:
            full.add(pair)  # parked seqs are left: no room for a revision after the cursor
        n = 0 if pair in full else room[pair] + 1
        news.append((s.org, s.namespace, s.after, s.through, n, s.at))
    async with pg.durable_transaction() as conn:
        rows = await conn.fetch(
            _LINK_PAGE,
            *[[n[i] for n in news] for i in range(6)],
            *[[p[i] for p in parked] for i in range(4)],
        )
        # a share's rows carry its floor, a parked seq's none
        floors = {
            (r["org"], r["namespace"]): int(r["floor"]) for r in rows if r["floor"] is not None
        }
        revisions: list[LinkRevision] = []
        first_at: dict[tuple[str, str], float] = {}
        taken: dict[tuple[str, str], int] = defaultdict(int)
        read = (r for r in rows if r["seq"] is not None)  # a share with none reads its floor
        for r in sorted(read, key=lambda r: (r["org"], r["namespace"], r["seq"])):
            pair = (r["org"], r["namespace"])
            rev = LinkRevision(
                pair[0], pair[1], int(r["seq"]), str(r["memory_id"]),
                r["committed_at"].timestamp(), bool(r["parked"]),
            )  # fmt: skip
            if not rev.parked:
                first_at.setdefault(pair, rev.committed_at)
                if taken[pair] == room[pair]:
                    full.add(pair)  # the one more: left for the next visit
                    continue
                taken[pair] += 1
            revisions.append(rev)
        args = _id_triples((r.org, r.namespace, r.memory_id) for r in revisions)
        heads = await conn.fetch(_HEADS_HOLDING_IDS_IN, *args) if args else []
    return LinkPage(revisions, [decode_head(h) for h in heads], full, first_at, floors)


@dataclass(frozen=True)
class LinkWatermark:
    """Where a namespace's link cursor may stand: its generation; its link watermark, the
    last seq below which every revision's memory row is in ClickHouse or parked; the
    commit time of the revision just above it when one is owed (`owed_at`); and its
    parked memory-row seqs at or below it, each with its commit time, in seq order."""

    org: str
    namespace: str
    generation: int
    watermark: int
    owed_at: float | None
    parked: tuple[tuple[int, float], ...]


def _watermarks_sql(source: str, limit_param: int) -> str:
    """The link watermarks of the namespaces `source` lists as (org, namespace, through),
    each capped at its `through`: one probe of memory_deliveries_owed and one of
    memory_deliveries_parked a namespace, each owing the memory row. Not `capture`'s
    published watermark, which waits for the search document too. A delivery's commit
    time is its stamp, or its row's `updated_at` when earlier: a carry-forward stamps a
    delivery later than its commit (as `oldest_owed_row_commit` counts it)."""
    deliveries = (
        "least(d.committed_at, (j.payload->'row'->>'updated_at')::timestamp AT TIME ZONE "
        f"'UTC') AS committed_at FROM loom.memory_deliveries d "
        f"LEFT JOIN loom.memory_journal j ON {_POINTED} "
        f"WHERE d.org = k.org AND d.namespace = k.namespace AND d.targets & {MEMORY_ROW} <> 0 "
    )
    return (
        f"WITH k AS ({source}) "
        "SELECT k.org, k.namespace, k.through, o.seq AS owed, o.committed_at AS owed_at, "
        "p.seqs, p.ats FROM k "
        f"LEFT JOIN LATERAL (SELECT d.seq, {deliveries}"
        f"AND {_OWED_DELIVERY} AND d.seq <= k.through ORDER BY d.seq LIMIT 1) o ON true "
        "LEFT JOIN LATERAL (SELECT array_agg(x.seq ORDER BY x.seq) AS seqs, "
        "array_agg(x.committed_at ORDER BY x.seq) AS ats FROM ("
        f"SELECT d.seq, {deliveries}AND {_PARKED_DELIVERY} "
        "AND d.seq <= coalesce(o.seq - 1, k.through) "
        f"ORDER BY d.seq LIMIT ${limit_param}) x) p ON true"
    )


async def link_watermarks(
    scopes: Sequence[tuple[str, str, int]] | None, limit: int
) -> tuple[list[LinkWatermark], float]:
    """The link watermark (`LinkWatermark`) of each (org, namespace, generation) of
    `scopes`, or with None of every namespace `link_generations` reads, at its generation
    now, and Postgres's clock at the read (epoch seconds). Up to `limit` parked seqs a
    namespace. One durable statement, whatever the number of namespaces."""
    if scopes is None:
        source = (
            "SELECT g.org, g.scope AS namespace, g.generation AS through "
            f"FROM loom.scope_generations g WHERE {_LINKED_SCOPES}"
        )
        args: list[Any] = [sorted(POLICY_SCOPE_NAMES), [], limit]
    else:
        source = (
            "SELECT * FROM unnest($1::text[], $2::text[], $3::bigint[]) "
            "AS u(org, namespace, through)"
        )
        args = [[s[i] for s in scopes] for i in range(3)] + [limit]
    async with pg.durable_transaction() as conn:
        clock = await conn.fetchval("SELECT now()")
        rows = await conn.fetch(_watermarks_sql(source, len(args)), *args)
    out = []
    for r in rows:
        through, owed = int(r["through"]), r["owed"]
        parked = zip(r["seqs"] or [], r["ats"] or [], strict=True)
        out.append(
            LinkWatermark(
                r["org"],
                r["namespace"],
                through,
                through if owed is None else int(owed) - 1,
                None if owed is None else r["owed_at"].timestamp(),
                tuple((int(seq), at.timestamp()) for seq, at in parked),
            )
        )
    return out, clock.timestamp()


async def head_seqs(org: str, namespace: str, memory_ids: Sequence[str]) -> dict[str, int]:
    """memory_id -> the seq of the newest head of `namespace` that holds it: the revision
    the namespace's link cursor must have passed for the memory to have been read."""
    if not memory_ids or pg.unstorable([org, namespace]):
        return {}
    rows = await pg.fetch(
        "SELECT memory_id, max(seq) AS seq FROM loom.memory_current "
        "WHERE org = $1 AND memory_id = ANY($2::uuid[]) AND namespace = $3 GROUP BY memory_id",
        org,
        sorted({UUID(mid) for mid in memory_ids}),
        namespace,
    )
    return {str(r["memory_id"]): int(r["seq"]) for r in rows}


async def high_entities_by_ids(
    org: str, namespace: str, memory_ids: Sequence[str]
) -> dict[str, list[str]]:
    """The entities of the newest `high` head of each id in (`org`, `namespace`), a deleted
    one included, keyed by the id. Read durably (`_read`): the answer decides which links
    ClickHouse deletes."""
    if not memory_ids or pg.unstorable(org) or pg.unstorable(namespace):
        return {}
    rows = await _read(
        f"SELECT DISTINCT ON (memory_id) memory_id, {fields_sql('c', ('entities',))} AS content, "
        f"{key_sql('c')} AS content_key FROM loom.memory_current c "
        "WHERE memory_id = ANY($1::uuid[]) AND org = $2 "
        "AND namespace = $3 AND row->>'sensitivity' = 'high' "
        "ORDER BY memory_id, version DESC",
        [UUID(mid) for mid in memory_ids],
        org,
        namespace,
        durable=True,
    )
    return {
        str(r["memory_id"]): open_row(r["content"], r["content_key"]).get("entities") or []
        for r in rows
    }


async def head_sensitivities(keys: Sequence[IdentityKey]) -> dict[IdentityKey, str]:
    """The live head's sensitivity per exact key, a key with none absent. Read durably
    (`_read`): the answer decides which copied vectors ClickHouse tombstones."""
    keys = [k for k in keys if not pg.unstorable(k)]
    if not keys:
        return {}
    rows = await _read(
        "SELECT c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, "
        "coalesce(c.row->>'sensitivity', '') AS sensitivity"
        + _EXACT_KEYS
        + "WHERE c.row->>'tombstoned_at' IS NULL",
        *_key_arrays(keys),
        durable=True,
    )
    return {identity_key(r): r["sensitivity"] for r in rows}


# The head fields a graph fence tests (`graph_holders`).
_FENCE_FIELDS = ("status", "tombstoned_at", "expires_at", "valid_to", "sensitivity", "entities")
# Stripping the nulls leaves a sparse field out, so `decode_row` sets its default.
_FENCE_HEAD_SQL = fields_sql("c", _FENCE_FIELDS)


def fence_head(stored: Mapping[str, Any], key: bytes | None) -> dict[str, Any]:
    """A stored head as a graph fence reads it, opened with its content key `key`: only
    `_FENCE_FIELDS`, a field left out at its default."""
    decoded = decode_stored(stored, key)
    return {f: decoded[f] for f in _FENCE_FIELDS}


async def heads_at_values(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, str]],
    *,
    key: tuple[str, str, str, str] | None = None,
) -> list[dict[str, Any]]:
    """The heads of (`org`, `namespace`) whose current value is one of `versions`
    ((memory_id, content_sha256) pairs), deleted ones included, each with only the
    fields a graph fence tests (`_FENCE_FIELDS`). `key` (agent, user_id, session_id,
    memory_key) narrows the read to that one row. A plain read (storage-authority.md,
    "Only durable revisions are published")."""
    if not versions or pg.unstorable((org, namespace, *(key or ()))):
        return []
    args: list[Any] = [org, namespace, [UUID(m) for m, _ in versions], [s for _, s in versions]]
    keyed = ""
    if key is not None:
        args += list(key)
        keyed = " AND c.agent = $5 AND c.user_id = $6 AND c.session_id = $7 AND c.memory_key = $8"
    rows = await pg.fetch(
        f"SELECT c.memory_id, c.content_sha256, {_FENCE_HEAD_SQL} AS head, "
        f"{key_sql('c')} AS content_key "
        "FROM loom.memory_current c "
        "JOIN unnest($3::uuid[], $4::text[]) AS v(memory_id, content_sha256) "
        "ON c.memory_id = v.memory_id AND c.content_sha256 = v.content_sha256 "
        f"WHERE c.org = $1 AND c.namespace = $2{keyed}",
        *args,
    )
    heads = []
    for r in rows:
        head = fence_head(r["head"], r["content_key"])
        head["memory_id"] = str(r["memory_id"])
        head["content_sha256"] = r["content_sha256"]
        heads.append(head)
    return heads


async def erased_ids(org: str, namespace: str, memory_ids: Sequence[str]) -> set[str]:
    """Which of these memories (canonical ids) an erasure removed from (org, namespace)
    while their deletion evidence is kept."""
    ids = [UUID(i) for i in memory_ids]
    if not ids or pg.unstorable(org) or pg.unstorable(namespace):
        return set()
    rows = await pg.fetch(
        "SELECT memory_id FROM loom.erased_memories "
        "WHERE org = $1 AND namespace = $2 AND memory_id = ANY($3::uuid[]) "
        "AND erased_at > now() - make_interval(hours => $4)",
        org,
        namespace,
        ids,
        settings.pg_erasure_evidence_hours,
    )
    return {str(r["memory_id"]) for r in rows}


async def profile_keys_built_from(
    org: str, namespace: str, user_id: str, memory_id: str
) -> list[dict[str, Any]]:
    """The user's profile keys with a revision in the journal built from `memory_id`,
    redacted or not, each with the newest such version: what a redaction of it reaches that
    ClickHouse may not hold yet (`redaction.profile_keys_built_from` adds ClickHouse's)."""
    try:
        mid = UUID(memory_id)
    except ValueError:
        return []
    if pg.unstorable(org) or pg.unstorable(namespace) or pg.unstorable(user_id):
        return []
    rows = await pg.fetch(
        f"SELECT agent, session_id, memory_key, max(version) AS newest {_PROFILE_ROWS} "
        "GROUP BY 1, 2, 3 ORDER BY 1, 2, 3",
        org,
        namespace,
        user_id,
        mid,
    )
    return [{**dict(r), "newest": int(r["newest"])} for r in rows]


@functools.cache
def _mark_sql() -> str:
    """One unconfirmed marker per cleared target ($5, a delivery's MEMORY_ROW and
    SEARCH_DOC bits) of each delivery ($1-$4), witnessed by the key and version of the
    journal row it points at (`unconfirmed.spec`), whose seq and commit time it keeps, and
    the writer the delivery names ($7); its search document's also by scope 'private' and
    the model it was built with ($6)."""

    def witness(table: str) -> str:
        given = {"scope": "'private'::text", "embedding_model": "d.model"}
        columns = unconfirmed.spec(table).columns
        return f"jsonb_build_array({', '.join(given.get(c) or f'j.{c}' for c, _ in columns)})"

    return (
        f"INSERT INTO {unconfirmed.TABLE} (org, namespace, tbl, witness, version, user_id, seq, "
        f"committed_at, actor) SELECT j.org, j.namespace, t.tbl, CASE t.bit WHEN {MEMORY_ROW} "
        f"THEN {witness('memory')} ELSE {witness('memory_embeddings')} END, j.version, "
        "j.user_id, j.seq, j.committed_at, d.actor FROM unnest($1::text[], $2::text[], "
        "$3::bigint[], $4::timestamptz[], $5::int[], $6::text[], $7::text[]) "
        "AS d(org, namespace, seq, committed_at, bits, model, actor) "
        f"JOIN loom.memory_journal j ON {_POINTED} "
        f"JOIN (VALUES ({MEMORY_ROW}, 'memory'), ({SEARCH_DOC}, 'memory_embeddings')) "
        "AS t(bit, tbl) ON d.bits & t.bit <> 0"
    )


# What `history_target` and `history_targets` read of a journal revision.
_HISTORY_TARGET_SELECT: Final = (
    "SELECT org, memory_id::text AS memory_id, namespace, agent, user_id, session_id, "
    f"memory_key, version, content_sha256, {_PAYLOAD_ROW}->>'redacted_at' AS redacted_at, "
    f"{_PAYLOAD_ROW}->>'expires_at' AS expires_at, {_PAYLOAD_ROW}->'tags' AS tags, "
    f"{_PAYLOAD_ROW}->>'source_trace' AS source_trace, "
    f"{_PAYLOAD_ROW}->>'memory_type' AS memory_type, "
    f"{_PAYLOAD_ROW}->'input_namespaces' AS input_namespaces, "
    f"{_PAYLOAD_ROW}->'reach_removed' AS reach_removed, "
    f"({_PAYLOAD_ROW}->>'label_set_id')::numeric AS label_set_id "
    "FROM loom.memory_journal WHERE org = $1 "
)


async def history_target(org: str, memory_id: str, version: int) -> dict[str, Any] | None:
    """The journal's revision `(memory_id, version)`, or None when the journal does not
    hold it (`history.find_history_target` then reads ClickHouse's): the key a redaction of
    it acts on and its label columns, delivered to ClickHouse or not. A namespace restored
    from another, or into itself under another agent, keeps the id under other keys and
    fresh versions, so the version names one row."""
    try:
        mid = UUID(memory_id)
    except ValueError:
        return None
    if pg.unstorable(org):
        return None
    r = await pg.fetchrow(
        _HISTORY_TARGET_SELECT + "AND memory_id = $2 AND version = $3 LIMIT 1",
        org,
        mid,
        version,
    )
    if r is None:
        return None
    return dict(r)


async def history_targets(org: str, spans: Sequence[tuple[str, int, int]]) -> list[dict[str, Any]]:
    """`history_target` of every journal revision each span `(memory_id, first, last)`
    names (each id a UUID): the revisions of the memory from version `first` to `last`,
    delivered to ClickHouse or not. The ids narrow the read by `memory_journal_by_id`: a
    semi-join on a range cannot be driven from its spans, so without them the org's whole
    journal would be scanned."""
    if pg.unstorable(org) or not spans:
        return []
    rows = await pg.fetch(
        _HISTORY_TARGET_SELECT + "AND memory_id = ANY($2::uuid[]) AND EXISTS (SELECT 1 FROM"
        " unnest($2::uuid[], $3::bigint[], $4::bigint[]) AS s(id, lo, hi)"
        " WHERE s.id = memory_id AND version BETWEEN s.lo AND s.hi)",
        org,
        [UUID(m) for m, _, _ in spans],
        [int(lo) for _, lo, _ in spans],
        [int(hi) for _, _, hi in spans],
    )
    return [dict(r) for r in rows]


async def copy_traces(key: IdentityKey, memory_id: str, first: int, last: int) -> set[str]:
    """The source traces of the journal's revisions of `memory_id` on `key` from version
    `first` to `last` (`history.copy_traces`)."""
    org, namespace, agent, user_id, session_id, memory_key = key
    rows = await pg.fetch(
        f"SELECT DISTINCT {_PAYLOAD_ROW}->>'source_trace' AS source_trace "
        "FROM loom.memory_journal WHERE org = $1 AND namespace = $2 AND user_id = $3 "
        "AND memory_id = $4 AND agent = $5 AND session_id = $6 AND memory_key = $7 "
        "AND version BETWEEN $8 AND $9",
        org,
        namespace,
        user_id,
        UUID(str(memory_id)),
        agent,
        session_id,
        memory_key,
        first,
        last,
    )
    return {r["source_trace"] or "" for r in rows}


async def status_before(
    key: IdentityKey, memory_id: str, version: int, *, skipping: tuple[str, ...]
) -> tuple[int, str, bool] | None:
    """The journal's newest revision of `key` holding `memory_id` below `version` whose
    status is not in `skipping`: its version, its status, and whether it answers
    `history.status_before` alone, which a revision above its namespace's journal floor
    does (every later revision of the key is in the journal too). None for none."""
    org, namespace, agent, user_id, session_id, memory_key = key
    status = f"coalesce({_PAYLOAD_ROW}->>'status', 'active')"
    r = await pg.fetchrow(
        f"SELECT version, {status} AS status, seq > {_floor('$1', '$2')} AS whole "
        "FROM loom.memory_journal WHERE org = $1 AND memory_id = $7 AND namespace = $2 "
        "AND agent = $3 AND user_id = $4 AND session_id = $5 AND memory_key = $6 "
        f"AND version < $8 AND {status} <> ALL($9::text[]) ORDER BY version DESC LIMIT 1",
        org,
        namespace,
        agent,
        user_id,
        session_id,
        memory_key,
        UUID(memory_id),
        version,
        list(skipping),
    )
    return None if r is None else (int(r["version"]), r["status"], bool(r["whole"]))


async def status_at_version(key: IdentityKey, memory_id: str, version: int) -> str | None:
    """The status of the journal's revision of `key` holding `memory_id` at `version`, as
    the request's label scope reads it (that of the name's target, over the payload's row,
    `label_scope.where_pg`); None where the journal holds no such revision the scope admits,
    as for one below its namespace's floor, which ClickHouse's history holds."""
    org, namespace, agent, user_id, session_id, memory_key = key
    if pg.unstorable([org, namespace]):
        return None
    args: list[Any] = [org, namespace, agent, user_id, session_id, memory_key]
    args += [UUID(memory_id), version]
    admitted = await label_scope.where_pg(
        args,
        org=org,
        targets=[target_of(namespace)],
        row=_PAYLOAD_ROW,
        table="loom.memory_versions",
    )
    r = await pg.fetchrow(
        f"SELECT coalesce({_PAYLOAD_ROW}->>'status', 'active') AS status "
        "FROM loom.memory_journal WHERE org = $1 "
        "AND (namespace, agent, user_id, session_id, memory_key) = ($2, $3, $4, $5, $6) "
        f"AND memory_id = $7 AND version = $8 AND {admitted} LIMIT 1",
        *args,
    )
    return None if r is None else str(r["status"])


async def revisions_at(
    org: str, namespace: str, read: Sequence[MemoryRow]
) -> dict[tuple[str, int], MemoryRow]:
    """These versions of `namespace`, read from ClickHouse's history, as the authority holds
    them, by `(memory_id, version)`: a redaction scrubs the journal and records itself in
    `memory_redactions` before it scrubs ClickHouse's copies, and an erasure removes the
    journal's rows and keeps the memory's id as deletion evidence. A version the journal
    does not hold because a drop took it (`_dropped_through`) serves ClickHouse's row,
    scrubbed when a redaction of it is recorded, and nothing while its memory's id is
    erased; one a failover lost is not served. A rollback reads one version a key, so each
    version is judged by its own memory's revisions alone: a lost version of a key written
    over a deleted memory, with no earlier revision of its memory above the floor, is served
    as one a drop took."""
    if pg.unstorable([org, namespace]):
        return {}
    # A key Postgres cannot store has no revision it holds.
    by_version = {
        (str(r.memory_id), int(r.version)): r
        for r in read
        if not pg.unstorable(key_in_namespace(r))
    }
    if not by_version:
        return {}
    dropped = _dropped_through("w", "w.memory_key", "ARRAY[w.memory_id]")
    rows = await pg.fetch(
        "SELECT w.memory_id::text AS wanted_id, w.version AS wanted_version, j.*, "
        "x.redacted_at AS redacted_at, x.reason AS redaction_reason, "
        "e.memory_id IS NOT NULL AS erased, "
        # Read only for a version the journal lacks.
        f"CASE WHEN j.row IS NULL THEN w.version <= {dropped} END AS dropped "
        "FROM unnest($3::uuid[], $4::bigint[], $6::text[], $7::text[], $8::text[], "
        "$9::text[]) AS w(memory_id, version, agent, user_id, session_id, memory_key) "
        f"LEFT JOIN LATERAL (SELECT {_JOURNAL} FROM loom.memory_journal j "
        "  WHERE j.org = $1 AND j.memory_id = w.memory_id AND j.namespace = $2 "
        "  AND j.version = w.version LIMIT 1) j ON true "
        "LEFT JOIN loom.memory_redactions x ON x.org = $1 AND x.memory_id = w.memory_id "
        "  AND x.version = w.version AND x.namespace = $2 "
        "LEFT JOIN loom.erased_memories e ON e.org = $1 AND e.namespace = $2 "
        "  AND e.memory_id = w.memory_id AND e.erased_at > now() - make_interval(hours => $5)",
        org,
        namespace,
        [UUID(m) for m, _v in by_version],
        [v for _m, v in by_version],
        settings.pg_erasure_evidence_hours,
        *[[key_in_namespace(r)[k] for r in by_version.values()] for k in range(4)],
    )
    out: dict[tuple[str, int], MemoryRow] = {}
    for r in rows:
        at = (r["wanted_id"], int(r["wanted_version"]))
        if r["row"] is not None:
            # Served only under the key ClickHouse's row names: a namespace restored into
            # itself holds the id under another key too.
            held = _hydrate(decode_head(r))
            if identity_key(held) == identity_key(by_version[at]):
                out[at] = held
        elif r["dropped"] and not r["erased"]:
            copy = by_version[at]
            out[at] = copy if r["redacted_at"] is None else _scrubbed(copy, r)
    return out


def _scrubbed(row: MemoryRow, redaction: Mapping[str, Any]) -> MemoryRow:
    """`row` with the text a redaction clears (`SCRUBBED`) cleared and its set-aside note
    tag dropped, and the redaction's time and reason from its `memory_redactions` row. A
    row an `anonymize` expiry stamped keeps its stored reason, as the authority's own rows
    of such a version do (`_scrubbed_row`)."""
    return row.model_copy(
        update={
            **deepcopy(SCRUBBED),
            "value": parse_memory_value(REDACTED_VALUE),
            "value_text": REDACTED_VALUE,
            "tags": [t for t in row.tags if not t.startswith(SET_ASIDE_NOTE)],
            "redacted_at": to_naive_utc_second(redaction["redacted_at"]),
            "redaction_reason": redacted_reason(
                row.redaction_reason, redaction["redaction_reason"]
            ),
        }
    )


async def live_heads(
    org: str, ids: Sequence[str], label: LabelScope, *, own_actor: str = ""
) -> list[IdHead]:
    """`reads.live_heads` from the authority: the head of each key of `org` that carries
    one of `ids`, deleted, rejected and redacted heads included, inside `label`
    (`label_scope.pg_namespaces`): its targets and their readable shadows, less the heads
    it leaves out, and with `own_actor`, a write's writer, its own shadow heads too. For
    an org-wide `label`, every namespace's heads, each with its label columns while
    `label` reads them, so `reads._readable` can judge each head by its own namespace's
    scope. An id that is no UUID and a name Postgres cannot store hold no row."""
    if len(ids) > LIVE_HEADS_IDS_MAX:
        raise ValueError(f"live_heads reads at most {LIVE_HEADS_IDS_MAX} ids a call")
    uuids: set[UUID] = set()
    for memory_id in ids:
        try:
            uuids.add(UUID(memory_id))
        except ValueError:
            continue
    if not uuids or pg.unstorable(org):
        return []
    args: list[Any] = [org, sorted(uuids)]
    sql = (
        "SELECT namespace, memory_id, row->>'tombstoned_at' AS deleted_at, "
        "coalesce(row->>'status', 'active') AS head_status, "
        "row->>'redacted_at' IS NOT NULL AS redacted"
    )
    if label.targets is None:
        columns = f", {_LABEL_FIELDS}" if label.reads_labels else ""
        sql += f"{columns} FROM loom.memory_current WHERE org = $1"
    else:
        storable = tuple(ns for ns in label.targets if not pg.unstorable(ns))
        if not storable:
            return []
        sql += " FROM loom.memory_current WHERE org = $1 AND " + label_scope.pg_namespaces(
            replace(label, targets=storable),
            label_scope.binder(args),
            own_actor=own_actor,
            table="loom.memory",
        )
    rows = await pg.fetch(
        sql + " AND memory_id = ANY($2::uuid[]) ORDER BY namespace, memory_id", *args
    )
    return [
        IdHead(
            namespace=str(r["namespace"]),
            memory_id=str(r["memory_id"]),
            # the ISO text the row holds, to the second (`encode_row`)
            tombstoned_at=datetime.fromisoformat(r["deleted_at"]) if r["deleted_at"] else None,
            status=str(r["head_status"]),
            redacted=bool(r["redacted"]),
            reach_removed=tuple(r.get("reach_removed") or ()),
            label_set_id=int(r.get("label_set_id") or 0),
            input_namespaces=tuple(r.get("input_namespaces") or ()),
        )
        for r in rows
    ]


# A head search may show: not rejected, and not labelled 'high' (no document of it is
# served, whatever ClickHouse still holds).
_SERVABLE = (
    " AND coalesce(c.row->>'status', 'active') <> 'rejected'"
    " AND coalesce(c.row->>'sensitivity', '') <> 'high'"
    # A scrubbed head keeps its hash, so a search document of its old text would still
    # match it.
    " AND c.row->>'redacted_at' IS NULL"
)


Writer = tuple[str, str, str, str]


async def chunk_heads(
    org: str, ids: Sequence[Writer], *, servable: bool = True
) -> tuple[dict[Writer, list[tuple[Any, str]]], set[Writer]]:
    """For these (namespace, agent, user_id, memory_key), the (value, memory_type) of each
    live head under any session: what a chunk of that writer is checked by. By default only
    the heads search serves: unexpired, servable, and inside the request's label scope,
    and apart the writers that hold a head under some session the scope leaves out,
    whatever it holds, deleted or expired too, or a move's deletion there whose key's head
    of that session under its other name (`naming.other_key_name`) is one the scope leaves
    out that is live or newer than the deletion, as `live_versions` reports a document's:
    what a passage whose row its hit does not name is judged by
    (`pg_validation.stale_flags`). A redaction (`servable` False) reads every live head,
    whatever its caller may read, and reports none apart."""
    if not ids:
        return {}, set()
    args: list[Any] = [
        org,
        *[[i[k] for i in ids] for k in range(4)],
        [other_key_name(i[0]) for i in ids],
    ]
    writer = (
        "c.org = $1 AND c.namespace = h.namespace AND c.memory_key = h.memory_key "
        "AND c.agent = h.agent AND c.user_id = h.user_id"
    )
    if servable:
        args.append(SUPERSEDED_TRACE)  # $7
        targets = {target_of(i[0]) for i in ids}
        in_label = await label_scope.where_pg(
            args, org=org, targets=targets, alias="c", table="loom.memory"
        )
        live = _live_sql(include_tombstoned=False, include_expired=False) + _SERVABLE
        live += f" AND {in_label}"
        in_other = await label_scope.where_pg(
            args, org=org, targets=targets, alias="o", table="loom.memory"
        )
        # Whether the writer holds a head the scope leaves out, or a move's deletion whose
        # key holds one under its other name, live or newer than the deletion: one index
        # probe a writer, which stops at the first, and which LIMIT 1 keeps from turning
        # into a join. The other name is probed under a move's deletion alone.
        apart_sql = (
            "LEFT JOIN LATERAL (SELECT true AS hidden FROM loom.memory_current c "
            f"WHERE {writer} AND (NOT coalesce({in_label}, false) OR "
            "(c.row->>'tombstoned_at' IS NOT NULL AND c.row->>'source_trace' = $7 "
            "AND EXISTS (SELECT 1 FROM loom.memory_current o WHERE o.org = $1 "
            "AND o.namespace = h.other AND o.agent = c.agent AND o.user_id = c.user_id "
            "AND o.session_id = c.session_id AND o.memory_key = c.memory_key "
            "AND (o.row->>'tombstoned_at' IS NULL OR o.version > c.version) "
            f"AND NOT coalesce({in_other}, false)))) LIMIT 1) w ON true "
        )
        hidden = "coalesce(w.hidden, false)"
    else:
        live = _live_sql(include_tombstoned=False, include_expired=True)
        apart_sql, hidden = "", "false"
    rows = await pg.fetch(
        "SELECT h.namespace, h.agent, h.user_id, h.memory_key, head.content, "
        "head.content_key, head.memory_type, h.hidden "
        # The writers with their probe, apart from their heads: OFFSET 0 keeps the planner
        # from joining the heads first and probing once a head.
        "FROM (SELECT h.namespace, h.agent, h.user_id, h.memory_key, "
        f"{hidden} AS hidden FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], "
        f"$6::text[]) AS h(namespace, agent, user_id, memory_key, other) {apart_sql}OFFSET 0) h "
        # Each writer's heads by index: a plain join may hash every head of the org.
        # OFFSET 0 keeps the planner from turning the probe back into that join.
        f"LEFT JOIN LATERAL (SELECT {fields_sql('c', ('value',))} AS content, "
        f"{key_sql('c')} AS content_key, c.row->>'memory_type' AS memory_type "
        f"FROM loom.memory_current c WHERE {writer}{live} OFFSET 0) head ON true",
        *args,
    )
    out: dict[Writer, list[tuple[Any, str]]] = {}
    apart: set[Writer] = set()
    for r in rows:
        key = (r["namespace"], r["agent"], r["user_id"], r["memory_key"])
        if r["hidden"]:
            apart.add(key)
        if r["content"] is None:
            continue  # the writer holds no head this read serves
        # As the writer cut it into chunks.
        value = parse_memory_value(open_row(r["content"], r["content_key"]).get("value"))
        out.setdefault(key, []).append((value, str(r["memory_type"] or "")))
    return out, apart


async def high_writers(org: str, ids: Sequence[Writer]) -> set[Writer]:
    """Those of these (namespace, agent, user_id, memory_key) that hold a live `high` head
    under some session: the writers whose long-value chunks a read of a chunk's text
    leaves out (`lookups.without_chunks_under_high`) and a chunk writer does not keep
    (`lookups.holds_high_head`). Every head of a writer counts, one its caller may not
    read too. A writer whose key Postgres cannot store holds no head."""
    ids = [i for i in ids if not pg.unstorable(i)]
    if not ids or pg.unstorable(org):
        return set()
    rows = await pg.fetch(
        "SELECT h.namespace, h.agent, h.user_id, h.memory_key "
        "FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) "
        "AS h(namespace, agent, user_id, memory_key) "
        # Each writer's heads by index, up to the first `high` one.
        "WHERE EXISTS (SELECT 1 FROM loom.memory_current c WHERE c.org = $1 "
        "AND c.namespace = h.namespace AND c.memory_key = h.memory_key "
        "AND c.agent = h.agent AND c.user_id = h.user_id "
        "AND c.row->>'tombstoned_at' IS NULL AND c.row->>'sensitivity' = 'high')",
        org,
        *[[i[k] for i in ids] for k in range(4)],
    )
    return {(r["namespace"], r["agent"], r["user_id"], r["memory_key"]) for r in rows}


@dataclass(frozen=True)
class ParentHead:
    """What the chunk leg judges a chunk's parent by (`parent_heads`). `deleted` holds too
    for a head the request's label scope leaves out: its chunks are not served either."""

    status: str
    deleted: bool


@dataclass(frozen=True)
class KeyHeads:
    """What a key's live heads inside a read's bounds say: their newest `temporal_anchor`
    and `valid_at`, the classes they store, and whether one of them is an `external` head
    no attestation covers."""

    temporal_anchor: datetime | None
    valid_at: datetime | None
    classes: tuple[str, ...]
    unattested_external: bool


@dataclass(frozen=True)
class ParentRead:
    """A `parent_heads` read: the head of each exact key that has one, and what the parent
    keys' live heads say."""

    heads: dict[RowKey, ParentHead]
    key_heads: dict[str, KeyHeads]


# 'head' rows: the heads of exact keys ($1..$6, `_EXACT_KEYS`), a head the label condition
# (`/*label*/`) leaves out read as deleted. 'key' rows: the newest dates, the classes and
# whether one is an `external` head that does not attest its content (`trust.attests`: an
# actor, and an attested hash that is set and equal to the content hash) over the live
# heads of keys $8 of org $7 inside the label condition and the read's bounds (`/*reach*/`).
_PARENT_HEADS = f"""
SELECT 'head' AS kind, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key,
       coalesce(c.row->>'status', 'active') AS status,
       c.row->>'tombstoned_at' IS NOT NULL OR NOT coalesce(/*label*/, false) AS deleted,
       NULL::timestamp AS temporal_anchor, NULL::timestamp AS valid_at,
       NULL::text[] AS classes, NULL::boolean AS unattested_external
{_EXACT_KEYS}
UNION ALL
SELECT 'key', NULL, NULL, NULL, NULL, c.memory_key, NULL, NULL,
       max((c.row->>'temporal_anchor')::timestamp), max((c.row->>'valid_at')::timestamp),
       array_agg(DISTINCT coalesce(c.row->>'source_class', '')),
       coalesce(bool_or(c.row->>'source_class' = 'external'
                        AND NOT coalesce(coalesce(c.row->>'verified_by', '') <> ''
                            AND coalesce(c.row->>'verified_sha256', '') NOT IN ('', '0')
                            AND c.row->>'verified_sha256' = c.content_sha256, false)),
                false)
FROM loom.memory_current c
WHERE c.org = $7 AND /*label*/ AND c.memory_key = ANY($8::text[])
  AND c.row->>'tombstoned_at' IS NULL/*reach*/
GROUP BY c.memory_key"""


def _user_session_and(
    args: list[Any], user_id: str | None, session_id: str | None, sessions: Sequence[str]
) -> str:
    """The ` AND` terms that keep a read of `loom.memory_current c` to a user, a session
    and a set of sessions, as `search_sql.user_session_bounds` spells them for ClickHouse;
    their values go on the end of `args`. None names every user or every session, and an
    empty `sessions` every session."""
    terms = ""
    for column, value in (("user_id", user_id), ("session_id", session_id)):
        if value is not None:
            args.append(value)
            terms += f" AND c.{column} = ${len(args)}"
    if sessions:
        args.append(list(sessions))
        terms += f" AND c.session_id = ANY(${len(args)}::text[])"
    return terms


def _parent_reach(
    args: list[Any],
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    sessions: Sequence[str],
    run_id: str | None,
) -> str:
    """The ` AND` terms that keep a read of `loom.memory_current c` (`parent_heads`' key
    heads, `usage_rows`, `newest_live_ids`) to the read's agent, user, session, session
    set and run; their values go on the end of `args`."""
    reach = ""
    if agent is not None:
        args.append(agent)
        reach = f" AND c.agent = ${len(args)}"
    reach += _user_session_and(args, user_id, session_id, sessions)
    if run_id is not None:
        # A row written for no run stores none (`SPARSE_DEFAULTS`).
        args.append(run_id)
        reach += f" AND coalesce(c.row->>'run_id', '-') = ${len(args)}"
    return reach


async def parent_heads(
    org: str,
    namespace: str,
    keys: Sequence[RowKey],
    memory_keys: Sequence[str],
    *,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    run_id: str | None,
) -> ParentRead:
    """What the chunk leg reads of its chunks' parents, in one statement, under the label
    scope of the request's read of `namespace`. `heads` holds the head of each row of
    `keys` in `org`, deleted ones included: a chunk's parent in the namespace the chunk is
    stored in (the target, or for a labelled row's chunks its shadow), as ClickHouse's
    `NOT IN loom.memory FINAL` reads it by the chunk's namespace. A key with no head is
    absent, and a head the request's label scope leaves out reads as deleted. `key_heads`
    holds, for each of `memory_keys`, the newest `temporal_anchor` and `valid_at`, the
    classes and whether one is an `external` head no attestation covers, over its live
    heads inside that scope and the read's bounds, as ClickHouse's parent-date join gives
    them; a key with no such head is absent. The bounds are `agent`, `user_id`,
    `session_id`, `session_ids` and `run_id`, each required: None names every agent,
    user, session or run and an empty `session_ids` every session, and a bound Postgres
    cannot store names no head."""
    exact = [(org, *k) for k in keys if not pg.unstorable((org, *k))]
    memory_keys = [k for k in memory_keys if not pg.unstorable(k)]
    sessions = pg.storable(session_ids)
    if pg.unstorable([agent, user_id, session_id, run_id]) or (session_ids and not sessions):
        memory_keys = []
    out = ParentRead({}, {})
    if (not exact and not memory_keys) or pg.unstorable([org, namespace]):
        return out
    args: list[Any] = [*_key_arrays(exact), org, memory_keys]
    in_label = await label_scope.where_pg(
        args, org=org, targets=[namespace], alias="c", table="loom.memory"
    )
    sql = _PARENT_HEADS.replace("/*label*/", in_label)
    # The bounds are on the key heads alone, and are bound only while a key is read:
    # with none, a bound Postgres cannot store is in no argument.
    reach = _parent_reach(args, agent, user_id, session_id, sessions, run_id) if memory_keys else ""
    sql = sql.replace("/*reach*/", reach)
    rows = await pg.fetch(sql, *args)
    for r in rows:
        if r["kind"] == "key":
            out.key_heads[r["memory_key"]] = KeyHeads(
                r["temporal_anchor"],
                r["valid_at"],
                tuple(r["classes"]),
                bool(r["unattested_external"]),
            )
        else:
            row = RowKey(r["namespace"], r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            out.heads[row] = ParentHead(str(r["status"]), bool(r["deleted"]))
    return out


async def usage_rows(
    org: str,
    namespaces: Sequence[str],
    memory_keys: Sequence[str],
    *,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    run_id: str | None,
) -> list[dict[str, Any]]:
    """`memory.search`'s `include_usage` rows from the heads, by (org, namespace,
    memory_key): for each (namespace, memory_key) with a live head, every live head's
    memory_id (`mids`), each head's (agent, user_id, memory_id) (`copies`) and the greatest
    `pinned`, `evidence_count` (a head's counter row's when greater) and
    `reinforcement_count` (`reinforcement_base`) over them. Only the heads of `agent`, of
    `user_id`, of `session_id`, of the sessions in `session_ids` and of `run_id` count
    when given (`_parent_reach`), inside the request's label scope with no version an open
    publication request lets in, which no search serves
    (`label_scope.without_requested`): the copies the reader may see. The five are
    required, so no caller counts every agent's, user's, session's or run's heads by
    leaving them out. A bound Postgres cannot store, or a set none of whose sessions it
    can store, names no head. None of those fields is sealed, so the rows are not opened."""
    namespaces = [ns for ns in namespaces if not pg.unstorable(ns)]
    memory_keys = [k for k in memory_keys if not pg.unstorable(k)]
    sessions = pg.storable(session_ids)
    if not namespaces or not memory_keys:
        return []
    if pg.unstorable([org, agent, user_id, session_id, run_id]):
        return []
    if session_ids and not sessions:
        return []
    args: list[Any] = [org, memory_keys]
    in_label = await label_scope.where_pg(
        args, org=org, targets=namespaces, alias="c", table="loom.memory", requested=False
    )
    where = (
        f"c.org = $1 AND {in_label} AND c.memory_key = ANY($2::text[])"
        " AND c.row->>'tombstoned_at' IS NULL"
    ) + _parent_reach(args, agent, user_id, session_id, sessions, run_id)
    # A field a row leaves out is at its default (`SPARSE_DEFAULTS`): 1 for evidence_count
    # and reinforcement_count, 0 for pinned. `pinned` is cast to boolean because writers
    # store it as 1 or as true.
    sql = f"""
SELECT c.namespace, c.memory_key, array_agg(c.memory_id::text) AS mids,
       array_agg(ARRAY[c.agent, c.user_id, c.memory_id::text]) AS copies,
       coalesce(bool_or((c.row->>'pinned')::boolean), false)::int AS pinned,
       max(greatest(coalesce((c.row->>'evidence_count')::bigint, 1), uc.folded_evidence))
         AS evidence_count,
       max(coalesce((c.row->>'reinforcement_count')::bigint, 1)) AS reinforcement_base
FROM loom.memory_current c {_COUNTERS}
WHERE {where}
GROUP BY c.namespace, c.memory_key"""
    # Each copy arrives as one (agent, user_id, memory_id) array of a two-dimensional one.
    return [
        {**dict(r), "copies": [tuple(copy) for copy in r["copies"]]}
        for r in await pg.fetch(sql, *args)
    ]


Doc = tuple[str, str, str, str, str, str, int, str]


async def live_versions(org: str, ids: Sequence[Doc]) -> tuple[set[Doc], set[Doc]]:
    """Of these (namespace, agent, user_id, session_id, memory_key, memory_type, version,
    content_sha256) of search documents, the ones whose key has a live head of that type
    ('': any) showing the document's content: the head is at or below the document's
    version (a writer lifts a document's version above a delete's), or the document
    carries the head's content hash, or the newest revision at or below its version holds
    that hash (a change of tags, confidence or expiry writes a revision with the same
    content). A document that carries its row's content hash ('': none read) is also
    refused unless the head holds that hash: the document of a commit a failover lost
    sits above a revision the journal still holds. A version of 0 (a leg that did not
    read it) is refused.

    The newest revision below the head is read from the journal, every partition of which
    a statement on it plans, so only for the documents the heads alone do not decide. One
    whose revisions at or below its version left the journal is kept, since the journal
    no longer tells its content: a later content change publishes a document of its own,
    which replaces it in ClickHouse.

    Apart, the documents whose head the request's label scope leaves out, whatever that
    head holds: such a key answers as one with no head, as a read by key answers it
    (`head_by_key`), so a document of an older revision does not stand in for it, and its
    caller is not told what the head holds. A key is one row across a target and its
    derived shadow (`labels.key_pair`): a labelled write stored under one name deletes the
    key's version under the other (`labels.supersede_other_name`), its deletion traced
    `labels.SUPERSEDED_TRACE`. So a document whose head is such a deletion is reported
    apart too when the key's other name (`naming.other_key_name`) holds a head the scope
    leaves out that is live, or newer than the deletion, whatever it holds, and a caller
    that does not read that write is not told such a key apart from one that still shows
    the document. Any other deletion the caller reads decides as it does with no other
    name, whatever that name holds."""
    if not ids:
        return set(), set()
    args: list[Any] = [
        org,
        *[[i[k] for i in ids] for k in range(6)],
        [int(i[6]) for i in ids],
        [i[7] for i in ids],
        [other_key_name(i[0]) for i in ids],
        SUPERSEDED_TRACE,
    ]
    targets = {target_of(i[0]) for i in ids}
    in_label = await label_scope.where_pg(
        args, org=org, targets=targets, alias="c", table="loom.memory"
    )
    rows = await pg.fetch(
        "SELECT h.namespace, h.agent, h.user_id, h.session_id, h.memory_key, h.memory_type, "
        "h.version, h.content_sha256, head.memory_id, head.version AS head_version, "
        "head.content_sha256 AS head_sha, head.admitted, other.hidden IS NOT NULL AS moved "
        "FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], $7::text[], "
        "$8::bigint[], $9::text[], $10::text[]) AS h(namespace, agent, user_id, session_id, "
        "memory_key, memory_type, version, content_sha256, other) "
        # One index probe a document for its head (the six columns are the primary key): a
        # plain join may hash every head of the org, and LIMIT 1 keeps the planner from
        # turning the probe back into that join. The head is read whatever it holds, so a
        # hidden one is told apart from one that shows no document.
        "CROSS JOIN LATERAL (SELECT c.memory_id, c.version, c.content_sha256, "
        f"coalesce({in_label}, false) AS admitted, "
        "coalesce(c.row->>'tombstoned_at' IS NOT NULL AND c.row->>'source_trace' = $11, "
        "false) AS by_a_move, coalesce(TRUE"
        f"{_live_sql(include_tombstoned=False, include_expired=False)}{_SERVABLE} "
        "AND (h.memory_type = '' OR c.row->>'memory_type' = h.memory_type) "
        "AND (h.content_sha256 = '' OR c.content_sha256 = h.content_sha256), false) AS shows "
        "FROM loom.memory_current c "
        "WHERE c.org = $1 AND c.namespace = h.namespace "
        "AND c.agent = h.agent AND c.user_id = h.user_id AND c.session_id = h.session_id "
        "AND c.memory_key = h.memory_key "
        "LIMIT 1) head "
        # The key's head under its other name, one probe, sent only under an admitted head
        # that a move deleted: the test reads the outer row alone, so the planner makes it
        # once before the probe.
        "LEFT JOIN LATERAL (SELECT true AS hidden FROM loom.memory_current c "
        "WHERE head.admitted AND head.by_a_move AND c.org = $1 AND c.namespace = h.other "
        "AND c.agent = h.agent AND c.user_id = h.user_id AND c.session_id = h.session_id "
        "AND c.memory_key = h.memory_key "
        "AND (c.row->>'tombstoned_at' IS NULL OR c.version > head.version) "
        f"AND NOT coalesce({in_label}, false) LIMIT 1) other ON true "
        "WHERE h.version > 0 AND (head.shows OR NOT head.admitted OR other.hidden IS NOT NULL)",
        *args,
    )
    live, older, hidden = [], [], []
    for r in rows:
        if not r["admitted"] or r["moved"]:
            hidden.append(r)
        elif int(r["head_version"]) <= int(r["version"]) or r["content_sha256"]:
            live.append(r)  # the head is the newest revision at or below it, or its content
        else:
            older.append(r)
    if older:
        live += await _same_content_below(org, older)
    return {_doc(r) for r in live}, {_doc(r) for r in hidden}


def _doc(r: Mapping[str, Any]) -> Doc:
    """The search document a `live_versions` row answers for."""
    return (
        r["namespace"],
        r["agent"],
        r["user_id"],
        r["session_id"],
        r["memory_key"],
        r["memory_type"],
        int(r["version"]),
        r["content_sha256"],
    )


async def _same_content_below(org: str, docs: Sequence[Mapping[str, Any]]) -> list[Any]:
    """Of `live_versions`' documents below their heads, those whose key's newest revision
    at or below the document's version holds the head's content hash, read from the
    journal above the namespace's floor (a revision there has every later one of its key
    beside it), or that have no such revision there."""
    found = await pg.fetch(
        "SELECT w.i FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::text[], "
        "$7::uuid[], $8::bigint[], $9::text[]) WITH ORDINALITY AS w(namespace, agent, user_id, "
        "session_id, memory_key, memory_id, version, head_sha, i) "
        "WHERE w.head_sha = coalesce((SELECT j.content_sha256 FROM loom.memory_journal j "
        "  WHERE j.org = $1 AND j.memory_id = w.memory_id AND j.namespace = w.namespace "
        "  AND j.user_id = w.user_id AND j.agent = w.agent AND j.session_id = w.session_id "
        "  AND j.memory_key = w.memory_key AND j.version <= w.version "
        f"  AND j.seq > {_floor('$1', 'w.namespace')} ORDER BY j.version DESC LIMIT 1), "
        "w.head_sha)",
        org,
        *[
            [d[col] for d in docs]
            for col in ("namespace", "agent", "user_id", "session_id", "memory_key")
        ],
        [d["memory_id"] for d in docs],
        [int(d["version"]) for d in docs],
        [d["head_sha"] for d in docs],
    )
    return [docs[int(f["i"]) - 1] for f in found]


async def duplicate_status(
    org: str, rows: Sequence[RowKey], *, scope: ReadFilters
) -> list[dedup.DuplicateStatus]:
    """The status, and the canonical a duplicate names, of the live head of each row a
    search pooled in `scope` and the request's label scope (each row by its namespace's
    target, as `dedup.status_by_rows` reads it): what the search's duplicate step hides by.
    An expired head answers too, as `dedup.status_by_rows` does."""
    keys = sorted({(org, *r) for r in rows if r.memory_key and not pg.unstorable((org, *r))})
    if not keys:
        return []
    args: list[Any] = _key_arrays(keys)
    targets = {target_of(ns) for _, ns, *_ in keys}
    in_label = await label_scope.where_pg(
        args, org=org, targets=targets, alias="c", table="loom.memory"
    )
    found = await pg.fetch(
        "SELECT c.namespace, c.agent, c.user_id, c.session_id, c.memory_key, "
        "coalesce(c.row->>'status', 'active') AS row_status, "
        "c.row->>'duplicate_of' AS canonical_id"
        + _EXACT_KEYS
        + "WHERE c.row->>'tombstoned_at' IS NULL"
        + f" AND {in_label}"
        + pg_scope_and(scope, args),
        *args,
    )
    return [dedup.DuplicateStatus.from_row(r) for r in found]


async def fold_usage(
    targets: Sequence[tuple[str, str, str, int, int, datetime | None]],
) -> int:
    """The usage fold's counters in loom.memory_usage_counters, each only raised:
    (org, namespace, memory_id, evidence_count, recall_count, last_recalled_at), one entry
    per memory, since a duplicate fails the ON CONFLICT statement
    (docs/architecture/storage-authority.md#usage-counters). Returns the number of
    counter rows written. Leader-only: fenced by the workers election's term."""
    targets = [t for t in targets if not pg.unstorable(t[:2])]
    if not targets:
        return 0
    done = await pg.execute(
        f"""
        -- A MATERIALIZED CTE drops covered targets before any head is read: the fold
        -- re-reads its visibility window and the reconcile walk a day of totals, so most
        -- are covered, and ON CONFLICT would lock every row it reaches, even for no change.
        WITH short AS MATERIALIZED (
            SELECT t.org, t.namespace, t.memory_id, t.ev, t.rc, t.lra
            FROM unnest($1::text[], $2::text[], $3::uuid[], $4::bigint[], $5::bigint[],
                        $6::timestamp[]) AS t(org, namespace, memory_id, ev, rc, lra)
            WHERE (t.ev > 1 OR t.rc > 0 OR t.lra IS NOT NULL)
              AND NOT EXISTS (
                SELECT 1 FROM loom.memory_usage_counters x
                WHERE x.org = t.org AND x.namespace = t.namespace
                  AND x.memory_id = t.memory_id
                  AND x.evidence_count >= t.ev AND x.recall_count >= t.rc
                  AND (t.lra IS NULL OR x.last_recalled_at >= t.lra)))
        INSERT INTO loom.memory_usage_counters AS u
            (org, namespace, memory_id, evidence_count, recall_count, last_recalled_at)
        SELECT s.org, s.namespace, s.memory_id, s.ev, s.rc, s.lra
        FROM short s
        WHERE EXISTS (
            SELECT 1 FROM loom.memory_current c
            WHERE c.org = s.org AND c.memory_id = s.memory_id AND c.namespace = s.namespace
              AND c.row->>'tombstoned_at' IS NULL)
          AND {election_fence.fence(7, 8)}
        -- In the primary key's order, so two folds overlapping at a leader handover lock
        -- the counter rows alike and never deadlock.
        ORDER BY s.org COLLATE "C", s.namespace COLLATE "C", s.memory_id
        ON CONFLICT (org, namespace, memory_id) DO UPDATE SET
            evidence_count = greatest(u.evidence_count, EXCLUDED.evidence_count),
            recall_count = greatest(u.recall_count, EXCLUDED.recall_count),
            last_recalled_at = greatest(u.last_recalled_at, EXCLUDED.last_recalled_at)
        """,
        [t[0] for t in targets],
        [t[1] for t in targets],
        [UUID(str(t[2])) for t in targets],
        [int(t[3]) for t in targets],
        [int(t[4]) for t in targets],
        [to_naive_utc_second(t[5]) if t[5] is not None else None for t in targets],
        *election_fence.fence_args(),
    )
    return int(done.split()[-1])


async def live_heads_in(
    org: str,
    namespace: str,
    *,
    user_id: str | None = None,
    agent: str | None = None,
    after: IdentityKey | None = None,
    limit: int = 1000,
) -> list[dict[str, Any]]:
    """A page of a namespace's live heads (of one user and/or one agent when given) in
    key order, the next after the key `after`."""
    if pg.unstorable((org, namespace, user_id or "", agent or "")):
        return []  # no head holds what Postgres cannot store
    args: list[Any] = [org, namespace, limit]
    where = "org = $1 AND namespace = $2 AND row->>'tombstoned_at' IS NULL"
    if user_id is not None:
        args.append(user_id)
        where += f" AND user_id = ${len(args)}"
    if agent is not None:
        args.append(agent)
        where += f" AND agent = ${len(args)}"
    if after is not None:
        args += list(after[2:])
        n = len(args)
        where += (
            f" AND (agent, user_id, session_id, memory_key) > (${n - 3}, ${n - 2}, ${n - 1}, ${n})"
        )
    rows = await pg.fetch(
        f"SELECT {_COUNTED_ROW} FROM loom.memory_current c {_COUNTERS} WHERE {where} "
        "ORDER BY org, namespace, agent, user_id, session_id, memory_key LIMIT $3",
        *args,
    )
    return [_counted(r) for r in rows]


async def served_heads_page(
    org: str,
    namespace: str,
    label: LabelScope,
    *,
    after: IdentityKey | None = None,
    limit: int = 1000,
) -> tuple[list[dict[str, Any]], IdentityKey | None]:
    """The heads that `label`'s condition admits among a namespace's next `limit` live
    heads in key order after the key `after`, and the last key of those `limit`, which the
    next page starts after: None once no head is left. The statement takes the page by key
    with no label condition and tests the condition on the page alone, so it reads at most
    `limit` live heads, and the deleted heads among them, and a head the condition leaves
    out sends nothing back but its key when it ends the page, which moves the reader past a
    page with no head served."""
    if pg.unstorable((org, namespace)):
        return [], None  # no head holds what Postgres cannot store
    args: list[Any] = [org, namespace, limit]
    where = "c.org = $1 AND c.namespace = $2 AND c.row->>'tombstoned_at' IS NULL"
    if after is not None:
        args += list(after[2:])
        where += " AND (c.agent, c.user_id, c.session_id, c.memory_key) > ($4, $5, $6, $7)"
    served = label_scope.pg_namespaces(
        label, label_scope.binder(args), alias="c", table="loom.memory"
    )
    rows = await pg.fetch(
        f"""
        WITH page AS MATERIALIZED (
            SELECT c.* FROM loom.memory_current c WHERE {where}
            ORDER BY c.org, c.namespace, c.agent, c.user_id, c.session_id, c.memory_key
            LIMIT $3
        ), tail AS (
            SELECT agent, user_id, session_id, memory_key FROM page
            ORDER BY agent DESC, user_id DESC, session_id DESC, memory_key DESC LIMIT 1
        )
        SELECT tail.agent AS next_agent, tail.user_id AS next_user_id,
               tail.session_id AS next_session_id, tail.memory_key AS next_memory_key, h.*
        FROM tail LEFT JOIN LATERAL (
            SELECT {_COUNTED_ROW} FROM page c {_COUNTERS} WHERE {served}
        ) h ON true
        """,
        *args,
    )
    if not rows:
        return [], None
    end = rows[0]
    cursor = (
        org,
        namespace,
        end["next_agent"],
        end["next_user_id"],
        end["next_session_id"],
        end["next_memory_key"],
    )
    return [_counted(r) for r in rows if r["memory_key"] is not None], cursor


# What a blacklist sweep reads of a live head (`swept_heads`): the value it judges, its
# status, and the fields `label_scope.admits` (the label columns and the writer) and
# `protection.is_protected` (the pin, the attestation and the expiry) read. Its typed
# columns give its key, id and content hash.
SWEPT_FIELDS = (
    "value",
    "status",
    "actor",
    "input_namespaces",
    "label_set_id",
    "reach_removed",
    "expires_at",
    "pinned",
    "pinned_by",
    "verified_via",
    "verified_by",
    "verified_sha256",
)


async def swept_heads(
    org: str, namespace: str | None, *, after: IdentityKey | None, limit: int
) -> list[Any]:
    """A page of the live heads of `namespace`, or with None of every namespace of `org`, in
    key order after the key `after`, as a blacklist sweep judges them: `SWEPT_FIELDS`
    sealed, as text, beside the head's content key and typed columns. The page costs the
    event loop no decryption and no JSON; `open_swept` opens each head, on the sweep's
    thread. The read walks the primary key from `after` and stops at the page."""
    if pg.unstorable((org, namespace or "")):
        return []  # no head holds what Postgres cannot store
    cursor: tuple[str, ...] = ("c.agent", "c.user_id", "c.session_id", "c.memory_key")
    if namespace is None:
        args: list[Any] = [org, limit]
        where = "c.org = $1"
        cursor = ("c.namespace", *cursor)
    else:
        args = [org, namespace, limit]
        where = "c.org = $1 AND c.namespace = $2"
    page = f"${len(args)}"
    if after is not None:
        first = len(args) + 1
        args += list(after[-len(cursor) :])
        marks = ", ".join(f"${n}" for n in range(first, len(args) + 1))
        where += f" AND ({', '.join(cursor)}) > ({marks})"
    # As text: the driver would decode its JSON on the event loop; `open_swept` does.
    rows: list[Any] = await pg.fetch(
        f"SELECT {_HEAD_TYPED}, {fields_sql('c', SWEPT_FIELDS)}::text AS row, "
        f"{key_sql('c')} AS content_key FROM loom.memory_current c "
        f"WHERE {where} AND c.row->>'tombstoned_at' IS NULL {_KEY_ORDER} LIMIT {page}",
        *args,
    )
    return rows


def open_swept(record: Mapping[str, Any]) -> dict[str, Any]:
    """A `swept_heads` row opened with its content key and decoded (`decode_row`), its typed
    columns laid over it."""
    return decode_row(
        typed_over(open_row(json.loads(record["row"]), record["content_key"]), record)
    )


async def kept_head_count(org: str, shadow: str) -> int:
    """How many live heads of the derived shadow `shadow` carry a person's kept entry
    (`label_scope.is_kept_entry`), with no read scope, in one statement:
    `reads.kept_row_count` on the authority, which a snapshot's count of the kept rows it
    leaves out starts from."""
    if pg.unstorable((org, shadow)):
        return 0  # no head holds what Postgres cannot store
    return int(
        await pg.fetchval(
            "SELECT count(*) FROM loom.memory_current WHERE org = $1 AND namespace = $2 "
            "AND row->>'tombstoned_at' IS NULL AND EXISTS (SELECT 1 FROM "
            "jsonb_array_elements_text(row->'input_namespaces') AS e(entry) "
            "WHERE starts_with(e.entry, $3) AND right(e.entry, $5) = $4)",
            org,
            shadow,
            label_scope.PERSON_ENTRY_PREFIX,
            label_scope.KEPT_SUFFIX,
            len(label_scope.KEPT_SUFFIX),
        )
    )


async def set_head_counts(
    org: str, pairs: Sequence[tuple[str, int]], label: LabelScope, *, cap: int
) -> dict[str, int]:
    """`reads.set_row_counts` on the authority, given its (shadow, label set id) `pairs`:
    the served heads of each shadow under one of its sets there, less those the removal
    entries of `label` leave out, at most `cap` in all, in one statement. A head's label set
    id is the unsigned ClickHouse id, kept as a number in its jsonb."""
    names, ids = zip(*pairs, strict=True)
    shadows = sorted(set(names))
    args: list[Any] = [org, shadows, list(names), list(ids), cap]
    removals = label_scope.pg_shadow_removals_and(label, shadows, label_scope.binder(args))
    rows = await pg.fetch_rows(
        "SELECT namespace, count(*) AS n FROM (SELECT namespace FROM loom.memory_current "
        "WHERE org = $1 AND namespace = ANY($2::text[]) "
        "AND (namespace, (row->>'label_set_id')::numeric) "
        "IN (SELECT * FROM unnest($3::text[], $4::numeric[])) "
        "AND row->>'tombstoned_at' IS NULL AND coalesce(row->>'status', 'active') IN "
        f"({', '.join(map(repr, SERVED_STATUSES))}){removals} LIMIT $5) AS live GROUP BY namespace",
        *args,
    )
    return {str(r["namespace"]): int(r["n"]) for r in rows}


async def held_in(
    org: str,
    namespace: str,
    *,
    keys: Sequence[str],
    after: KeyInNamespace | None = None,
    limit: int = 5000,
) -> list[tuple[KeyInNamespace, bool]]:
    """A page of the namespace's heads whose key is one of `keys`, deleted ones included,
    in key order after `after`, each with whether it is a namespace definition: what the
    namespace holds or has held, its publication to ClickHouse owed or not."""
    if pg.unstorable((org, namespace)):
        return []
    args: list[Any] = [org, namespace, limit]
    where = "org = $1 AND namespace = $2"
    if after is not None:
        args += list(after)
        where += " AND (agent, user_id, session_id, memory_key) > ($4, $5, $6, $7)"
    args.append([k for k in keys if not pg.unstorable(k)])
    where += f" AND memory_key = ANY(${len(args)}::text[])"
    rows = await pg.fetch(
        "SELECT agent, user_id, session_id, memory_key, row->>'memory_type' AS memory_type "
        f"FROM loom.memory_current WHERE {where} "
        "ORDER BY org, namespace, agent, user_id, session_id, memory_key LIMIT $3",
        *args,
    )
    return [(key_in_namespace(r), is_namespace_definition(dict(r))) for r in rows]


async def unpublished_comparisons(org: str, namespace: str, ids: Sequence[str]) -> set[str]:
    """The candidates named on either side of a comparison still owed to ClickHouse.

    A later revision can clear the reciprocal flags and arrive first. A merge
    must leave both sides alone until it can read that history. Only open the
    journal when the namespace owes memory rows, including parked ones.
    """
    if not ids:
        return set()
    pending = await barrier(org, [namespace], MEMORY_ROW, parked="history")
    if not pending.behind and not pending.parked:
        return set()
    rows = await pg.fetch(
        f"""
        SELECT DISTINCT side.mid
        FROM loom.memory_deliveries d JOIN loom.memory_journal j ON {_POINTED}
        CROSS JOIN LATERAL jsonb_array_elements_text(
            j.payload->'row'->'conflict_with'
        ) AS pair(peer)
        CROSS JOIN LATERAL (VALUES (j.memory_id::text), (pair.peer)) AS side(mid)
        WHERE d.org = $1 AND d.namespace = $2 AND d.targets & $3 <> 0
          AND (({_OWED_DELIVERY}) OR ({_PARKED_DELIVERY} AND d.last_error <> '{PAYLOAD_CLEARED}'))
          AND side.mid = ANY($4::text[])
        """,
        org,
        namespace,
        MEMORY_ROW,
        list(ids),
    )
    return {r["mid"] for r in rows}


async def unpublished_keepers(
    org: str, namespace: str, agent: str, user_id: str, shas: Sequence[str], *, scope: Any
) -> list[dict[str, Any]]:
    """The keys of one identity (any session) committed with one of the content hashes
    `shas` whose memory row ClickHouse is still owed, in `scope`: the keepers an identity
    dedup that reads ClickHouse cannot see yet (a write answered at its commit).
    `head_sha`, `session_id`, `memory_key` and `memory_id`; the caller still checks each
    against its head. Read through the namespace's deliveries still owing the row; a
    parked one (ClickHouse kept refusing it) is left out, and the connection's statement
    timeout bounds the read."""
    if not shas or pg.unstorable((org, namespace, agent, user_id)):
        return []
    args: list[Any] = [org, namespace, agent, user_id, list(shas), MEMORY_ROW]
    scoped = ""
    if scope.narrowed:
        args.append(scope.user_id)
        scoped += f" AND j.user_id = ${len(args)}"
        if scope.scope == "own_session":
            args.append(scope.session_id)
            scoped += f" AND j.session_id = ${len(args)}"
    rows = await pg.fetch(
        "SELECT DISTINCT j.content_sha256 AS head_sha, j.session_id, j.memory_key, "
        "j.memory_id::text AS memory_id "
        f"FROM loom.memory_deliveries d JOIN loom.memory_journal j ON {_POINTED} "
        "WHERE d.org = $1 AND d.namespace = $2 "
        f"AND {_OWED_DELIVERY} AND d.targets & $6 <> 0 "
        "AND j.user_id = $4 AND j.agent = $3 AND j.content_sha256 = ANY($5::text[])"
        f"{scoped}",
        *args,
    )
    return [dict(r) for r in rows]


async def live_keys(
    org: str,
    namespaces: Sequence[str],
    keys: Sequence[str],
    *,
    deleted: bool = False,
    label: LabelScope | None = None,
) -> set[str]:
    """Which of `keys` have a live head in any of `namespaces`, in any identity; with
    `deleted`, a head of any kind, a deleted one too. Each key is one probe that ends at
    its first such head, so a key every identity of the namespaces holds reads one of
    them. A report supplies its label scope so an unreadable head cannot keep a sample."""
    wanted = [k for k in keys if not pg.unstorable(k)]  # no head holds one Postgres cannot store
    if not wanted or pg.unstorable((org, *namespaces)):
        return set()
    live = "" if deleted else " AND c.row->>'tombstoned_at' IS NULL"
    args: list[Any] = [org, list(namespaces), wanted]
    if label is not None:
        live += " AND " + label_scope.pg_namespaces(
            label_scope.without_requested(label),
            label_scope.binder(args),
            alias="c",
            table="loom.memory",
        )
    rows = await pg.fetch(
        "SELECT w.memory_key FROM unnest($3::text[]) AS w(memory_key) WHERE EXISTS ("
        "SELECT 1 FROM loom.memory_current c WHERE c.org = $1 "
        "AND c.namespace = ANY($2::text[]) "
        f"AND c.memory_key = w.memory_key{live})",
        *args,
    )
    return {str(r["memory_key"]) for r in rows}


async def consolidated_heads(
    org: str, namespaces: Sequence[str], source_key: str
) -> list[dict[str, Any]]:
    """The key, tags and label columns of each live consolidated head of `namespaces`
    built from `source_key` (`src:<key>`)."""
    if pg.unstorable((org, *namespaces, source_key)):
        return []
    rows = await pg.fetch(
        "SELECT org, namespace, agent, user_id, session_id, memory_key, row->'tags' AS tags, "
        f"{_LABEL_FIELDS} "
        "FROM loom.memory_current WHERE org = $1 AND namespace = ANY($2::text[]) "
        "AND consolidated AND row->'tags' ? $3 AND row->>'tombstoned_at' IS NULL",
        org,
        list(namespaces),
        f"src:{source_key}",
    )
    return [dict(r) for r in rows]


async def live_key_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: Any,
    status: str = "",
    deleted: bool = False,
) -> list[dict[str, Any]]:
    """The live heads of `keys` in `namespace`, of every identity `scope` may read: what a
    write's same-key read decides on, current at the commit, where ClickHouse may not
    hold a write that answered at it yet. `status` keeps the heads in that status alone.
    `deleted` adds the deleted heads."""
    wanted = sorted({k for k in keys if not pg.unstorable(k)})
    if not wanted or pg.unstorable((org, namespace)):
        return []  # no head holds what Postgres cannot store
    args: list[Any] = [org, namespace, wanted]
    kept = ""
    if status:
        args.append(status)
        kept = f" AND coalesce(row->>'status', 'active') = ${len(args)}"
    if not deleted:
        kept += " AND row->>'tombstoned_at' IS NULL"
    rows = await pg.fetch(
        f"SELECT {_COUNTED_ROW} FROM loom.memory_current c {_COUNTERS} "
        "WHERE org = $1 AND namespace = $2 "
        f"AND memory_key = ANY($3::text[]){kept}{pg_scope_and(scope, args)}",
        *args,
    )
    return [_counted(r) for r in rows]


async def pinned_key_heads(
    org: str, label: LabelScope, keys: Sequence[str]
) -> list[dict[str, Any]]:
    """The live pinned heads of `keys`, of every identity, under the names `label`'s
    condition reads (`label_scope.pg_namespaces_with_key`): what a write's pin guard reads
    (`conflict_candidates.pinned_key_holders`), current at the commit, in one statement
    over the target and its shadow."""
    wanted = sorted({k for k in keys if not pg.unstorable(k)})
    if not wanted or pg.unstorable((org, *(label.targets or ()))):
        return []  # no head holds what Postgres cannot store
    args: list[Any] = [org, wanted]
    # With the keys, the names make the read a lookup in `memory_current_by_key` per name.
    names = label_scope.pg_namespaces_with_key(label, label_scope.binder(args), table="loom.memory")
    rows = await pg.fetch(
        f"SELECT {HEAD_COLUMNS} FROM loom.memory_current c "
        "WHERE org = $1 AND memory_key = ANY($2::text[]) "
        "AND coalesce((row->>'pinned')::boolean, false) AND row->>'tombstoned_at' IS NULL "
        f"AND {names}",
        *args,
    )
    return [decode_head(r) for r in rows]


# A served head has neither expired (a demoted one still serves) nor passed its validity:
# `reads._KIND_HEADS_SQL`'s condition over a head's `row`.
_CURRENT = f" AND (NOT {_EXPIRED} OR row->>'on_expire' = 'demote') AND {_VALID}"


async def readable_key_heads(
    org: str,
    keys: Sequence[str],
    *,
    label: LabelScope,
    scope: ReadFilters,
    first: tuple[str, str, str] | None,
    per: int,
) -> list[dict[str, Any]]:
    """`reads.kind_heads` from the authority, as its ClickHouse statement reads it: the
    live, served heads of `keys` (`SERVED_STATUSES`, `reads._KIND_HEADS_SQL`) in the names
    `label` reads, kept by its condition rendered on `loom.memory`, of every identity
    `scope` may read, so a key's kept version and its shared one are two heads. At most
    `per` a key, by (agent, user_id, session_id), the identity `first` names leading its
    key, so a key held in many sessions fetches only the rows kept; in key order, each
    key's rows in that order."""
    wanted = sorted({k for k in keys if not pg.unstorable(k)})
    if not wanted or pg.unstorable((org, *(label.targets or ()))):
        return []  # no head holds what Postgres cannot store
    args: list[Any] = [org, wanted, sorted(SERVED_STATUSES), per]
    # With the keys, the names make the read a lookup in `memory_current_by_key` per name.
    condition = label_scope.pg_namespaces_with_key(
        label, label_scope.binder(args), table="loom.memory"
    )
    lead = ""
    if first and not pg.unstorable(first):
        args.extend(first)
        n = len(args)
        lead = f"(agent, user_id, session_id) <> (${n - 2}::text, ${n - 1}::text, ${n}::text), "
    ranked = (
        "SELECT *, row_number() OVER (PARTITION BY memory_key "
        f"ORDER BY {lead}agent, user_id, session_id, namespace) AS key_rank "
        f"FROM loom.memory_current WHERE org = $1 AND {condition} "
        "AND memory_key = ANY($2::text[]) AND row->>'tombstoned_at' IS NULL "
        "AND coalesce(row->>'status', 'active') = ANY($3::text[])"
        f"{_CURRENT}{pg_scope_and(scope, args)}"
    )
    rows = await pg.fetch(
        _counted_pick(ranked) + "WHERE c.key_rank <= $4 ORDER BY c.memory_key, c.key_rank",
        *args,
    )
    return [_counted(r) for r in rows]


async def newest_version(org: str, namespace: str) -> int:
    """`reads.namespace_version` of every row (`WHOLE_NAMESPACE`, no label scope), as of the
    last commit; 0 for a namespace with no memory."""
    newest = await pg.fetchval(
        "SELECT max(version) FROM loom.memory_current WHERE org = $1 AND namespace = $2",
        org,
        namespace,
    )
    return int(newest or 0)


async def tagged_revisions(
    org: str, namespace: str, prefix: str, *, limit: int
) -> list[dict[str, Any]]:
    """The heads of `namespace` with a tag that starts with `prefix`, deleted ones too, and
    its revisions with one whose row ClickHouse's history lacks, still owed or parked, newest
    version first."""
    tagged = (
        "EXISTS (SELECT 1 FROM jsonb_array_elements_text({row}->'tags') AS t(tag) "
        "WHERE starts_with(t.tag, $3))"
    )
    rows = await pg.fetch(
        f"SELECT {HEAD_COLUMNS} FROM loom.memory_current c "
        f"WHERE c.org = $1 AND c.namespace = $2 AND {tagged.format(row='c.row')} "
        f"UNION ALL SELECT {_JOURNAL} FROM loom.memory_deliveries d "
        f"JOIN loom.memory_journal j ON {_POINTED} WHERE d.org = $1 AND d.namespace = $2 "
        f"AND NOT d.settled AND d.targets & {MEMORY_ROW} <> 0 "
        f"AND {tagged.format(row="j.payload->'row'")} ORDER BY version DESC LIMIT $4",
        org,
        namespace,
        prefix,
        limit,
    )
    return [decode_head(r) for r in rows]


async def holds_readable_fact(org: str, namespace: str, memory_key: str) -> bool:
    """`reads.key_holds_established_fact` from the authority: whether a live head of
    `memory_key`, of any identity, that the request's label scope of `namespace` admits
    (under the target or its shadow) holds an accepted fact, in one statement."""
    if pg.unstorable((org, namespace, memory_key)):
        return False  # no head holds what Postgres cannot store
    args: list[Any] = [org, memory_key, list(LIVE_STATUSES)]
    admitted = await label_scope.where_pg(
        args, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    return bool(
        await pg.fetchval(
            "SELECT EXISTS (SELECT 1 FROM loom.memory_current WHERE org = $1"
            f" AND memory_key = $2 AND {admitted} AND row->>'tombstoned_at' IS NULL"
            " AND coalesce(row->>'status', 'active') = ANY($3::text[]))",
            *args,
        )
    )


async def live_sibling_heads(
    org: str, namespace: str, bases: Sequence[str], suffix: str
) -> list[dict[str, Any]]:
    """The heads in `namespace`, of every identity, whose key is a base key of `bases`
    followed by a match of `suffix` (a regular expression anchored at the end): each
    one's key, id and status, without its row, for `fact_ids_by_keys`."""
    wanted = sorted({b for b in bases if not pg.unstorable(b)})
    if not wanted or pg.unstorable((org, namespace)):
        return []  # no head holds what Postgres cannot store
    rows = await pg.fetch(
        "SELECT memory_key, memory_id::text AS memory_id,"
        " coalesce(row->>'status', 'active') AS status FROM loom.memory_current"
        " WHERE org = $1 AND namespace = $2 AND row->>'tombstoned_at' IS NULL"
        " AND memory_key ~ $3 AND regexp_replace(memory_key, $3, '') = ANY($4::text[])",
        org,
        namespace,
        suffix,
        wanted,
    )
    return [dict(r) for r in rows]


async def newest_live_ids(
    org: str,
    pairs: Iterable[tuple[str, str]],
    *,
    scope: Any,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: Sequence[str],
    run_id: str | None,
    label: LabelScope | None = None,
) -> list[dict[str, Any]]:
    """`usage.newest_key_ids` from the authority: for each (namespace, memory_key), the live
    head inside `scope`, inside the agent, user, session, session set and run a read was
    bounded to (`_parent_reach`; None, or an empty set, names every one, and the five are
    required) and inside `label`'s condition when one is given, with the newest
    `updated_at`, the later commit on a tie, read through `memory_current_by_key`
    (storage-authority.md, usage credit). A bound Postgres cannot store names no head."""
    wanted = sorted({p for p in pairs if not pg.unstorable(p)})
    sessions = pg.storable(session_ids)
    if not wanted or pg.unstorable([org, agent, user_id, session_id, run_id]):
        return []  # no head holds what Postgres cannot store
    if session_ids and not sessions:
        return []
    # $1 the org, $2 and $3 the pairs' namespaces and keys, then the scope's and the bounds'.
    args: list[Any] = [org, [ns for ns, _k in wanted], [k for _ns, k in wanted]]
    in_reach = pg_scope_and(scope, args) + _parent_reach(
        args, agent, user_id, session_id, sessions, run_id
    )
    if label is None:
        return await _newest_heads(args, in_reach)
    return await _newest_admitted_heads(args, in_reach, label)


async def _newest_heads(args: list[Any], in_reach: str) -> list[dict[str, Any]]:
    """`newest_live_ids` with no label condition, for the usage fold's acted credit and a
    request with no caller (auth off): the newest live head of each pair of `args` inside
    `in_reach`, the scope's and the bounds' terms."""
    sql = f"""
        SELECT h.memory_id::text AS memory_id, k.ns AS namespace, k.key AS memory_key
        FROM unnest($2::text[], $3::text[]) AS k(ns, key)
        CROSS JOIN LATERAL (
            SELECT memory_id FROM loom.memory_current c
            WHERE org = $1 AND namespace = k.ns AND memory_key = k.key
              AND row->>'tombstoned_at' IS NULL{in_reach}
            ORDER BY (row->>'updated_at') COLLATE "C" DESC, seq DESC
            LIMIT 1
        ) AS h
        """
    return [dict(r) for r in await pg.fetch(sql, *args)]


async def _newest_admitted_heads(
    args: list[Any], in_reach: str, label: LabelScope
) -> list[dict[str, Any]]:
    """`newest_live_ids` under the reader's label condition `label`, rendered as its point
    lookup renders it: the newest live head of each pair of `args` inside `in_reach` among
    those the condition admits."""
    admitted = label_scope.pg_namespaces(label, label_scope.binder(args), table="loom.memory")
    sql = f"""
        SELECT h.memory_id::text AS memory_id, k.ns AS namespace, k.key AS memory_key
        FROM unnest($2::text[], $3::text[]) AS k(ns, key)
        CROSS JOIN LATERAL (
            SELECT memory_id FROM loom.memory_current c
            WHERE org = $1 AND namespace = k.ns AND memory_key = k.key
              AND row->>'tombstoned_at' IS NULL{in_reach} AND {admitted}
            ORDER BY (row->>'updated_at') COLLATE "C" DESC, seq DESC
            LIMIT 1
        ) AS h
        """
    return [dict(r) for r in await pg.fetch(sql, *args)]


async def update_key_candidates(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    scope: Any,
    agent: str | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """At most ten live revision candidates, including expired heads, without values; none
    the request's label scope leaves out (`label_scope.where_pg`)."""
    if pg.unstorable((org, namespace, memory_key, agent or "", user_id or "", session_id or "")):
        return []  # no head holds what Postgres cannot store
    args: list[Any] = [org, memory_key]
    where = (
        "org = $1 AND memory_key = $2 "
        "AND row->>'tombstoned_at' IS NULL "
        "AND coalesce(row->>'status', 'active') IN ('active', 'duplicate', 'conflicted')"
    )
    for column, value in (("agent", agent), ("user_id", user_id), ("session_id", session_id)):
        if value is not None:
            args.append(value)
            where += f" AND {column} = ${len(args)}"
    where += " AND " + await label_scope.where_pg(
        args, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    where += pg_scope_and(scope, args)
    rows = await pg.fetch(
        "SELECT memory_id, namespace, agent, user_id, session_id, version, "
        "coalesce(row->>'status', 'active') AS status FROM loom.memory_current "
        f"WHERE {where} ORDER BY version DESC LIMIT 10",
        *args,
    )
    return [
        {**dict(r), "memory_id": str(r["memory_id"]), "version": int(r["version"])} for r in rows
    ]


async def live_heads_of(
    org: str, namespace: str, agent: str, user_id: str, memory_key: str
) -> list[dict[str, Any]]:
    """Every session's live head of one user's key."""
    if pg.unstorable((org, namespace, agent, user_id, memory_key)):
        return []  # no head holds what Postgres cannot store
    rows = await pg.fetch(
        f"SELECT {_COUNTED_ROW} FROM loom.memory_current c {_COUNTERS} "
        "WHERE org = $1 AND namespace = $2 "
        "AND agent = $3 AND user_id = $4 AND memory_key = $5 "
        "AND row->>'tombstoned_at' IS NULL",
        org,
        namespace,
        agent,
        user_id,
        memory_key,
    )
    return [_counted(r) for r in rows]


# The fields a redaction matches on: the heads' key columns and `row` fields.
_HEAD_FIELDS = {
    "agent": "agent",
    "session_id": "session_id",
    "memory_key": "memory_key",
    "memory_type": "row->>'memory_type'",
    "source_trace": "row->>'source_trace'",
    "redacted_at": "row->>'redacted_at'",
    "redaction_reason": "row->>'redaction_reason'",
}


def _folded_profile(f: Mapping[str, str]) -> str:
    """A profile version a builder folded, whichever memories it was built from, told by
    its columns as ClickHouse tells it (`redaction._FOLDED_PROFILE`)."""
    return (
        f"{f['agent']} = '-' AND {f['memory_type']} = 'profile' "
        f"AND starts_with({f['source_trace']}, 'profile.fold:')"
    )


def _profile_built_from(f: Mapping[str, str]) -> str:
    """A profile row of the user ($3) built from the memory ($4): what a redaction of it
    reaches. The ids are read before a move's marker (`delete_marks.trace_body`)."""
    body = f"split_part({f['source_trace']}, E'\\nmoved:', 1)"
    return (
        f"user_id = $3 AND {_folded_profile(f)} "
        f"AND $4::uuid::text = ANY (regexp_split_to_array({body}, '[:,]'))"
    )


def _unscrubbed(f: Mapping[str, str]) -> str:
    """A row a redaction has yet to clear, in the table whose fields are `f`: one not
    redacted, or one an `anonymize` expiry stamped, whose stored reason starts with the
    expiry's marker and which can hold the columns a redaction clears. A redacted row that
    stores no reason reads NULL there, and is not one. ClickHouse's test
    (`redaction._UNSCRUBBED`) also takes a redacted row without the marker whose
    rejection reason is left; the authority holds no such row."""
    return (
        f"({f['redacted_at']} IS NULL "
        f"OR starts_with({f['redaction_reason']}, '{ANONYMIZED_REASON}'))"
    )


# Every statement of `redact` that reads the key binds a prefix of one layout: $1 org, $2
# namespace, $3 user_id, $4 memory_id, $5 agent, $6 session_id, $7 memory_key, $8 version,
# $9 the copies, $10 the redaction's time, $11 its reason, $12 the memories it rewrites, $13
# the cleared content sealed under each one's key.
def _redacted_in(f: Mapping[str, str], p: Mapping[str, str], *, scrubbed_too: bool = False) -> str:
    """The redacted version of the key and the later versions of the key that copy its
    text (`$9`, `redaction_lineage.later_copies`), and the user's profile versions folded
    from the memory: the rows `redaction._REDACTED_ROWS` chooses, in the table whose
    fields are `f` (the key arm) and `p` (the profile arm). The named version takes the
    latest call's time and reason; a copy or a profile version already redacted keeps its
    first, and is left out unless `scrubbed_too` (a retry waits out its publishers all the
    same). A copy or a profile version an `anonymize` expiry stamped is not left out
    (`_unscrubbed`): each call clears it and stamps it with its own time, as it does the
    named version, and its reason stays its stored one (`_scrubbed_row`)."""
    key = (
        f"user_id = $3 AND {f['agent']} = $5 AND {f['session_id']} = $6 AND {f['memory_key']} = $7"
    )
    unscrubbed = "" if scrubbed_too else f" AND {_unscrubbed(f)}"
    profile_unscrubbed = "" if scrubbed_too else f" AND {_unscrubbed(p)}"
    return (
        f"org = $1 AND namespace = $2 AND (({key} AND memory_id = $4::uuid AND (version = $8 "
        f"OR (version = ANY($9::bigint[]){unscrubbed}))) "
        f"OR ({_profile_built_from(p)}{profile_unscrubbed}))"
    )


_REDACTED_HEADS = _redacted_in(_HEAD_FIELDS, _HEAD_FIELDS)
# `loom.memory_journal`'s rows: typed key columns, the rest in its payload's row.
_PAYLOAD_FIELDS = {
    **_HEAD_FIELDS,
    **{
        f: f"{_PAYLOAD_ROW}->>'{f}'"
        for f in ("memory_type", "source_trace", "redacted_at", "redaction_reason")
    },
}
_REDACTED_PAYLOADS = _redacted_in(_PAYLOAD_FIELDS, _PAYLOAD_FIELDS)
_REDACTED_EVER = _redacted_in(_PAYLOAD_FIELDS, _PAYLOAD_FIELDS, scrubbed_too=True)
# The journal's profile rows of the user built from the memory, redacted or not.
_PROFILE_ROWS = (
    "FROM loom.memory_journal WHERE org = $1 AND namespace = $2 AND "
    + _profile_built_from(_PAYLOAD_FIELDS)
)


def _record_redactions(source: str, when: str, reason: str, update_where: str = "") -> str:
    """The `memory_redactions` row (`x`) of each version `source` names (`org`,
    `memory_id`, `version`, `namespace`, `agent`, `user_id`, `session_id`), redacted at
    `when` for `reason` (text parameters). One already recorded takes them, or with
    `update_where` only where that holds of it (`x`), and otherwise keeps its own."""
    where = f" WHERE {update_where}" if update_where else ""
    return (
        "INSERT INTO loom.memory_redactions AS x (org, memory_id, version, namespace, agent, "
        "user_id, session_id, redacted_at, reason) "
        "SELECT org, memory_id, version, namespace, agent, user_id, session_id, "
        f"{when}::text::timestamp AT TIME ZONE 'UTC', {reason}::text FROM {source} "
        "ON CONFLICT (org, memory_id, version) DO UPDATE "
        f"SET redacted_at = EXCLUDED.redacted_at, reason = EXCLUDED.reason{where}"
    )


# The memories whose rows a redaction rewrites, each with its content key: those of the
# heads and journal rows the two statements below choose.
_SCRUBBED_KEYS = (
    f"SELECT m.memory_id, {key_sql('m')} AS content_key FROM ("
    f"SELECT org, namespace, memory_id FROM loom.memory_current WHERE {_REDACTED_HEADS} "
    "UNION SELECT org, namespace, memory_id FROM loom.memory_journal "
    f"WHERE {_REDACTED_PAYLOADS}) m"
)


def _scrubbed_row(row: str) -> str:
    """`row` with its content replaced by the cleared content sealed under its memory's
    key ($12, $13), its set-aside note tag dropped (`redaction._NOTE_DROPPED`), and the
    redaction's time ($10) and reason: its stored one, whole, on a row an `anonymize`
    expiry stamped, the call's ($11) on any other (`expire_reasons.redacted_reason`)."""
    kept = (
        "coalesce((SELECT jsonb_agg(t.tag ORDER BY t.at) "
        f"FROM jsonb_array_elements_text({row}->'tags') WITH ORDINALITY AS t(tag, at) "
        f"WHERE NOT starts_with(t.tag, '{SET_ASIDE_NOTE}')), '[]'::jsonb)"
    )
    # A row that stores no reason reads NULL, which takes the call's.
    stored = f"{row}->>'redaction_reason'"
    reason = (
        f"CASE WHEN starts_with({stored}, '{ANONYMIZED_REASON}') THEN {stored} ELSE $11::text END"
    )
    return (
        f"{row} || (SELECT s.sealed FROM unnest($12::uuid[], $13::jsonb[]) AS s(id, sealed) "
        "WHERE s.id = memory_id) "
        f"|| jsonb_build_object('tags', {kept}, 'redacted_at', $10::text, "
        f"'redaction_reason', {reason})"
    )


_SCRUBBED = _scrubbed_row("row")
_SCRUBBED_PAYLOAD = f"jsonb_set(payload, '{{row}}', {_scrubbed_row(_PAYLOAD_ROW)})"


# A redaction's advance of its namespace's generation, which owes ClickHouse nothing.
_ADVANCE = (
    "INSERT INTO loom.scope_generations AS g (org, scope, generation) VALUES ($1, $2, 1) "
    "ON CONFLICT (org, scope) DO UPDATE SET generation = g.generation + 1"
)


async def redact(
    key: IdentityKey,
    memory_id: str,
    version: int,
    *,
    when: datetime,
    reason_blob: str,
    head: tuple[str, int] | None,
    delivered: Sequence[Version],
    profiles: Sequence[tuple[str, str]],
) -> tuple[list[float], list[int]]:
    """`memory.redact` on the authority: the same rows' text, in the heads and
    `loom.memory_journal`, their staged vectors, and the memory's content in the jobs that
    carry it (`jobs.scrub_memory`), with a `loom.memory_redactions` row for each version it
    scrubs there and for the redacted version and its later copies wherever they are held,
    in one transaction. `key` is the redacted version's key and `head` the (memory_id,
    version) of its live head the caller checked, None for none: a head written or restored
    there since answers 503, and the retry checks it again. `delivered` are the key's
    versions of the memory from the redacted one on and `profiles` the (session_id,
    memory_key) of the user's profile keys built from the memory, both as ClickHouse holds
    them: the journal holds only its horizon's. Returns the seconds left on the leases of
    the scrubbed revisions' deliveries and jobs, whose holders may still be sending the old
    text (`pg.wait_out`), and the later copies of the version on the key, redacted now or
    before."""
    org, namespace, agent, user_id, session_id, memory_key = key
    mid = UUID(str(memory_id))
    checked = None if head is None else (UUID(str(head[0])), int(head[1]))
    async with pg.transaction() as conn:
        await pg.bound_lock_waits(conn)
        # The key's head and the heads of the profile keys with a revision built from the
        # memory (`profile_keys_built_from`, the handler's check), locked in key order, as
        # a commit takes them: a write or a lock since that check refuses the redact here,
        # under the row lock.
        key_args = (org, namespace, user_id, mid, agent, session_id, memory_key)
        locked = await conn.fetch(
            f"SELECT {HEAD_COLUMNS} FROM loom.memory_current c "
            "WHERE c.org = $1 AND c.namespace = $2 "
            "AND ((c.agent, c.user_id, c.session_id, c.memory_key) = ($5, $3, $6, $7) "
            "OR (c.agent = '-' AND c.user_id = $3 AND (c.session_id, c.memory_key) "
            f"IN (SELECT session_id, memory_key {_PROFILE_ROWS} "
            "UNION ALL SELECT * FROM unnest($8::text[], $9::text[])))) "
            f"{_KEY_ORDER} FOR UPDATE OF c",
            *key_args,
            [p[0] for p in profiles],
            [p[1] for p in profiles],
        )
        heads = await _with_keys(conn, locked)
        live = None
        live_sha = ""
        for stored in heads:
            row = decode_head(stored)
            _lock.assert_unlocked(_hydrate(row), "delete", op="memory.redact")
            if identity_key(row) == key and row.get("tombstoned_at") is None:
                live = (UUID(str(row["memory_id"])), int(row["version"]))
                live_sha = str(row.get("content_sha256") or "")
        if live != checked:
            raise AdmissionContendedError("the memory was written while it was redacted")
        # Then the namespace's generation, before the deliveries, in a commit's lock order:
        # no commit lands in the namespace until this one ends, and one that judged it
        # before this advance judges again, and so sees the redaction
        # (`_refuse_moved_sources`). Its seq has no revision, as an erasure's advance has
        # none (`pg_admission._gap`).
        await conn.execute(_ADVANCE, org, namespace)
        # The key's versions from the redacted one on, the journal's and ClickHouse's: a
        # namespace restored into itself under another agent holds the same id under a
        # second key.
        journal = await conn.fetch(
            "SELECT DISTINCT version, content_sha256 FROM loom.memory_journal "
            "WHERE org = $1 AND namespace = $2 AND user_id = $3 AND memory_id = $4 "
            "AND agent = $5 AND session_id = $6 AND memory_key = $7 AND version >= $8",
            *key_args,
            int(version),
        )
        history = [Version(int(r["version"]), r["content_sha256"]) for r in journal]
        copies = later_copies(
            sorted([*history, *delivered]),
            int(version),
            live=live[1] if live and live[0] == mid else None,
        )
        redacted_args = (*key_args, int(version), copies)
        at = to_naive_utc_second(when).isoformat()
        # The cleared content each rewritten row stores, sealed under its memory's key.
        scrubbed = await conn.fetch(_SCRUBBED_KEYS, *redacted_args)
        if any(r["content_key"] is None for r in scrubbed):
            raise RuntimeError("a memory row to redact has no content key")
        # Older publishers reject applies_when. Keep the other cleared fields explicit.
        cleared = {k: v for k, v in SCRUBBED.items() if k != "applies_when"}
        args = (
            *redacted_args,
            at,
            reason_blob,
            [r["memory_id"] for r in scrubbed],
            [seal_row(cleared, r["content_key"]) for r in scrubbed],
        )
        await conn.execute(
            f"UPDATE loom.memory_current SET row = {_SCRUBBED} WHERE {_REDACTED_HEADS}", *args
        )
        # Then the deliveries, before the journal's rows, as an erasure takes them: locked
        # before their leases are read; fenced with a new token, the ended lease kept in
        # `fenced_until` for a retry and an erasure to wait out (storage-authority.md).
        # Matched by seq, not by the journal row each points at: a carry-forward that
        # repoints one while this waits for its lock leaves it matched.
        leases = await conn.fetch(
            fence_deliveries_sql(
                "(d.org, d.namespace, d.seq) IN (SELECT org, namespace, seq "
                f"FROM loom.memory_journal WHERE {_REDACTED_EVER})",
                lease_left=pg.LEASE_LEFT_S,
            ),
            *redacted_args,
        )
        # Then the markers of its revisions, before the journal, as a drop's carry-forward
        # takes them: a copy of a marked revision with no delivery left commits before the
        # journal's scrub below, which then finds it, or waits for this one to commit and
        # copies the scrubbed row (`pg_journal._lock_marked`).
        await conn.execute(lock_markers_sql(_REDACTED_EVER), *redacted_args)
        # Then the journal rows it scrubs that are stamped delivered late, as a drop's late
        # carry takes them: a copy of one, which may have no delivery or marker left,
        # commits before the scrub below, which then finds it, or waits for this one to
        # commit and copies the scrubbed row (`pg_journal._lock_late`).
        await conn.execute(lock_late_sql(_REDACTED_PAYLOADS), *redacted_args)
        # The rows in the journal, so a later send of one publishes the scrubbed text. Each
        # version it scrubs records the redaction for ClickHouse history reads and a
        # restore's replay, with its identity.
        await conn.execute(
            "WITH journal AS ("
            f"UPDATE loom.memory_journal SET payload = {_SCRUBBED_PAYLOAD} "
            f"WHERE {_REDACTED_PAYLOADS} "
            "RETURNING org, memory_id, version, namespace, agent, user_id, session_id), "
            # A carried-forward row is in the journal twice.
            "scrubbed AS (SELECT DISTINCT ON (memory_id, version) * FROM journal) "
            + _record_redactions("scrubbed", "$10", "$11"),
            *args,
        )
        # The redacted version and its later copies wherever they are held, so one only
        # ClickHouse holds (older than the journal's horizon) is recorded too; a copy
        # recorded before keeps the time and reason its row holds: its first, or this
        # call's where the statement above scrubbed it again (`_unscrubbed`).
        await conn.execute(
            "WITH held AS (SELECT $1::text AS org, $2::uuid AS memory_id, v AS version, "
            "$3::text AS namespace, $4::text AS agent, $5::text AS user_id, "
            "$6::text AS session_id FROM unnest(array_prepend($9::bigint, $10::bigint[])) v) "
            + _record_redactions("held", "$7", "$8", update_where="x.version = $9"),
            org,
            mid,
            namespace,
            agent,
            user_id,
            session_id,
            at,
            reason_blob,
            int(version),
            copies,
        )
        # Every staged vector of a version it scrubs, now or before: a send never publishes
        # vectors of the redacted text.
        await conn.execute(
            "DELETE FROM loom.memory_vector_stage WHERE org = $1 AND namespace = $2 "
            "AND (memory_id, version) IN ("
            f"SELECT memory_id, version FROM loom.memory_journal WHERE {_REDACTED_EVER})",
            *redacted_args,
        )
        # The memory's content in the jobs that carry it, a pending shared copy of any of
        # its versions included; their runs may still send the old text until their leases
        # end.
        job_leases = await jobs.scrub_memory(conn, org, namespace, mid)
        await _redact_shared(conn, key, [*history, *delivered], int(version), live_sha)
    return [float(r["left_s"]) for r in leases] + job_leases, copies


async def _redact_shared(
    conn: Any, key: IdentityKey, versions: Sequence[Version], version: int, live_sha: str
) -> None:
    """The shared heads promoted from the redacted key: those whose row is the redacted
    version's copy (its text read from `versions`, the journal's and ClickHouse's) are
    scrubbed, unless the key's live head still holds the text (as ClickHouse's scrub of the
    copies spares them then), and every head the key's entry names gets a job built from it
    as it now stands (`pg_shared.redact`)."""
    from server.memory.domain.promotion_source import promotion_source
    from server.memory.store import pg_shared

    redacted = next((str(v.content_sha256) for v in versions if v.version == version), "")
    if redacted == live_sha:
        redacted = ""  # the text is still live: no copy is scrubbed
    await pg_shared.redact(conn, key[0], promotion_source(*key), redacted, REDACTED_VALUE)


async def key_versions(key: IdentityKey, memory_ids: Sequence[str]) -> list[Version]:
    """The journal's versions of `key` under `memory_ids`, each with its content hash,
    whether it deletes the key and whether a redaction scrubbed it (the redaction stamps
    each revision's payload row): `redaction.key_versions` for the revisions ClickHouse may
    not hold yet."""
    org, namespace, agent, user_id, session_id, memory_key = key
    rows = await pg.fetch(
        "SELECT DISTINCT version, content_sha256, "
        f"{_PAYLOAD_ROW}->>'tombstoned_at' IS NOT NULL AS tomb, "
        f"{_PAYLOAD_ROW}->>'redacted_at' IS NOT NULL AS red FROM loom.memory_journal "
        "WHERE org = $1 AND memory_id = ANY($2::uuid[]) AND namespace = $3 AND user_id = $4 "
        "AND agent = $5 AND session_id = $6 AND memory_key = $7",
        org,
        [UUID(str(m)) for m in memory_ids],
        namespace,
        user_id,
        agent,
        session_id,
        memory_key,
    )
    return [
        Version(
            int(r["version"]),
            r["content_sha256"],
            tombstoned=bool(r["tomb"]),
            redacted=bool(r["red"]),
        )
        for r in rows
    ]


async def held_revisions(
    org: str,
    memory_key: str,
    versions: Sequence[tuple[str, str, str, str, str, int]],
) -> set[tuple[str, int]]:
    """Of these (namespace, memory_id, agent, user_id, session_id, version) of
    `memory_key`, read from ClickHouse's history, each under the namespace it is stored in
    (a labelled version's is its target's derived shadow, whose journal holds its commit),
    the (memory_id, version) the authority holds or may have dropped from its journal: a
    commit a failover lost is a version ClickHouse alone holds. A version is lost when the
    journal of its namespace lacks it and no drop can have taken it (`_dropped_through`,
    over every memory of the page). An id that is no UUID and a name Postgres cannot store
    name no revision."""
    wanted: list[tuple[str, UUID, str, str, str, int]] = []
    for namespace, memory_id, agent, user_id, session_id, version in versions:
        try:
            mid = UUID(memory_id)
        except ValueError:
            continue
        if not pg.unstorable((namespace, agent, user_id, session_id)):
            wanted.append((namespace, mid, agent, user_id, session_id, int(version)))
    if not wanted or pg.unstorable((org, memory_key)):
        return set()
    # Whether the journal holds each version is one read of the memories' rows, and the
    # version a drop may have taken one read for each identity in each name over every
    # memory of the page, not one for each version. The id may sit under another key too
    # (a namespace restored into itself).
    dropped = _dropped_through("k", "$2", "$4::uuid[]", namespace="k.namespace")
    rows = await pg.fetch(
        "WITH w AS (SELECT * FROM unnest($3::text[], $4::uuid[], $5::text[], $6::text[], "
        "$7::text[], $8::bigint[]) AS w(namespace, memory_id, agent, user_id, session_id, "
        "version)), "
        "held AS MATERIALIZED (SELECT j.namespace, j.memory_id, j.version, j.agent, "
        "j.user_id, j.session_id FROM loom.memory_journal j WHERE j.org = $1 "
        "AND j.memory_id = ANY($4::uuid[]) AND j.namespace = ANY($3::text[]) "
        "AND j.memory_key = $2), "
        "keys AS MATERIALIZED (SELECT k.namespace, k.agent, k.user_id, k.session_id, "
        f"{dropped} AS dropped "
        "FROM (SELECT DISTINCT namespace, agent, user_id, session_id FROM w) k) "
        "SELECT w.memory_id::text AS memory_id, w.version FROM w "
        "JOIN keys USING (namespace, agent, user_id, session_id) "
        "WHERE w.version <= keys.dropped "
        "OR (w.namespace, w.memory_id, w.version, w.agent, w.user_id, w.session_id) "
        "IN (SELECT * FROM held)",
        org,
        memory_key,
        *[[w[k] for w in wanted] for k in range(6)],
    )
    return {(str(r["memory_id"]), int(r["version"])) for r in rows}


async def revisions_since(
    org: str, namespace: str, after: int, through: int
) -> list[dict[str, Any]] | None:
    """The journal's revisions of seqs `after` (excluded) through `through`, or None when
    the gap reaches below the namespace's journal floor: a gap read that cannot see a row."""
    return await _gap_rows(pg.fetch, org, namespace, after, through)


# For each revision ($3..$6: memory id, version, the lowest version that may serve it,
# content hash), the newest stage row of its memory from that version through its own with
# its content: its own, or for a newer copy (`newer_copy`: a pin, a touch, a status) the one
# of the revision whose search document it reuses. Only the journal holds an older
# stage's sealed cues. Without that revision the published path must measure the row.
_SERVING_STAGE = f"""
SELECT k.i, s.agent, s.user_id, s.session_id, s.embedding_model, s.embedding,
       s.version = k.version AS own, prior.revision, prior.content_key
FROM unnest($3::uuid[], $4::bigint[], $5::bigint[], $6::text[])
    WITH ORDINALITY AS k(memory_id, version, lowest, content_sha256, i)
CROSS JOIN LATERAL (
    SELECT v.agent, v.user_id, v.session_id, v.embedding_model, v.embedding, v.version
    FROM loom.memory_vector_stage v
    WHERE v.org = $1 AND v.namespace = $2 AND v.memory_id = k.memory_id
    AND v.version BETWEEN k.lowest AND k.version AND v.content_sha256 = k.content_sha256
    ORDER BY v.version DESC LIMIT 1
) s
LEFT JOIN LATERAL (
    SELECT j.payload->'row' AS revision, {key_sql("j")} AS content_key
    FROM loom.memory_journal j
    WHERE s.version < k.version AND j.org = $1 AND j.namespace = $2
      AND j.memory_id = k.memory_id AND j.version = s.version
      AND j.content_sha256 = k.content_sha256
    ORDER BY j.committed_at DESC LIMIT 1
) prior ON true
"""


async def staged_vectors(
    org: str, namespace: str, revisions: Sequence[Mapping[str, Any]], model: str
) -> list[list[float] | None]:
    """The vectors of the embedder's `model` staged for the search document each of these
    live, embedded revisions serves (`_SERVING_STAGE`), as ClickHouse stores them. None for
    one with none: published (the delivery that publishes a document deletes its stage row),
    lost (a crash empties the table), a stub, or staged under another identity or model, as
    a lane would send it as a stub. Only a real content hash lets an earlier revision serve
    a later one."""
    if not revisions:
        return []
    hashes = [str(r.get("content_sha256") or "") for r in revisions]
    versions = [int(r["version"]) for r in revisions]
    records = await pg.fetch(
        _SERVING_STAGE,
        org,
        namespace,
        [UUID(str(r["memory_id"])) for r in revisions],
        versions,
        [0 if is_content_hash(h) else v for h, v in zip(hashes, versions, strict=True)],
        hashes,
    )
    out: list[list[float] | None] = [None] * len(revisions)
    for s in records:
        i = int(s["i"]) - 1
        r = revisions[i]
        if not s["own"] and (
            s["revision"] is None
            or s["content_key"] is None
            or open_row(s["revision"], s["content_key"]).get("applies_when", [])
            != r.get("applies_when", [])
        ):
            continue
        writer = (r["agent"], r["user_id"], r["session_id"])
        staged_as = (s["agent"], s["user_id"], s["session_id"])
        if staged_as == writer and s["embedding_model"] == model and s["embedding"]:
            out[i] = bfloat16_floats(bytes(s["embedding"]))
    return out


# ---- reconcile after a restore ----------------------------------------------------


# The parked deliveries an operator may release ($1, $2: an org and a namespace, each NULL
# for any): not those whose payload was cleared ($3), which have nothing to send.
_RELEASABLE = (
    "NOT settled AND lease_until = 'infinity' AND last_error <> $3 "
    "AND org = coalesce($1, org) AND namespace = coalesce($2, namespace)"
)


async def parked_to_release(org: str | None = None, namespace: str | None = None) -> int:
    """How many parked deliveries `release_parked` would make due."""
    return int(
        await pg.fetchval(
            f"SELECT count(*) FROM loom.memory_deliveries WHERE {_RELEASABLE}",
            org,
            namespace,
            PAYLOAD_CLEARED,
        )
    )


async def release_parked(org: str | None = None, namespace: str | None = None) -> int:
    """Make the parked deliveries (of `org`, of its `namespace`) due now with their
    attempts and `silent_sends` at 0 and not isolated, once what refused them is fixed
    (`loom deliveries release`). Each keeps its fence, which covers its last send. Returns
    how many."""
    done = await pg.execute(
        "UPDATE loom.memory_deliveries SET lease_until = now(), attempts = 0, isolate = false, "
        f"silent_sends = 0, last_error = '' WHERE {_RELEASABLE}",
        org,
        namespace,
        PAYLOAD_CLEARED,
    )
    return int(done.split()[-1])


async def redacted_since(after: datetime) -> list[dict[str, Any]]:
    """The revisions a redaction scrubbed after `after`, from their `memory_redactions`
    rows, which the journal's horizon keeps: (org, memory_id, version, redaction_reason),
    oldest redaction first."""
    rows = await pg.fetch(
        "SELECT org, memory_id, version, reason AS redaction_reason "
        "FROM loom.memory_redactions WHERE redacted_at > $1::timestamp AT TIME ZONE 'UTC' "
        "ORDER BY redacted_at, org, memory_id, version",
        to_naive_utc(after),
    )
    return [dict(r) for r in rows]


# `_PAYLOAD_FIELDS` on the alias `j` a journal probe gives its row (`_journal_probe`), for
# a statement that names another table beside it.
_PROBED_FIELDS = {
    f: f"j.{sql}" if sql == f else sql.replace(_PAYLOAD_ROW, "(j.payload->'row')")
    for f, sql in _PAYLOAD_FIELDS.items()
}
# A journal row as a redaction leaves it: not a row one has yet to clear (`_unscrubbed`),
# so a redacted row that stores no reason is one, and a row an `anonymize` expiry stamped
# is not.
_REDACTION_STAMPED = _unscrubbed(_PROBED_FIELDS) + " IS NOT TRUE"
# The time `redacted_owed` counts up to: its argument in seconds before the store's now.
_OWED_BY = "now() - make_interval(secs => $1)"


async def redacted_owed(ago_s: float) -> tuple[str, str] | None:
    """The org and namespace of one revision, of any org, that still owes ClickHouse a
    memory row a redaction stamped at least `ago_s` seconds ago; None with none. Its
    delivery owes MEMORY_ROW and points at a journal row that carries `redacted_at`, a
    time that long before Postgres's now, with a reason that does not start with the
    marker of an `anonymize` expiry (`_REDACTION_STAMPED`), so its send publishes the row
    stamped. The row's version, a writer's clock at a write or just above a head that ran
    ahead of it (`rows.version_over`), is no later than that time either: a row of a later
    version is not counted, whatever stamp it stores. Nor is a folded profile version
    (`_folded_profile`), which names no operand at its key.
    What the redacted operand sweep asks before its walk starts, with the time since a
    process that stores an operand with no content hash could last stamp a row: a
    redaction stamped later deletes its operands itself. A parked delivery counts, since
    an operator's retry sends it; one parked with PAYLOAD_CLEARED never sends and does
    not. A delivery of an org no claim takes (`org_registry.work_refused`) counts too: a
    claim takes it once a suspended org is active again, and an org's deletion removes it.
    So does one stored under a namespace's derived shadow. One statement over the
    deliveries of every org that still owe the memory row, each followed to the journal
    row it points at (`_journal_probe`)."""
    row = await pg.fetchrow(
        "SELECT d.org, d.namespace FROM loom.memory_deliveries d "
        f"{_journal_probe(_POINTED)} "
        f"WHERE (({_OWED_DELIVERY}) OR ({_PARKED_DELIVERY} "
        f"AND d.last_error <> '{PAYLOAD_CLEARED}')) AND d.targets & {MEMORY_ROW} <> 0 "
        f"AND {_REDACTION_STAMPED} "
        f"AND ({_folded_profile(_PROBED_FIELDS)}) IS NOT TRUE "
        f"AND ({_PROBED_FIELDS['redacted_at']})::timestamp AT TIME ZONE 'UTC' <= {_OWED_BY} "
        f"AND j.version <= (extract(epoch FROM {_OWED_BY}) * 1000000000)::bigint "
        "LIMIT 1",
        float(ago_s),
    )
    return None if row is None else (str(row["org"]), str(row["namespace"]))


# A purge's rows of its (namespace, memory_id) pairs ($2, $3), the id arm first so it
# reads the (org, memory_id) index, as an erasure page's (`steps_pg._page_where`).
def _pairs_where(alias: str) -> str:
    return (
        f"{alias}org = $1 AND {alias}memory_id = ANY($3::uuid[]) AND "
        f"({alias}namespace, {alias}memory_id) IN (SELECT * FROM unnest($2::text[], $3::uuid[]))"
    )


async def identities_at_keys(
    org: str, namespace: str, keys: Sequence[str]
) -> list[tuple[str, str, str, str, datetime | None, str, bool]]:
    """(agent, user_id, session_id, memory_key, written_at, memory_id, moved) of every
    head at `keys` in `namespace`, a deleted one too; one statement on
    `memory_current_by_key`. `written_at` is the head's write time, None for another
    hand's delete: the decision cascade's own privacy tombstone counts
    (`delete_marks.CASCADE_PRIVACY_TRACE`). `moved`: the head is the tombstone a move left
    (`labels.SUPERSEDED_TRACE`), the memory living on under the key's other name."""
    named = sorted({k for k in keys if not pg.unstorable_key([org, namespace, k])})
    if not named:
        return []
    rows = await pg.fetch(
        "SELECT agent, user_id, session_id, memory_key, memory_id::text AS memory_id, "
        "CASE WHEN row->>'tombstoned_at' IS NULL OR starts_with(row->>'source_trace', $4) "
        "THEN (row->>'updated_at')::timestamp END AS written_at, "
        "(row->>'tombstoned_at' IS NOT NULL AND row->>'source_trace' IS NOT DISTINCT FROM $5)"
        " AS moved FROM loom.memory_current "
        "WHERE org = $1 AND namespace = $2 AND memory_key = ANY($3::text[])",
        org,
        namespace,
        named,
        CASCADE_PRIVACY_TRACE,
        SUPERSEDED_TRACE,
    )
    return [
        (
            r["agent"],
            r["user_id"],
            r["session_id"],
            r["memory_key"],
            r["written_at"],
            r["memory_id"],
            bool(r["moved"]),
        )
        for r in rows
    ]


async def delete_pg_memory_keys(
    org: str,
    pairs: Sequence[tuple[str, str]],
    *,
    rows: Sequence[Mapping[str, Any]],
    saga: str = "",
) -> int:
    """Heads, the deliveries and unconfirmed markers of every revision, followers, usage
    counters and content keys of these (namespace, memory_id) pairs, a shared head of a
    pair's id with its sources, and their content in the jobs that carry it, in one
    transaction, each memory id kept as evidence (`loom.erased_memories`); then the wait
    for the removed deliveries' publishers and the scrubbed jobs' runs. The statements and
    lock order of an erasure page (`steps_pg._erase_page`), whose content-key delete goes
    with a memory's last row. `rows` are the keys' identities, for the scope's refusal
    locks: `refusals.RefusalLocked` while an erasure holds the scope. The org is marked owed
    a retirement, and the receipt of erasure `saga` ('' for none) raised to it. Called
    inside the decision purge's fence; takes none of its own. Answers the rows removed."""
    from server.memory.store import refusals

    wanted = [(ns, UUID(i)) for ns, i in sorted({(str(ns), str(i)) for ns, i in pairs})]
    if not wanted:
        return 0
    args: list[Any] = [org, [ns for ns, _ in wanted], [i for _, i in wanted]]
    where_c, where_r = _pairs_where(""), _pairs_where("r.")
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await refusals.lock_postgres(conn, rows)
        # A commit's lock order: heads by key, then generations, then deliveries by seq.
        await conn.execute(
            f"SELECT 1 FROM loom.memory_current c WHERE {_pairs_where('c.')} {_KEY_ORDER} "
            "FOR UPDATE",
            *args,
        )
        # An admission that captured the old generation checks its gap again.
        await conn.execute(
            "INSERT INTO loom.scope_generations AS g (org, scope, generation) "
            'SELECT $1, ns, 1 FROM unnest($2::text[]) AS ns ORDER BY ns COLLATE "C" '
            "ON CONFLICT (org, scope) DO UPDATE SET generation = g.generation + 1",
            org,
            sorted({ns for ns, _ in wanted}),
        )
        # Found by seq in the journal, as an erasure page finds them.
        await conn.execute(
            "SELECT 1 FROM loom.memory_deliveries d WHERE (d.org, d.namespace, d.seq) IN ("
            f"SELECT r.org, r.namespace, r.seq FROM loom.memory_journal r WHERE {where_r}) "
            "ORDER BY d.org, d.namespace, d.seq FOR UPDATE OF d",
            *args,
        )
        await conn.execute(lock_markers_sql(where_r), *args)
        await conn.execute(lock_late_sql(where_r), *args)
        await conn.execute(
            "DELETE FROM loom.memory_usage_counters WHERE (org, namespace, memory_id) IN ("
            "SELECT u.org, u.namespace, u.memory_id FROM loom.memory_usage_counters u "
            f"WHERE {_pairs_where('u.')} ORDER BY u.org, u.namespace, u.memory_id "
            "FOR UPDATE OF u)",
            *args,
        )
        # The deliveries go before the journal rows that find them.
        removed = await conn.fetchrow(
            delete_deliveries_sql(
                where_r, f"${len(args) + 1}", lease_left=pg.LEASE_LEFT_S, audit_row=AUDIT_ROW
            ),
            *args,
            pg.insert_bound_s(),
        )
        follow = await conn.fetchval(delete_followers_sql(where_r), *args)
        heads = await conn.fetchrow(
            f"WITH gone AS (DELETE FROM loom.memory_current WHERE {where_c} "
            "RETURNING org, namespace, memory_id, row->>'tombstoned_at' AS tombstoned_at), "
            f"{evidence_cte()} SELECT count(*) AS n, "
            "count(*) FILTER (WHERE tombstoned_at IS NULL) AS live FROM gone",
            *args,
        )
        # A promoted row's head, its sources with it (ON DELETE CASCADE), before the content
        # keys, which a shared head keeps; as an erasure page takes it after the heads.
        shared = await conn.fetchval(
            f"WITH gone AS (DELETE FROM loom.shared_current WHERE {where_c} RETURNING 1) "
            "SELECT count(*) FROM gone",
            *args,
        )
        deleted = await conn.execute(DELETE_CONTENT_KEYS_SQL, *args)
        # A transfer job's payload carrying a memory's content loses it, as at a redaction.
        job_leases = await jobs.scrub_memories(conn, org, wanted)
        await usage_counts.apply(conn, org, org_quota.MEMORIES, -int(heads["live"]), key=org)
        if deleted != "DELETE 0":
            # Last, so the org's retirement row is held only to the commit.
            await content_keys.mark_deleted(conn, org, saga)
    await pg.wait_out([*(float(x) for x in removed["left_s"]), *job_leases])
    return int(heads["n"]) + int(shared or 0) + int(follow or 0)
