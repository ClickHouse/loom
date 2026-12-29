"""The kept decisions a narrowing of a source splits (docs/architecture/decision-lineage.md,
Narrowing a source), as the sync worker: run by the assignment that stores the switch and
again by each pass of the retirement the switch queued, which retires the copies the switch
left in the namespace only once a run leaves no decision there (`source_retirements`). Each
run finds only what an earlier one left, since a decision split or moved holds no edge from
the source's documents in the namespace any more, and every run of one switch queues its
re-derivations under one change (`change_id`). The switch marks the split owed in the
source's sync state (`SPLIT_OWED`) in the state write that asks for its full turn, so the
copy age scan runs it again once the copies are retired, whichever build retired them; a
retirement pass marks it for an entry whose switch wrote no mark (`owe_split`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping

from server.core import request_work
from server.core.diagnostics import private_work
from server.knowledge.app import mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.sources import KnowledgeSource, json_object
from server.memory.app import decision_narrowing

# The key of a source's sync state under which the split of its narrowing is owed: the
# `queued_at` of the switch's entry, which names the change its re-derivations are queued
# under (`change_id`). Once the entry is gone the copy age scan runs the split again each
# pass until a run leaves no decision, one left for a person included, which it counts
# meanwhile (`source_retirements._split_owed`).
SPLIT_OWED = "decisions_split_owed"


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


async def owe_split(src: KnowledgeSource, queued_at: str) -> None:
    """Mark in `src`'s sync state, under its namespace's sources lease, that the split of
    its narrowing queued at `queued_at` is owed (`SPLIT_OWED`), as the switch does: called
    by each retirement pass whose run leaves a decision or raises, before the copies
    retire, for an entry an earlier build's switch queued with no mark, which a build whose
    retirement runs no split retires at once. The state is read first without the lease,
    and the lease taken only to write a mark it lacks."""
    if _owed(await source_ops._read_state(src)) == queued_at:
        return
    async with source_ops.sources_lease(src.org, src.namespace):
        stored = await source_ops._read_state(src)
        if _owed(stored) != queued_at:
            await source_ops._update_state(src, stored, {SPLIT_OWED: queued_at})


def _owed(state: Mapping[str, str]) -> str:
    """The switch whose split the sync state `state` marks owed, '' for none."""
    return str(json_object(state.get("detail", "")).get(SPLIT_OWED) or "")


__all__ = ["SPLIT_OWED", "change_id", "owe_split", "split_decisions"]
