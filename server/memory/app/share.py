"""memory.update_by_id's share of a row kept in its person's own scope
(`per_item_outcome: labelled`): the row's next version, with or without a new value,
carries its items and its namespace label without its kept entry, so every reader of its
target that each item's list admits reads it, and it replaces the key's shared version
under the other name. Only the row's person shares it, with write access on its target;
a row of a personal collection, one past `write_label_max_items` and one that carries a
person entry from an audience read are refused, with nothing stored."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from server.auth import sharing
from server.core import label_scope
from server.core.errors import (
    AudiencePersonEntryError,
    AuthInsufficientError,
    PerItemLabelOverLimitError,
)
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import labels
from server.memory.app import provenance as app_provenance
from server.memory.domain import labels as rules
from server.memory.domain.labels import LabelSet, Resolved, RevisedRow
from server.memory.store.rows import Identity
from server.settings import settings

if TYPE_CHECKING:
    from server.memory.api.models_crud import MemoryUpdateByIdInput
    from server.memory.store import MemoryRow

SHARE_WRITER_TEXT: Final = (
    "Sharing a kept row needs write access to its target, so it was not shared and nothing "
    "was stored."
)
SHARE_PERSONAL_TEXT: Final = (
    "A row kept in your personal collection is not shared with a target: disclose it "
    "instead. Nothing was stored."
)


class NotShared(LookupError):
    """The row is kept for another person or for a writer identity: its share answers as
    for a missing row."""


@dataclass(frozen=True, slots=True)
class Share:
    """A share the checks let through: the label the row's next version stores, how its
    answer reads (`resolved`), and the key's versions under the other name it replaces."""

    label: LabelSet
    resolved: Resolved
    replaced: tuple[MemoryRow, ...]


def asks_share(input: MemoryUpdateByIdInput) -> bool:
    """Whether a revision by id asks to share the row it revises."""
    return input.per_item_outcome == "labelled"


async def refuse_unwritten(org: str, memory_id: str) -> None:
    """For a share whose caller writes no namespace holding `memory_id`: 403
    `writer_required` when the caller reads the row and it is kept for the caller's
    person (a writer grant revoked since it was kept included), with nothing stored and no
    item named. Returns for any other caller, whom the share answers as for a missing row
    (`update._no_live_row`, which files the call under no namespace)."""
    import server.memory.store as memory_repo
    from server.memory.app.id_namespace import namespace_for_id

    own = app_provenance.writer_actor() or ""
    namespace = await namespace_for_id(org, memory_id, strong=True, own_actor=own)
    if namespace is None:
        return
    row = await memory_repo.get_by_id(
        memory_id,
        org=org,
        namespace=namespace,
        fresh=True,
        strong=True,
        scope=WHOLE_NAMESPACE,
        own_actor=own,
    )
    if row is not None and _callers(await labels.revised_row(org, row)):
        raise AuthInsufficientError(SHARE_WRITER_TEXT, reason="writer_required")


async def planned(input: MemoryUpdateByIdInput, existing: MemoryRow) -> Share | None:
    """The share of `existing`, read by a caller with write access on its target, as the
    revision `input` asks it; None for a row that is not kept, which the revision writes
    as any other. Its checks, in order: the row is kept for the caller's person
    (`NotShared` otherwise); its target is no personal collection (403
    `personal_collection`); its items are within `write_label_max_items` (422
    `per_item_label_over_limit`, cause `share_width`); its label carries no person entry
    from an audience read (422 `audience_person_entry`). The label set the next version
    carries is stored here, before the row, and `input` takes its columns."""
    revised, item_set = await labels.revised_with_set(input.org, existing)
    if not revised.kept:
        return None
    if not _callers(revised):
        raise NotShared()
    if sharing.is_personal(revised.home):
        raise AuthInsufficientError(SHARE_PERSONAL_TEXT, reason="personal_collection")
    if len(revised.items) > int(settings.write_label_max_items):
        raise PerItemLabelOverLimitError(cause="share_width")
    entries, removed = rules.row_label(existing)
    if any(label_scope.is_person_entry(e) and not label_scope.is_kept_entry(e) for e in entries):
        raise AudiencePersonEntryError()
    label = LabelSet(
        tuple(sorted(e for e in entries if not label_scope.is_kept_entry(e))),
        removed,
        "person",
        "person",
        checked=False,
        items=revised.items,
        item_set_id=item_set,
    )
    own = app_provenance.writer_actor() or ""
    pair = await labels.key_pair(
        Identity(**{field: getattr(existing, field) for field in Identity.model_fields}),
        existing.memory_key,
        scope=WHOLE_NAMESPACE,
        own_actor=own,
    )
    resolved = await labels.shared_outcome(input.org, revised.home, revised.items, revised.person)
    await labels.record_write(input.org, revised.home, label, actor=own)
    input._relabel = {"input_namespaces": list(label.entries), "label_set_id": label.label_set_id}
    return Share(label, resolved, pair.others(existing.namespace))


async def finished(share: Share, op: str) -> dict[str, Any]:
    """Once the shared version is stored: the key's versions under the other name retired
    (`labels.supersede_other_name`), and the answer's per-item parts (`withheld`,
    `withheld_from_readers`)."""
    await labels.supersede_other_name(share.replaced, op)
    return labels.per_item_fields(replace(share.label, resolved=share.resolved))


def _callers(revised: RevisedRow) -> bool:
    """Whether `revised` is kept for the person the request reads as."""
    return revised.kept and bool(revised.person) and revised.person == labels.request_person()
