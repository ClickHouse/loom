"""The recall check on a Postgres database and content shards of the test's own (LOOM_PG_DSN,
LOOM_CH_*) (docs/architecture/content-shards.md#the-recall-check): a sampled search of a
trained slice is checked against the exact top ten on the search service, reading around
the cache and logged without its text, and counted in the shard's `metering` rows under
its model; the daily pass raises the probes of a slice whose recall is below the floor,
which the next search's plan reads, and the slice's next training check trains it once and
keeps the raise."""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Iterator, Sequence
from datetime import datetime, timedelta, tzinfo

import numpy as np
import pytest

from server.core import content_directory, rmt_carry
from server.core.logging_config import request_id_var
from server.knowledge.app import content_writer as cw
from server.knowledge.app import recall_check, vector_leg
from server.knowledge.domain.vector_lists import Rescored, Slice
from server.knowledge.store import content_metering
from server.knowledge.store import vector_codes as store
from server.knowledge.store.vector_codes import LegQuery
from server.settings import settings
from tests.integration._content_shards import Shards, vector_leg_search, writer_shards
from tests.integration.test_content_writers_pg import _namespace
from tests.integration.test_vector_leg_pg import _docs, _exact, _probed_in_part, _query, _scope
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
    """Small trained slices read by some of their lists, trained only when a test says so
    (`_train`), every search sampled, and the samples' `metering` rows an hour after the
    training."""
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    _probed_in_part(monkeypatch)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    monkeypatch.setattr(settings, "content_recall_sample_share", 1.0)
    monkeypatch.setattr(content_metering, "datetime", _HourLater)
    yield
    recall_check._pending.clear()


async def _plan(entry: content_directory.Entry) -> vector_leg.Plan:
    """The leg's plan of the namespace's slice for a namespace-wide caller."""
    client = await content_directory.search_client(entry.shard_of_bucket(0))
    stats = await store.slice_stats(
        client, entry.org_id, {entry.ns_id: entry.models[0]}, _scope(entry)
    )
    return vector_leg.plan(stats, slice_count=1)


async def _search(
    entry: content_directory.Entry, query: np.ndarray, probes: int | None = None
) -> tuple[list[Slice], dict[str, LegQuery], list[Rescored]]:
    """The leg over the namespace's slice for a namespace-wide caller, as planned or at
    `probes`: the slices, the queries and the rescored candidates."""
    shard = entry.shard_of_bucket(0)
    planned = await _plan(entry)
    if probes is not None:
        [s] = planned.slices
        planned = vector_leg.Plan([Slice(s.ns_id, s.model, probes)], planned.coarse)
    queries = {entry.models[0]: store.leg_query(query)}
    _, rescored = await vector_leg_search(shard, entry.org_id, planned, queries, _scope(entry))
    return planned.slices, queries, rescored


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


def _metrics(
    entry: content_directory.Entry, samples: int, wanted: int, hits: int, probes: int
) -> dict[str, int]:
    """The slice's recall counts under its serving model, by `metering` measure."""
    counts = {
        store.RECALL_SAMPLES: samples,
        store.RECALL_WANTED: wanted,
        store.RECALL_HITS: hits,
        store.RECALL_PROBES: probes,
    }
    return {store.recall_metric(kind, entry.models[0]): n for kind, n in counts.items()}


