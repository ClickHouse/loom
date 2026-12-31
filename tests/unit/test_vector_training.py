"""A content slice's training (server/knowledge/app/vector_training.py), on fakes: the
writer of the namespace's lowest bucket on a shard trains that shard's slice; a space trains
once it is due, and again once its own model's probes were raised after its newest
generation, keeping the raise unless growth made it due too, whose training clears a raise
written while it ran as well; a check whose bucket lost its lease reads nothing; a mark is
live only while the lease that wrote it holds the same nonce; a namespace that is not
`active` trains nothing and clears its mark; a mark whose second write fails is cleared; a
check deletes what a training left of a space that is not due; an old generation is deleted,
centres first and code rows after the send bound; the re-list codes each chunk with no row
at the same or a later `ins_time` in the new generation, with the writers' assignment; a
recompute leaves a slice with a live mark as it is; and a server's processes take the
training lock one at a time, for a training's sample and k-means alone, a cancelled one's
k-means holding it until its thread ends, and a training whose sample fails, is cancelled,
stops or is empty releasing it.
tests/integration/test_vector_training_pg.py runs them on ClickHouse and Postgres."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from server.core import content_directory, file_lock, leases, rmt_carry, runtime_files
from server.core.content_directory import Entry, ShardRange
from server.knowledge.app import vector_training as vt
from server.knowledge.domain import vector_lists
from server.knowledge.domain.content_vectors import sign_code
from server.knowledge.store import vector_codes as store
from server.settings import settings

AT = datetime(2026, 1, 1)
HOUR = timedelta(hours=1)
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


def _gen(
    model: str, generation: int, *, rows: int = 0, completed: datetime = AT
) -> vector_lists.Generation:
    return vector_lists.Generation(
        model, generation, True, AT, rows=rows, lists=3, completed=completed
    )


async def test_a_space_trains_once_due_and_again_once_its_probes_rose_after_its_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_exhaustive_rows", 100)
    monkeypatch.setattr(settings, "content_retrain_growth", 2.0)
    trained: list[tuple[str, bool]] = []
    found: list[vector_lists.Generation] = []
    coded: dict[tuple[str, int], int] = {}
    raised: dict[str, store.Mark] = {}
    asked: list[list[str]] = []

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        return found

    async def slice_rows(*_a: Any) -> dict[tuple[str, int], int]:
        return coded

    async def marks(_c: Any, _o: int, _n: int, passes: list[str]) -> dict[str, store.Mark]:
        asked.append(passes)
        return {p: m for p, m in raised.items() if p in passes}

    async def train(_t: Any, model: str, *_a: Any, clear_probes: bool = False) -> bool:
        trained.append((model, clear_probes))
        return True

    monkeypatch.setattr(store, "generations", generations)
    monkeypatch.setattr(store, "slice_rows", slice_rows)
    monkeypatch.setattr(store, "marks", marks)
    monkeypatch.setattr(vt, "train", train)
    m, n = store.probes_pass("m"), store.probes_pass("n")
    # Untrained: past the exhaustive rows in its one list. A raise of a space with no
    # complete generation trains nothing: its searches read it whole.
    coded.update({("m", 0): 101, ("n", 0): 100})
    raised[n] = _mark(n)
    await vt.check(_trainer())
    assert trained == [("m", True)]
    # One read of each space's probes mark.
    assert asked == [[m, n]]
    # Trained on 1,000 rows: due at twice that.
    trained.clear()
    raised.clear()
    found += [_gen("m", 1, rows=1000), _gen("n", 1, rows=1000)]
    coded.clear()
    coded.update({("m", 1): 1999, ("n", 1): 2000})
    await vt.check(_trainer())
    assert trained == [("n", True)]
    # The recall check raised m's probes after its generation was complete: m retrains and
    # keeps the raise, as only the raise made it due; a raise is its own model's.
    trained.clear()
    raised[m] = _mark(m)
    coded[("n", 1)] = 1000
    found[:] = [_gen("m", 1, rows=1000, completed=AT - HOUR), _gen("n", 1, rows=1000)]
    await vt.check(_trainer())
    assert trained == [("m", False)]
    # Once a generation completed after the raise, the raise is answered: no training.
    trained.clear()
    found[0] = _gen("m", 2, rows=1000, completed=AT + HOUR)
    coded[("m", 2)] = 1999
    await vt.check(_trainer())
    assert trained == []
    # Growth makes it due again, and that training clears the mark.
    coded[("m", 2)] = 2000
    await vt.check(_trainer())
    assert trained == [("m", True)]
    # A cleared mark raises none.
    trained.clear()
    raised[m] = _mark(m, cleared=True)
    found[0] = _gen("m", 2, rows=1000, completed=AT - HOUR)
    coded[("m", 2)] = 1000
    await vt.check(_trainer())
    assert trained == []


def _lease_row(nonce: uuid.UUID, *, stale: bool = False) -> leases.WriterRow:
    return leases.WriterRow("pod-a", nonce, "10.0.0.1:1", -1.0 if stale else 30.0)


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


async def test_the_writers_check_runs_as_the_orgs_own_and_not_the_batchs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A training belongs to no batch: the writer starts its check (`_check_training`) in a
    task of its own, whose statements carry their own tag and the org's tenant key, and the
    batch keeps its own. They send no quota key: a content shard meters a select with one as
    that org's search CPU, and a synchronous write's batch runs in its caller's task. Fails
    when the check counts under the `-` tenant key, as the trainings of every org would
    then share the slots the tenant reserve leaves one key, and when the writer starts it
    in the batch's context, which carries the caller's quota key."""
    from server.core import ch, tenant_pool
    from server.knowledge.app import content_writer as cw

    seen: list[tuple[str, str, str]] = []

    async def check(_t: Any) -> None:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()))

    monkeypatch.setattr(vt, "check", check)
    monkeypatch.setattr(cw.org_lists, "start_check", lambda _entry: None)
    # The fields of a writer bucket the training start reads: the lowest bucket on shard 5.
    bucket = SimpleNamespace(
        entry=ENTRY,
        bucket=0,
        name="content-writer:7:9:0",
        lease=SimpleNamespace(nonce=NONCE, held=True),
        stopping=False,
        training=None,
        training_checked=float("-inf"),
        training_again=False,
    )

    async def batch() -> tuple[str, str, str]:
        ch.set_query_tag("knowledge.write req-1")
        ch.set_quota_key("acme:alice")
        cw._check_training(bucket, _Shard())  # type: ignore[arg-type]
        assert bucket.training is not None
        await bucket.training
        return ch.current_query_tag(), ch.quota_key_var.get(), tenant_pool.current_key()

    assert await asyncio.create_task(batch()) == ("knowledge.write req-1", "acme:alice", "-")
    assert seen == [("content_training", "", "acme")]


