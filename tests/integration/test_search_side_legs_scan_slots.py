"""A memory search's side legs on the configured ClickHouse, run in this process: under the
Postgres authority the entity boost's and the session summaries' statements, which the
search starts as tasks of its own, count on the search's scan slot, so their `log_comment`
ends with `scan_slot` in `system.query_log`, and with the org's one slot held by another
request they wait for it rather than run beside it. Under the ClickHouse authority the same
statements carry no mark.

A defect these fail on: a task a search starts for its own reads that runs outside the
search's scan slot account (server/core/background.py `outside_request`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import background, ch_names, pg, scan_slots
from server.core.ch import query_tag
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app.search.handler import handle_memory_search
from server.memory.app.write import handle_memory_set
from server.settings import settings
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

NS = "side-legs"
# The tables only the side legs read: the entity boost's and the session summaries'.
SIDE_TABLES = ("entity_vectors", "session_summaries")


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    async with stores() as client:
        yield client
        # A search's scan slot is released a linger after it answers: the release lands
        # before the pool closes.
        await asyncio.sleep(settings.memory_search_slot_linger_ms / 1000)
        assert await background.drain_task_sets(timeout_s=10)


async def _org_with_a_memory() -> str:
    org = unique_org("side-legs")
    await handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=NS,
            agent="a",
            memory_key="acme/renewal",
            value="We renewed the acme contract for two years at the March review.",
            wait_for_verdict=True,
        )
    )
    return org


async def _search(org: str, run: str) -> MemorySearchOutput:
    """A search that runs both side legs: an entity filter starts the entity boost, and a
    request that leaves `legs` unset reads the session summaries."""
    with query_tag(run):
        return await handle_memory_search(
            MemorySearchInput(
                org=org,
                namespace=NS,
                agent="a",
                query="when did we renew the acme contract",
                entity_filter=["acme"],
            )
        )


async def _side_statements(ch: Any, run: str) -> list[dict[str, Any]]:
    """The finished statements tagged `run` that read a side leg's table, each with its
    `log_comment`."""
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    tables = [f"{ch_names.physical('loom')}.{t}" for t in SIDE_TABLES]
    rows: list[dict[str, Any]] = await ch.query_all(
        """
        SELECT log_comment, arrayFilter(t -> has({tables:Array(String)}, t), tables) AS read
        FROM system.query_log
        WHERE type = 'QueryFinish' AND event_date >= yesterday()
          AND startsWith(log_comment, {run:String})
          AND hasAny(tables, {tables:Array(String)})
        """,
        params={"run": run, "tables": tables},
    )
    return rows


def _read(rows: list[dict[str, Any]]) -> set[str]:
    return {t.rsplit(".", 1)[1] for row in rows for t in row["read"]}


def _marked(row: dict[str, Any]) -> bool:
    return str(row["log_comment"]).split(" ")[-1] == scan_slots.MARK


def _run() -> str:
    return f"it.side_legs.{uuid.uuid4().hex[:8]}"


async def test_the_side_legs_count_on_the_searchs_scan_slot(ch: Any) -> None:
    pg.enabled() or pytest.skip("scan slots are counted under the Postgres authority")
    org, run = await _org_with_a_memory(), _run()
    await _search(org, run)
    assert await background.drain_task_sets(timeout_s=10)
    rows = await _side_statements(ch, run)
    assert _read(rows) == set(SIDE_TABLES)
    assert all(_marked(row) for row in rows), rows


async def test_the_side_legs_wait_for_the_orgs_one_slot(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pg.enabled() or pytest.skip("scan slots are counted under the Postgres authority")
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 1)
    monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 0)
    org, run = await _org_with_a_memory(), _run()
    # Another request holds the org's one slot.
    await pg.execute(scan_slots.SEED_SQL, org, 1, 0)
    await pg.execute(
        "UPDATE loom.org_scan_slots SET holder = 1, holder_org = org,"
        " held_until = clock_timestamp() + make_interval(secs => 30)"
        " WHERE org = $1 AND slot = 0",
        org,
    )
    # Outside a request the search's claims wait for a row rather than answer 429.
    search = asyncio.create_task(_search(org, run))
    await asyncio.sleep(1.0)
    assert not search.done()
    assert await _side_statements(ch, run) == []
    await pg.execute(scan_slots.RELEASE_SQL, org, 0, 1)
    await asyncio.wait_for(search, 30)
    assert await background.drain_task_sets(timeout_s=10)
    rows = await _side_statements(ch, run)
    assert _read(rows) == set(SIDE_TABLES)
    assert all(_marked(row) for row in rows), rows


async def test_under_the_clickhouse_authority_no_side_leg_is_counted(ch: Any) -> None:
    if pg.enabled():
        pytest.skip("the ClickHouse authority counts no statement on a scan slot")
    org, run = await _org_with_a_memory(), _run()
    await _search(org, run)
    assert await background.drain_task_sets(timeout_s=10)
    rows = await _side_statements(ch, run)
    assert _read(rows) == set(SIDE_TABLES)
    assert not any(_marked(row) for row in rows), rows
