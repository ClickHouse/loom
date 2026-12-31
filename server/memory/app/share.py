"""memory.update_by_id's share of a row kept in its person's own scope
(`per_item_outcome: labelled`): the row's next version, as it is, carries its items and
its namespace label without its kept entry, so every reader of its target that each
item's list admits reads it, and it replaces the key's shared version under the other
name. Only the row's person shares it, with write access on its target; a share that
also changes what the row says, a row of a personal collection, one past
`write_label_max_items` and one that carries a person entry from an audience read are
refused, with nothing stored, and so are one that would replace a shared version a person
stands behind and one of a kind's or a decision's row. The label set the shared row carries
is stored by its write right before the row, so a share refused before then stores none; a
head moved since the read (503 `ADMISSION_CONTENDED`) leaves the set stored, serving no
row. A share sent again over a row it shared and stopped before replacing the other name's
versions replaces them. A share's dry run runs the same checks and answers as the
share would, storing nothing: the dashboard's confirm states its count from it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from server.auth import sharing
from server.core import label_scope
from server.core.errors import (
    AudiencePersonEntryError,
    AuthInsufficientError,
    PerItemLabelOverLimitError,
    ValidationError,
)
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import labels
from server.memory.app import provenance as app_provenance
from server.memory.domain import labels as rules
from server.memory.domain.labels import LabelSet, Resolved, RevisedRow
from server.memory.store import protection_gate
from server.memory.store.rows import identity_of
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
SHARE_CHANGES_TEXT: Final = (
    "A share stores the row as it is, so it takes no {field}: revise the row first, then "
    "share it. Nothing was stored."
)
# The fields of a revision that change what the row says, which a share's label, the kept
# row's items, says nothing of. Each replaces the row's own once sent, empty or not.
_CHANGES: Final = ("value", "tags", "concepts", "entities", "relations", "entity_types")


class NotShared(LookupError):
    """The row is not served to the request, is kept for another person or for a writer
    identity, or holds nothing to share: its share answers as for a missing row."""


@dataclass(frozen=True, slots=True)
class Share:
    """A share the checks let through: the label the row's next version stores, how its
    answer reads (`resolved`), the key's versions under the other name it replaces, the
    label columns the revision stores in place of the kept row's (`columns`; None for a
    row shared already, which keeps its own), the cap it stores (`char_limit`): the
    one the call sends, else the row's own, since a share stores the row as it is, and the
    row's target (`home`), under whose shadow its label set is stored (`store_label`)."""

    label: LabelSet
    resolved: Resolved
    replaced: tuple[MemoryRow, ...]
    columns: Mapping[str, Any] | None
    char_limit: int | None
    home: str

    @property
    def items_read(self) -> bool:
        """Whether every item the shared row carries admits the caller, as the share's
        settlement found (`Resolved.names_items`): what its pin guard takes as
        `items_read` (`conflict_candidates._reads_unseen`), which decides whether it reads
        the pinned rows of the set the shared row is stored with where the request's scope
        did not check that set."""
        return self.resolved.names_items


def asks_share(input: MemoryUpdateByIdInput) -> bool:
    """Whether a revision by id asks to share the row it revises."""
    return input.per_item_outcome == "labelled"


def refuse_changes(input: MemoryUpdateByIdInput) -> None:
    """Refuse a share that also changes what the row says (422 `VALIDATION_FAILED`, reason
    `share_changes`, with `field` naming the first such field sent): the shared row
    carries the kept row's items, which name no read the new content came from. A field is
    a change once sent, empty or not, since it replaces the row's own (`[]` clears its
    tags); one sent as null keeps the row's and passes. Nothing is stored."""
    for name in _CHANGES:
        if name in input.model_fields_set and getattr(input, name) is not None:
            text = SHARE_CHANGES_TEXT.format(field=name)
            raise ValidationError(text, reason="share_changes", field=name)


async def refuse_unwritten(org: str, memory_id: str) -> None:
    """For a share whose caller writes no namespace holding `memory_id`, when the request
    is served the row (`labels.serves`) and it is kept for the caller's person: 403
    `personal_collection` for a row kept in a personal collection, as a caller who writes
    it is refused, else 403 `writer_required` (a writer grant revoked since it was kept
    included), with nothing stored and no item named. Returns for any other caller, whom
    the share answers as for a missing row (`update._no_live_row`, which files the call
    under no namespace)."""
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
    if row is None or not await labels.serves(org, row):
        return
    revised = await labels.revised_row(org, row)
    if not _callers(revised):
        return
    if sharing.is_personal(revised.home):
        raise AuthInsufficientError(SHARE_PERSONAL_TEXT, reason="personal_collection")
    raise AuthInsufficientError(SHARE_WRITER_TEXT, reason="writer_required")


