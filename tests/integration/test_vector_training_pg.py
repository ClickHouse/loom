"""A content slice's training, centre recompute and coverage on a Postgres database and
content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#training): the writer of the namespace's lowest bucket
trains under its lease, re-lists every code row into the new generation with its group
index and `ins_time`, sets each centre to the unit mean of its list, writes the complete
row, deletes the old generation and clears its mark, and retrains once the rows double; a
batch inside the check interval leaves its check for the interval's end; a stopped
training's generation and mark are cleaned up by the next check, whether or not its space
is due; a namespace that moves trains nothing; a narrowing written after the new centres
wins over the re-list, and the second pass codes a row that landed during the first; a
recompute skips a slice with a live mark and sets each centre to what its list keeps; and
the coverage check codes exactly the vectors that have no code row, their keys read off one
anti-join."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import numpy as np
import pytest

from server.core import ch_stream, content_directory, rmt_carry
from server.core.content_directory import ShardRange
from server.core.vectors.prefix import parse_prefix_label
from server.knowledge.app import content_writer as cw
from server.knowledge.app import vector_training as vt
from server.knowledge.domain import vector_lists
from server.knowledge.domain.content_batch import Embedded, Entry, Op, Read
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.store import shard_writes
from server.knowledge.store import vector_codes as store
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration.test_content_writers_pg import (
    _bucket,
    _codes,
    _heads,
    _namespace,
    _narrow,
    _shard,
    _write,
)

pytestmark = pytest.mark.asyncio

# The check a batch starts: no batch starts one in these tests unless one says so, so a
# test that stores a generation by hand keeps it until it calls the check (`_train`).
_CHECK = cw._check_training


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    async with writer_shards(monkeypatch) as found:
        yield found


@pytest.fixture(autouse=True)
def _small_slices(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lists of 8 rows, merged below 2, and the send bound a training waits out kept
    short. No slice is due until a test says so (`_due`), and no batch starts a check."""
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    monkeypatch.setattr(settings, "content_exhaustive_rows", 10**9)
    monkeypatch.setattr(settings, "content_retrain_growth", 1e9)
    monkeypatch.setattr(settings, "content_list_rows", 8)
    monkeypatch.setattr(settings, "content_list_min_rows", 2)
    monkeypatch.setattr(settings, "content_training_check_seconds", 3600.0)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.05)
    monkeypatch.setattr(cw, "_check_training", lambda _b, _shard: None)


