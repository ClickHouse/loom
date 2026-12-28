"""The clusters of a namespace's clustered document copy (`loom.chunk_ivf`) whose rows a
delete outside the clusters lease took: the purge of retired versions
(`retired_purge.delete_copies`) and every delete of versions (`chunks.delete_versions`:
the document purge, a move taken back, a write's own chunks of a document an erasure
removed). A centroid is a mean of the rows its cluster held when it was taken, so such a
cluster's centroid may still be computed from a vector no row holds any more, which a
later erasure of its writer could not find. Each delete therefore records the clusters
that hold one of its rows on the namespace's `recentre` state row, before it runs and
again after it, and the upkeep of the clusters and every user erasure re-centre them
from the rows left, then settle the record (`vector_ivf_maintenance`). A derived shadow's
row is its target's `recentre/documents/derived` (`methods.SHADOW_RECENTRE_SLOT`), as no
state row is written under a shadow's name; its clusters are trained within its label
sets (`shadow_clusters`), and their upkeep re-centres them, or an erasure drops them.

The row's detail is a counter and, per cluster, the count it was last recorded at. A
re-centre settles only the clusters it moved, at counts up to the one it read: a delete
that records a cluster again meanwhile, whose rows the re-centre may have read before
they went, keeps it for the next: recording after the delete covers a row still live
when it is deleted, which a re-centre between the two records may have counted (a mean
leaves a retired row out). Every write of the row runs under the namespace's short
`vector_recentre` lease, held for one read and one write of the row.

A copy under the clusters lease (a split's, an assignment's or a rewrite's) that read a
row before the delete masked it and committed after it writes the row back under
another cluster. The copy reads the rows it copied from again once it committed, and
deletes the copies of those gone; that read misses a delete not applied yet. So the
delete, which waits until every replica applied it, is followed by a read of the rows
it named: a cluster that holds one still is recorded, and the delete sent again. One of
the two reads runs after both the copy's commit and the delete's mask, and each is
sequentially consistent, so it sees a copy committed on another replica.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Collection, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Final

from server.core import leases, naming
from server.core.ch import decision_reads, own_write_reads
from server.core.repo_base import _CHClient
from server.core.vectors.index import methods
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX

# The lease over the `recentre` row, held for one read and one write of it.
# not a setting: one read and one write of a row fit it many times over
LEASE_SECONDS: Final = 60.0
# not a setting: a delete that cannot record its clusters within the wait fails, and
# runs again
WAIT_SECONDS: Final = 30.0
_HELD: Final = "<held>"
# The clusters of the namespace that hold a row the delete's condition names; the fresh
# tier has no centroid.
CLUSTERS_HELD: Final = (
    "SELECT groupUniqArray(cid) AS cids FROM loom.chunk_ivf WHERE org = {org:String} "
    f"AND namespace = {{ns:String}} AND cid != 0 AND ({_HELD})"
)


@dataclass(frozen=True)
class Due:
    """A namespace's `recentre` row: the counter, and each cluster's count when it was
    last recorded."""

    seq: int = 0
    clusters: Mapping[int, int] = field(default_factory=dict)

    def upto(self, cid: int) -> Due:
        """The clusters up to `cid` alone, as read at the same count: those a re-centre
        that stopped after `cid` moved."""
        return Due(self.seq, {c: n for c, n in self.clusters.items() if c <= cid})


def _lease_name(org: str, namespace: str) -> str:
    """The key of the namespace's `vector_recentre` lease, which a LeaseBusy names as the
    lease it could not take: one spelling, so every build contends for the same key."""
    return f"vector_recentre:{org}:{namespace}"


def lease(org: str, namespace: str) -> AbstractAsyncContextManager[bool]:
    """Claim the namespace's `recentre` row for one read and one write of it."""
    return leases.holding(_lease_name(org, namespace), ttl_s=LEASE_SECONDS, wait_s=WAIT_SECONDS)


