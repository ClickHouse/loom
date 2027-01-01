"""`memory.update_by_id` with `disclosure`: a person publishes a kept or labelled row they
read to the readers of its own target (docs/architecture/labels.md, "Disclosure").

The row is the one the caller reads (`namespace_for_id` with viewer, then the caller's label
scope), never one it must write: a holder confirming a row writes the target, not the
namespace the row is stored in. A kept row of anyone else is answered as a missing row,
unless an open publication request naming the caller lets it read that version
(`publish_requests`). The target is bound before any check: the target of such a request
that the call names, else the row's own (`disclosure.own_target`), else the newest such
request's. A caller who reads the row through requests alone and names another target is
answered as for a missing row, and the requests stay open. A kept row's disclosure, once
recorded, closes its open requests to the target. A labelled row is rewritten in place
without its items (`declassify.drop_items`), once no pinned row of another identity holds
its key against the readers the rewrite adds (`_refuse_beside_pin`, at its preview too); a
kept row is copied into the target as a write of its key over memory.set's path, which
judges the copy against the pins and stores the copy's label without the items or the kept
entry once it is settled over the version it revises, and retires no kept row, so the kept
row stays as it was; a copy the target already states in another row stores nothing and
is refused (409 `already_stated`). A kept row's preview is judged as its copy where
memory.set is served that row: its person's disclosure to its own target, while no newer
version of the key is served to them (`_confirm_serves_row`). A kind's row the
disclosure would store apart, a kept row's copy or a labelled row rewritten in its shadow,
is refused (422 `label_too_wide`), at the preview too. The call publishes the row as it is:
a change to the row beside the disclosure is refused, and `dry_run` previews a disclosure,
or a share (`share.asks_share`), never a revision.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

import server.memory.store as memory_repo
from server.auth import namespace_labels
from server.core import label_scope, naming, request_work
from server.core.ch import get_client
from server.core.errors import LabelTooWideError, PreconditionFailedError, ValidationError
from server.core.label_scope import ItemRef
from server.identity.app.policy_gate import gate_row
from server.identity.app.request_scope import request_scope
from server.memory.api.models_crud import MemoryUpdateByIdInput, MemoryUpdateByIdOutput
from server.memory.api.models_labels import Disclosure
from server.memory.app import declassify, disclosure, labels, pin_guard, publish_requests, share
from server.memory.app.get_output import set_input_from_row
from server.memory.app.id_namespace import (
    checking_id,
    namespace_for_id,
    refuse_wildcard_row,
    requested_only,
)
from server.memory.app.write import handle_memory_set, nested_value_refusal
from server.memory.domain import labels as label_rules
from server.memory.domain.delete_marks import carried_trace
from server.memory.domain.provenance import (
    class_from_trace,
    class_marker,
    fenced_class,
    is_declarable,
)
from server.memory.domain.transcript_rows import EVENT_SOURCE_TRACE
from server.memory.store.rows import MemoryRow, identity_of, serves_unread_text
from server.operations.base import Role

OP: Final = "memory.update_by_id"
# The fields of the call a disclosure takes beside the row's id.
_DISCLOSURE_CALL: Final = frozenset({"org", "memory_id", "disclosure", "preview_sha256", "dry_run"})
ALONE_TEXT: Final = (
    "A disclosure publishes the row as it is: send it without a change to the row, and edit "
    "the row first or after."
)
DRY_RUN_ALONE_TEXT: Final = (
    "dry_run previews a disclosure or a share on memory.update_by_id: send it with "
    "disclosure, or with per_item_outcome labelled. A revision is written as sent."
)


def refuse_without_disclosure(input: MemoryUpdateByIdInput) -> None:
    """422, before anything is read, for a field only a disclosure takes sent without
    one: `preview_sha256`, and `dry_run` unless it previews a share, since it previews no
    revision."""
    disclosure.refuse_hash_alone(input.preview_sha256)
    if input.dry_run and not share.asks_share(input):
        raise ValidationError(DRY_RUN_ALONE_TEXT, field="dry_run")


async def handle_disclosure_by_id(
    input: MemoryUpdateByIdInput, sent: Disclosure
) -> MemoryUpdateByIdOutput:
    """The disclosure `sent` of the row `input.memory_id` (module docstring): its
    preview, stored nowhere, for a dry run or a call with no `preview_sha256`; else, once
    the confirm's checks pass, the row published and the disclosure recorded."""
    if other := sorted(input.model_fields_set - _DISCLOSURE_CALL):
        raise ValidationError(ALONE_TEXT, field=other[0])
    with checking_id():
        read = await _read_row(input)
    target = "" if read is None else _bound_target(read, sent.target)
    if read is None or target is None:
        # The answer for an id no namespace holds, so the call's ledger row names no
        # namespace either.
        request_work.drop_row_namespace()
        return MemoryUpdateByIdOutput(updated=False, dry_run=input.dry_run)
    row = read.row
    # The op's name is written out: tests/unit/test_ledger_row_handler_namespace.py reads it.
    await gate_row("memory.update_by_id")
    entries = list(row.input_namespaces)
    if not target:
        raise disclosure.no_target()
    revised = await labels.revised_row(input.org, row)
    if revised.items:
        request_work.mark_mirrored()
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
    # Refused once the disclosure's own checks pass, at the preview too, which no later
    # preview changes: a kept row's copy writes the value back as it is, which a value whose
    # text the read did not carry cannot be; and a kind's row the disclosure would store
    # apart, a kept row's copy as memory.set's dry run refuses it, a labelled row rewritten
    # in place in its shadow. A kept row's copy judges again the version it is served, for
    # one that moved since this read, and meets the pin guard on memory.set's path at the
    # confirm, so only its preview is judged here, and only where memory.set is served the
    # kept row (`_confirm_serves_row`).
    if revised.kept and serves_unread_text(row):
        raise nested_value_refusal()
    refused = disclosure.kind_disclosure_refusal(row.memory_type, row.tags, entries)
    if refused is not None:
        raise refused
    if not revised.kept or (preview is not None and await _confirm_serves_row(read, target)):
        await _refuse_beside_pin(row, target)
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
    if revised.kept:
        await publish_requests.close_on_disclosure(input.org, str(row.memory_id), target)
    return MemoryUpdateByIdOutput(updated=True)


