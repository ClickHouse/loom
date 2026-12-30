"""The loads a search shares with other callers, on the configured ClickHouse and run in this
process. A centroid load counts on no request's scan slot account: under the Postgres
authority a request of a full org that was not admitted still sends the load's statement,
unmarked, and claims no row. A memory filter count is sent once for the reads of one
account: two requests that miss it together each send their own, counted on their own
claim, while reads on no account, and every read under the ClickHouse authority, share one
unmarked statement.

A defect these fail on: a centroid load that counts on the request that starts it, so its
refusal is kept as every caller's none (server/core/vectors/index/router_cache.py), or a
count one request's reads share with another's (`memory_vector_leg._counted`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import background, ch_names, pg, scan_slots, tenant_slots
from server.core.ch import query_tag
from server.core.vectors.index import copy_routers, vector_centroids
from server.memory.app.retrieval import memory_vector_leg as leg
from server.memory.store import vector_index as repo
from server.settings import settings
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NS, MODEL = "shared-loads", "m"


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    leg.reset_caches()
    copy_routers.reset_cache()
    async with stores() as client:
        yield client
        # A claim is released a linger after its last statement: the release lands before
        # the pool closes.
        await asyncio.sleep(settings.memory_search_slot_linger_ms / 1000)
        assert await background.drain_task_sets(timeout_s=10)
    leg.reset_caches()
    copy_routers.reset_cache()


def _run() -> str:
    return f"it.shared_loads.{uuid.uuid4().hex[:8]}"


async def _statements(ch: Any, run: str, table: str) -> list[str]:
    """The `log_comment` of each finished statement tagged `run` that read `table`."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    db, name = table.split(".")
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT log_comment FROM system.query_log
        WHERE type = 'QueryFinish' AND event_date >= yesterday()
          AND startsWith(log_comment, {run:String}) AND has(tables, {table:String})
        """,
        params={"run": run, "table": f"{ch_names.physical(db)}.{name}"},
    )
    return [str(row["log_comment"]) for row in rows]


def _marked(comment: str) -> bool:
    return comment.split(" ")[-1] == scan_slots.MARK


async def _slot_rows(org: str) -> list[tuple[int, int, str]]:
    rows = await pg.fetch(
        "SELECT slot, holder, held_until::text AS until FROM loom.org_scan_slots "
        "WHERE org = $1 ORDER BY slot",
        org,
    )
    return [(r["slot"], r["holder"], r["until"]) for r in rows]


def _count(org: str) -> Any:
    """The scope's rows in the index for `_counted`: one statement on loom.memory_vectors."""
    return lambda bound: repo.scope_rows(
        org, NS, model=MODEL, scope=leg.PEER_SCOPE, terms=[], params=bound
    )


async def _two_counts(org: str, *, requests: bool) -> list[int | None]:
    """Two callers that miss one count together: two requests of `org`, or two reads on no
    account."""
    of = (org, NS, leg.PEER_SCOPE, MODEL)

    async def _caller() -> int | None:
        if not requests:
            return await leg._counted(leg._rows, of, [], {}, _count(org))
        with tenant_slots.hold(org), scan_slots.counting(org):
            return await leg._counted(leg._rows, of, [], {}, _count(org))

    return list(await asyncio.gather(_caller(), _caller()))


async def test_a_centroid_load_counts_on_no_requests_scan_slot(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg.enabled() or pytest.skip("scan slots are counted under the Postgres authority")
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 1)
    monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 0)
    org, run = unique_org("shared-loads"), _run()
    # Another request holds the org's one slot.
    await pg.execute(scan_slots.SEED_SQL, org, 1, 0)
    await pg.execute(
        "UPDATE loom.org_scan_slots SET holder = 1, holder_org = org,"
        " held_until = clock_timestamp() + make_interval(secs => 30)"
        " WHERE org = $1 AND slot = 0",
        org,
    )
    before = await _slot_rows(org)
    key = ("memory", org, NS, "ivf:private", MODEL, "1:t")

    async def _load() -> Any:
        return await vector_centroids.read_generation(
            org, NS, "memory", "ivf:private", model=MODEL, generation=1
        )

    # A request that was not admitted: a claim of its own would answer 429.
    with query_tag(run), tenant_slots.hold(org), scan_slots.counting(org):
        assert await copy_routers.routed(key, _load) is None
    comments = await _statements(ch, run, vector_centroids.TABLE)
    assert len(comments) == 1 and not _marked(comments[0]), comments
    assert await _slot_rows(org) == before


async def test_two_requests_that_miss_one_count_each_send_it_on_their_own_slot(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg.enabled() or pytest.skip("scan slots are counted under the Postgres authority")
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 2)
    monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 0)
    org, run = unique_org("shared-loads"), _run()
    with query_tag(run):
        assert await _two_counts(org, requests=True) == [0, 0]
    comments = await _statements(ch, run, "loom.memory_vectors")
    assert len(comments) == 2 and all(_marked(c) for c in comments), comments
    # Each request claimed a row of its own.
    holders = [holder for _, holder, _ in await _slot_rows(org)]
    assert len(holders) == 2 and 0 not in holders and holders[0] != holders[1]


async def test_reads_on_no_account_share_one_count(ch: Any) -> None:
    # A write's conflict read, or a listing: nothing counts it, in either mode.
    org, run = unique_org("shared-loads"), _run()
    with query_tag(run):
        assert await _two_counts(org, requests=False) == [0, 0]
    comments = await _statements(ch, run, "loom.memory_vectors")
    assert len(comments) == 1 and not _marked(comments[0]), comments


async def test_under_the_clickhouse_authority_two_requests_share_one_count(ch: Any) -> None:
    if pg.enabled():
        pytest.skip("the ClickHouse authority counts no statement on a scan slot")
    org, run = unique_org("shared-loads"), _run()
    with query_tag(run):
        assert await _two_counts(org, requests=True) == [0, 0]
    comments = await _statements(ch, run, "loom.memory_vectors")
    assert len(comments) == 1 and not _marked(comments[0]), comments
