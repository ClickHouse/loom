"""The kept decisions a narrowing of a source splits (docs/architecture/decision-lineage.md,
Narrowing a source), as the sync worker: run by the assignment that stores the switch and
again by each pass of the retirement the switch queued, which retires the copies the switch
left in the namespace only once a run leaves no decision there (`source_retirements`). Each
run finds only what an earlier one left, since a decision split or moved holds no edge from
the source's documents in the namespace any more, and every run of one switch queues its
re-derivations under one change (`change_id`)."""

from __future__ import annotations

from collections.abc import Callable

from server.core import request_work
from server.core.diagnostics import private_work
from server.knowledge.app import mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.app import decision_narrowing


def change_id(source_id: str, queued_at: str) -> str:
    """The change a narrowing's re-derivations are queued and capped under: one per
    switch, named by the source and the time its retirement entry was queued, which the
    assignment and each retirement pass read alike."""
    return f"narrowed:{source_id}:{queued_at}"


async def split_decisions(
    src: KnowledgeSource, queued_at: str, spent: Callable[[], bool]
) -> decision_narrowing.Narrowed:
    """Split the kept decisions of `src`'s namespace that its documents support, now that
    `src` is read per item, under the change its switch queued at `queued_at`
    (`decision_narrowing.narrow`), starting none once `spent` answers True; the
    namespace's mirror is made when it has none and a decision is split."""

    async def mirror_of() -> str:
        async def still_current() -> None:
            await source_ops._require_source_namespace(src.org, src.namespace)
            await source_ops._require_no_erasure(src.org, src.namespace)

        return await mirrors.ensure_mirror(src.org, src.namespace, still_current=still_current)

    # The split reads and writes the mirror's rows: a request is marked as one that does.
    request_work.mark_mirrored()
    with private_work():
        return await decision_narrowing.narrow(
            src.org,
            collection=src.namespace,
            mirror_of=mirror_of,
            source_name=src.name,
            source_id=src.source_id,
            change_id=change_id(src.source_id, queued_at),
            spent=spent,
        )


__all__ = ["change_id", "split_decisions"]