async def prepare(input: MemoryUpdateByIdInput, existing: MemoryRow) -> Share:
    """The share of `existing`, fetched for a caller with write access on its target
    whatever its label, as the revision `input` asks it, checked, storing nothing: a dry
    run is answered from the share returned (`answer`), and the write stores the label set
    of a kept row's next version once its own checks pass (`store_label`). A row that is
    neither kept nor carries an item, which holds nothing to share, and a row the request
    is not served (`labels.serves`) are answered as missing (`NotShared`), never revised
    with no change. Its checks over a kept row, in order: the row is kept for the caller's
    person (`NotShared` otherwise); its target is no personal collection (403
    `personal_collection`); its items are within `write_label_max_items` (422
    `per_item_label_over_limit`, cause `share_width`); its label carries no person entry
    from an audience read (422 `audience_person_entry`).
    Then, over any row, no version it replaces is one a person stands behind, as
    memory.set refuses (`protection_gate`). The checks every revision runs follow, at the
    dry run and at the write (`update._refuse_unrevisable`): a kind's or a decision's row
    stored in a derived shadow is refused there (422 `label_too_wide`, cause `record`). A
    row that carries items and no kept entry is shared already: the share replaces what
    the other name still holds of its key, and writes it again under its own label."""
    revised, item_set = await labels.revised_with_set(input.org, existing)
    if not (revised.kept or revised.items) or not await labels.serves(input.org, existing):
        raise NotShared()
    if revised.kept:
        _refuse_unshareable(revised, existing)
    entries, removed = rules.row_label(existing)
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
        identity_of(existing), existing.memory_key, scope=WHOLE_NAMESPACE, own_actor=own
    )
    replaced = pair.others(existing.namespace)
    await protection_gate.refuse_early(replaced, "text")
    # A row shared already names no person: its answer is the caller's.
    person = revised.person or labels.request_person()
    resolved = await labels.shared_outcome(input.org, revised.home, revised.items, person)
    cap = existing.char_limit if input.char_limit is None else input.char_limit
    if not revised.kept:
        return Share(label, resolved, replaced, None, cap, revised.home)
    columns = {"input_namespaces": list(label.entries), "label_set_id": label.label_set_id}
    return Share(label, resolved, replaced, columns, cap, revised.home)


async def store_label(org: str, share: Share | None) -> None:
    """Store the label set a kept row's shared version carries (`labels.record_write`),
    which its write (`update._write_revision`) asks right before the row, once every check
    of the share and of the write has passed, so a share refused before then stores none; a
    head moved since the read (503 `ADMISSION_CONTENDED`) leaves the set stored, serving no
    row. Nothing for a revision that shares nothing (None) or a row shared already, which
    keeps its own."""
    if share is None or share.columns is None:
        return
    await labels.record_write(
        org, share.home, share.label, actor=app_provenance.writer_actor() or ""
    )


def _refuse_unshareable(revised: RevisedRow, existing: MemoryRow) -> None:
    """`prepare`'s checks of a kept row, in order, each storing nothing and naming no
    item."""
    if not _callers(revised):
        raise NotShared()
    if sharing.is_personal(revised.home):
        raise AuthInsufficientError(SHARE_PERSONAL_TEXT, reason="personal_collection")
    if len(revised.items) > int(settings.write_label_max_items):
        raise PerItemLabelOverLimitError(cause="share_width")
    if label_scope.holds_audience_entry(rules.row_label(existing)[0]):
        raise AudiencePersonEntryError()


async def finished(share: Share, op: str) -> dict[str, Any]:
    """Once the shared version is stored: the key's versions under the other name retired
    (`labels.supersede_other_name`), and the answer's per-item parts (`answer`)."""
    await labels.supersede_other_name(share.replaced, op)
    return answer(share)


def answer(share: Share) -> dict[str, Any]:
    """The per-item parts of a share's answer (`withheld`, `withheld_from_readers`), its
    dry run's included."""
    return labels.per_item_fields(replace(share.label, resolved=share.resolved))


def _callers(revised: RevisedRow) -> bool:
    """Whether `revised` is kept for the person the request reads as."""
    return revised.kept and bool(revised.person) and revised.person == labels.request_person()
