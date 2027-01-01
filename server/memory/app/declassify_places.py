"""The writers a declassification rewrites a row through, one per table it rewrites
(`store.declassify.TABLES`): each stores the row with its new label under the name the
label selects, the target's derived shadow while it names a namespace and the target once
it is empty, and retires the version under the other name, so the key keeps one current
version. A row that moved since the selection is left as it is. A memory row whose key
holds a newer live version under the other name, which that version's write failed to
supersede, is superseded now and not rewritten, so no later dry run selects it again. A
declassification discloses a memory row, never the turns a capture stored beside it in
the shadow: its links to them are retired before its new version is stored and again
once it is in, and before a row left behind is superseded."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Final

import server.memory.store as memory_repo
from server.core import naming
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.knowledge.app import move
from server.memory.app import labels, working_memory
from server.memory.app.embed_queue import queue_written
from server.memory.domain.labels import LabelSet, left_by_a_move
from server.memory.domain.webhook_events import EventType
from server.memory.store import apart_turns
from server.memory.store.declassify import Selected
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.store.rows import MemoryRow, next_version, version_over

_MOVED_TEXT: Final = "the document could not be moved to {target} ({reason}); nothing of it changed"

# A memory row moved from the shadow to the target: the event its new version is announced
# with to the target's webhooks, and that version.
Moved = tuple[EventType, dict[str, Any]]


async def place(
    org: str, target: str, row: Selected, label: LabelSet, landed: Callable[[], object]
) -> Moved | None:
    """Rewrite `row`, a selected row of `target` or its shadow, with `label`, calling
    `landed` once its new version is stored: a moved memory row's embedding queue raises
    after the row counts as rewritten; a failed supersede of its version under the other
    name (`labels.supersede_other_name`), or a failed relabel of a row's vectors or chunks,
    is logged and leaves them as they were, served to fewer readers. A row that moved
    since the selection is left, and `landed` is not called. Returns the announcement of
    a memory row moved from the shadow to the target (`Moved`), which a disclosure sends;
    None for any other row."""
    if row.table == "loom.memory":
        return await _memory(org, target, row, label, landed)
    if row.table == "loom.working_memory":
        if await _block(org, target, row, label):
            landed()
    elif row.table == "loom.documents":
        if await _document(org, target, row, label):
            landed()
    else:
        raise ValueError(f"no declassify writer for {row.table}")
    return None


async def _memory(
    org: str, target: str, row: Selected, label: LabelSet, landed: Callable[[], object]
) -> Moved | None:
    """A memory row, as a copy writes one (`copy_ops.copy_one`): the heads at the key under
    both names read with sequential consistency, the new version held to the head under
    the name it is stored in, the version under the other name superseded. A head that
    moved before the write refuses it (503 `ADMISSION_CONTENDED`, nothing written), so
    the row is left. A row whose key holds a newer live version under the other name,
    left live by a supersede that failed (reads serve the newer), is superseded as that
    write would have done, and not counted: writing it over the newer version would serve
    older text. Its links in the shadow to turns stored there are retired first, and a
    retirement that fails refuses the confirm: a capture that read the row while it stood
    may have linked them after the move's own retirements, and a later version stored in
    the shadow under its id would read them. A decision's or another kind's row whose new
    label still names a namespace is rewritten in the shadow as any row is: its text does
    not change, as a touch, a verify, an unpin and an item re-point write such a row's
    versions there, and leaving it would make the confirm's count depend on the type of
    rows the caller may not read. A row that stays where it is keeps its vectors and
    chunks, relabelled; a row that moves is queued for the embedding worker, as a copy is.
    Its links in the shadow to turns stored there are retired before the write and again
    once it ends (`labels.links_retired`): those turns were read under the label being
    narrowed, and a read judges a turn by the label of the memory version whose link it
    follows, this one or a later version of the same id stored in the shadow again under
    another label. A retirement before the write that fails stops the row unwritten. The
    one after it catches a capture that linked the row between the two and read its
    version before the insert (`evidence.unlink_moved`); it records a failure for repair
    when it fails or the row was sent and not confirmed in, and never raises. Returns the
    announcement of a row moved to the target (`Moved`), else None."""
    namespace, agent, user_id, session_id, key = row.key
    store_in = labels.store_namespace(target, label)
    other = naming.shadow_of(target) if store_in == target else target
    keys = [(org, n, agent, user_id, session_id, key) for n in (store_in, other)]
    ch = get_client()
    heads = await memory_repo.memory_rows_by_identity_keys(
        keys, ch=ch, sequential=True, include_tombstoned=True
    )
    current = heads.get((org, namespace, agent, user_id, session_id, key))
    if current is None or current.tombstoned_at is not None or current.version != row.version:
        return None
    shadowed = naming.is_shadow(namespace)
    if any(
        h is not None and h.tombstoned_at is None and h.version > current.version
        for h in heads.values()
    ):
        if shadowed:
            # A capture that read this version while it stood linked turns to it, which a
            # later version stored in the shadow under this id would read.
            await apart_turns.retire_links(org, namespace, key, row.id, ch=ch)
        await labels.supersede_other_name([current], "governance.declassify")
        return None
    head = heads.get(keys[0])
    version = version_over(head) if head is not None else next_version()
    new = memory_repo.build_memory_version_row(
        current,
        namespace=store_in,
        version=version,
        updated_at=memory_repo.written_now(),
        **labels.label_columns(label),
    )
    # The row's links in the shadow to turns stored there, retired around the insert.
    retired = [
        {
            "org": org,
            "namespace": namespace,
            "agent": agent,
            "user_id": user_id,
            "memory_key": key,
            "memory_id": row.id,
        }
    ]
    moved: Moved | None = None
    try:
        async with labels.links_retired(
            retired if shadowed else [], op="governance.declassify", ch=ch
        ) as landing:
            # `confirm` runs before the insert's holder cleanup, publication or hearing of
            # evidence can fail: the row is in.
            await memory_repo.insert_versions_over_heads(
                [new], [head], ch=ch, exact=True, on_send=landing.send, on_commit=landing.confirm
            )
            landed()
            if store_in != namespace:
                await labels.supersede_other_name([current], "governance.declassify")
                await queue_written([new], ch=ch)
                moved = (_event_over(head), new) if store_in == target else None
            else:
                await labels.relabel_in_place(
                    current,
                    version=version,
                    label_set_id=label.label_set_id,
                    reach_removed=label.reach_removed,
                    ch=ch,
                    op="declassify",
                )
    except AdmissionContendedError:
        return None  # refused before the insert was sent: nothing written
    return moved


def _event_over(head: MemoryRow | None) -> EventType:
    """The event of a version moved to the target over `head`, its key's version there:
    `memory.revised` over one the target's webhooks last announced as live, a live version
    or the deletion a write to the shadow left unannounced (`left_by_a_move`),
    else `memory.written`."""
    if head is not None and (head.tombstoned_at is None or left_by_a_move(head)):
        return "memory.revised"
    return "memory.written"


async def _block(org: str, target: str, row: Selected, label: LabelSet) -> bool:
    """A working-memory block (`working_memory.relabel_block`)."""
    namespace, agent, user_id, session_id, run_id, block_key = row.key
    block = working_memory.BlockAt(
        org=org,
        namespace=target,
        agent=agent,
        user_id=user_id,
        session_id=session_id,
        run_id=run_id,
        block_key=block_key,
    )
    return await working_memory.relabel_block(block, at=(namespace, row.version), label=label)


async def _document(org: str, target: str, row: Selected, label: LabelSet) -> bool:
    """A document: stored again in place with its chunks relabelled while its label names
    a namespace, or moved to the target as `knowledge.move` moves one once the label is
    empty (`move.relabel`). A document a source sync owns, or one the move leaves where it
    is, refuses the confirm: nothing of it changed."""
    namespace, uri = row.key
    reason = await move.relabel(
        org,
        namespace,
        uri,
        version=row.version,
        dst=labels.store_namespace(target, label),
        label=labels.label_columns(label),
    )
    if reason == "busy":
        return False
    if reason:
        raise ValidationError(_MOVED_TEXT.format(target=target, reason=reason))
    return True
