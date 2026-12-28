"""The recall check on a Postgres database and content shards of the test's own (LOOM_PG_DSN,
LOOM_CH_*) (docs/architecture/content-shards.md#the-recall-check): a sampled search of a
trained slice is checked against the exact top ten on the search service, reading around
the cache and logged without its text, and counted in the shard's `metering` rows; the
daily pass raises the probes of a slice whose recall is below the floor, which the next
search's plan reads."""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import datetime, timedelta, tzinfo

import numpy as np
import pytest

from server.core import content_directory, rmt_carry
from server.core.logging_config import request_id_var
from server.knowledge.app import recall_check, vector_leg
from server.knowledge.domain.vector_lists import Rescored, Slice
from server.knowledge.store import vector_codes as store
from server.knowledge.store.vector_codes import LegQuery
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration.test_content_writers_pg import _namespace
from tests.integration.test_vector_leg_pg import _docs, _exact, _query, _scope
from tests.integration.test_vector_training_pg import _train

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


class _HourLater(datetime):
    """The clock of the `metering` rows a check writes, an hour on: a window counts whole
    hours after the slice's training, which a test runs in the same hour."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
        return datetime.now(tz) + timedelta(hours=1)


@pytest.fixture(autouse=True)
def _sampled(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Small trained slices read by their lists, every search sampled, and the samples'
    `metering` rows an hour after the training."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    monkeypatch.setattr(settings, "content_recall_sample_share", 1.0)
    monkeypatch.setattr(store, "datetime", _HourLater)
    yield
    recall_check._pending.clear()


async def _search(
    entry: content_directory.Entry, query: np.ndarray, slices: list[Slice] | None = None
) -> tuple[list[Slice], dict[str, LegQuery], list[Rescored]]:
    """The leg over the namespace's slice for a namespace-wide caller, as planned or at
    `slices`: the slices, the queries and the rescored candidates."""
    shard = entry.shard_of_bucket(0)
    scope = _scope(entry)
    if slices is None:
        client = await content_directory.search_client(shard)
        models = {entry.ns_id: entry.models[0]}
        slices = vector_leg.plan(
            await store.slice_stats(client, entry.org_id, models, scope), slices=1
        )
    queries = {entry.models[0]: store.leg_query(query)}
    found = await vector_leg.candidates(shard, entry.org_id, slices, queries, scope, shards=1)
    return slices, queries, await vector_leg.rescore(entry.org_id, [found], queries)


async def _offer(
    entry: content_directory.Entry,
    request_id: str,
    slices: list[Slice],
    queries: dict[str, LegQuery],
    rescored: Sequence[Rescored],
) -> int:
    """Offer the search as request `request_id` and wait for its check."""
    token = request_id_var.set(request_id)
    try:
        kept = recall_check.offer(
            entry.org,
            entry.org_id,
            {entry.shard_of_bucket(0): slices},
            {entry.ns_id: entry.namespace},
            queries,
            _scope(entry),
            rescored,
        )
    finally:
        request_id_var.reset(token)
    checking = recall_check._checking
    assert checking is not None
    await checking
    assert recall_check.pending() == 0
    return kept


async def _counts(entry: content_directory.Entry) -> dict[str, int]:
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await writer.query_all(
        "SELECT metric, sum(value) AS value FROM metering "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} GROUP BY metric",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )
    return {str(r["metric"]): int(r["value"]) for r in rows}


def _hits(exact: list[bytes], rescored: Sequence[Rescored]) -> int:
    return len(set(exact) & {r.candidate.doc_key for r in rescored})


async def test_a_sampled_search_is_counted_and_a_slice_below_the_floor_is_raised(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "rc-raise")
    docs = await _docs(entry, 0, 64)
    await _train(entry)
    query = _query(entry, 0, 1)
    slices, queries, rescored = await _search(entry, query)
    [planned] = slices
    assert planned.probes > 0
    exact = _exact(entry, query, docs)
    assert await _offer(entry, "rc-raise-1", slices, queries, rescored) == 1
    # One sample: all ten of the exact top ten were wanted, as the search's tenth best is
    # at most the exact tenth, and its hits are those it found.
    found = _hits(exact, rescored)
    assert await _counts(entry) == {
        store.RECALL_SAMPLES: 1,
        store.RECALL_WANTED: 10,
        store.RECALL_HITS: found,
        store.RECALL_PROBES: planned.probes,
    }
    # A search that missed its three best results: its tenth best is lower, so the whole
    # exact top ten is still wanted, and three fewer of it found.
    missed = rescored[3:]
    assert await _offer(entry, "rc-raise-2", slices, queries, missed) == 1
    assert await _counts(entry) == {
        store.RECALL_SAMPLES: 2,
        store.RECALL_WANTED: 20,
        store.RECALL_HITS: found + _hits(exact, missed),
        store.RECALL_PROBES: 2 * planned.probes,
    }

    # The daily pass: the slice's two samples hold at most 17 of 20, below the floor.
    monkeypatch.setattr(settings, "content_recall_min_samples", 2)
    result = await recall_check.adjust()
    assert result.as_dict() == {"judged": 1, "raised": 1}
    raised = math.ceil(planned.probes * settings.content_recall_probe_growth)
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    mark = (await store.marks(writer, entry.org_id, entry.ns_id, [store.PROBES]))[store.PROBES]
    assert (mark.probes, mark.cleared) == (raised, False)
    # The next search's plan reads the raised probes, within the slice's lists.
    client = await content_directory.search_client(entry.shard_of_bucket(0))
    stats = await store.slice_stats(
        client, entry.org_id, {entry.ns_id: entry.models[0]}, _scope(entry)
    )
    assert stats[entry.ns_id].raised == raised
    done = stats[entry.ns_id].done
    assert done is not None
    [replanned] = vector_leg.plan(stats, slices=1)
    assert replanned.probes == max(planned.probes, min(raised, done.lists))


async def test_a_slice_at_the_floor_is_left_and_an_unsampled_search_is_not_checked(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "rc-floor")
    docs = await _docs(entry, 0, 64)
    await _train(entry)
    query = _query(entry, 1, 2)
    slices, queries, rescored = await _search(entry, query)
    # Every one of the exact top ten found, as a search at full probes finds it.
    [planned] = slices
    full = [Slice(planned.ns_id, planned.model, 10**6)]
    _, _, whole = await _search(entry, query, full)
    assert _hits(_exact(entry, query, docs), whole) == 10
    monkeypatch.setattr(settings, "content_recall_min_samples", 1)
    assert await _offer(entry, "rc-floor-1", full, queries, whole) == 1
    assert (await recall_check.adjust()).as_dict() == {"judged": 1, "raised": 0}
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    assert await store.marks(writer, entry.org_id, entry.ns_id, [store.PROBES]) == {}
    # A search the choice by request id leaves out is neither kept nor counted.
    monkeypatch.setattr(settings, "content_recall_sample_share", 0.0)
    token = request_id_var.set("rc-floor-2")
    try:
        shard = entry.shard_of_bucket(0)
        names = {entry.ns_id: entry.namespace}
        kept = recall_check.offer(
            entry.org, entry.org_id, {shard: slices}, names, queries, _scope(entry), rescored
        )
    finally:
        request_id_var.reset(token)
    assert (kept, recall_check.pending()) == (0, 0)
    assert (await _counts(entry))[store.RECALL_SAMPLES] == 1


async def test_the_truth_reads_around_the_cache_and_is_logged_without_its_text(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "rc-log")
    await _docs(entry, 0, 32)
    await _train(entry)
    slices, queries, rescored = await _search(entry, _query(entry, 2, 3))
    assert await _offer(entry, "rc-log-1", slices, queries, rescored) == 1
    client = await content_directory.search_client(entry.shard_of_bucket(0))
    await client.execute("SYSTEM FLUSH LOGS")
    database = shards.databases[shards.pooled.index(entry.shard_of_bucket(0))]
    rows = await client.query_all(
        "SELECT query, formatted_query, log_comment, "
        "Settings['read_from_filesystem_cache_if_exists_otherwise_bypass_cache'] AS bypass, "
        "Settings['log_queries_cut_to_length'] AS cut FROM system.query_log "
        "WHERE current_database = {db:String} AND type = 'QueryFinish' "
        "AND mapContains(Settings, 'read_from_filesystem_cache_if_exists_otherwise_bypass_cache') "
        "AND event_time > now() - INTERVAL 10 MINUTE",
        {"db": database},
    )
    # The check's one statement: around the cache, its text cut before the query vector.
    [truth] = rows
    assert (truth["bypass"], truth["cut"]) == ("1", "1")
    assert "dotProduct" not in truth["query"] and truth["formatted_query"] == ""
    assert "content_recall_check" in truth["log_comment"]
