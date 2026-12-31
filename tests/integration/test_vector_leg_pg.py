"""The vector leg and its rescoring on a Postgres database and content shards of the
test's own (LOOM_PG_DSN, LOOM_CH_*) (docs/architecture/content-shards.md#the-vector-leg):
a written slice's code rows come back through the caller's bitmaps, a narrowing from the
next statement on, and never another org's; rescoring scores each by its vector of record;
a trained slice's probed lists find the exact top ten; the slices' plan reads the shard's
generations and counts; and the forced merge leaves a partition one part, the leg answering
the same, and starts none while a training mark is live."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import numpy as np
import pytest

from server.core import content_directory, rmt_carry
from server.knowledge.app import content_writer as cw
from server.knowledge.app import vector_codes_merge as merge
from server.knowledge.app import vector_leg
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import vector_lists
from server.knowledge.domain.access_groups import AccessScope, Group, HeadTerms, namespace_group
from server.knowledge.domain.content_batch import Embedded, Entry, Op, Read
from server.knowledge.domain.content_seal import DIRECT, doc_address
from server.knowledge.domain.content_vectors import dot
from server.knowledge.store import shard_writes
from server.knowledge.store import vector_codes as store
from server.settings import settings
from tests.integration._content_shards import Shards, vector_leg_search, writer_shards
from tests.integration.test_content_writers_pg import _bucket, _heads, _namespace, _narrow, _write
from tests.integration.test_vector_training_pg import _train, _uri, _width

# Documents in four clusters, each near one axis with its own spread over the dimensions
# after them: a list of a trained slice holds rows of one cluster.
CLUSTERS, SPREAD = 4, range(4, 36)

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _small_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lists of 8 rows, merged below 2; no slice trains until a test trains it (`_train`),
    since a batch starts no training check, and the send bound a training waits out is
    short."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)


def _probed_in_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default table with a made-up point at one list, so a slice of about 8 lists
    probes some of its lists; under the default table it probes them all."""
    table = json.loads(settings.content_probe_table)
    lists = [[1, 1], *table["lists"]]
    monkeypatch.setattr(settings, "content_probe_table", json.dumps({**table, "lists": lists}))


def _scope(
    entry: content_directory.Entry, *principals: bytes, ordinary: bool = True
) -> AccessScope:
    """A caller of `principals`; with `ordinary` False, as in a mirror namespace, where
    the namespace-wide groups pass no one."""
    wide = frozenset({entry.ns_id}) if ordinary else frozenset()
    return AccessScope(frozenset(principals), {entry.ns_id: HeadTerms()}, wide)


def _values(entry: content_directory.Entry, i: int) -> tuple[int, ...]:
    """Document `i`'s int8 vector, in cluster `i % CLUSTERS`."""
    out = np.zeros(_width(entry), dtype=np.int64)
    out[SPREAD.start : SPREAD.stop] = np.random.default_rng(i).integers(-20, 21, len(SPREAD))
    out[i % CLUSTERS] = 127
    return tuple(int(x) for x in out)


def _query(entry: content_directory.Entry, axis: int, seed: int) -> np.ndarray:
    q = np.zeros(_width(entry), dtype=np.float32)
    q[SPREAD.start : SPREAD.stop] = np.random.default_rng(seed).normal(0, 0.2, len(SPREAD))
    q[axis] = 1.0
    return q


async def _docs(entry: content_directory.Entry, first: int, count: int) -> dict[bytes, int]:
    """Documents `first` to `first + count - 1` written with their vectors: each doc key's
    index."""
    docs = range(first, first + count)
    writes = [_write(entry, f"text {i}", uri=_uri(i)) for i in docs]
    assert await cw.write(entry.org, entry.namespace, 0, writes) == [None] * count
    vectors = []
    for i in docs:
        [head] = await _heads(entry, _uri(i))
        vectors.append(
            Embedded(
                doc_key=doc_address(_uri(i)),
                content_version=head.content_version,
                chunk=0,
                model=entry.models[0],
                values=_values(entry, i),
                scale=0.01,
                input_hmac=b"\x01" * 32,
                hidden=False,
                hidden_passage=0,
            )
        )
    assert await cw.submit_vectors(entry, vectors) == [True] * count
    return {doc_address(_uri(i)): i for i in docs}


