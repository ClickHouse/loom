"""A namespace's vector index for an integration test, a document index unless the call
names another plane's: its method row, written through the state module for a test that
needs an index without the op's dry run and budget checks, and the `building` row of a
build that began, from which a write copies its index rows; the raw state rows of an org
and the clock of the store that holds them (ClickHouse's, or Postgres's under the
Postgres authority); and the build's turns for that one namespace, run in the test's
process against the test's stores. Each is called inside `tests.integration._in_process`,
which connects the client and closes the Postgres pool. `build_until_ready` runs the
build's turns until the index is `ready`, `build_until` until the state is as a test
needs it, and `turn` runs one; a memory graph is built per scope, so its calls name the
scope. `audit_due` makes the ready index's hourly audit due at its next turn, and
`restarted` makes its graphs read as every replica reads them after a restart.
`memory_ivf_until_ready` runs the memory `ivf` build's turns for a namespace's memories
or chunks until it is `ready`, `memory_ivf_audited` runs one with its hourly audit due,
and `memory_dead_deleted` deletes the copy rows of versions a revision replaced, by key,
as the build does. `ivf_until_ready` runs the `ivf` build's turns for a namespace until
it is `ready`: as one cluster below the scan threshold, past it once its clusters pass
their recall check.
`ivf_turn` runs one more, and `fills_aged` makes the build's last fill batch two hours
old, so an erasure waits out none. `ivf_pass` runs one pass of the `ivf` builds over the
namespaces it names, as the worker runs it after the `hnsw` turns, and
`clusters_until_ready` its passes until a namespace set to `hnsw` has its copy clustered
and checked. `copy_counted` writes a namespace's `copy/documents` row as the daily count
does. `delete_user_copies` deletes a user's copy rows as the user
step does, without the re-centre around the deletes.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any

from server.core import governance_journal, pg
from server.core.ch import get_client
from server.core.vectors.index import budget, pg_state
from server.core.vectors.index import build as engine
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.embedding import get_embedder
from server.erasure.store import steps_memory
from server.knowledge.app import vector_copy_state, vector_ivf_build, vector_ivf_maintenance
from server.knowledge.app import vector_index_build as build
from server.knowledge.domain.chunk_terms import TERMS, TERMS_RESET
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_copy as copy_repo
from server.memory.app import vector_ivf_build as memory_ivf_build
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import vector_copy as memory_copy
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


async def begin_build(org: str, namespace: str) -> None:
    """Write the namespace's `building` row, as a build writes it when it begins: a write
    copies the namespace's index rows from then on, into `loom.chunk_vectors`, where an
    index with no graph slot is."""
    await index_state.write_build(
        DOCUMENT_INDEX, org, namespace, vi.BUILDING, detail=json.dumps({"reset": 0}), actor="test"
    )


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


async def _no_fill_wait(*_: Any, **__: Any) -> float:
    return 0.0


@contextmanager
def _no_waits(tables_per_class: int = 1) -> Iterator[None]:
    """The test is the namespace's only writer, no search holds an older state and no fill
    statement of an earlier build still runs, so neither the drop nor the catch-up waits,
    and the build takes the staging table's parts
    as they are once their count stops falling. A first build places the index in
    `loom.chunk_vectors`, the table the tests read, or with `tables_per_class` above 1 in
    the first that many tables as the part budget places it."""
    whole_after_ms, engine.whole_after_ms = engine.whole_after_ms, lambda: 0
    unread_after_ms, engine.unread_after_ms = engine.unread_after_ms, lambda: 0
    fill_wait, index_state.fill_wait_seconds = index_state.fill_wait_seconds, _no_fill_wait
    settle, vi.MERGE_SETTLE_SECONDS = vi.MERGE_SETTLE_SECONDS, 0
    per_class = settings.vector_index_tables_per_class
    settings.vector_index_tables_per_class = tables_per_class
    try:
        yield
    finally:
        engine.whole_after_ms = whole_after_ms
        engine.unread_after_ms = unread_after_ms
        index_state.fill_wait_seconds = fill_wait
        vi.MERGE_SETTLE_SECONDS = settle
        settings.vector_index_tables_per_class = per_class


async def turn(
    org: str,
    namespace: str,
    *,
    model: str,
    plane: engine.Plane = build.DOCUMENTS,
    scope: str = "",
) -> str:
    """One turn of the build of `plane` for the namespace, or for its `scope` where the
    index builds scopes apart (`IndexSpec.scopes`), as a pass gives it: with the graph
    table the index is in from the same state read (`IndexState.placed`), and whether a
    first build may be placed in the other graph tables from the live processes
    (`engine.read_tables_ready`); what it left the build as."""
    spec = plane.spec
    state = await index_state.build_state(spec, org, namespace, scope)
    width, quantization = await index_state.declared_index(spec)
    env = engine.Pass(
        plane=plane,
        model=model,
        width=width,
        quantization=quantization,
        fleet=await engine.read_fleet(spec),
        limit=await budget.limit_bytes(),
        tables={(org, namespace): state.placed} if state.placed else {},
        tables_ready=await engine.read_tables_ready(spec),
    )
    return await engine.advance(state, env)


async def build_until_ready(
    org: str,
    namespace: str,
    *,
    model: str,
    plane: engine.Plane = build.DOCUMENTS,
    scope: str = "",
    tables_per_class: int = 1,
) -> vi.IndexState:
    """The build's turns for the namespace's index of `plane`, or for its `scope`'s
    graph, until it is `ready`, half a second apart while the staging table's merges and
    the mutation that builds its graphs run in the background (`_no_waits`)."""
    with _no_waits(tables_per_class):
        outcomes: list[str] = []
        while vi.READY not in outcomes[-1:] and len(outcomes) < 120:
            if outcomes:
                await asyncio.sleep(0.5)
            outcomes.append(await turn(org, namespace, model=model, plane=plane, scope=scope))
    assert outcomes[-1] == vi.READY, outcomes[-10:]
    return await index_state.build_state(plane.spec, org, namespace, scope)


async def build_until(
    org: str,
    namespace: str,
    *,
    model: str,
    done: Callable[[vi.IndexState], bool],
    plane: engine.Plane = build.DOCUMENTS,
    scope: str = "",
) -> vi.IndexState:
    """The build's turns for the namespace, or for its `scope`'s graph, as
    `build_until_ready` runs them, until the state after one is `done`."""
    with _no_waits():
        for _ in range(120):
            await turn(org, namespace, model=model, plane=plane, scope=scope)
            state = await index_state.build_state(plane.spec, org, namespace, scope)
            if done(state):
                return state
            await asyncio.sleep(0.5)
    raise AssertionError(f"not reached: {state.build} {state.detail.get('phase')}")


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


async def memory_ivf_until_ready(
    org: str,
    namespace: str,
    *,
    kind: memory_ivf_build.Kind = memory_ivf_build.FACTS,
    turns: int = 8,
) -> list[str]:
    """The memory `ivf` build's turns for a namespace's copy of `kind` (`loom.memory_ivf`
    for its memories, `loom.memory_chunk_ivf` for their chunks), each in a pass of its
    own, until it is `ready`: below the scan threshold its fill copies every head and it
    is `ready` as one cluster; past it a training, the rewrite into the clusters and the
    recall check first. Neither the begin nor a fill waits (`_no_waits`)."""
    outcomes: list[str] = []
    with _no_waits():
        while vi.READY not in outcomes[-1:] and len(outcomes) < turns:
            outcomes.append(await _memory_ivf_turn(org, namespace, kind))
    assert outcomes[-1] == vi.READY, outcomes
    return outcomes


async def memory_ivf_audited(org: str, namespace: str) -> str:
    """One turn of the namespace's ready memory `ivf` build, its build row written again
    as its last audit ran two hours ago: the audit copies every head a write left out and
    deletes the dead rows once they pass their share. What it left the build as."""
    state = await index_state.copy_state(MEMORY_INDEX, org, namespace)
    assert (state.build, state.detail.get("method")) == (vi.READY, vi.IVF), state.detail
    old = stamp(await store_now_ms() - 2 * 3600 * 1000)
    await index_state.write_build(
        MEMORY_INDEX,
        org,
        namespace,
        vi.READY,
        detail=json.dumps({**state.detail, vi.AUDITED_AT: old}),
        actor="test",
    )
    return await _memory_ivf_turn(org, namespace, memory_ivf_build.FACTS)


async def _memory_ivf_turn(org: str, namespace: str, kind: memory_ivf_build.Kind) -> str:
    """One turn of the memory `ivf` build of the namespace's copy of `kind`, in a pass of
    its own that holds no other build's slot and reads the copy's bands, as a pass does."""
    embedder = get_embedder()
    env = memory_ivf_build.Pass(
        kind,
        model=embedder.model_name,
        dim=int(embedder.dim),
        flights=budget.Flights(),
        bands=await memory_ivf_build.read_bands(kind),
    )
    state = await index_state.copy_state(kind.spec, org, namespace)
    return await memory_ivf_build.turn(state, env)


async def memory_dead_deleted(org: str, namespace: str) -> int:
    """Delete the dead rows of the namespace's `loom.memory_ivf` by key, a scope at a time,
    each delete applied before it returns, as the build's fill does
    (`memory_ivf_build.delete_dead`): the rows of versions that are no longer their key's
    servable head. The keys deleted."""
    model, deleted = get_embedder().model_name, 0
    for scope in ("private", "shared"):
        keys = await memory_copy.dead_keys(
            memory_copy.FACTS, org, namespace, model=model, scope=scope
        )
        with governance_journal.not_journalled("vector_index.ivf_build"):
            await memory_copy.delete_dead(
                memory_copy.FACTS, org, namespace, model=model, scope=scope, keys=keys, wait=True
            )
        deleted += len(keys)
    return deleted


# How long the helper waits for ClickHouse to apply the deletes of a rewrite's moved rows.
REWRITES_APPLIED_S = 120.0


async def ivf_until_ready(org: str, namespace: str, *, turns: int = 8) -> list[str]:
    """The `ivf` build's turns for a namespace until it is `ready`: below the scan
    threshold `ready` as one cluster; past it a training, the rewrite into the clusters
    and the recall check first. The check begins once ClickHouse applied the rewrite's
    deletes, which a pass's interval gives it time for: the turns here follow one another
    at once, so each waits for them first."""
    outcomes: list[str] = []
    while vi.READY not in outcomes[-1:] and len(outcomes) < turns:
        await _rewrites_applied(org, namespace)
        outcomes.append(await ivf_turn(org, namespace))
    assert outcomes[-1] == vi.READY, outcomes
    return outcomes


async def _rewrites_applied(org: str, namespace: str) -> None:
    """Wait until ClickHouse applied every delete of the rows the namespace's rewrite
    moved into their clusters."""
    deadline = time.monotonic() + REWRITES_APPLIED_S
    while unapplied := await copy_repo.rewrites_unapplied(org, namespace):
        assert time.monotonic() < deadline, unapplied
        await asyncio.sleep(0.5)


async def ivf_turn(org: str, namespace: str) -> str:
    """One turn of the namespace's `ivf` build, in a pass of its own. No other org's
    build holds a slot of the builds in flight: those of other tests' orgs are none of
    this one's."""
    state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    flights = budget.Flights()

    async def held() -> budget.Flights:
        return flights

    env = await vector_ivf_build.read_pass(engine.AfterPass([state], time.monotonic(), [], held))
    return await vector_ivf_build.turn(state, env)


