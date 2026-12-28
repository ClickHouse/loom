"""A content slice's training (server/knowledge/app/vector_training.py), on fakes: the
writer of the namespace's lowest bucket on a shard trains that shard's slice; a space
trains once it is due, the serving one also once its probes were raised; a mark is live
only while the lease that wrote it holds the same nonce; a namespace that is not `active`
trains nothing and clears its mark; a mark whose second write fails is cleared; a check
deletes what a training left of a space that is not due; an old generation is deleted,
centres first and code rows after the send bound; the re-list codes each chunk with no row at
the same or a later `ins_time` in the new generation, with the writers' assignment; and
a recompute leaves a slice with a live mark as it is.
tests/integration/test_vector_training_pg.py runs them on ClickHouse and Postgres."""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import numpy as np
import pytest

from server.core import content_directory, leases, rmt_carry
from server.core.content_directory import Entry, ShardRange
from server.knowledge.app import vector_training as vt
from server.knowledge.domain import vector_lists
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.store import vector_codes as store
from server.settings import settings

AT = datetime(2026, 1, 1)
NONCE = uuid.UUID("44444444-4444-4444-8444-444444444444")
# Buckets 0 and 1 on shard 5, 2 and 3 on shard 6; the serving model first.
ENTRY = Entry(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=9,
    shards=(ShardRange(0, 1, 5), ShardRange(2, 3, 6)),
    state="active",
    generation=3,
    writer_buckets=4,
    models=("m", "n"),
)


def test_the_lowest_bucket_on_each_shard_trains_its_slice() -> None:
    assert vt.lowest_bucket(ENTRY, 5) == 0
    assert vt.lowest_bucket(ENTRY, 6) == 2


