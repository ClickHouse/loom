"""memory.amend: the corrected text of a bounded past span of one key.

A Revise that never touches the current belief. The call writes two versions of the key
in one insert: the correction, which holds the corrected text for `[valid_from,
valid_to)` and carries the `amend:` marker on its trace, and two stamps above it a copy
of the head, so the head's text stays the key's newest version and every read with no
time field answers as before. Both stamps fall in one microsecond
(`rows.amend_versions`): no record time holds the correction without the copy.

A read of the past (`server.memory.domain.past_time.decide`) takes the correction as
deciding only inside its span. When the span ends after the head's world start, or the
head has none, the copy states its start at the span's end: the head's text holds from
where the correction stops, and the version below still answers for the dates before
the span.

The checks are a revision's (ownership, a kind's row stored in the derived shadow, lock,
expiry, hash precondition, size, refused value, and the insert's own review and refusal
checks), so the call writes nothing memory.set would refuse for the caller and the key.
The correction is the caller's text, so it carries the label the caller's reads give it
joined with the head's, as a revision does (`write.revision_label`,
`write.revised_label`), and the copy keeps the head's. A correction of a row of the
target whose label only the derived shadow carries is refused (`refused_apart`), where
memory.update hands such a revision to memory.set. The head's text does not change, so
there is no embedding call, conflict read, supersession, graph projection or webhook
event.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Final

from fastapi import HTTPException

from server.code.app.member_writes import assert_own_row
from server.core.ch import get_client
from server.core.datetimes import (
    as_aware_utc,
    fits_datetime_column,
    naive_utc_now,
    to_naive_utc,
    to_naive_utc_second,
)
from server.core.errors import ValidationError
from server.core.hashing import sha256_value
from server.core.naming import target_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryAmendInput, MemoryAmendOutput
from server.memory.app import labels
from server.memory.app.provenance import writer_actor
from server.memory.app.set_entities import revision_entities, stored_entities
from server.memory.app.update import (
    ambiguous_key,
    candidate_key,
    check_update_precondition,
    enforce_char_limit,
    live_rows_for_key,
    refuse_blacklisted,
    unserved_over,
    update_sensitivity,
)
from server.memory.app.write import StoredApart, revised_label, revision_label
from server.memory.domain import admission
from server.memory.domain import lock as _lock
from server.memory.domain.delete_marks import amend_trace
from server.memory.domain.labels import LabelSet
from server.memory.domain.memory_types import is_embedded
from server.memory.domain.past_time import world_start
from server.memory.domain.provenance import source_class_for
from server.memory.store.rows import MemoryRow, amend_versions, json_column
from server.observability import metrics

log = logging.getLogger("loom.memory.amend")

_OP = "memory.amend"
# The reason of an amend whose correction's label only a row of the derived shadow carries,
# over a row stored in its target (`refused_apart`).
STORED_APART: Final = "amend_stored_apart"
STORED_APART_TEXT: Final = (
    "memory.amend corrects a past span where its memory is stored, served to every reader "
    "of its namespace, and this correction draws on namespaces, a person or restricted "
    "documents that not every reader there reads, so it could only be stored apart from "
    "the memory. Nothing was written. Revise the memory with memory.update, which stores "
    "such a version apart and supersedes the memory there, or amend it from a run that "
    "read none of them."
)


def refused_apart(apart: StoredApart) -> ValidationError:
    """The 422 `amend_stored_apart` of a correction whose label only a row of the derived
    shadow carries, over a row of the target (`write.StoredApart`): a corrected past span
    under the other name means nothing, as the head's text there does not change. One drawn
    from per-item reads is counted as a refused write drawn from a mirror."""
    if apart.stored.items:
        metrics.count_write_derived_from_mirror("refused", apart.stored.writer_kind)
    return ValidationError(STORED_APART_TEXT, reason=STORED_APART)


def _not_found(input: MemoryAmendInput) -> MemoryAmendOutput:
    return MemoryAmendOutput(amended=False, reason="not_found", memory_key=input.memory_key)


def _refuse_expired(head: MemoryRow) -> None:
    """An expired head is hidden from every read with no time field and the op has no
    revival: memory.update with `revive` brings the key back first."""
    expired_at = head.expires_at
    if expired_at is None or expired_at > naive_utc_now():
        return
    raise HTTPException(
        status_code=409,
        detail={
            "code": "EXPIRED",
            "message": (
                f"memory {head.memory_key!r} expired at {expired_at.isoformat()}Z; "
                "revive it with memory.update (revive=true) before amending it"
            ),
            "memory_key": head.memory_key,
            "memory_id": str(head.memory_id),
            "expires_at": expired_at.isoformat(),
        },
    )


def _span(input: MemoryAmendInput, head: MemoryRow) -> tuple[datetime, datetime]:
    """The span as the columns hold it (naive UTC, to the second), or the 422 that names
    the rule it breaks."""
    if not (fits_datetime_column(input.valid_from) and fits_datetime_column(input.valid_to)):
        raise ValidationError("valid_from and valid_to must fall between 1970 and 2106")
    start, end = to_naive_utc_second(input.valid_from), to_naive_utc_second(input.valid_to)
    if start >= end:
        raise ValidationError("the span is empty: valid_from must be before valid_to")
    if end > naive_utc_now():
        raise ValidationError("the span ends in the future: valid_to must not be after now")
    head_end = to_naive_utc(head.valid_to)
    if head_end is not None and end > head_end:
        raise ValidationError(
            "the span ends after the memory's own end: valid_to must not be after "
            f"{head_end.isoformat()}Z"
        )
    return start, end


async def _correction_row(
    input: MemoryAmendInput,
    head: MemoryRow,
    serialized: str,
    sha: str,
    *,
    version: int,
    start: datetime,
    end: datetime,
    label: LabelSet | None,
) -> dict[str, Any]:
    """The correction: a revision of `head` holding the corrected text for the span. It
    is the caller's row (`actor` from the token, `source_class` from the caller's
    trace), labelled no lower than the head, and carrying `label`, the head's joined with
    the one the caller's reads give it, in place of the head's label columns when it is
    another (`write.revised_label`)."""
    import server.memory.store as memory_repo

    sensitivity, tags = await update_sensitivity(head, serialized, list(head.tags or []))
    # The head's entities the corrected text still names, as a revision keeps them.
    entities = revision_entities(
        None,
        head.entities,
        input.value if sha != head.content_sha256 else None,
        high=sensitivity == "high",
    )
    return memory_repo.build_revision_row(
        head,
        {
            "value": serialized,
            "value_json": json_column(input.value, serialized),
            "content_sha256": sha,
            "version": version,
            "updated_at": memory_repo.written_now(),
            "valid_at": start,
            "valid_to": end,
            "actor": writer_actor(fallback=head.actor),
            "source_class": source_class_for(default="asserted", source_trace=input.source_trace),
            "source_trace": amend_trace(input.source_trace),
            "sensitivity": sensitivity,
            "tags": tags,
            **({} if entities is None else {"entities": stored_entities(entities, declared=False)}),
            **({} if label is None else labels.label_columns(label)),
        },
    )


def _head_copy(head: MemoryRow, *, version: int, end: datetime) -> tuple[dict[str, Any], bool]:
    """(The head re-emitted above the correction, whether its stated start moved). Every
    column is the head's, its `actor` and `source_class` included: its text is
    unchanged. A span that ends after the head's world start, or on a head that held
    from an unknown time, moves the copy's stated start to the span's end."""
    import server.memory.store as memory_repo

    start = world_start(head)[0]
    moved = start is None or as_aware_utc(end) > start
    overrides = {"valid_at": end} if moved else {}
    return memory_repo.build_memory_version_row(head, version=version, **overrides), moved


async def _mirror_start(head: MemoryRow, *, version: int, end: datetime, ch: Any) -> None:
    """The head's moved start on its search document, which copies `valid_at`: a
    versioned re-emit of the stored row, with no provider call."""
    import server.memory.store as memory_repo

    # A 'high' head keeps no vector: never copy one forward under it.
    if not is_embedded(head.memory_type, head.sensitivity):
        return
    try:
        await memory_repo.reemit_embedding_rows_for_key(
            head.org,
            head.namespace,
            head.agent,
            head.user_id,
            head.session_id,
            head.memory_key,
            ch=ch,
            version=version,
            valid_at=end,
        )
    except Exception as e:  # noqa: BLE001 — the start mirror is best-effort; both memory rows are in
        log.warning("memory_embeddings start mirror failed (non-fatal): %s", e)


async def handle_memory_amend(input: MemoryAmendInput) -> MemoryAmendOutput:
    """Write the corrected text of `[valid_from, valid_to)` under the key's head, and
    the head's copy above it."""
    import server.memory.store as memory_repo

    ch = get_client()
    candidates = await live_rows_for_key(input, ch)
    if not candidates:
        return _not_found(input)
    if len(candidates) > 1:
        raise ambiguous_key(input.memory_key, input.namespace, candidates, other="")
    memory_id = str(candidates[0]["memory_id"])
    head = await memory_repo.get_by_id(
        memory_id,
        org=input.org,
        namespace=str(candidates[0]["namespace"]),
        at_key=candidate_key(candidates[0], input.memory_key),
        fresh=True,
        strong=True,  # the head feeds a write
        scope=WHOLE_NAMESPACE,
    )
    if head is None:
        return _not_found(input)
    assert_own_row(head, op=_OP)
    # The correction is the caller's text: labelled from its reads first, as memory.set
    # labels a write before its checks.
    input._label = computed = await revision_label(input.org, head)
    # A kind's row stored in the shadow, apart from its typed record, takes no new text.
    labels.refuse_kind_row_in_shadow(
        _OP, head.namespace, head.memory_type, head.tags, text=labels.KIND_ROW_AMEND_TEXT
    )
    _lock.assert_unlocked(head, "value", op=_OP)
    _refuse_expired(head)
    check_update_precondition(input, head)
    start, end = _span(input, head)
    serialized = json.dumps(input.value)
    sha = sha256_value(input.value)
    enforce_char_limit(head.char_limit, serialized)
    policy = await refuse_blacklisted(input.org, head.namespace, serialized)
    try:
        label = await revised_label(input.org, computed, head, tags=head.tags or ())
    except StoredApart as apart:
        raise refused_apart(apart) from None

    correction_version, head_version = amend_versions(head)
    correction = await _correction_row(
        input,
        head,
        serialized,
        sha,
        version=correction_version,
        start=start,
        end=end,
        label=label,
    )
    copy, moved = _head_copy(head, version=head_version, end=end)
    unserved = await unserved_over(head, correction)
    if label is not None:
        # Its set and removal entries before the row that carries them.
        actor = writer_actor() or ""
        await labels.record_write(input.org, target_of(head.namespace), label, actor=actor)
    # One insert of both rows over the head read above: a head that moved since answers
    # 503 with nothing written, so no correction lands without the copy above it.
    with admission.unserved(unserved):
        await memory_repo.insert_versions_over_heads(
            [correction, copy], [head, head], exact=True, policy=policy, ch=ch
        )
    labels.count_stored(_OP, computed)
    if moved:
        await _mirror_start(head, version=head_version, end=end, ch=ch)
    return MemoryAmendOutput(
        amended=True,
        memory_id=memory_id,
        memory_key=head.memory_key,
        correction_version=correction_version,
        head_version=head_version,
        content_sha256=sha,
        head_valid_from=as_aware_utc(copy["valid_at"]),
    )


def amend_audit_subject(input: MemoryAmendInput, response: dict[str, Any]) -> dict[str, Any]:
    """What an amend's audit row records, never the corrected text nor its hash: the key,
    the span, the caller's reason, the two versions written and the fields of the label
    the caller's reads gave the correction (`labels.audit_fields`). No reader needs the
    hash, and the answer does not say whether the text is `high`."""
    return {
        **labels.audit_fields(input._label),
        "org": input.org,
        "namespace": input.namespace,
        "memory_key": str(response["memory_key"]),
        "memory_id": str(response["memory_id"]),
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "valid_from": to_naive_utc_second(input.valid_from).isoformat(),
        "valid_to": to_naive_utc_second(input.valid_to).isoformat(),
        "reason": input.reason,
        "amended": bool(response["amended"]),
        "correction_version": response["correction_version"],
        "head_version": response["head_version"],
        "source_class": source_class_for(default="asserted", source_trace=input.source_trace),
    }