async def ivf_pass(*scopes: tuple[str, str]) -> dict[str, int]:
    """One pass of the `ivf` builds over the (org, namespace) `scopes`, as the worker runs
    it after the `hnsw` turns (`vector_ivf_build.run_once`): the clusters of an `ivf`
    namespace, and of one set to `hnsw` whose copy's count reaches the scan threshold.
    No other org's build holds a slot of the builds in flight."""
    states = [await index_state.build_state(DOCUMENT_INDEX, o, n) for o, n in scopes]
    flights = budget.Flights()

    async def held() -> budget.Flights:
        return flights

    return await vector_ivf_build.run_once(engine.AfterPass(states, time.monotonic(), [], held))


async def clusters_until_ready(
    org: str, namespace: str, *, also: Sequence[tuple[str, str]] = (), passes: int = 8
) -> int:
    """The `ivf` passes over a namespace set to `hnsw`, and the namespaces `also` names,
    until its clusters build is `ready`: how many passes that took. Each first waits for
    ClickHouse to apply the deletes of the rows the build's rewrite moved, as
    `ivf_until_ready` does."""
    for done in range(1, passes + 1):
        await _rewrites_applied(org, namespace)
        if await ivf_pass((org, namespace), *also) == {"ivf.ready": 1}:
            return done
    raise AssertionError(f"the clusters build is not ready after {passes} passes")