async def _counts(entry: content_directory.Entry) -> dict[str, int]:
    """The recall check's counts of the namespace; its writes count their chunks without a
    vector beside them."""
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    rows = await writer.query_all(
        "SELECT metric, sum(value) AS value FROM metering "
        "WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND startsWith(metric, 'recall_') GROUP BY metric",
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
    # One sample: all ten of the exact top ten were wanted, as the search's tenth best is at
    # most the exact tenth, and its hits are those it found.
    found = _hits(exact, rescored)
    assert await _counts(entry) == _metrics(entry, 1, 10, found, planned.probes)
    # A search that missed its three best results: its tenth best is lower, so the whole
    # exact top ten is still wanted, and three fewer of it found.
    missed = rescored[3:]
    assert await _offer(entry, "rc-raise-2", slices, queries, missed) == 1
    hits = found + _hits(exact, missed)
    assert await _counts(entry) == _metrics(entry, 2, 20, hits, 2 * planned.probes)

    # The daily pass: the slice's two samples hold at most 17 of 20, below the floor.
    monkeypatch.setattr(settings, "content_recall_min_samples", 2)
    result = await recall_check.adjust()
    assert result.as_dict() == {"judged": 1, "unjudged": 0, "raised": 1}
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    [done] = [g for g in await store.generations(writer, entry.org_id, entry.ns_id) if g.complete]
    raised = min(done.lists, math.ceil(planned.probes * settings.content_recall_probe_growth))
    probes = store.probes_pass(entry.models[0])
    mark = (await store.marks(writer, entry.org_id, entry.ns_id, [probes]))[probes]
    assert (mark.probes, mark.cleared) == (raised, False)
    # The next search's plan reads the raised probes.
    [replanned] = (await _plan(entry)).slices
    assert replanned.probes == max(planned.probes, raised)

    # The slice's next training check trains it again and keeps the raise, which no further
    # check trains for: only the slice's growth would.
    await _train(entry)
    trained = {g.generation for g in await store.generations(writer, entry.org_id, entry.ns_id)}
    assert trained == {done.generation + 1}
    mark = (await store.marks(writer, entry.org_id, entry.ns_id, [probes]))[probes]
    assert (mark.probes, mark.cleared) == (raised, False)
    await _train(entry)
    gens = await store.generations(writer, entry.org_id, entry.ns_id)
    assert {g.generation for g in gens} == {done.generation + 1}
    [replanned] = (await _plan(entry)).slices
    assert replanned.probes >= raised


async def test_a_slice_at_the_floor_is_left_and_an_unsampled_search_is_not_checked(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "rc-floor")
    docs = await _docs(entry, 0, 64)
    await _train(entry)
    query = _query(entry, 1, 2)
    slices, queries, rescored = await _search(entry, query)
    # Every one of the exact top ten found, as a search at full probes finds it.
    full, _, whole = await _search(entry, query, probes=10**6)
    assert _hits(_exact(entry, query, docs), whole) == 10
    monkeypatch.setattr(settings, "content_recall_min_samples", 1)
    assert await _offer(entry, "rc-floor-1", full, queries, whole) == 1
    assert (await recall_check.adjust()).as_dict() == {"judged": 1, "unjudged": 0, "raised": 0}
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    probes = store.probes_pass(entry.models[0])
    assert await store.marks(writer, entry.org_id, entry.ns_id, [probes]) == {}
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
    assert (await _counts(entry))[store.recall_metric(store.RECALL_SAMPLES, entry.models[0])] == 1


async def test_the_truth_reads_around_the_cache_and_is_logged_without_its_text(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "rc-log")
    await _docs(entry, 0, 32)
    await _train(entry)
    slices, queries, rescored = await _search(entry, _query(entry, 2, 3))
    assert await _offer(entry, "rc-log-1", slices, queries, rescored) == 1
    client = await content_directory.search_client(entry.shard_of_bucket(0))
    await client.execute("SYSTEM FLUSH LOGS query_log")
    database = shards.databases[shards.pooled.index(entry.shard_of_bucket(0))]
    rows = await client.query_all(
        "SELECT query, formatted_query, log_comment, "
        "Settings['read_from_filesystem_cache_if_exists_otherwise_bypass_cache'] AS bypass, "
        "Settings['log_queries_cut_to_length'] AS cut, "
        "Settings['max_execution_time'] AS deadline FROM system.query_log "
        "WHERE current_database = {db:String} AND type = 'QueryFinish' "
        "AND mapContains(Settings, 'read_from_filesystem_cache_if_exists_otherwise_bypass_cache') "
        "AND event_time > now() - INTERVAL 10 MINUTE",
        {"db": database},
    )
    # The check's exact top 10: around the cache, its text cut before the query vector,
    # under its own deadline.
    [truth] = rows
    assert (truth["bypass"], truth["cut"]) == ("1", "1")
    assert float(truth["deadline"]) == settings.content_recall_truth_seconds
    assert "dotProduct" not in truth["query"] and truth["formatted_query"] == ""
    assert "content_recall_check" in truth["log_comment"]
