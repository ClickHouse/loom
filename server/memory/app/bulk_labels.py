"""Each entry of a bulk memory write labelled on its own (docs/architecture/labels.md).

`memory.bulk_set` and `memory.import` compute every entry's label before anything is
written, from one read of the request's run evidence (`labels.one_call`) and the entry's
own declarations (`derived_from`, `derived_from_run`, `labels`, `derived_from_complete`).
An entry whose label is refused answers that refusal's reason as its verdict and is not
written; the others are. An entry whose label names no namespace and drops none is
written with the rest by the batch path; one whose label does is written alone, as
`memory.set` stores a labelled write: in the target's derived shadow, over the one
current version of its key. A read that fails refuses the whole call before any write.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import HTTPException

from server.core.errors import ChecksRequiredError, LoomServerError, ValidationError
from server.memory.api.models_bulk import (
    BLACKLISTED,
    CHECKS_REQUIRED,
    LOCKED,
    PINNED,
    REVIEW_REQUIRED,
    MemoryBulkSetInput,
    MemoryBulkSetOutput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_common import ChecksHeld
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import labels
from server.memory.app import provenance as app_provenance
from server.memory.app.bulk_set import handle_memory_bulk_set
from server.memory.domain.labels import LabelSet

MEMORY_BULK_SET: Final = "memory.bulk_set"

# The verdict of a labelled entry that a write of it alone refused, by the refusal's code.
_VERDICT_OF_CODE: Final[dict[str, str]] = {
    "PINNED_CONFLICT": PINNED,
    "LOCKED": LOCKED,
    "BLACKLISTED": BLACKLISTED,
    "CHECKS_REQUIRED": CHECKS_REQUIRED,
    "KEY_HOLDS_FACT": REVIEW_REQUIRED,
}
# The fields of an entry a labelled write alone stores no column or row for.
_BATCH_ONLY: Final = (
    "concepts",
    "derived",
    "question_topic",
    "temporal_anchor",
    "temporal_confidence",
    "topics",
)
# The fields of the call a labelled entry's write takes as its own.
_CALL_FIELDS: Final[set[str]] = set(MemorySetInput.model_fields) & (
    set(MemoryBulkSetInput.model_fields) - {"entries"}
)
_ENTRY_FIELDS: Final[set[str]] = set(MemorySetInput.model_fields) & set(_BulkSetEntry.model_fields)


async def handle_memory_bulk_set_op(input: MemoryBulkSetInput) -> MemoryBulkSetOutput:
    """memory.bulk_set over the wire: each entry labelled on its own."""
    out, _ = await write_labelled(input, op=MEMORY_BULK_SET)
    return out


async def write_labelled(
    input: MemoryBulkSetInput, *, op: str, dry_run: bool = False, **batch: Any
) -> tuple[MemoryBulkSetOutput, list[LabelSet | None]]:
    """The bulk write of `input` for `op`, each entry labelled first, and each entry's
    label (None for one its label refused). `batch`: the options of the batch path
    (`handle_memory_bulk_set`) for the entries it writes. Every result carries
    `label_checked` and `input_namespaces`."""
    ctx = labels.WriteContext.current(input.org, input.namespace, op)
    with labels.one_call():
        found = [await labels.entry_label(ctx, _declared(e)) for e in input.entries]
    results: list[_BulkSetResult | None] = [None] * len(found)
    plain: list[int] = []
    apart: list[int] = []
    for i, f in enumerate(found):
        if isinstance(f, ValidationError):
            results[i] = _refused(input.entries[i].memory_key, f)
        else:
            (apart if labels.carries_label(f) else plain).append(i)
    out = MemoryBulkSetOutput(written=[])
    if plain:
        out = await handle_memory_bulk_set(
            input.model_copy(update={"entries": [input.entries[i] for i in plain]}),
            dry_run=dry_run,
            **batch,
        )
        for i, r in zip(plain, out.written, strict=True):
            results[i] = r.model_copy(update=labels.reply_fields(_label(found[i])))
    for i in apart:
        results[i] = await _write_alone(input, input.entries[i], _label(found[i]), out, dry_run)
    out.written = [r for r in results if r is not None]
    return out, [f if isinstance(f, LabelSet) else None for f in found]


def _declared(entry: _BulkSetEntry) -> labels.Declared:
    refs = [labels.parse_ref(r) for r in entry.derived_from or ()]
    return labels.Declared.of(entry, refs)


def _label(found: LabelSet | ValidationError) -> LabelSet:
    assert isinstance(found, LabelSet)  # a refused entry is answered, never written
    return found


def _refused(memory_key: str, e: ValidationError) -> _BulkSetResult:
    """The result of an entry whose label a write of it alone would refuse."""
    detail = e.to_detail()
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=str(detail.get("reason") or "derivation_required"),
        next=str(detail.get("message") or ""),
    )


async def _write_alone(
    input: MemoryBulkSetInput,
    entry: _BulkSetEntry,
    label: LabelSet,
    out: MemoryBulkSetOutput,
    dry_run: bool,
) -> _BulkSetResult:
    """`entry` written as memory.set writes a labelled write, its label stored first
    unless the call is a dry run; a refusal of the write answers as the batch path
    answers it, and is listed where the batch lists it."""
    from server.memory.app.write import handle_memory_set

    body = MemorySetInput.model_validate(
        {
            **input.model_dump(include=_CALL_FIELDS),
            **entry.model_dump(include=_ENTRY_FIELDS),
            "dry_run": dry_run,
        }
    )
    body._grounding, body._evidence = entry.grounding, entry.evidence
    body._label = label
    try:
        person = await labels.person_user(input.org, label, body.user_id)
    except ValidationError as e:  # a label for one person, sent for another user
        return _refused(entry.memory_key, e)
    if person:
        body.user_id = person
    if not dry_run:
        await labels.record_write(
            input.org, input.namespace, label, actor=app_provenance.writer_actor() or ""
        )
    try:
        written = await handle_memory_set(body)
    except (HTTPException, LoomServerError) as e:
        return _write_refused(entry.memory_key, e, out, label)
    dropped = [f for f in _BATCH_ONLY if f in entry.model_fields_set]
    note = f"stored alone for its label, without {', '.join(dropped)}" if dropped else ""
    return _BulkSetResult(
        memory_key=entry.memory_key,
        version=written.version,
        memory_id=written.memory_id,
        conflict_verdict=written.conflict_verdict,
        peers=written.peers,
        next=" ".join(n for n in (written.next, note) if n),
        **labels.reply_fields(written._label or label),
    )


def _write_refused(
    memory_key: str, e: HTTPException | LoomServerError, out: MemoryBulkSetOutput, label: LabelSet
) -> _BulkSetResult:
    """The result of a labelled entry its own write refused with a code the batch path
    answers per entry (a pinned or locked key, the blacklist, a required suite, a key
    that holds an accepted fact); any other refusal is the call's."""
    detail: Any = e.detail if isinstance(e, HTTPException) else e.to_detail()
    code = str(detail.get("code", "")) if isinstance(detail, dict) else ""
    verdict = _VERDICT_OF_CODE.get(code)
    if verdict is None or e.status_code >= 500:
        raise e
    if isinstance(e, ChecksRequiredError):
        out.skipped_checks_required.extend(ChecksHeld.model_validate(h) for h in e.held)
    else:
        listed = {
            PINNED: out.skipped_pinned,
            LOCKED: out.skipped_locked,
            BLACKLISTED: out.skipped_blacklisted,
            REVIEW_REQUIRED: out.skipped_review_required,
        }[verdict]
        listed.append(memory_key)
    return _BulkSetResult(
        memory_key=memory_key,
        version=0,
        conflict_verdict=verdict,
        next=str(detail.get("message", "")),
        pinned_blocker_id=str(detail.get("pinned_blocker_id", "")),
        **labels.reply_fields(label),
    )