async def test_a_check_whose_bucket_lost_its_lease_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read: list[str] = []

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        read.append("generations")
        return []

    monkeypatch.setattr(store, "generations", generations)
    with pytest.raises(vt.Stopped):
        await vt.check(_trainer(held=False))
    assert read == []


def _lock_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """The training lock's file under `tmp_path`, polled every 10 ms."""
    monkeypatch.setattr(runtime_files, "server_file", lambda name: str(tmp_path / f"loom-{name}"))
    monkeypatch.setattr(vt, "_LOCK_POLL_S", 0.01)
    return str(tmp_path / "loom-content-training.lock")


def _locked(path: str) -> bool:
    """Whether another descriptor, as another process's would, holds the lock on `path`."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        file_lock.lock_exclusive(fd)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


async def test_a_servers_processes_take_the_training_lock_one_at_a_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = _lock_path(monkeypatch, tmp_path)
    # Another process holds it: the training waits.
    other = os.open(path, os.O_RDWR | os.O_CREAT)
    file_lock.lock_exclusive(other)
    waiting = asyncio.create_task(vt.training_lock())
    await asyncio.sleep(0.05)
    assert not waiting.done()
    os.close(other)
    held = await asyncio.wait_for(waiting, 1)
    assert _locked(path)
    # A wait cancelled while another holds it leaves nothing held.
    second = asyncio.create_task(vt.training_lock())
    await asyncio.sleep(0.05)
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)
    os.close(held)
    assert not _locked(path)


async def test_a_cancelled_trainings_k_means_holds_the_lock_until_its_thread_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A cancel ends the await, not the thread, which holds the sample until it returns.
    path = _lock_path(monkeypatch, tmp_path)
    started, finish = threading.Event(), threading.Event()

    def train(*_a: Any, **_k: Any) -> vector_lists.Trained:
        started.set()
        finish.wait(5)
        raise vt.Stopped()

    monkeypatch.setattr(vector_lists, "train", train)
    lock = await vt.training_lock()
    drawn = np.zeros((1, 2), np.int8)
    task = asyncio.create_task(vt._k_means(_trainer().raise_if_stopped, lock, drawn, 1, 1))
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _locked(path)
    finish.set()
    for _ in range(100):
        if not _locked(path):
            break
        await asyncio.sleep(0.01)
    assert not _locked(path)


def _fake_steps(monkeypatch: pytest.MonkeyPatch, step: Callable[[str], None]) -> None:
    """A training's sample, k-means, re-lists and recompute faked, each calling `step`
    with its name, and its deletes of the old generation left out."""

    async def width(*_a: Any) -> int:
        return 2

    async def sample(*_a: Any, **_k: Any) -> np.ndarray:
        step("sample")
        return np.ones((40, 2), dtype=np.int8)

    def train(*_a: Any, **_k: Any) -> vector_lists.Trained:
        step("k-means")
        unit = np.asarray([[1.0, 0.0]], dtype=np.float32)
        return vector_lists.Trained(unit, np.asarray([40]), unit, np.asarray([0]))

    async def centres(*_a: Any) -> vector_lists.Centres:
        return vector_lists.centres_of(1, [(vector_lists.list_id(1, 0), [100, 0], 0.01)])

    async def relist(*_a: Any) -> None:
        step("re-list")

    async def recompute(*_a: Any, **_k: Any) -> None:
        step("recompute")

    async def keep_only(*_a: Any, **_k: Any) -> None:
        pass

    monkeypatch.setattr(store, "width", width)
    monkeypatch.setattr(store, "sample", sample)
    monkeypatch.setattr(vector_lists, "train", train)
    monkeypatch.setattr(store, "centres", centres)
    monkeypatch.setattr(vt, "relist", relist)
    monkeypatch.setattr(vt, "recompute", recompute)
    monkeypatch.setattr(vt, "_keep_only", keep_only)
    monkeypatch.setattr(rmt_carry, "send_bound_s", lambda: 0.0)


async def test_a_training_holds_the_lock_for_its_sample_and_k_means_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = _lock_path(monkeypatch, tmp_path)
    seen: list[tuple[str, bool]] = []
    _fake_steps(monkeypatch, lambda name: seen.append((name, _locked(path))))
    shard = _Shard()
    await vt._build(_trainer(shard), "m", [], {("m", 0): 5000}, False)
    assert seen == [
        ("sample", True),
        ("k-means", True),
        ("re-list", False),
        ("re-list", False),
        ("recompute", False),
    ]
    assert [table for table, _ in shard.done] == ["vector_centres", "vector_centres"]


async def test_the_cutovers_training_codes_nothing_and_holds_the_lock_for_its_sample_and_k_means(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the cutover's first training of a slice re-lists or recomputes (its
    caller codes and then recomputes), or holds the lock past its k-means."""
    path = _lock_path(monkeypatch, tmp_path)
    seen: list[tuple[str, bool]] = []
    _fake_steps(monkeypatch, lambda name: seen.append((name, _locked(path))))
    shard = _Shard()
    assert await vt.train_uncoded(shard, ENTRY, "m", 5000) == 1  # type: ignore[arg-type]
    assert seen == [("sample", True), ("k-means", True)]
    assert not _locked(path)
    centres, complete = shard.done
    assert centres[0] == complete[0] == "vector_centres"
    assert [(r["generation"], r["complete"], r["rows"]) for r in complete[1]] == [(1, 1, 5000)]