async def _search(
    entry: content_directory.Entry, query: np.ndarray, scope: AccessScope | None = None
) -> tuple[list[vector_lists.Candidate], list[vector_lists.Rescored]]:
    """The leg over the namespace's slice as planned for the caller, and its rescoring."""
    shard = entry.shard_of_bucket(0)
    scope = scope or _scope(entry)
    client = await content_directory.search_client(shard)
    stats = await store.slice_stats(client, entry.org_id, {entry.ns_id: entry.models[0]}, scope)
    planned = vector_leg.plan(stats, slice_count=1)
    queries = {entry.models[0]: store.leg_query(query)}
    found, rescored = await vector_leg_search(shard, entry.org_id, planned, queries, scope)
    return found.candidates, rescored


def _exact(
    entry: content_directory.Entry, query: np.ndarray, docs: dict[bytes, int]
) -> list[bytes]:
    """The ten best documents by the int8 dot product with every one's vector."""
    keys = sorted(docs)
    values = np.asarray([_values(entry, docs[k]) for k in keys], dtype=np.int8)
    scores = dot(query, values, np.full(len(keys), 0.01, dtype=np.float32))
    return [keys[i] for i in np.argsort(-scores, kind="stable")[:10]]


async def test_a_slice_comes_back_through_the_callers_bitmaps_and_rescores_by_its_vector(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "vl-read")
    other = await _namespace(shards, "vl-other")
    assert other.shard_of_bucket(0) == entry.shard_of_bucket(0)
    docs = await _docs(entry, 0, 24)
    await _docs(other, 0, 24)
    query = _query(entry, 0, 1)
    found, rescored = await _search(entry, query)
    # Every code row of the untrained list the namespace-wide group admits, of its own org.
    assert sorted(c.doc_key for c in found) == sorted(docs)
    assert {(c.ns_id, c.model) for c in found} == {(entry.ns_id, entry.models[0])}
    for r in rescored:
        values = np.asarray([_values(entry, docs[r.candidate.doc_key])], dtype=np.int8)
        want = float(dot(query, values, np.asarray([0.01], dtype=np.float32))[0])
        assert r.score == pytest.approx(want, rel=1e-4)
    assert [r.candidate.doc_key for r in rescored[:10]] == _exact(entry, query, docs)
    # The plan read the bitmaps' counts: every row readable.
    client = await content_directory.search_client(entry.shard_of_bucket(0))
    stats = await store.slice_stats(
        client, entry.org_id, {entry.ns_id: entry.models[0]}, _scope(entry)
    )
    assert (stats[entry.ns_id].rows, stats[entry.ns_id].readable) == (24, 24)
    assert stats[entry.ns_id].lists == 0

    # A narrowing of document 0 to ana: its bitmap passes ana's principal from the next
    # statement on, where principal 0's rows pass no one.
    narrow = _narrow(entry)
    ana = _scope(entry, narrow.members[0].principal, ordinary=False)
    assert await _search(entry, query, ana) == ([], [])
    await _group(entry, _uri(0), narrow)
    found, _ = await _search(entry, query, ana)
    assert [c.doc_key for c in found] == [doc_address(_uri(0))]
    # Once the chunk's two rows merge, the namespace-wide group no longer passes it.
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    await writer.execute("OPTIMIZE TABLE vector_codes FINAL")
    found, _ = await _search(entry, query)
    assert doc_address(_uri(0)) not in {c.doc_key for c in found} and len(found) == 23
    # A widening back passes it from the next statement on.
    await _group(entry, _uri(0), namespace_group(entry.ns_id, DIRECT))
    found, _ = await _search(entry, query)
    assert sorted(c.doc_key for c in found) == sorted(docs)