async def fills_aged(org: str, namespace: str) -> None:
    """Write the namespace's build row again as its last fill batch began two hours ago:
    an erasure then waits out no batch of it."""
    state = await index_state.build_state(DOCUMENT_INDEX, org, namespace)
    old = stamp(await store_now_ms() - 2 * 3600 * 1000)
    await index_state.write_build(
        DOCUMENT_INDEX,
        org,
        namespace,
        state.build,
        detail=json.dumps({**state.detail, vi.FILL_STARTED_AT: old}),
        actor="test",
    )


async def copy_counted(org: str, namespace: str, *, model: str) -> None:
    """The namespace's `copy/documents` row written `ready` with its count of `model`'s
    rows, as the daily count writes it (`vector_copy_state`): every write took its copy
    row first, so the copy holds them all. The count is of this namespace alone, so the
    test writes no other test's row."""
    rows = await copy_repo.chunk_rows(org, namespace, model=model)
    detail = vector_copy_state.counted("", {}, model=model, rows=rows)
    await vector_copy_state.write_ready(
        org, namespace, detail, actor=DOCUMENT_INDEX.actor, stamp=(vi.READY_AT,)
    )


async def delete_user_copies(org: str, user_id: str) -> int:
    """Delete the user's copy rows of the org, a namespace and model at a time
    (`steps_memory.delete_chunk_ivf`), as the user step does once their clusters are
    re-centred; the rows deleted."""
    scope = steps_memory.chunk_ivf_of_user(user_id)
    found = await vector_ivf_maintenance.erased_models(org, steps_memory.erasable(scope))
    deleted = 0
    for namespace, models in sorted(found.items()):
        for model in models:
            deleted += await steps_memory.delete_chunk_ivf(org, namespace, model, scope)
    return deleted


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