def _due(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slice of any row trains, and retrains once its rows double."""
    monkeypatch.setattr(settings, "content_exhaustive_rows", 0)
    monkeypatch.setattr(settings, "content_retrain_growth", 2.0)


def _width(entry: content_directory.Entry) -> int:
    parsed = parse_prefix_label(entry.models[0])
    assert parsed is not None
    return int(parsed[0])


def _values(entry: content_directory.Entry, i: int) -> tuple[int, ...]:
    """Document `i`'s int8 vector: near the first axis for an even `i`, near the second for
    an odd one, each a little apart."""
    rng = np.random.default_rng(i)
    out = rng.integers(-6, 7, _width(entry))
    out[i % 2] = 127
    return tuple(int(x) for x in out)


def _uri(i: int) -> str:
    return f"doc://training-{i}"


async def _docs(entry: content_directory.Entry, first: int, count: int) -> dict[bytes, int]:
    """Documents `first` to `first + count - 1` written with their vectors: each doc key's
    index."""
    org, namespace = entry.org, entry.namespace
    docs = range(first, first + count)
    writes = [_write(entry, f"text {i}", uri=_uri(i)) for i in docs]
    assert await cw.write(org, namespace, 0, writes) == [None] * count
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


async def _train(entry: content_directory.Entry) -> None:
    """One training check of the slice by its lowest bucket's writer, as a batch starts it."""
    b = _bucket(entry)
    b.training_checked = float("-inf")
    _CHECK(b, await _shard(entry))
    assert b.training is not None
    await b.training


async def _centre_rows(entry: content_directory.Entry) -> list[dict[str, Any]]:
    shard = await _shard(entry)
    return await shard.query_all(
        "SELECT generation, level, list, centre, scale, rows, parent, complete "
        "FROM vector_centres WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "ORDER BY generation, level, list",
        {"org_id": entry.org_id, "ns_id": entry.ns_id},
    )


async def _mark(entry: content_directory.Entry) -> store.Mark | None:
    found = await store.marks(await _shard(entry), entry.org_id, entry.ns_id, [store.TRAINING])
    return found.get(store.TRAINING)


def _unit_mean(rows: list[tuple[int, ...]]) -> tuple[list[int], float]:
    units = np.asarray(rows, dtype=np.float64)
    units /= np.linalg.norm(units, axis=1)[:, None]
    [stored] = vector_lists.quantized(vector_lists.unit_means(units.sum(axis=0)[None]))
    return stored


async def _check_generation(
    entry: content_directory.Entry, generation: int, docs: dict[bytes, int]
) -> list[dict[str, Any]]:
    """The slice holds `generation` alone, complete, with every doc of `docs` coded into
    its nearest list once, each centre the unit mean of its list's vectors and each coarse
    centre above its fine ones: its code rows."""
    rows = await _centre_rows(entry)
    assert {r["generation"] for r in rows} == {generation}
    fine = [r for r in rows if r["level"] == vector_lists.FINE]
    coarse = [r for r in rows if r["level"] == vector_lists.COARSE]
    [complete] = [r for r in rows if r["complete"] == 1]
    assert (complete["list"], complete["rows"]) == (len(fine), len(docs))
    assert 1 <= len(fine) <= max(1, len(docs) // settings.content_list_rows)
    assert len(coarse) == vector_lists.coarse_count(len(fine))
    assert {r["parent"] for r in fine} <= {r["list"] for r in coarse}
    codes = await _codes(entry)
    assert sorted(c["doc_key"] for c in codes) == sorted(docs)
    centres = await store.centres(
        await _shard(entry), entry.org_id, entry.ns_id, entry.models[0], generation
    )
    for c in codes:
        values = np.asarray([_values(entry, docs[c["doc_key"]])], dtype=np.int8)
        assert c["list"] == vector_lists.assign(centres, values)[0]
    for r in fine:
        members = [_values(entry, docs[c["doc_key"]]) for c in codes if c["list"] == r["list"]]
        assert r["rows"] == len(members)
        if members:
            assert (list(r["centre"]), pytest.approx(r["scale"])) == _unit_mean(members)
        else:
            assert (set(r["centre"]), r["scale"]) == ({0}, 0.0)
    return codes


async def test_a_slice_trains_under_its_lowest_buckets_lease_and_retrains_once_it_doubles(
    shards: Shards,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _namespace(shards, "vt-train")
    docs = await _docs(entry, 0, 32)
    before = {c["doc_key"]: c for c in await _codes(entry)}
    assert {c["list"] for c in before.values()} == {vector_lists.UNTRAINED_LIST}
    _due(monkeypatch)
    await _train(entry)
    codes = await _check_generation(entry, 1, docs)
    # Each re-listed row keeps its untrained row's group index and `ins_time`.
    for c in codes:
        old = before[c["doc_key"]]
        assert (c["group_index"], c["ins_time"]) == (old["group_index"], old["ins_time"])
    # The mark, written under the bucket's lease, is cleared once the old generation's
    # delete applied.
    mark = await _mark(entry)
    assert mark is not None and mark.cleared and mark.nonce == _bucket(entry).lease.nonce
    assert await vt.live_training(await _shard(entry), entry, shards.pooled[0]) is None
    # Not due again until the rows double.
    await _train(entry)
    assert {r["generation"] for r in await _centre_rows(entry)} == {1}
    docs |= await _docs(entry, 32, 32)
    await _train(entry)
    await _check_generation(entry, 2, docs)


async def test_a_batch_inside_the_check_interval_leaves_its_check_for_the_intervals_end(
    shards: Shards,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cw, "_check_training", _CHECK)
    monkeypatch.setattr(settings, "content_training_check_seconds", 1.0)
    _due(monkeypatch)
    entry = await _namespace(shards, "vt-window")
    # The documents' batch starts a check, which finds no code row; their vectors' batch
    # lands inside the interval, and no batch follows it.
    docs = await _docs(entry, 0, 16)
    b = _bucket(entry)
    assert b.training is not None
    await asyncio.wait_for(b.training, 30)
    await _check_generation(entry, 1, docs)


async def test_a_stopped_trainings_generation_and_mark_are_cleaned_up_by_the_next_check(
    shards: Shards,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = await _namespace(shards, "vt-stopped")
    docs = await _docs(entry, 0, 16)
    shard = await _shard(entry)
    model, org_id, ns_id = entry.models[0], entry.org_id, entry.ns_id
    # What a training stopped part way left: generation 1's centres, a row it coded and
    # its mark, whose nonce no lease holds.
    width = _width(entry)
    stale = store.centre_row(
        org_id, ns_id, model, 1, vector_lists.FINE, 1 << 24, [1] * width, 0.5, 99
    )
    await shard_writes.insert(shard, "vector_centres", [stale])
    [first, *_] = await _codes(entry)
    left = {k: v for k, v in first.items() if k != "ins_time"} | {"list": 1 << 24 | 7}
    await shard_writes.insert(shard, "vector_codes", [left])
    names = {"org": entry.org, "namespace": entry.namespace}
    await shard_writes.insert(
        shard,
        "pass_marks",
        [store.mark_row(org_id, ns_id, names, store.TRAINING, nonce=uuid.uuid4())],
    )
    assert await vt.live_training(shard, entry, shards.pooled[0]) is None
    _due(monkeypatch)
    await _train(entry)
    await _check_generation(entry, 1, docs)
    assert 99 not in {r["rows"] for r in await _centre_rows(entry)}
    mark = await _mark(entry)
    assert mark is not None and mark.cleared and mark.nonce == _bucket(entry).lease.nonce
    # One that failed after it left generation 2's centres and a row: the next check
    # deletes them, though no space is due.
    stale = store.centre_row(
        org_id, ns_id, model, 2, vector_lists.FINE, 2 << 24, [1] * width, 0.5, 99
    )
    await shard_writes.insert(shard, "vector_centres", [stale])
    await shard_writes.insert(shard, "vector_codes", [left | {"list": 2 << 24 | 7}])
    await _train(entry)
    await _check_generation(entry, 1, docs)


async def test_a_namespace_that_moves_trains_nothing_and_clears_its_mark(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _namespace(shards, "vt-moving")
    await _docs(entry, 0, 16)
    async with content_directory.writing() as w:
        target = (ShardRange(0, entry.writer_buckets - 1, shards.pooled[1]),)
        await content_directory.set_state(w, entry.org, entry.namespace, "moving", target=target)
    _due(monkeypatch)
    await _train(entry)
    assert await _centre_rows(entry) == []
    assert {c["list"] for c in await _codes(entry)} == {vector_lists.UNTRAINED_LIST}
    mark = await _mark(entry)
    assert mark is not None and mark.cleared


def _trainer(entry: content_directory.Entry, shard: Any, shard_id: int) -> vt.Trainer:
    b = _bucket(entry)
    return vt.Trainer(entry, shard_id, shard, b.lease.nonce, lambda: cw._sending(b), lambda: True)


async def test_the_relist_keeps_a_later_narrowing_and_its_second_pass_codes_late_rows(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "vt-relist")
    docs = await _docs(entry, 0, 3)
    shard = await _shard(entry)
    model, org_id, ns_id = entry.models[0], entry.org_id, entry.ns_id
    width = _width(entry)
    # Generation 1 trains: its centres are stored, so every later batch codes into both.
    first_axis = [127] + [0] * (width - 1)
    second_axis = [0, 127] + [0] * (width - 2)
    await shard_writes.insert(
        shard,
        "vector_centres",
        [
            store.centre_row(
                org_id, ns_id, model, 1, vector_lists.FINE, 1 << 24, first_axis, 0.01, 0
            ),
            store.centre_row(
                org_id, ns_id, model, 1, vector_lists.FINE, 1 << 24 | 1, second_axis, 0.01, 0
            ),
        ],
    )
    # Document 0 is narrowed after that: its batch writes both generations.
    narrowed = _uri(0)
    [head] = await _heads(entry, narrowed)
    change = Entry(
        narrowed,
        Op.METADATA,
        over=Read(head.content_version, head.head_version),
        content_version=head.content_version,
        group=_narrow(entry),
    )
    assert await cw.write(entry.org, entry.namespace, 0, [change]) == [None]
    later = {(c["doc_key"], c["list"] >> 24): c for c in await _codes(entry)}
    key0 = doc_address(narrowed)
    assert (key0, 1) in later
    before = {k: c for k, c in later.items() if k[1] == 0}
    centres = await store.centres(shard, org_id, ns_id, model, 1)
    t = _trainer(entry, shard, shards.pooled[0])
    await vt.relist(t, model, 0, centres, width)
    after = {(c["doc_key"], c["list"] >> 24): c for c in await _codes(entry)}
    assert len([k for k in after if k[1] == 1]) == len(docs)
    # The narrowing's row stays as it was; the others carry their untrained rows' group
    # index and `ins_time`, in their nearest list.
    assert after[(key0, 1)] == later[(key0, 1)]
    for key, i in docs.items():
        if key == key0:
            continue
        coded = after[(key, 1)]
        assert coded["list"] == vector_lists.list_id(1, i % 2)
        old = before[(key, 0)]
        assert (coded["group_index"], coded["ins_time"]) == (old["group_index"], old["ins_time"])
    # A batch that read the generations before generation 1's centres landed codes only
    # generation 0, during the first pass: the second pass codes it.
    [late] = await _docs(entry, 3, 1)
    await shard.execute(
        "DELETE FROM vector_codes WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND doc_key = {key:FixedString(16)} AND list >= {first:UInt32}",
        {"org_id": org_id, "ns_id": ns_id, "key": late, "first": 1 << 24},
    )
    await vt.relist(t, model, 0, centres, width)
    assert sorted(c["list"] >> 24 for c in await _codes(entry) if c["doc_key"] == late) == [0, 1]
    # A pass with nothing left to re-list inserts nothing.
    counting = _Inserts(shard)
    await vt.relist(_trainer(entry, counting, shards.pooled[0]), model, 0, centres, width)
    assert counting.tables == []


class _Inserts:
    """A shard client that records the tables it inserts into."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.tables: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.tables.append(table)
        await self.client.insert(table, rows)


async def _complete_generation(entry: content_directory.Entry) -> None:
    """Generation 1, complete, with two fine lists under one coarse one."""
    shard = await _shard(entry)
    model, org_id, ns_id = entry.models[0], entry.org_id, entry.ns_id
    width = _width(entry)
    coarse = 1 << 24
    rows = [
        store.centre_row(
            org_id,
            ns_id,
            model,
            1,
            vector_lists.FINE,
            1 << 24,
            [127] + [0] * (width - 1),
            0.01,
            0,
            parent=coarse,
        ),
        store.centre_row(
            org_id,
            ns_id,
            model,
            1,
            vector_lists.FINE,
            1 << 24 | 1,
            [0, 127] + [0] * (width - 2),
            0.01,
            0,
            parent=coarse,
        ),
        store.centre_row(
            org_id,
            ns_id,
            model,
            1,
            vector_lists.COARSE,
            coarse,
            [90, 90] + [0] * (width - 2),
            0.01,
            0,
        ),
        store.complete_row(org_id, ns_id, model, 1, 2, 0),
    ]
    await shard_writes.insert(shard, "vector_centres", rows)


async def test_a_recompute_skips_a_slice_with_a_live_mark_then_sets_each_centre_to_its_list(
    shards: Shards,
) -> None:
    entry = await _namespace(shards, "vt-recompute")
    await _complete_generation(entry)
    docs = await _docs(entry, 0, 4)
    shard = await _shard(entry)
    org_id, ns_id = entry.org_id, entry.ns_id
    # The second axis's documents were erased: list 1 keeps nothing.
    await shard.execute(
        "DELETE FROM vector_codes WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND list = {list:UInt32}",
        {"org_id": org_id, "ns_id": ns_id, "list": 1 << 24 | 1},
    )
    # A training runs under the lowest bucket's lease: the slice is left as it is.
    names = {"org": entry.org, "namespace": entry.namespace}
    nonce = _bucket(entry).lease.nonce
    await shard_writes.insert(
        shard, "pass_marks", [store.mark_row(org_id, ns_id, names, store.TRAINING, nonce=nonce)]
    )
    untouched = await _centre_rows(entry)
    assert not await vt.recompute_slice(shard, entry, shards.pooled[0])
    assert await _centre_rows(entry) == untouched
    mark = await _mark(entry)
    assert mark is not None
    t = _trainer(entry, shard, shards.pooled[0])
    await vt._clear(t, mark)
    assert await vt.recompute_slice(shard, entry, shards.pooled[0])
    rows = await _centre_rows(entry)
    # One row a list: the rows the recompute replaced are deleted.
    assert [(r["level"], r["list"]) for r in rows] == [
        (vector_lists.FINE, 1 << 24),
        (vector_lists.FINE, 1 << 24 | 1),
        (vector_lists.COARSE, 1 << 24),
        (vector_lists.COMPLETE, 2),
    ]
    kept = [_values(entry, i) for i in docs.values() if i % 2 == 0]
    assert (list(rows[0]["centre"]), pytest.approx(rows[0]["scale"])) == _unit_mean(kept)
    assert rows[0]["rows"] == 2 and rows[0]["parent"] == 1 << 24
    assert (set(rows[1]["centre"]), rows[1]["scale"], rows[1]["rows"]) == ({0}, 0.0, 0)
    # The coarse centre is its fine centres weighted by their rows: the first alone.
    assert list(rows[2]["centre"]) == list(rows[0]["centre"]) and rows[2]["rows"] == 2
    # A later vector along the second axis joins no zero centre.
    more = await _docs(entry, 5, 1)
    [coded] = [c for c in await _codes(entry) if c["doc_key"] in more]
    assert coded["list"] == 1 << 24


async def test_the_coverage_check_codes_exactly_the_vectors_with_no_code_row(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A page a row: the keys still come off one anti-join, and each page reads its vector.
    monkeypatch.setattr(settings, "content_relist_page_rows", 1)
    statements: list[str] = []
    fixed_rows = ch_stream.fixed_rows

    def spy(client: Any, sql: str, *args: Any, **kwargs: Any) -> Any:
        statements.append(sql.split("*/")[0])
        return fixed_rows(client, sql, *args, **kwargs)

    monkeypatch.setattr(ch_stream, "fixed_rows", spy)
    entry = await _namespace(shards, "vt-cover")
    await _complete_generation(entry)
    await _docs(entry, 0, 4)
    shard = await _shard(entry)
    before = await _codes(entry)
    assert len(before) == 4
    # A restore or a move left two of them uncoded.
    gone = sorted(c["doc_key"] for c in before)[:2]
    await shard.execute(
        "DELETE FROM vector_codes WHERE org_id = {org_id:UInt64} AND ns_id = {ns_id:UInt64} "
        "AND doc_key IN {keys:Array(FixedString(16))}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "keys": gone},
    )
    statements.clear()
    assert await vt.cover(shard, entry) == 2
    assert statements == ["/* content:uncoded_vectors "] + ["/* content:uncoded_page "] * 2
    after = await _codes(entry)

    def sent(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            ({k: v for k, v in r.items() if k != "ins_time"} for r in rows),
            key=lambda r: r["doc_key"],
        )

    assert sent(after) == sent(before)
    assert await vt.cover(shard, entry) == 0