async def _group(entry: content_directory.Entry, uri: str, group: Group) -> None:
    """Move `uri`'s live version to `group`, which codes its vectors again under it."""
    head = cb.current(await _heads(entry, uri))
    assert head is not None
    over = Read(head.content_version, head.head_version)
    change = Entry(uri, Op.METADATA, over=over, content_version=head.content_version, group=group)
    assert await cw.write(entry.org, entry.namespace, 0, [change]) == [None]


async def test_a_trained_slices_probed_lists_find_the_exact_top_ten(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "vl-ivf")
    docs = await _docs(entry, 0, 64)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    _probed_in_part(monkeypatch)
    await _train(entry)
    client = await content_directory.search_client(entry.shard_of_bucket(0))
    stats = await store.slice_stats(
        client, entry.org_id, {entry.ns_id: entry.models[0]}, _scope(entry)
    )
    lists = stats[entry.ns_id].lists
    assert lists > 1
    [planned] = vector_leg.plan(stats, slice_count=1).slices
    assert 0 < planned.probes < lists
    hits = 0
    for seed in range(8):
        query = _query(entry, seed % CLUSTERS, seed)
        found, rescored = await _search(entry, query)
        assert len(found) < len(docs)
        exact = _exact(entry, query, docs)
        hits += len(set(exact) & {r.candidate.doc_key for r in rescored[:10]})
    assert hits / 80 >= 0.95
    # Read whole, the slice's newest complete generation answers exactly.
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    query = _query(entry, 0, 99)
    found, rescored = await _search(entry, query)
    assert sorted(c.doc_key for c in found) == sorted(docs)
    assert [r.candidate.doc_key for r in rescored[:10]] == _exact(entry, query, docs)


async def _parts(entry: content_directory.Entry) -> store.Partition:
    client = await content_directory.writer_client(entry.shard_of_bucket(0))
    [found] = [
        p for p in await store.code_partitions(client) if p.partition_id == str(entry.ns_id % 64)
    ]
    return found


async def _keys(entry: content_directory.Entry, query: np.ndarray) -> list[tuple[bytes, int]]:
    found, _ = await _search(entry, query)
    return [(c.doc_key, c.code) for c in found]


async def test_the_forced_merge_leaves_a_partition_one_part_and_none_while_training(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_codes_merge_share", 0.01)
    entry = await _namespace(shards, "vl-merge")
    writer = await content_directory.writer_client(entry.shard_of_bucket(0))
    await writer.execute("SYSTEM STOP MERGES vector_codes")
    try:
        for first in (0, 8, 16):
            await _docs(entry, first, 8)
        before = await _parts(entry)
        assert vector_lists.merge_due(before.rows, before.largest, share=0.01)
        query = _query(entry, 1, 3)
        answer = await _keys(entry, query)
        # A live training mark: no merge starts, where an `OPTIMIZE` would fail while
        # merges are stopped.
        names = {"org": entry.org, "namespace": entry.namespace}
        nonce = _bucket(entry).lease.nonce
        live = store.mark_row(entry.org_id, entry.ns_id, names, store.TRAINING, nonce=nonce)
        await shard_writes.insert(writer, "pass_marks", [live])
        assert await merge.forced_merge(entry.shard_of_bucket(0), [entry]) == 0
        cleared = {**live, "cleared": 1}
        await shard_writes.insert(writer, "pass_marks", [cleared])
    finally:
        await writer.execute("SYSTEM START MERGES vector_codes")
    # A background merge may take it first; either way the partition ends in one part.
    assert await merge.forced_merge(entry.shard_of_bucket(0), [entry]) <= 1
    for _ in range(100):
        after = await _parts(entry)
        if after.rows == after.largest:
            break
        await asyncio.sleep(0.1)
    assert (after.rows, after.largest) == (24, 24)
    assert await _keys(entry, query) == answer
