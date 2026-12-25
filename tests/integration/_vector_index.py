"""A namespace's vector index for an integration test, a document index unless the call
names another plane's: its method row, written through the state module for a test
that needs an index on a namespace below the size `knowledge.vector_search_set` offers
one from; the raw state rows of an org and the clock of the store that holds them
(ClickHouse's, or Postgres's under the Postgres authority); and the build's turns for
that one namespace, run in the test's process against the test's stores. Each is called
inside `tests.integration._in_process`, which connects the client and closes the
Postgres pool. `audit_due` makes the ready index's hourly audit due at its next turn,
and `restarted` makes its graphs read as every replica reads them after a restart.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from server.core import instances, pg
from server.core.ch import get_client
from server.core.vectors.index import budget, pg_state
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.chunk_terms import TERMS, TERMS_RESET
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.settings import settings

_SLOTS = (vi.METHOD, vi.RESET, vi.BUILD, vi.PURGE, vi.PURGE_DUE, TERMS, TERMS_RESET)
_ROWS = (
    "SELECT namespace, slot, value, detail, toUnixTimestamp64Milli(written_at) AS written_ms "
    "FROM loom.chunk_vector_state FINAL WHERE org = {org:String} ORDER BY namespace, slot"
)
_CH_NOW = "SELECT toUnixTimestamp64Milli(now64(3)) AS now_ms"
_PG_NOW = "SELECT floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint AS now_ms"


async def set_method(
    org: str, namespace: str, value: str = vi.HNSW, *, spec: vi.IndexSpec = DOCUMENT_INDEX
) -> None:
    """Write the namespace's `method` row in the index of `spec`."""
    await index_state.write_method(spec, org, namespace, value, actor="test")


async def state_rows(org: str) -> list[dict[str, Any]]:
    """Every state row of the org's namespaces, in the store that holds them: its
    namespace, slot, value, parsed detail and version in epoch milliseconds."""
    if index_state.in_postgres(DOCUMENT_INDEX):
        rows, _now_ms = await pg_state.read_slots(_SLOTS, org=org)
    else:
        rows = await get_client().query_all(_ROWS, {"org": org})
    return [
        {
            "namespace": str(r["namespace"]),
            "slot": str(r["slot"]),
            "value": str(r["value"]),
            "detail": r["detail"]
            if isinstance(r["detail"], dict)
            else json.loads(r["detail"] or "{}"),
            "written_ms": int(r["written_ms"]),
        }
        for r in rows
    ]


async def store_now_ms() -> int:
    """The clock of the store that holds the state, in epoch milliseconds: what a
    stamp the state module writes is."""
    if index_state.in_postgres(DOCUMENT_INDEX):
        return int(await pg.fetchval(_PG_NOW))
    row = await get_client().query_one(_CH_NOW)
    return int(row["now_ms"])


def stamp(ms: int) -> str:
    """A time as a writer stamps it in a detail (`YYYY-MM-DD HH:MM:SS.mmm`, UTC)."""
    return vi.from_epoch_ms(ms).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


async def build_until_ready(
    org: str, namespace: str, *, model: str, plane: engine.Plane = build.DOCUMENTS
) -> vi.IndexState:
    """The build's turns for the namespace's index of `plane` until it is `ready`, half
    a second apart while the staging table's merges and the mutation that builds its
    graphs run in the background. The test is the namespace's only writer and no search
    holds an older state, so neither the drop nor the catch-up waits, and the build
    takes the staging table's parts as they are once their count stops falling. A first
    build places a document index in `loom.chunk_vectors`, the table the tests read."""
    ch, spec = get_client(), plane.spec
    whole_after_ms, engine.whole_after_ms = engine.whole_after_ms, lambda: 0
    unread_after_ms, engine.unread_after_ms = engine.unread_after_ms, lambda: 0
    settle, vi.MERGE_SETTLE_SECONDS = vi.MERGE_SETTLE_SECONDS, 0
    per_class = settings.vector_index_tables_per_class
    settings.vector_index_tables_per_class = 1
    try:
        outcomes: list[str] = []
        while vi.READY not in outcomes[-1:] and len(outcomes) < 120:
            if outcomes:
                await asyncio.sleep(0.5)
            below_age_ms, below_live = await instances.read_below(ch, spec.migration)
            _, staging_live = await instances.read_below(ch, spec.staging_migration)
            env = engine.Pass(
                plane=plane,
                model=model,
                width=await index_state.declared_width(spec),
                below_age_ms=below_age_ms,
                below_live=below_live,
                staging_live=staging_live,
                limit=await budget.limit_bytes(),
                tables=await index_state.table_slots(spec) if len(spec.tables) > 1 else {},
            )
            state = await index_state.build_state(spec, org, namespace)
            outcomes.append(await engine.advance(state, env))
        assert outcomes[-1] == vi.READY, outcomes[-10:]
        return await index_state.build_state(spec, org, namespace)
    finally:
        engine.whole_after_ms = whole_after_ms
        engine.unread_after_ms = unread_after_ms
        vi.MERGE_SETTLE_SECONDS = settle
        settings.vector_index_tables_per_class = per_class


async def audit_due(org: str, namespace: str) -> None:
    """Write the namespace's ready row again as it reads two hours on: its audit is due,
    and no fill statement of the build can still commit."""
    state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    assert state.build == vi.READY
    old = stamp(await store_now_ms() - 2 * 3600 * 1000)
    await index_state.write_build(
        DOCUMENT_INDEX,
        org,
        namespace,
        vi.READY,
        detail=json.dumps({**state.detail, vi.AUDITED_AT: old, vi.FILL_STARTED_AT: old}),
        actor="test",
    )


async def restarted(org: str, namespace: str) -> None:
    """Write the namespace's ready row again with each replica's warm-up older than any
    replica's start, as the row reads once every replica restarted: a search scans the
    namespace as `cold` until a build pass warms its graphs again."""
    state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    assert state.build == vi.READY and state.detail.get(vi.WARM), state.detail
    before = {replica: {**entry, "at": 0} for replica, entry in state.detail[vi.WARM].items()}
    await index_state.write_build(
        DOCUMENT_INDEX,
        org,
        namespace,
        vi.READY,
        detail=json.dumps({**state.detail, vi.WARM: before}),
        actor="test",
    )