async def test_the_cutovers_training_cancelled_in_k_means_holds_the_lock_until_its_thread_ends(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a cancelled await of the cutover's k-means lets the training lock go while
    its thread still holds the sample."""
    path = _lock_path(monkeypatch, tmp_path)
    started, finish = threading.Event(), threading.Event()

    async def width(*_a: Any) -> int:
        return 2

    async def sample(*_a: Any, **_k: Any) -> np.ndarray:
        return np.ones((40, 2), dtype=np.int8)

    def train(*_a: Any, **_k: Any) -> vector_lists.Trained:
        started.set()
        finish.wait(5)
        raise RuntimeError("ended")

    monkeypatch.setattr(store, "width", width)
    monkeypatch.setattr(store, "sample", sample)
    monkeypatch.setattr(vector_lists, "train", train)
    shard = _Shard()
    task = asyncio.create_task(vt.train_uncoded(shard, ENTRY, "m", 5000))  # type: ignore[arg-type]
    await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _locked(path)
    finish.set()
    for _ in range(100):
        if not _locked(path):
            break
        await asyncio.sleep(0.01)
    assert not _locked(path)
    assert shard.done == []


def _sample_only(monkeypatch: pytest.MonkeyPatch, sample: Any) -> None:
    """`_build` with `sample` as its sample read, its width and housekeeping faked, and a
    k-means that fails the test if it runs."""

    async def width(*_a: Any) -> int:
        return 2

    async def keep_only(*_a: Any, **_k: Any) -> None:
        pass

    def train(*_a: Any, **_k: Any) -> vector_lists.Trained:
        raise AssertionError("k-means ran")

    monkeypatch.setattr(store, "width", width)
    monkeypatch.setattr(store, "sample", sample)
    monkeypatch.setattr(vector_lists, "train", train)
    monkeypatch.setattr(vt, "_keep_only", keep_only)


@pytest.mark.parametrize(("bound", "drawn"), [(10_000, 5_000 // 355 * 76), (200, 2 * 76), (50, 50)])
async def test_a_training_draws_at_most_the_sample_bound(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, bound: int, drawn: int
) -> None:
    """Fails when a training of 5,000 rows samples more than 76 vectors a list, gives a
    slice more lists than `content_training_sample_rows` holds 76 of, or samples past that
    bound where it holds fewer than one list's."""
    _lock_path(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "content_list_rows", 355)
    monkeypatch.setattr(settings, "content_training_sample_rows", bound)
    asked: list[int] = []

    async def sample(*_a: Any, rows: int, **_k: Any) -> np.ndarray:
        asked.append(rows)
        return np.zeros((0, 2), dtype=np.int8)

    _sample_only(monkeypatch, sample)
    await vt._build(_trainer(), "m", [], {("m", 0): 5000}, None)
    assert asked == [drawn]


@pytest.mark.parametrize("ending", ["fails", "stops", "is empty"])
async def test_a_training_whose_sample_fails_stops_or_is_empty_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ending: str
) -> None:
    path = _lock_path(monkeypatch, tmp_path)

    async def sample(*_a: Any, **_k: Any) -> np.ndarray:
        assert _locked(path)
        if ending == "fails":
            raise RuntimeError("shard down")
        return np.zeros((0 if ending == "is empty" else 40, 2), dtype=np.int8)

    _sample_only(monkeypatch, sample)
    shard = _Shard()
    # "stops": the bucket lost its lease while the sample was read.
    build = vt._build(_trainer(shard, held=ending != "stops"), "m", [], {("m", 0): 5000}, False)
    if ending == "is empty":
        await build
    else:
        with pytest.raises(RuntimeError if ending == "fails" else vt.Stopped):
            await build
    assert shard.done == []
    assert not _locked(path)


