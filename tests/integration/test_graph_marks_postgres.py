"""The entity graph's marks under the Postgres authority, on a live ClickHouse with its
Keeper and a Postgres database of the test's own: a projection one process records in
either store alone holds a walk of another process, and a write recorded in Postgres
alone retires the other process's remembered walk (docs/architecture/rolling-upgrades.md,
"The entity graph's marks in Postgres"). The other process is a second set of layouts:
the marks a walk reads are only those in the stores. Skips without LOOM_CH_HOST or
LOOM_PG_DSN."""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import pg
from server.core.ch import get_client
from server.memory.api.models_facts import FactsTraverseInput, FactsTraverseOutput
from server.memory.app import facts, graph_write_marks
from server.memory.store import graph_projections as gp
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The pooled Postgres statements go to a database of the test's own."""
    import asyncpg

    if not os.environ.get("LOOM_CH_HOST"):
        pytest.skip("LOOM_CH_HOST not set")
    async with own_database() as dsn:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4)
        try:
            monkeypatch.setattr(settings, "storage_authority", "postgres")
            monkeypatch.setattr(pg, "execute", pool.execute)
            monkeypatch.setattr(pg, "fetchrow", pool.fetchrow)
            await get_client().connect()
            graph_write_marks._reset_for_tests()
            yield pool
        finally:
            graph_write_marks._reset_for_tests()
            await get_client().disconnect()
            await pool.close()


def _namespace() -> tuple[str, str]:
    return unique_org("graphmarks"), "ns"


@pytest.mark.parametrize("store", [gp.KEEPER, gp.POSTGRES])
async def test_a_walk_waits_on_another_processs_projection_in_one_store(
    stores: Any, store: str
) -> None:
    org, ns = _namespace()
    other = gp.KeeperLayout() if store == gp.KEEPER else gp.PostgresLayout()
    ch = get_client()

    async def call(name: str, *args: Any, **kw: Any) -> Any:
        method = getattr(other, name)
        return await (method(ch, *args, **kw) if store == gp.KEEPER else method(*args, **kw))

    token = await call("begin", org, ns, stale_s=15)
    assert token is not None

    async def lands() -> None:
        await asyncio.sleep(0.4)
        await call("note_writes", [(org, ns)])
        if store == gp.KEEPER:
            await call("end", org, ns, token, held_s=0.4, stale_s=15, certain=True)
        else:
            await call("end", org, ns, token)  # a Postgres end always deletes its row

    landing = asyncio.create_task(lands())
    t0 = time.monotonic()
    marks = await graph_write_marks.last_write(org, ns, wait_s=3.0)
    await landing
    assert 0.4 <= time.monotonic() - t0 < 2.5
    assert not marks.write_now
    if store == gp.POSTGRES:
        assert marks.generation == 1 and marks.keeper_written is None
    else:
        assert marks.generation == 0 and marks.keeper_written is not None


async def test_a_postgres_only_write_retires_another_processs_memo(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = _namespace()
    walks: list[int] = []

    async def walk(inp: FactsTraverseInput) -> FactsTraverseOutput:
        walks.append(1)
        return FactsTraverseOutput(seed=inp.seed_entity, nodes=[], truncated=False)

    monkeypatch.setattr(facts, "_handle_facts_traverse_uncached", walk)
    monkeypatch.setattr(facts, "_memo", facts._WalkMemo())
    monkeypatch.setattr(settings, "ch_read_your_writes_window_s", 0.0)
    inp = FactsTraverseInput(org=org, namespace=ns, seed_entity="alice", max_hops=2)
    await facts.handle_facts_traverse(inp)
    await facts.handle_facts_traverse(inp)
    assert len(walks) == 1
    await gp.PostgresLayout().note_writes([(org, ns)])  # a process that writes Postgres alone
    await facts.handle_facts_traverse(inp)
    assert len(walks) == 2


async def test_a_begin_clears_its_namespaces_stale_rows_and_writes_count_up(
    stores: Any,
) -> None:
    org, ns = _namespace()
    dead = uuid.uuid4()
    await stores.execute(
        "INSERT INTO loom.graph_inflight (org, namespace, token, started_at) "
        "VALUES ($1, $2, $3, clock_timestamp() - interval '1 minute')",
        org,
        ns,
        dead,
    )
    layout = gp.PostgresLayout()
    token = await layout.begin(org, ns, stale_s=15)
    rows = await stores.fetch(
        "SELECT token::text FROM loom.graph_inflight WHERE org = $1 AND namespace = $2", org, ns
    )
    assert [r[0] for r in rows] == [token]
    await layout.note_writes([(org, ns), (org, "other")])
    await layout.note_writes([(org, ns)])
    snap = await layout.snapshot(org, ns, stale_s=15)
    assert snap.generation == 2 and snap.busy == frozenset({token})
    assert snap.written is not None and snap.written <= snap.now
    await layout.end(org, ns, token)
    assert (await layout.snapshot(org, ns, stale_s=15)).busy == frozenset()