async def _refuse_beside_pin(row: MemoryRow, target: str) -> None:
    """Refuse a disclosure as `pin_guard.refuse_relabelled` refuses the version it would
    store: the row without its items or a kept entry (`disclosure.copy_label`; a labelled
    row's rewrite also keeps the row's run, `declassify.drop_items_label`, which no pin
    check reads), in the target's shadow while that label stores it apart, else in the
    target. Its text reaches readers the items or the kept entry left out, so a pinned row
    of another identity among the rows that label is judged beside holds the key against
    it, as against a new text (`pin_guard.reaches_past`): a labelled row's disclosure and
    its preview, and a kept row's preview where its confirm's memory.set is served that
    row and judges the copy so over it (`_confirm_serves_row`)."""
    label = disclosure.copy_label(*label_rules.row_label(row))
    stored = naming.shadow_of(target) if label.stored_apart else target
    columns = {"namespace": stored, **labels.label_columns(label)}
    await pin_guard.refuse_relabelled(row, columns, ch=get_client())


async def _confirm_serves_row(read: _Read, target: str) -> bool:
    """Whether memory.set, writing the copy of a kept row's disclosure to `target`, is
    served that row, the version it judges the copy over (`labels.key_pair`, read only
    then): for the row's person disclosing to its own target, while no newer version of the
    key is served to them. memory.set serves a kept version to its person alone, so a holder
    through a publication request is served another version of the key or none; so is a
    person disclosing to a target their own request names, which does not hold the kept
    row. Those previews are not judged beside pins, so they can pass where their confirm is
    refused."""
    if target != read.own:
        return False
    row = read.row
    writer = identity_of(row).model_copy(update={"namespace": target})
    served = (await labels.key_pair(writer, row.memory_key, scope=request_scope())).served
    at = (row.memory_id, row.namespace, row.version)
    return served is not None and (served.memory_id, served.namespace, served.version) == at


@dataclass(frozen=True, slots=True)
class _Read:
    """The row a disclosure names as the caller reads it, the row's own target for the
    caller (`disclosure.own_target`), and the targets of the open requests naming the
    caller that let it read this version, the newest first."""

    row: MemoryRow
    own: str
    requested: tuple[str, ...]


def _bound_target(read: _Read, sent: str) -> str | None:
    """The target a disclosure of `read` is bound to: a requested target the call names, so
    the row's person named in their own request publishes to it as any holder does, else
    the row's own, else the newest requested one, which the checks then refuse the call's
    other target against. '' for a row with neither; None for a row the caller reads
    through requests alone when the call names none of their targets."""
    if sent in read.requested:
        return sent
    if read.own:
        return read.own
    if not read.requested:
        return ""
    entries = list(read.row.input_namespaces)
    if label_rules.kept_person(entries) != labels.request_person():
        return None
    return read.requested[0]


