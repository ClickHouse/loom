"""`memory.update_by_id` with `disclosure`: a person publishes a kept or labelled row they
read to the readers of its own target (docs/architecture/labels.md, "Disclosure").

The row is the one the caller reads (`namespace_for_id` with viewer, then the caller's
label scope), never one it must write: a holder confirming a row writes the target, not
the namespace the row is stored in. A kept row of anyone else, read through nothing, is
answered as a missing row. The target is the row's own (`disclosure.own_target`), bound
before any check. A labelled row is rewritten in place without its items
(`declassify.drop_items`); a kept row is copied into the target as a write of its key over
memory.set's path, which stores the copy's label without the items or the kept entry once
it is settled over the version it revises, and retires no kept row, so the kept row stays
as it was; a copy the target already states in another row stores nothing and is refused
(409 `already_stated`). The call publishes the row as it is: a change to the row beside
the disclosure is refused, and `dry_run` previews a disclosure only.
"""

from __future__ import annotations

from typing import Any, Final

import server.memory.store as memory_repo
from server.core import label_scope, request_work
from server.core.errors import PreconditionFailedError, ValidationError
from server.core.label_scope import ItemRef
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryUpdateByIdOutput
from server.memory.api.models_labels import Disclosure
from server.memory.app import declassify, disclosure, labels
from server.memory.app.get_output import set_input_from_row
from server.memory.app.id_namespace import namespace_for_id, refuse_wildcard_row
from server.memory.app.write import handle_memory_set, nested_value_refusal
from server.memory.domain import labels as label_rules
from server.memory.domain.delete_marks import carried_trace
from server.memory.store.rows import MemoryRow, serves_unread_text
from server.operations.base import Role

OP: Final = "memory.update_by_id"
# The fields of the call a disclosure takes beside the row's id.
_DISCLOSURE_CALL: Final = frozenset({"org", "memory_id", "disclosure", "preview_sha256", "dry_run"})
ALONE_TEXT: Final = (
    "A disclosure publishes the row as it is: send it without a change to the row, and edit "
    "the row first or after."
)
DRY_RUN_ALONE_TEXT: Final = (
    "dry_run previews a disclosure on memory.update_by_id: send it with disclosure. A "
    "revision is written as sent."
)


def refuse_without_disclosure(input: MemoryUpdateByIdInput) -> None:
    """422, before anything is read, for a field only a disclosure takes sent without
    one: `preview_sha256`, and `dry_run`, which previews no revision."""
    disclosure.refuse_hash_alone(input.preview_sha256)
    if input.dry_run:
        raise ValidationError(DRY_RUN_ALONE_TEXT, field="dry_run")


async def handle_disclosure_by_id(
    input: MemoryUpdateByIdInput, sent: Disclosure
) -> MemoryUpdateByIdOutput:
    """The disclosure `sent` of the row `input.memory_id` (module docstring): its
    preview, stored nowhere, for a dry run or a call with no `preview_sha256`; else, once
    the confirm's checks pass, the row published and the disclosure recorded."""
    if other := sorted(input.model_fields_set - _DISCLOSURE_CALL):
        raise ValidationError(ALONE_TEXT, field=other[0])
    row = await _read_row(input)
    if row is None:
        # The answer for an id no namespace holds, so the call's ledger row names no
        # namespace either.
        request_work.drop_row_namespace()
        return MemoryUpdateByIdOutput(updated=False, dry_run=input.dry_run)
    # The op's name is written out: tests/unit/test_ledger_row_handler_namespace.py reads it.
    await gate_row("memory.update_by_id")
    entries = list(row.input_namespaces)
    target = disclosure.own_target(row.namespace, entries)
    if not target:
        raise disclosure.no_target()
    revised = await labels.revised_row(input.org, row)
    subject = disclosure.Subject(
        op=OP,
        org=input.org,
        target=target,
        items=revised.items,
        memory_id=str(row.memory_id),
        version=int(row.version),
        has_audience_entry=label_scope.holds_audience_entry(entries),
    )
    preview = await disclosure.decide(
        subject, sent, dry_run=input.dry_run, preview_sha256=input.preview_sha256
    )
    if revised.kept and serves_unread_text(row):
        # A copy writes the value back as it is, which a value whose text the read did
        # not carry cannot be: refused once the disclosure's own checks pass, at the
        # preview too, which no later preview changes.
        raise nested_value_refusal()
    if preview is not None:
        return MemoryUpdateByIdOutput(updated=False, dry_run=True, disclosure_preview=preview)
    subject = await disclosure.with_item_set(subject)
    if revised.kept:
        published = await _publish_copy(row, target, subject.items)
    elif (label := await declassify.drop_items(input.org, target, row)) is not None:
        published = {
            "memory_id": str(row.memory_id),
            "namespace": target,
            **labels.label_columns(label),
        }
    else:
        # The row moved between the confirm's read and its rewrite: nothing was stored.
        raise PreconditionFailedError(disclosure.CHANGED_TEXT, reason="preview_changed")
    await disclosure.record(subject, published)
    return MemoryUpdateByIdOutput(updated=True)


async def _read_row(input: MemoryUpdateByIdInput) -> MemoryRow | None:
    """The row as the caller reads it, or None: an id it reads in no namespace, a row its
    label scope does not admit, and a kept row of anyone else."""
    namespace = await namespace_for_id(input.org, input.memory_id, Role.VIEWER, strong=True)
    if namespace is None:
        return None
    refuse_wildcard_row(namespace)
    row = await memory_repo.get_by_id(
        input.memory_id,
        org=input.org,
        namespace=namespace,
        fresh=True,
        strong=True,
        scope=request_scope(),
    )
    if row is None:
        return None
    entries = list(row.input_namespaces)
    person = labels.request_person()
    if label_scope.holds_kept(entries) and label_rules.kept_person(entries) != person:
        return None
    return row


async def _publish_copy(row: MemoryRow, target: str, items: tuple[ItemRef, ...]) -> dict[str, Any]:
    """A kept row's disclosure of `items`: a write of its key into `target`, its content
    as it is, over memory.set's path. The write settles its label over the version it is
    served, the kept row or a newer one, then stores it without the items or the kept entry
    (`disclosure.settled`), and retires no kept row. The copy as stored; 409
    `already_stated` when the write merged into a row of `target` that states the value
    already, which stores nothing, so there is nothing to record.

    A kept row whose label also names namespaces is copied into the target's shadow, under
    the kept row's own name: there the copy is that row's next version."""
    copy = set_input_from_row(
        row,
        namespace=target,
        entities=list(row.entities),
        confidence=float(row.confidence),
        source_trace=carried_trace(row.source_trace),
        valid_at=row.valid_at,
        valid_to=row.valid_to,
        sensitivity=row.sensitivity or "",
    )
    entries, removed = label_rules.row_label(row)
    copy._label = disclosure.disclosed_label(
        label_rules.LabelSet(entries, removed, "person", "person")
    )
    copy._disclosed = items
    out = await handle_memory_set(copy, op=OP, retry_what="the publication")
    if out.noop:
        raise disclosure.already_stated(target, out.merged_into_key)
    return out._row