class _Shard:
    """A shard client that records its inserts and mutations in order."""

    def __init__(self) -> None:
        self.done: list[tuple[str, Any]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.done.append((table, rows))


@contextlib.contextmanager
def _sending() -> Iterator[None]:
    yield


def _trainer(shard: _Shard | None = None, *, held: bool = True) -> vt.Trainer:
    return vt.Trainer(ENTRY, 5, shard or _Shard(), NONCE, _sending, lambda: held)  # type: ignore[arg-type]


def _mark(pass_: str, *, cleared: bool = False, nonce: uuid.UUID = NONCE) -> store.Mark:
    return store.Mark(pass_, AT, 0, cleared, nonce, AT)


def _gen(model: str, generation: int, *, rows: int = 0) -> vector_lists.Generation:
    return vector_lists.Generation(model, generation, True, AT, rows=rows, lists=3)


async def test_a_space_trains_once_due_and_the_serving_one_also_once_its_probes_rose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_exhaustive_rows", 100)
    monkeypatch.setattr(settings, "content_retrain_growth", 2.0)
    trained: list[tuple[str, store.Mark | None]] = []
    found: list[vector_lists.Generation] = []
    coded: dict[tuple[str, int], int] = {}
    raised: dict[str, store.Mark] = {}

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        return found

    async def slice_rows(*_a: Any) -> dict[tuple[str, int], int]:
        return coded

    async def marks(*_a: Any) -> dict[str, store.Mark]:
        return raised

    async def train(_t: Any, model: str, *_a: Any, probes: store.Mark | None = None) -> bool:
        trained.append((model, probes))
        return True

    monkeypatch.setattr(store, "generations", generations)
    monkeypatch.setattr(store, "slice_rows", slice_rows)
    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(vt, "train", train)
    # Untrained: past the exhaustive rows in its one list.
    coded.update({("m", 0): 101, ("n", 0): 100})
    await vt.check(_trainer())
    assert trained == [("m", None)]
    # Trained on 1,000 rows: due at twice that.
    trained.clear()
    found += [_gen("m", 1, rows=1000), _gen("n", 1, rows=1000)]
    coded.clear()
    coded.update({("m", 1): 1999, ("n", 1): 2000})
    await vt.check(_trainer())
    assert trained == [("n", None)]
    # The recall check raised the slice's probes: the serving space retrains, with the
    # mark it clears; the other space's probes are not its own.
    trained.clear()
    raised[store.PROBES] = _mark(store.PROBES)
    coded[("n", 1)] = 1000
    await vt.check(_trainer())
    assert trained == [("m", raised[store.PROBES])]
    # A cleared mark raises none.
    trained.clear()
    raised[store.PROBES] = _mark(store.PROBES, cleared=True)
    await vt.check(_trainer())
    assert trained == []


def _lease_row(nonce: uuid.UUID, *, stale: bool = False) -> leases.WriterRow:
    return leases.WriterRow("pod-a", nonce, "10.0.0.1:1", stale)


async def test_a_mark_is_live_only_while_its_lease_holds_the_same_nonce(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held: dict[str, store.Mark] = {}
    rows: dict[str, leases.WriterRow] = {}
    asked: list[str] = []

    async def marks(*_a: Any) -> dict[str, store.Mark]:
        return held

    async def writer_row(name: str) -> leases.WriterRow | None:
        asked.append(name)
        return rows.get(name)

    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(leases, "writer_row", writer_row)
    shard6 = ENTRY.lease_names()[2]
    assert await vt.live_training(None, ENTRY, 6) is None  # type: ignore[arg-type]
    held[store.TRAINING] = _mark(store.TRAINING)
    rows[shard6] = _lease_row(NONCE)
    assert await vt.live_training(None, ENTRY, 6) == held[store.TRAINING]  # type: ignore[arg-type]
    # Shard 6's slice is trained under bucket 2's lease.
    assert asked[-1] == shard6
    # Cleared, expired, released or taken over: a stopped training.
    held[store.TRAINING] = _mark(store.TRAINING, cleared=True)
    assert await vt.live_training(None, ENTRY, 6) is None  # type: ignore[arg-type]
    held[store.TRAINING] = _mark(store.TRAINING)
    rows[shard6] = _lease_row(NONCE, stale=True)
    assert await vt.live_training(None, ENTRY, 6) is None  # type: ignore[arg-type]
    rows[shard6] = _lease_row(uuid.uuid4())
    assert await vt.live_training(None, ENTRY, 6) is None  # type: ignore[arg-type]
    del rows[shard6]
    assert await vt.live_training(None, ENTRY, 6) is None  # type: ignore[arg-type]


def _fake_marks(monkeypatch: pytest.MonkeyPatch, shard: _Shard) -> None:
    """`store.marks` answering the newest `pass_marks` row the shard took of each pass."""

    async def marks(_c: Any, _o: int, _n: int, passes: list[str]) -> dict[str, store.Mark]:
        out: dict[str, store.Mark] = {}
        for table, rows in shard.done:
            for r in rows if table == "pass_marks" else ():
                if r["pass"] in passes:
                    out[r["pass"]] = store.Mark(
                        r["pass"], AT, 0, bool(r["cleared"]), r.get("nonce", NONCE), AT
                    )
        return out

    monkeypatch.setattr(store, "marks", marks)


async def test_a_namespace_that_is_not_active_trains_nothing_and_clears_its_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shard = _Shard()
    _fake_marks(monkeypatch, shard)

    async def moving(_org: str, _namespace: str) -> Entry:
        return Entry(**{**ENTRY.__dict__, "state": "moving"})

    monkeypatch.setattr(content_directory, "read_for_write", moving)
    await vt.train(_trainer(shard), "m", [], {("m", 0): 5000})
    # The mark, then again with the masking watermark, then its clear: nothing else.
    assert [table for table, _ in shard.done] == ["pass_marks"] * 3
    written = [rows[0] for _, rows in shard.done]
    assert [r["cleared"] for r in written] == [0, 0, 1]
    assert {r["nonce"] for r in written} == {NONCE}
    assert written[2]["ins_time"] == AT.replace(tzinfo=written[2]["ins_time"].tzinfo)


async def test_a_dropping_namespace_trains_nothing_either(monkeypatch: pytest.MonkeyPatch) -> None:
    shard = _Shard()
    _fake_marks(monkeypatch, shard)

    async def dropping(_org: str, _namespace: str) -> Entry:
        raise content_directory.ErasureRunningError("an erasure of this namespace is running")

    monkeypatch.setattr(content_directory, "read_for_write", dropping)
    await vt.train(_trainer(shard), "m", [], {("m", 0): 5000})
    assert [rows[0]["cleared"] for _, rows in shard.done] == [0, 0, 1]


async def test_an_old_generation_goes_centres_first_then_its_code_rows_after_the_send_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    steps: list[Any] = []

    async def centres_but(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        steps.append(("centres", model, generation))

    async def codes_but(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        steps.append(("codes", model, generation))

    async def sleep(seconds: float) -> None:
        steps.append(("wait", seconds))

    monkeypatch.setattr(store, "delete_centres_but", centres_but)
    monkeypatch.setattr(store, "delete_codes_but", codes_but)
    monkeypatch.setattr(vt.asyncio, "sleep", sleep)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 12.5)
    await vt._keep_only(_trainer(), "m", 4, centres=True, codes=True)
    assert steps == [("centres", "m", 4), ("wait", 12.5), ("codes", "m", 4)]
    # With no centres to delete, as after a first training's complete row, a batch that
    # read the generations before that row still lands within the bound.
    steps.clear()
    await vt._keep_only(_trainer(), "m", 1, centres=False, codes=True)
    assert steps == [("wait", 12.5), ("codes", "m", 1)]
    # A bucket that lost its lease deletes nothing.
    steps.clear()
    with pytest.raises(vt.Stopped):
        await vt._keep_only(_trainer(held=False), "m", 4, centres=True, codes=True)
    assert steps == []


async def test_a_check_cleans_up_what_a_training_left_of_a_space_that_is_not_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Generation 1 is complete; a training that stopped after its complete row left
    # generation 0's code rows, and one that failed left generation 2's centres and rows.
    shard = _Shard()
    _fake_marks(monkeypatch, shard)
    steps: list[Any] = []

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        return [_gen("m", 1, rows=1000), vector_lists.Generation("m", 2, False, AT)]

    async def slice_rows(*_a: Any) -> dict[tuple[str, int], int]:
        return {("m", 0): 40, ("m", 1): 1000, ("m", 2): 12}

    async def active(_org: str, _namespace: str) -> Entry:
        steps.append("active")
        return ENTRY

    async def centres_but(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        steps.append(("centres", model, generation))

    async def codes_but(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        steps.append(("codes", model, generation))

    async def sleep(_seconds: float) -> None:
        steps.append("wait")

    monkeypatch.setattr(store, "generations", generations)
    monkeypatch.setattr(store, "slice_rows", slice_rows)
    monkeypatch.setattr(content_directory, "read_for_write", active)
    monkeypatch.setattr(store, "delete_centres_but", centres_but)
    monkeypatch.setattr(store, "delete_codes_but", codes_but)
    monkeypatch.setattr(vt.asyncio, "sleep", sleep)
    monkeypatch.setattr(settings, "content_retrain_growth", 2.0)
    await vt.check(_trainer(shard))
    # Under the training mark, read active first; the other model's space holds nothing.
    assert steps == ["active", ("centres", "m", 1), "wait", ("codes", "m", 1)]
    assert [rows[0]["cleared"] for _, rows in shard.done] == [0, 0, 1]
    # A slice that holds only its newest complete generation is left as it is.
    steps.clear()
    shard.done.clear()

    async def kept(*_a: Any) -> dict[tuple[str, int], int]:
        return {("m", 1): 1000}

    async def newest(*_a: Any) -> list[vector_lists.Generation]:
        return [_gen("m", 1, rows=1000)]

    monkeypatch.setattr(store, "generations", newest)
    monkeypatch.setattr(store, "slice_rows", kept)
    await vt.check(_trainer(shard))
    assert steps == [] and shard.done == []


class _FailingShard(_Shard):
    """A shard whose `fail_at`-th insert fails."""

    def __init__(self, fail_at: int) -> None:
        super().__init__()
        self.fail_at = fail_at
        self.inserts = 0

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self.inserts += 1
        if self.inserts == self.fail_at:
            raise RuntimeError("insert failed")
        await super().insert(table, rows)


async def test_a_mark_whose_watermark_write_fails_is_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The lease still holds the mark's nonce: left live, it would hold the masking pass.
    shard = _FailingShard(fail_at=2)
    _fake_marks(monkeypatch, shard)
    with pytest.raises(RuntimeError, match="insert failed"):
        await vt.train(_trainer(shard), "m", [], {("m", 0): 5000})
    assert [rows[0]["cleared"] for _, rows in shard.done] == [0, 1]


def _page(rows: list[tuple[int, bytes, int, int, bool, list[int]]]) -> store.CodePage:
    """A code page of (list, doc_key, ins_ms, group_index, found, values) rows, a chunk a
    document."""
    return store.CodePage(
        np.asarray([r[0] for r in rows], dtype=np.uint32),
        [r[1] for r in rows],
        np.asarray([10] * len(rows), dtype=np.uint64),
        np.asarray([0] * len(rows), dtype=np.uint32),
        np.asarray([r[3] for r in rows], dtype=np.uint32),
        np.asarray([r[2] for r in rows], dtype=np.int64),
        np.asarray([r[4] for r in rows], dtype=bool),
        np.asarray([r[5] for r in rows], dtype=np.int8),
    )


async def test_the_relist_codes_each_chunk_the_new_generation_holds_no_newer_row_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b, c, d = (bytes([i]) * 16 for i in (1, 2, 3, 4))
    old = vector_lists.list_id(1, 0)
    page = _page(
        [
            (old, a, 1000, 3, True, [100, 0]),
            # Coded since with a later `ins_time`: a narrowing's row wins.
            (old, b, 1000, 3, True, [0, 100]),
            # Its new-generation row is older than its newest old-generation row.
            (old, c, 2000, 4, True, [0, 100]),
            # Its vector is gone: nothing to code.
            (old, d, 1000, 3, False, [0, 0]),
        ]
    )
    target = vector_lists.centres_of(
        2,
        [
            (vector_lists.list_id(2, 0), [100, 0], 0.01),
            (vector_lists.list_id(2, 1), [0, 100], 0.01),
        ],
    )
    pages = [page, None]
    asked: list[Any] = []

    async def code_page(*_a: Any, after: Any, **_k: Any) -> store.CodePage | None:
        asked.append(after)
        return pages.pop(0)

    async def held_codes(_c: Any, _o: int, _n: int, _m: str, keys: list[Any]) -> dict[Any, int]:
        asked.append(keys)
        return {keys[1]: 1500, keys[2]: 1999}

    monkeypatch.setattr(store, "code_page", code_page)
    monkeypatch.setattr(store, "held_codes", held_codes)
    shard = _Shard()
    await vt.relist(_trainer(shard), "m", 1, target, 2)
    # The first page from the start, the next past its last key; the found rows' keys.
    assert asked[0] is None and asked[2] == page.last()
    assert [k[1] for k in asked[1]] == [a, b, c]
    [(table, rows)] = shard.done
    assert table == "vector_codes"
    assert [(r["doc_key"], r["list"], r["group_index"]) for r in rows] == [
        (a, vector_lists.list_id(2, 0), 3),
        (c, vector_lists.list_id(2, 1), 4),
    ]
    assert rows[0]["code"] == list(sign_code(np.asarray([100, 0], dtype=np.int8)))
    assert [r["ins_time"] for r in rows] == [store._ms(1000), store._ms(2000)]


async def test_a_recompute_leaves_a_slice_with_a_live_training_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live: list[store.Mark | None] = [_mark(store.TRAINING)]
    recomputed: list[Any] = []

    async def live_training(*_a: Any) -> store.Mark | None:
        return live[0]

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        return [
            _gen("m", 1),
            vector_lists.Generation("m", 2, False, AT),
            _gen("n", 4),
            _gen("old", 1),
        ]

    async def recompute(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        recomputed.append((model, generation))

    monkeypatch.setattr(vt, "live_training", live_training)
    monkeypatch.setattr(store, "generations", generations)
    monkeypatch.setattr(vt, "recompute", recompute)
    assert not await vt.recompute_slice(None, ENTRY, 5)  # type: ignore[arg-type]
    assert recomputed == []
    # Once it clears: each complete generation of the spaces the namespace keeps.
    live[0] = None
    assert await vt.recompute_slice(None, ENTRY, 5)  # type: ignore[arg-type]
    assert recomputed == [("m", 1), ("n", 4)]


async def test_a_failed_check_is_logged_and_a_stop_ends_it_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def failing(_t: Any) -> None:
        raise RuntimeError("shard down")

    async def stopped(_t: Any) -> None:
        raise vt.Stopped()

    caplog.set_level(logging.INFO, logger=vt.__name__)
    monkeypatch.setattr(vt, "check", failing)
    await vt.run(_trainer())
    assert "content training of team failed: RuntimeError: shard down" in caplog.text
    monkeypatch.setattr(vt, "check", stopped)
    await vt.run(_trainer())
    assert "stopped with its lease" in caplog.text