async def _read_row(input: MemoryUpdateByIdInput) -> _Read | None:
    """The row as the caller reads it, or None: an id it reads in no namespace, a row its
    label scope does not admit, and a kept row of anyone else that no open request naming
    the caller lets it read."""
    namespace = await namespace_for_id(
        input.org, input.memory_id, Role.VIEWER, strong=True, via_request=True
    )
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
    if row is None or await requested_only(input.org, namespace, row):
        return None
    entries = list(row.input_namespaces)
    kept = label_scope.holds_kept(entries)
    requested: tuple[str, ...] = ()
    if kept:
        version = label_scope.row_version(row)
        targets = await namespace_labels.requested_targets(input.org, str(row.namespace), version)
        requested = tuple(targets)
    if kept and label_rules.kept_person(entries) != labels.request_person() and not requested:
        return None
    return _Read(row, disclosure.own_target(row.namespace, entries), requested)


# The trace that implies each class no write may declare, for a row whose own does not.
_CLASS_TRACES: Final = {"extracted": "conversation:", "observed": "observe.extract:"}


def _copy_trace(row: MemoryRow, target: str) -> str:
    """The trace a kept row's copy into `target` carries. For an `extracted` or `observed`
    row, a prefix that implies the class, without the source the row's trace names, since
    the target's readers may not be served that source; '' for any other class. A profile
    built from memories of `target` keeps its trace: `memory.redact` of one of them finds
    the profiles of its namespace under agent '-' by the ids there."""
    built = row.memory_type == "profile" and class_marker(row.source_trace) == "profile.fold"
    if built and row.agent == "-" and naming.target_of(row.namespace) == target:
        return carried_trace(row.source_trace)
    if row.source_class not in _CLASS_TRACES:
        return ""
    if row.source_class == "observed" and row.source_trace.startswith(EVENT_SOURCE_TRACE):
        return EVENT_SOURCE_TRACE  # by which reads tell a step's transcript from a fact
    marker = class_marker(row.source_trace)
    if class_from_trace(marker) == row.source_class:
        return marker
    return _CLASS_TRACES[row.source_class]


async def _publish_copy(row: MemoryRow, target: str, items: tuple[ItemRef, ...]) -> dict[str, Any]:
    """A kept row's disclosure of `items`: a write of its key into `target`, its content
    as it is, over memory.set's path. The write settles its label over the version it is
    served, the kept row or a newer one, then stores it without the items or the kept entry
    (`disclosure.settled`), and retires no kept row. The copy as stored; 409
    `already_stated` when the write merged into a row of `target` that states the value
    already, which stores nothing, so there is nothing to record.

    A kept row whose label also names namespaces is copied into the target's shadow, under
    the kept row's own name: there the copy is that row's next version, and memory.set
    retires the row's links to the turns its capture stored beside it right before the copy
    is stored (`labels.retire_narrowed_links`), since the copy drops the kept entry those turns
    were read under. A copy into the target reads no link of the shadow, and a copy into
    the shadow refused before that step stores nothing, so the kept row keeps its links; one
    refused after it leaves them retired, as failing closed takes: contention past the
    admission deadline, the write fence, a Postgres commit refusal, or under Postgres a
    verdict gone stale at the commit whose next round merges the copy, 409
    `already_stated`. A decision's or another kind's row whose copy would be stored there
    is refused 422 `label_too_wide`, cause `record`, as memory.set refuses one
    (`MemorySetInput._kind_row`): its typed record is stored in the namespace. The preview
    and the confirm refuse the row they read (`disclosure.kind_disclosure_refusal`); this
    judges the version the write is served, and refuses in the disclosure's words."""
    held = fenced_class(row.source_class)
    copy = set_input_from_row(
        row,
        namespace=target,
        entities=list(row.entities),
        confidence=float(row.confidence),
        source_trace=_copy_trace(row, target),
        # A class a write may declare is kept; the trace implies the others.
        source_class=held if is_declarable(held) else None,
        valid_at=row.valid_at,
        valid_to=row.valid_to,
        sensitivity=row.sensitivity or "",
    )
    copy._label = disclosure.copy_label(*label_rules.row_label(row))
    copy._disclosed = items
    copy._kind_row = labels.is_kind_row(copy.memory_type, copy.tags)
    try:
        out = await handle_memory_set(copy, op=OP, retry_what="the publication")
    except LabelTooWideError as e:
        if e.extra.get("cause") != "record":
            raise
        # A kept version that moved since the read, whose label the write joined.
        names = e.extra.get("namespaces") or ()
        raise labels.not_carried(
            disclosure.KIND_ROW_DISCLOSURE_TEXT, list(names), cause="record"
        ) from None
    if out.noop:
        raise disclosure.already_stated(target, out.merged_into_key)
    return out._row
