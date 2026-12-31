"""A document's row in `loom.decision_mining` on the test's own ClickHouse, its source
assigned to a worker subject and written through the worker turn ops in this process: a
mined document rewritten with its metadata alone a month later is not mined again and
its row stays `mined`; a removed document's row is deleted at the next pass; a document
whose chunks go live only ten passes after it was found waits, never given up, and is
mined then; a pass skips a source whose lease another process holds; and a sync write to
the source during a mining turn is not held up by it."""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.fixtures.mining_sources import (
    assign,
    decision_sources,
    mine,
    mining_rows,
    page,
    send,
    switch,
)
from tests.integration import _in_process
from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

HOME = "fleet-scout"
DESIGN = "# Export\n\nThe nightly export is written as Parquet. Readers load it in one pass."
OTHER = "# Retention\n\nExports are kept for ninety days. Older files are deleted."
_MONTH_NS = 30 * 86_400 * 10**9


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    async with _in_process.served(monkeypatch) as client:
        yield client


async def _mining(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, orgs: Any, label: str
) -> tuple[str, str]:
    """A fresh org whose assigned source mines: the org and its worker's token."""
    org = orgs(unique_org(label))
    admin, worker = await assign(served, mint_test_token, ch_client, org, HOME)
    assert (await switch(served, admin, org, HOME, True)).status_code == 200
    return org, worker


async def test_a_rewrite_of_the_metadata_alone_is_not_mined_again(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a document whose row a month later is written again with the same
    revision (a new title, a new version) is made pending or mined again."""
    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-meta")
    [put] = await send(served, worker, org, HOME, [page("page-1", DESIGN)])
    assert (await mine(org)).mined == 1
    uri = put["source_uri"]
    decided = decision_sources(ch_client, org, HOME)
    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE (version + {month:UInt64} AS version, "
        "ingested_at + INTERVAL 30 DAY AS ingested_at, 'Export, renamed' AS title) "
        "FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri = {uri:String}",
        parameters={"month": _MONTH_NS, "org": org, "ns": HOME, "uri": uri},
    )
    again = await mine(org)
    assert (again.discovered, again.mined) == (0, 0)
    assert mining_rows(ch_client, org) == {uri: ("mined", "", "document")}
    assert decision_sources(ch_client, org, HOME) == decided


async def test_a_removed_documents_row_is_deleted_at_the_next_pass(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the row of a document the worker reported gone outlives the pass that
    reads its tombstone, or another document's row goes with it."""
    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-gone")
    puts = await send(served, worker, org, HOME, [page("page-1", DESIGN), page("page-2", OTHER)])
    assert (await mine(org)).mined == 2
    await send(served, worker, org, HOME, [], gone=["page-1"])
    after = await mine(org)
    assert (after.forgotten, after.mined) == (1, 0)
    assert list(mining_rows(ch_client, org)) == [puts[1]["source_uri"]]


async def test_a_document_whose_chunks_go_live_late_is_mined_then(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a document found while its chunks are not searchable is given up, or
    counted as a failed try, in the ten passes before they are, or is not mined at the
    pass after."""
    from server.core.datetimes import utc_now
    from server.knowledge.app import decision_mining

    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-late")
    [put] = await send(served, worker, org, HOME, [page("page-1", DESIGN)])
    uri = put["source_uri"]
    where = {"org": org, "ns": HOME, "uri": uri}
    # Embedded again: its ingestion is retired, and its new chunks are not written yet.
    ch_client.command(
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        "doc_version, superseded_at) SELECT DISTINCT org, namespace, embedding_model, "
        "source_uri, doc_version, now() FROM loom.chunks WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters=where,
    )
    # Each pass half an hour after the last: past the longest wait.
    start, passes = utc_now(), itertools.count()
    monkeypatch.setattr(
        decision_mining, "utc_now", lambda: start + timedelta(minutes=31 * next(passes))
    )
    for _ in range(10):
        waited = await mine(org)
        assert (waited.mined, waited.failed, waited.given_up, waited.waiting) == (0, 0, 0, 1)
        assert mining_rows(ch_client, org) == {uri: ("waiting", "not_searchable", "document")}
    ch_client.command(
        "INSERT INTO loom.chunks SELECT * REPLACE (doc_version + 1 AS doc_version) "
        "FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} "
        "AND source_uri = {uri:String}",
        parameters=where,
    )
    assert (await mine(org)).mined == 1
    assert mining_rows(ch_client, org) == {uri: ("mined", "", "document")}


async def test_a_pass_skips_a_source_whose_lease_another_process_holds(
    served: httpx.AsyncClient, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a pass mines a source while another process holds its mining lease, or
    leaves its rows anything but as they were for that process."""
    from server.core import leases
    from server.knowledge.app import decision_mining
    from server.knowledge.store import sources as source_store

    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-lease")
    [put] = await send(served, worker, org, HOME, [page("page-1", DESIGN)])
    [src] = await source_store.active_sources_of(org)
    lease = decision_mining.lease_name(org, src.source_id)
    async with leases.cluster_lease(lease, ttl_s=decision_mining.MINING_LEASE_TTL_S):
        skipped = await mine(org)
    assert (skipped.mined, skipped.failed, skipped.waiting, skipped.errors) == (0, 0, 0, [])
    assert mining_rows(ch_client, org) == {put["source_uri"]: ("pending", "", "document")}
    assert decision_sources(ch_client, org, HOME) == []
    assert (await mine(org)).mined == 1


async def test_a_sync_write_during_a_mining_turn_is_not_held_up(
    served: httpx.AsyncClient,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the worker's turn on the source, run while the mining turn holds the
    source's lease and reads its document, waits for it or is refused."""
    from server.knowledge.app import decision_mining

    org, worker = await _mining(served, mint_test_token, ch_client, worker_source_org, "mine-sync")
    await send(served, worker, org, HOME, [page("page-1", DESIGN)])
    mine_one = decision_mining._mine_one
    written: list[dict[str, Any]] = []

    async def while_mining(*args: Any, **kwargs: Any) -> Any:
        written.extend(await send(served, worker, org, HOME, [page("page-2", OTHER)]))
        return await mine_one(*args, **kwargs)

    monkeypatch.setattr(decision_mining, "_mine_one", while_mining)
    assert (await mine(org)).mined == 1
    assert [w["status"] for w in written] == ["stored"]
