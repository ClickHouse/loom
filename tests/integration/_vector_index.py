"""A namespace's document vector index for an integration test: its method row, written
straight into `loom.chunk_vector_state` for a test that needs an index on a namespace
below the size `knowledge.vector_search_set` offers one from, and the build's turns for
that one namespace, run in the test's process against the test's ClickHouse.
"""

from __future__ import annotations

from server.core import instances
from server.core.ch import get_client
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain import vector_index as vi
from server.knowledge.store import vector_index as repo

_SET_METHOD = (
    "INSERT INTO loom.chunk_vector_state (org, namespace, slot, value, actor, written_at) "
    "SELECT {org:String}, {ns:String}, 'method', {value:String}, 'test', "
    "greatest(now64(3), newest + toIntervalMillisecond(1)) FROM ("
    "SELECT max(written_at) AS newest FROM loom.chunk_vector_state FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND slot = 'method')"
)


async def set_method(org: str, namespace: str, value: str = vi.HNSW) -> None:
    """Write the namespace's `method` row."""
    ch = get_client()
    await ch.connect()
    try:
        await ch.execute(_SET_METHOD, {"org": org, "ns": namespace, "value": value})
    finally:
        await ch.disconnect()


async def build_until_ready(org: str, namespace: str, *, model: str) -> vi.IndexState:
    """The build's turns for the namespace until its index is `ready`: one that begins
    and one that builds an index of this size, and a few more for a merge or a second
    catch-up walk. The test is the namespace's only writer and no search holds an
    older state, so neither the drop nor the catch-up waits."""
    ch = get_client()
    await ch.connect()
    whole_after_ms, build.whole_after_ms = build.whole_after_ms, lambda: 0
    unread_after_ms, build.unread_after_ms = build.unread_after_ms, lambda: 0
    try:
        outcomes: list[str] = []
        while vi.READY not in outcomes[-1:] and len(outcomes) < 8:
            below_age_ms, below_live = await instances.read_below(ch, vi.VECTOR_INDEX_MIGRATION)
            env = build.Pass(
                model=model,
                width=await repo.declared_width(),
                below_age_ms=below_age_ms,
                below_live=below_live,
            )
            outcomes.append(await build.advance(await repo.build_state(org, namespace), env))
        assert outcomes[-1] == vi.READY, outcomes
        return await repo.build_state(org, namespace)
    finally:
        build.whole_after_ms = whole_after_ms
        build.unread_after_ms = unread_after_ms
        await ch.disconnect()