async def delete_recorded(
    org: str,
    namespace: str,
    delete: Callable[[], Awaitable[object]],
    *,
    where: str,
    params: Mapping[str, Any],
    ch: _CHClient,
) -> None:
    """`delete` of the copy rows `where` names (a condition with no org or namespace
    term, with its `params`), which returns once every replica applied it, with the
    clusters that hold one recorded before it and, raised or not, again after it; then
    the same again for a row a copy wrote back meanwhile (the module's docstring).
    LeaseBusy when a record waits past `WAIT_SECONDS`: that delete is not sent. The reads
    are decision statements, read with sequential consistency: a cluster they miss keeps
    the vector of a row no erasure finds, and a copy committed on another replica just
    before is seen."""
    await _deleting(org, namespace, await _held(org, namespace, where, params, ch), delete)
    if back := await _held(org, namespace, where, params, ch):
        await _deleting(org, namespace, back, delete)


async def _held(
    org: str, namespace: str, where: str, params: Mapping[str, Any], ch: _CHClient
) -> set[int]:
    with own_write_reads(), decision_reads():
        row = await ch.query_one(
            CLUSTERS_HELD.replace(_HELD, where), {**params, "org": org, "ns": namespace}
        )
    return {int(c) for c in (row or {}).get("cids") or ()}


async def _deleting(
    org: str, namespace: str, cids: Collection[int], delete: Callable[[], Awaitable[object]]
) -> None:
    if cids:
        await _record(org, namespace, cids)
    try:
        await delete()
    finally:
        if cids:
            await _record(org, namespace, cids)


async def _record(org: str, namespace: str, cids: Collection[int]) -> None:
    async with lease(org, namespace) as mine:
        if not mine:
            raise leases.LeaseBusy(_lease_name(org, namespace))
        held = await due_in(org, namespace)
        seq = held.seq + 1
        await _write(org, namespace, seq, {**held.clusters, **dict.fromkeys(cids, seq)})


async def settle(org: str, namespace: str, read: Due) -> None:
    """Drop the clusters of `read`, as read before their re-centre, that no delete
    recorded again since; the others stay."""
    if not read.clusters:
        return
    async with lease(org, namespace) as mine:
        if not mine:
            raise leases.LeaseBusy(_lease_name(org, namespace))
        held = await due_in(org, namespace)
        left = {c: n for c, n in held.clusters.items() if c not in read.clusters or n > read.seq}
        await _write(org, namespace, held.seq, left)


def _address(namespace: str) -> tuple[str, str]:
    """The (namespace, slot) of the namespace's `recentre` row: a derived shadow's is its
    target's scope `derived` (`methods.state_address`)."""
    held, scope = methods.state_address(namespace)
    return held, methods.SHADOW_RECENTRE_SLOT if scope else methods.RECENTRE_SLOT


async def due_in(org: str, namespace: str) -> Due:
    """The namespace's `recentre` row, read now."""
    held, slot = _address(namespace)
    rows = await index_state.read_slots(DOCUMENT_INDEX, [slot], org=org, namespace=held)
    return _due(rows[0]["detail"]) if rows else Due()


async def due(org: str, namespaces: Collection[str] | None = None) -> dict[str, Due]:
    """Each namespace of the org (of `namespaces` alone, when given) with a cluster to
    re-centre, read now, a derived shadow under its own name."""
    rows = await index_state.read_slots(
        DOCUMENT_INDEX, [methods.RECENTRE_SLOT, methods.SHADOW_RECENTRE_SLOT], org=org
    )
    found = {
        naming.shadow_of(str(r["namespace"]))
        if r["slot"] == methods.SHADOW_RECENTRE_SLOT
        else str(r["namespace"]): _due(r["detail"])
        for r in rows
    }
    return {
        ns: d for ns, d in found.items() if d.clusters and (namespaces is None or ns in namespaces)
    }


def _due(detail: Mapping[str, Any]) -> Due:
    return Due(
        int(detail.get("seq") or 0), {int(c): int(n) for c, n in detail.get("clusters") or ()}
    )


async def _write(org: str, namespace: str, seq: int, clusters: Mapping[int, int]) -> None:
    held, slot = _address(namespace)
    await index_state.write_slot(
        DOCUMENT_INDEX,
        org,
        held,
        slot,
        str(len(clusters)) if clusters else "",
        detail=json.dumps({"seq": seq, "clusters": sorted(clusters.items())}),
        actor=DOCUMENT_INDEX.actor,
    )
