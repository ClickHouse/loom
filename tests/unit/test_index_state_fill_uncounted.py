"""A search or a write reads its org's vector index state, and the fleet's beats, from
this process's caches (`index_state._state`, `index_state.verified_states`,
`instances.fleet_state_cached`), filled by whichever request misses them. A fill reads
every namespace of the org, or every process sharing the store, so it is the request's
private work: what a request counts is the same whether the cache was cold or warm and
whatever other namespaces hold.

A defect these fail on: a fill whose statements count on the request that missed the
cache, in its ledger figures or its `Server-Timing`, or carry its request id in
`log_comment`, where `cost.summary`'s compute would charge them to the caller.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import ch as ch_module
from server.core import instances, pg, request_work
from server.core.schema import vector_index_ddl
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX
from server.transport.http import server_timing_header

ORG = "acme"
# The request's own statement: its read of the caller's namespace.
OWN_ROWS = 30
# The rows each namespace holds in a state table: method, build, reset and more.
UNIT_ROWS = 6
TAG = "memory.search req-1"


class _Store:
    """The state tables, the declared index and the heartbeats of an org whose namespaces
    are `namespaces`, each holding a graph; each statement notes what it read on the bound
    work, as the client notes a statement's summary, and the `log_comment` it would send."""

    def __init__(self, namespaces: list[str]) -> None:
        self.namespaces = namespaces
        self.comments: list[str] = []

    def _noted(self, rows: int) -> None:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
        )
        self.comments.append(ch_module.query_settings().get("log_comment", ""))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self._noted(UNIT_ROWS * len(self.namespaces))
        if sql == index_state.sql(DOCUMENT_INDEX).state:
            return [
                {"org": ORG, "namespace": ns, "slot": slot, "value": value, "detail": "{}"}
                for ns in self.namespaces
                for slot, value in ((vi.METHOD, vi.HNSW), (vi.BUILD, vi.READY))
            ]
        if sql == index_state.sql(MEMORY_INDEX).org_build_states:
            return [
                {
                    "org": ORG,
                    "namespace": ns,
                    "scope": "shared",
                    "method": vi.HNSW,
                    "build": vi.READY,
                    "build_detail": json.dumps({"model": "m", "width": 4}),
                }
                for ns in self.namespaces
            ]
        assert "argMax(schema_version, heartbeat_at)" in sql, sql
        return [{"instance_id": "i", "schema_version": MEMORY_INDEX.scopes_migration}]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self._noted(len(self.namespaces))
        if sql == vector_index_ddl.DECLARED:
            return {"type_full": "vector_similarity('hnsw', 'cosineDistance', 4, 'bf16', 32, 0)"}
        assert "newest_age_ms" in sql, sql
        return {"newest_age_ms": 10**9, "later_age_ms": 10**9, "lowest_live": None}


async def _slot_values() -> Any:
    return await index_state.slot_values(DOCUMENT_INDEX, ORG)


async def _fresh_slot_values() -> Any:
    return await index_state.fresh_slot_values(DOCUMENT_INDEX, ORG)


async def _verified_states() -> Any:
    found = await index_state.verified_states(MEMORY_INDEX, ORG)
    return None if found is None else found.indexed("team-a", "shared")


async def _whole_builds_live() -> Any:
    return await index_state.whole_builds_live(MEMORY_INDEX)


READS: dict[str, Callable[[], Awaitable[Any]]] = {
    "slot_values": _slot_values,
    "fresh_slot_values": _fresh_slot_values,
    "verified_states": _verified_states,
    "whole_builds_live": _whole_builds_live,
}


async def _request(
    monkeypatch: pytest.MonkeyPatch, read: str, *, others: bool, warm: bool
) -> tuple[tuple[int, int, int], str, list[str]]:
    """The counted work, the `Server-Timing` and the `log_comment` of each statement of one
    HTTP request of team-a's that reads its own rows and then `read`, on a cold cache or on
    one a call before it filled. With `others`, team-b holds a graph too."""
    store = _Store(["team-a", "team-b"] if others else ["team-a"])
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(index_state, "_default_client", lambda: store)
    monkeypatch.setattr(ch_module, "get_client", lambda: store)
    monkeypatch.setattr(instances, "get_client", lambda: store)
    index_state.reset_cache()
    instances._fleet.clear()
    if warm:
        await READS[read]()
        store.comments.clear()
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}),
        request_work.bind(bag),
        ch_module.query_tag(TAG),
    ):
        store._noted(OWN_ROWS)
        await READS[read]()
        timing = server_timing_header(5, narrowed=False)
    index_state.reset_cache()
    instances._fleet.clear()
    return (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes), timing, store.comments


@pytest.mark.parametrize("read", sorted(READS))
def test_a_cache_fill_counts_nothing_on_the_request_that_missed_it(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """team-a's request counts its own statement alone, whether it filled the cache with
    team-b's state in it, filled it with team-a's alone, or found it warm: the fill's
    statements, rows and bytes depend on other namespaces and on other requests' timing.
    They carry the op alone in `log_comment`, with no request id."""
    cold = asyncio.run(_request(monkeypatch, read, others=True, warm=False))
    alone = asyncio.run(_request(monkeypatch, read, others=False, warm=False))
    warm = asyncio.run(_request(monkeypatch, read, others=True, warm=True))
    work, timing, comments = cold
    assert work == alone[0] == warm[0] == (1, OWN_ROWS, 100 * OWN_ROWS)
    assert timing == alone[1] == warm[1]
    assert timing.endswith('ch;dur=1.0;desc="1 statement, 3 kB"'), timing
    own, *fill = comments
    assert own == TAG
    assert fill and set(fill) == {"memory.search"}