async def test_a_training_cancelled_in_its_sample_releases_the_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    path = _lock_path(monkeypatch, tmp_path)
    started = asyncio.Event()

    async def sample(*_a: Any, **_k: Any) -> np.ndarray:
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("the sample was not cancelled")

    _sample_only(monkeypatch, sample)
    task = asyncio.create_task(vt._build(_trainer(), "m", [], {("m", 0): 5000}, False))
    await asyncio.wait_for(started.wait(), 1)
    assert _locked(path)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _locked(path)


@pytest.mark.parametrize("grown", [True, False])
async def test_a_growth_training_clears_its_spaces_raise_one_written_while_it_ran_too(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, grown: bool
) -> None:
    _lock_path(monkeypatch, tmp_path)
    shard = _Shard()
    _fake_marks(monkeypatch, shard)
    names = {"org": ENTRY.org, "namespace": ENTRY.namespace}

    def step(name: str) -> None:
        # The daily pass raises m's probes while the first re-list runs, after the check
        # read its marks, and n's, which the training of m leaves alone.
        if name == "re-list" and not raised:
            for model in ("m", "n"):
                raised.append(store.probes_pass(model))
                mark = store.mark_row(ENTRY.org_id, ENTRY.ns_id, names, raised[-1])
                shard.done.append(("pass_marks", [mark]))

    raised: list[str] = []

    _fake_steps(monkeypatch, step)
    await vt._build(_trainer(shard), "m", [], {("m", 0): 5000}, grown)
    tables = [table for table, _ in shard.done]
    # The new complete row, then the clear of m's raise, read after it.
    cleared = [r["pass"] for table, rows in shard.done for r in rows if r.get("cleared")]
    assert tables[-1] == ("pass_marks" if grown else "vector_centres")
    assert cleared == ([store.probes_pass("m")] if grown else [])


async def test_a_restored_slice_keeps_each_models_newest_complete_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The backup copied m's complete row of generation 2 and n's codes of a generation 1
    # whose complete row it missed.
    found = [
        vector_lists.Generation("m", 1, True, AT),
        vector_lists.Generation("m", 2, True, AT),
        vector_lists.Generation("m", 3, False, AT),
        vector_lists.Generation("n", 1, False, AT),
    ]
    kept: list[tuple[str, str, int]] = []

    async def generations(*_a: Any) -> list[vector_lists.Generation]:
        return found

    async def centres_but(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        kept.append(("centres", model, generation))

    async def codes_but(_c: Any, _o: int, _n: int, model: str, generation: int) -> None:
        kept.append(("codes", model, generation))

    monkeypatch.setattr(store, "generations", generations)
    monkeypatch.setattr(store, "delete_centres_but", centres_but)
    monkeypatch.setattr(store, "delete_codes_but", codes_but)
    entry = Entry("acme", "docs", 7, 9, (ShardRange(0, 0, 1),), "restoring", 1, 1, (), ("m", "n"))
    await vt.keep_complete(object(), entry)  # type: ignore[arg-type]
    assert kept == [
        ("centres", "m", 2),
        ("codes", "m", 2),
        ("centres", "n", vector_lists.UNTRAINED),
        ("codes", "n", vector_lists.UNTRAINED),
    ]
