"""The writers a declassification rewrites a row through, one per table it rewrites
(`store.declassify.TABLES`): each stores the row with its new label under the name the
label selects, the target's derived shadow while it names a namespace and the target once
it is empty, and retires the version under the other name, so the key keeps one current
version. A row that moved since the selection is left as it is (False)."""

from __future__ import annotations

import logging
from typing import Final

from server.core import naming
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.memory.app import labels
from server.memory.domain.labels import LabelSet
from server.memory.store.declassify import Selected

log = logging.getLogger(__name__)

_MOVED_TEXT: Final = "the document could not be moved to {target} ({reason}); nothing of it changed"


async def place(org: str, target: str, row: Selected, label: LabelSet) -> bool:
    """Rewrite `row`, a selected row of `target` or its shadow, with `label`. Whether it
    was rewritten."""
    if row.table == "loom.memory":
        return await _memory(org, target, row, label)
    if row.table == "loom.working_memory":
        return await _block(org, target, row, label)
    if row.table == "loom.documents":
        return await _document(org, target, row, label)
    raise ValueError(f"no declassify writer for {row.table}")


async def _memory(org: str, target: str, row: Selected, label: LabelSet) -> bool:
    """A memory row, as a copy writes one (`copy_ops.copy_one`): the heads at the key under
    both names read with sequential consistency, the new version held to the head under
    the name it is stored in, the version under the other name superseded. A row that
    stays where it is keeps its vectors and chunks, relabelled; a row that moves is queued
    for the embedding worker, as a copy is."""
    import server.memory.store as memory_repo
    from server.memory.app import set_chunks
    from server.memory.app.embed_queue import queue_written
    from server.memory.domain.redaction_lineage import is_content_hash
    from server.memory.store.rows import next_version, version_over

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
        return False
    head = heads.get(keys[0])
    version = version_over(head) if head is not None else next_version()
    columns = labels.label_columns(label) | {"derived_from_run": row.run}
    new = memory_repo.build_memory_version_row(
        current,
        namespace=store_in,
        version=version,
        updated_at=memory_repo.written_now(),
        **columns,
    )
    await memory_repo.insert_versions_over_heads([new], [head], ch=ch, exact=True)
    if store_in != namespace:
        await labels.supersede([current], trace=labels.SUPERSEDED_TRACE)
        await queue_written([new], ch=ch)
        return True
    mirror = {"label_set_id": label.label_set_id, "reach_removed": list(label.reach_removed)}
    identity = keys[0]
    try:
        hashes = (
            {identity: current.content_sha256} if is_content_hash(current.content_sha256) else {}
        )
        await memory_repo.reemit_embedding_rows_for_keys(
            [(identity, mirror | ({"version": version} if hashes else {}))],
            ch=ch,
            of_content=hashes,
        )
    except Exception as e:  # noqa: BLE001 — the row's declassified version stands; an old label serves fewer readers
        log.warning("declassify: vector relabel failed (non-fatal): %s", type(e).__name__)
    await set_chunks.relabel_row_chunks(
        current,
        label_set_id=label.label_set_id,
        reach_removed=label.reach_removed,
        ch=ch,
    )
    return True


async def _block(org: str, target: str, row: Selected, label: LabelSet) -> bool:
    """A working-memory block (`working_memory.relabel_block`)."""
    from server.memory.app import working_memory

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
    relabelled = LabelSet(
        entries=label.entries,
        reach_removed=label.reach_removed,
        writer_rule=label.writer_rule,
        writer_kind=label.writer_kind,
        derived_from_run=row.run,
    )
    return await working_memory.relabel_block(block, at=(namespace, row.version), label=relabelled)


async def _document(org: str, target: str, row: Selected, label: LabelSet) -> bool:
    """A document: stored again in place with its chunks relabelled while its label names
    a namespace, or moved to the target as `knowledge.move` moves one once the label is
    empty (`move.relabel`). A document a source sync owns, or one the move leaves where it
    is, refuses the confirm: nothing of it changed."""
    from server.knowledge.app import move

    namespace, uri = row.key
    columns = labels.label_columns(label) | {"derived_from_run": row.run}
    reason = await move.relabel(
        org,
        namespace,
        uri,
        version=row.version,
        dst=labels.store_namespace(target, label),
        label=columns,
    )
    if reason == "busy":
        return False
    if reason:
        raise ValidationError(_MOVED_TEXT.format(target=target, reason=reason))
    return True
