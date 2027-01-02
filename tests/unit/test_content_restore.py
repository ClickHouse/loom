"""A content shard's restore (server/knowledge/app/content_restore.py,
server/knowledge/store/content_restores.py) without stores: the replay's pages and its order
across writer buckets, the flip it reads from once a move was set back after the backup, the
erasures a batch of unknown outcome is read against, failed ones among them, the ledger read
on clickhouse-local, the waits a held document of such a batch gets in place of its heads,
the run's failure where its holds cannot be read, the queue rows the drain has nothing to
send for, deleted a page at a time, the leases of buckets a change of count added, the name
a refusal gives a namespace a move or a drop runs on, the target a whole shard's run
restores into and what it drops there, the moves onto the lost shard whose drop was claimed
it points at the new one, the lost shard's database it drops, told from every serving
shard's by its UUID, clears of this cell's rows where another cell's namespaces serve from
it, or keeps whole where its `placement` does not read, a run on a replaced shard that does
that step again, a per-org run's scratch database, the tables it leaves and the namespaces
it hands the org lists, its refusal of an org with no namespace on the shard, the backups a
run refuses, what the runs mean for the backups, a restore whose status row is gone, the
thread a replay parses its logged batches and picks their rows on, the loop it leaves free
and a run cancelled during a parse.
tests/integration/test_content_restore_pg.py restores on ClickHouse and Postgres."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import gc
import logging
import random
import re
import threading
import time
import uuid
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.cli import content as content_cli
from server.clients import clickhouse_cloud
from server.core import ch, content_backups, content_directory, content_placement, pg
from server.core.cell import ORG_MAX_BYTES
from server.core.content_backups import Backup
from server.core.content_directory import Entry, Shard, ShardRange, ShardRefused, Warehouse
from server.core.errors import BackendTimeoutError, BackendUnavailableError, HoldsUnreadableError
from server.erasure.app import content_masking, saga_steps
from server.knowledge.app import content_holds, content_writer, org_lists
from server.knowledge.app import content_restore as restore
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.content_holds import NO_HOLDS, ShardHolds
from server.knowledge.domain.content_postings import Posting, TermCount
from server.knowledge.domain.content_replay import Batch
from server.knowledge.store import batch_logs, content_moves, shard_holds, shard_writes
from server.knowledge.store import content_backups as backup_store
from server.knowledge.store import content_cutover as cutover_store
from server.knowledge.store import content_postings as postings_store
from server.knowledge.store import content_restores as store
from server.knowledge.store.batch_logs import Log
from server.settings import settings
from tests.unit import clickhouse_local

AT = datetime(2026, 6, 1, 12, tzinfo=UTC)
SECOND = timedelta(seconds=1)
SOURCE = uuid.UUID(int=7)
BOBS_ERASURE = uuid.UUID(int=8)


@pytest.fixture(autouse=True)
def cutover(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """When the content tier's cutover copy ended, as a restore reads it: never, unless a
    test sets `copied`."""
    found = {"copied": ""}

    async def record(name: str, key: str = "") -> str:
        assert name == cutover_store.COPIED
        return found["copied"]

    monkeypatch.setattr(cutover_store, "record", record)
    return found


def _entry(buckets: int = 2, state: str = "restoring") -> Entry:
    return Entry("acme", "docs", 7, 9, (ShardRange(0, buckets - 1, 5),), state, 3, buckets)


def _run(target: int = 0, step: str = "started") -> store.Run:
    return store.Run("", uuid.UUID(int=1), 5, step, AT, "b1", AT - timedelta(hours=2), target)


def _head(doc: bytes, hv: int, user: str = "ann") -> dict[str, Any]:
    return cb.head_row(
        {
            "org_id": 7,
            "ns_id": 9,
            "doc_key": doc,
            "content_version": hv,
            "head_version": hv,
            "state": "live",
            "org": "acme",
            "namespace": "docs",
            "writer_bucket": 0,
            "source_uri": f"doc://{doc.hex()}",
            "user_id": user,
            "access_group": b"w" * 16,
            "revision": 1,
        }
    )


def _sync(value: str) -> dict[str, Any]:
    return {
        "org_id": 7,
        "ns_id": 9,
        "source_id": SOURCE,
        "consumer": "c",
        "scope": "s",
        "map": "m",
        "entry": "e",
        "value": value,
    }


def _segment(doc: bytes, chunk: int) -> dict[str, Any]:
    return {"org_id": 7, "ns_id": 9, "doc_key": doc, "content_version": 5, "chunk": chunk}


def _log(bucket: int, epoch: int, batch: int, at: datetime, **rows: Any) -> Log:
    kind = batch_logs.CLOSING if rows.pop("closing", False) else batch_logs.BATCH
    hv = cb.head_version(epoch, batch)
    return Log(7, 9, "acme", bucket, hv, kind, True, cb.payload(rows), at)


async def _stream(batches: Iterable[Batch]) -> AsyncIterator[Batch]:
    for b in batches:
        yield b


# -- step 3: one namespace back -------------------------------------------------------------


async def test_every_buckets_batches_go_in_by_when_they_were_logged() -> None:
    hv = cb.head_version
    zero = [Batch(hv(1, 1), {}, True, AT), Batch(hv(1, 2), {}, True, AT + 10 * SECOND)]
    # Bucket 1's second holder logged with a clock behind its first: it still sorts after.
    one = [
        Batch(hv(2, 1), {}, True, AT + 5 * SECOND),
        Batch(hv(3, 1), {}, True, AT + 2 * SECOND),
        Batch(hv(3, 2), {}, True, AT + 20 * SECOND),
    ]
    found = [
        (bucket, b.head_version)
        async for bucket, b in restore._in_log_order({0: _stream(zero), 1: _stream(one)})
    ]
    assert found == [(0, hv(1, 1)), (1, hv(2, 1)), (1, hv(3, 1)), (0, hv(1, 2)), (1, hv(3, 2))]


class _Replay:
    """The stores a replay sees: each bucket's log, the pages read, the rows inserted, the
    time the erasures were read from."""

    def __init__(self, logs: dict[int, list[Log]]) -> None:
        self.logs = logs
        # Each read: its bucket, the head version it starts after, its rows and its bytes.
        self.pages: list[tuple[int, int, int, int]] = []
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.erasures_since: list[datetime] = []
        # The namespace's active holds, as a read of them answers.
        self.holds = NO_HOLDS


@pytest.fixture
def replayed(monkeypatch: pytest.MonkeyPatch) -> _Replay:
    doc = b"d" * 16
    seen = _Replay(
        {
            # Bucket 0 logs an entry and a segment, then a batch no record names: its holder
            # was lost.
            0: [
                _log(0, 1, 1, AT, sync_entries=[_sync("old")]),
                _log(0, 1, 2, AT + SECOND, segments=[_segment(doc, 0)]),
                _log(0, 1, 2, AT + 2 * SECOND, closing=True),
                _log(0, 2, 1, AT + 5 * SECOND, heads=[_head(doc, cb.head_version(2, 1), "bob")]),
            ],
            # Bucket 1 logs the same entry later, as a document's rows move to another
            # bucket after a change of count.
            1: [
                _log(1, 3, 1, AT + 3 * SECOND, sync_entries=[_sync("new")]),
                _log(1, 3, 1, AT + 4 * SECOND, closing=True),
            ],
        }
    )

    async def page(
        _c: Any,
        _org_id: int,
        _ns_id: int,
        bucket: int,
        _at: datetime,
        after: Log | None,
        limit: int,
        max_bytes: int,
    ) -> list[Log]:
        seen.pages.append((bucket, 0 if after is None else after.head_version, limit, max_bytes))
        rows = seen.logs[bucket]
        start = 0 if after is None else rows.index(after) + 1
        found: list[Log] = []
        # Up to the row whose payload brings the read to `max_bytes`, as the statement cuts.
        for row in rows[start : start + limit]:
            if sum(len(r.payload) for r in found) >= max_bytes:
                break
            found.append(row)
        return found

    async def present(*_a: Any) -> set[str]:
        return set()

    async def insert(_c: Any, table: str, rows: list[dict[str, Any]], token: str = "") -> None:
        seen.inserted.append((table, list(rows)))

    async def epochs(*_a: Any) -> shard_writes.Epochs:
        return shard_writes.Epochs(0, 0)

    async def head_rows_of(*_a: Any) -> list[Any]:
        return []

    async def erasures_since(_cell: Any, _org: str, since: datetime) -> list[tuple[uuid.UUID, str]]:
        seen.erasures_since.append(since)
        return [(BOBS_ERASURE, "bob")]

    async def read_holds(entry: Entry) -> content_holds.Holds:
        return content_holds.Holds(entry.namespace, shard=seen.holds)

    async def named(
        _c: Any, _org_id: int, _ns_id: int, holds: ShardHolds, doc_keys: Iterable[bytes]
    ) -> dict[bytes, tuple[int, ...]]:
        # From the holds it is given, as the statement binds them.
        wanted = set(doc_keys)
        found: dict[bytes, tuple[int, ...]] = {}
        for doc, hold in holds.docs:
            if doc in wanted:
                found[doc] = (*found.get(doc, ()), hold)
        return found

    async def folded_spellings(_org: str, _user: str) -> list[str]:
        return []

    monkeypatch.setattr(ch, "get_client", object)
    monkeypatch.setattr(batch_logs, "page", page)
    monkeypatch.setattr(store, "present", present)
    monkeypatch.setattr(store, "erasures_since", erasures_since)
    monkeypatch.setattr(content_holds, "read", read_holds)
    monkeypatch.setattr(shard_holds, "named", named)
    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(shard_writes, "epochs", epochs)
    monkeypatch.setattr(shard_writes, "head_rows_of", head_rows_of)
    monkeypatch.setattr(saga_steps, "folded_spellings", folded_spellings)
    monkeypatch.setattr(settings, "content_restore_page_rows", 2)
    # The first two batches' payloads fill a page.
    first, second = (len(log.payload) for log in seen.logs[0][:2])
    monkeypatch.setattr(settings, "content_restore_page_bytes", first + second)
    return seen


async def test_a_replay_reads_and_inserts_a_page_at_a_time_in_log_order(
    replayed: _Replay,
) -> None:
    out = await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    # Two buckets share two rows and the page's bytes a read; each read starts after the
    # last row read, until one comes back empty.
    share = settings.content_restore_page_bytes // 2
    assert {(p[2], p[3]) for p in replayed.pages} == {(1, share)}
    assert (0, cb.head_version(1, 2), 1, share) in replayed.pages
    assert sum(p[0] == 1 for p in replayed.pages) == 3
    tables = [t for t, _ in replayed.inserted]
    # Two batches a page, each page's rows in a batch's insert order, then the head that
    # ends bob's version.
    assert tables == ["segments", "sync_entries", "heads", "sync_entries", "heads"]
    entries = [r["value"] for t, rows in replayed.inserted if t == "sync_entries" for r in rows]
    # Bucket 1 logged the entry last: its row goes in last and replaces bucket 0's.
    assert entries == ["old", "new"]
    assert (out.batches, out.unknown) == (4, 1)
    assert out.epochs == {0: 3, 1: 1}


async def test_a_replay_page_holds_batches_up_to_their_logged_payload(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One byte: each batch goes in on its own, in log order.
    monkeypatch.setattr(settings, "content_restore_page_bytes", 1)
    await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    tables = [t for t, _ in replayed.inserted]
    assert tables == ["sync_entries", "segments", "sync_entries", "heads", "heads"]
    # Every payload fits: one page, which inserts each entry's newest logged row alone.
    replayed.inserted.clear()
    monkeypatch.setattr(settings, "content_restore_page_bytes", 1 << 30)
    await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    assert [t for t, _ in replayed.inserted] == ["segments", "heads", "sync_entries", "heads"]
    entries = [r["value"] for t, rows in replayed.inserted if t == "sync_entries" for r in rows]
    assert entries == ["new"]


async def test_each_logged_batch_is_parsed_and_its_rows_picked_on_the_replay_thread(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch the next row decides, a closing row's heads, the last batch, which no row
    decides, and the rows a page inserts are read and picked on the replay thread, as a
    move's rows of its buckets are. Fails when one of them runs on the event loop."""
    ran: dict[str, set[str]] = {}

    def recording(module: Any, name: str) -> None:
        step = getattr(module, name)
        ran[name] = set()

        def recorded(*args: Any) -> Any:
            ran[name].add(threading.current_thread().name)
            return step(*args)

        monkeypatch.setattr(module, name, recorded)

    for name in ("rows_of", "heads_of"):
        recording(cb, name)
    for name in ("_candidates", "_missing", "_in_buckets"):
        recording(restore, name)
    out = await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    assert (out.batches, out.unknown) == (4, 1)

    async def before_page() -> None:
        return None

    c: Any = object()
    await restore.replay_postings(c, _entry(), AT, before_page, range(2))
    assert ran == dict.fromkeys(ran, {"loom-content-restore_0"})


def _long_batch() -> str:
    """The payload of a batch of 100 documents of about 2,800 tokens, as a writer logs it:
    their heads and a posting a token, over 50 MB."""
    rng = random.Random(7)
    rows: dict[str, list[dict[str, Any]]] = {"heads": [], "postings": []}
    for _ in range(100):
        doc = rng.randbytes(16)
        rows["heads"].append(_head(doc, cb.head_version(1, 1)))
        key8 = int.from_bytes(doc[:8], "big")
        rows["postings"] += [
            Posting(7, 9, rng.getrandbits(64), 1, key8, 5, i // 265, 1, 265, 0, 0, 0)._asdict()
            for i in range(2_800)
        ]
    return cb.payload(rows)


@pytest.mark.parametrize("move", [False, True])
async def test_a_replay_leaves_the_loop_free_while_it_takes_in_a_long_batch(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch, move: bool
) -> None:
    """A restore's replay, or a move's of the postings, of a logged batch of 100 documents
    of about 2,800 tokens leaves the loop free: a timer task on it is never late by 200 ms.
    Fails when the batch's parse, or the presence read's leads or missing rows of its
    postings, run on the loop."""
    text = _long_batch()
    assert len(text) > 50_000_000
    hv = cb.head_version(1, 1)
    replayed.logs = {
        0: [
            Log(7, 9, "acme", 0, hv, batch_logs.BATCH, True, text, AT),
            Log(7, 9, "acme", 0, hv, batch_logs.CLOSING, True, cb.payload({}), AT),
        ]
    }
    monkeypatch.setattr(settings, "content_restore_page_bytes", 1 << 30)
    late: list[float] = []
    reading = True

    async def timer() -> None:
        while reading:
            at = time.perf_counter()
            await asyncio.sleep(0.01)
            late.append(time.perf_counter() - at - 0.01)

    async def before_page() -> None:
        return None

    # As a server's startup does (`boot.freeze_startup_heap`; tests/conftest.py unfreezes):
    # a full collection then walks what was made since, not every module the test loaded.
    gc.collect()
    gc.freeze()
    ticking = asyncio.create_task(timer())
    await asyncio.sleep(0.05)
    c: Any = object()
    try:
        if move:
            await restore.replay_postings(c, _entry(1), AT, before_page, range(1))
        else:
            await restore._replay(c, _entry(1), [0], AT)
    finally:
        reading = False
        await ticking
    inserted = [len(rows) for t, rows in replayed.inserted if t == "postings"]
    assert inserted == [280_000]
    late.sort()
    p99 = late[len(late) * 99 // 100]
    assert late[-1] < 0.2, f"the loop waited {late[-1]:.3f} s (p99 {p99:.3f} s)"


async def test_a_replay_cancelled_while_a_batch_parses_inserts_each_logged_row_once(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run cancelled while a batch parses on the replay thread inserts nothing of that
    batch, whose parse goes on there, and a run started again inserts each logged row once,
    the restored table holding what the first run inserted."""
    doc = b"d" * 16
    logs = [_log(0, 1, n, AT + n * SECOND, segments=[_segment(doc, n)]) for n in range(1, 5)]
    replayed.logs = {0: logs}
    # One batch a page: each goes in before the next is parsed.
    monkeypatch.setattr(settings, "content_restore_page_bytes", 1)
    parsing, release = threading.Event(), threading.Event()
    rows_of = cb.rows_of

    def parse(payload: str) -> dict[str, list[dict[str, Any]]]:
        if payload == logs[2].payload and not release.is_set():
            parsing.set()
            release.wait(5)
        return rows_of(payload)

    async def present(_c: Any, table: Any, *_a: Any) -> set[str]:
        rows = [r for t, found in replayed.inserted if t == table.name for r in found]
        return {restore.content_replay.present_key(table, r) for r in rows}

    def chunks() -> list[int]:
        return [r["chunk"] for t, found in replayed.inserted if t == "segments" for r in found]

    monkeypatch.setattr(cb, "rows_of", parse)
    monkeypatch.setattr(store, "present", present)
    c: Any = object()
    run = asyncio.create_task(restore._replay(c, _entry(1), [0], AT))
    assert await asyncio.to_thread(parsing.wait, 5)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    release.set()
    # The parse ends on the thread, and nothing takes its batch.
    await asyncio.get_running_loop().run_in_executor(restore._REPLAYS, lambda: None)
    assert chunks() == [1, 2]
    await restore._replay(c, _entry(1), [0], AT)
    assert chunks() == [1, 2, 3, 4]


def test_a_splits_replay_keeps_the_postings_pairs_and_heads_of_its_buckets_documents() -> None:
    # A bucket's log from before a change of bucket count holds other buckets' documents.
    inside, outside = b"\x80" + bytes(15), b"\x10" + bytes(15)
    keyed = [{"doc_key8": int.from_bytes(k[:8], "big")} for k in (inside, outside)]
    batch = Batch(
        head_version=7,
        rows={
            "postings": keyed,
            "pair_postings": keyed,
            "heads": [{"doc_key": k} for k in (inside, outside)],
            "segments": [{"doc_key": inside}],
        },
        size=3,
    )
    kept = restore._in_buckets(batch, 4, {2, 3})
    assert kept.rows == {
        "postings": [{"doc_key8": 0x80 << 56}],
        "pair_postings": [{"doc_key8": 0x80 << 56}],
        "heads": [{"doc_key": inside}],
    }
    assert (kept.head_version, kept.size) == (7, 3)


def _posting(term: int, doc: bytes) -> dict[str, Any]:
    key8 = int.from_bytes(doc[:8], "big")
    row = {"org_id": 7, "ns_id": 9, "term": term, "level": 0, "doc_key8": key8}
    return {**row, "content_version": 5, "chunk": 0}


async def test_a_moves_replay_inserts_the_logged_postings_and_pairs_the_target_lacks(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A move's replay of what the writers logged since its copy read carries both tables a
    copy ranges by key, and inserts the rows whose key the target does not hold."""
    doc = b"d" * 16
    held, word, pair = _posting(1, doc), _posting(2, doc), _posting(3, doc)
    logged = {"postings": [held, word], "pair_postings": [pair], "segments": [_segment(doc, 0)]}
    replayed.logs = {0: [_log(0, 1, 1, AT, **logged)], 1: []}
    table = restore.content_replay.TABLES["postings"]

    async def present(_c: Any, found: Any, *_a: Any) -> set[str]:
        return {restore.content_replay.present_key(found, held)} if found is table else set()

    async def before_page() -> None:
        return None

    monkeypatch.setattr(store, "present", present)
    c: Any = object()
    out = await restore.replay_postings(c, _entry(), AT, before_page, range(2))
    assert replayed.inserted == [("postings", [word]), ("pair_postings", [pair])]
    assert out.postings == 2


async def test_each_buckets_read_is_cut_by_its_share_of_the_payload_bytes(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_restore_page_rows", 100)
    monkeypatch.setattr(settings, "content_restore_page_bytes", 2)
    out = await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    hv = cb.head_version
    # One byte a bucket: each read brings one row, the first of a read always coming back.
    assert [p[1] for p in replayed.pages if p[0] == 0] == [
        0,
        hv(1, 1),
        hv(1, 2),
        hv(1, 2),
        hv(2, 1),
    ]
    assert {(p[2], p[3]) for p in replayed.pages} == {(50, 1)}
    assert (out.batches, out.unknown) == (4, 1)


async def test_a_batch_of_unknown_outcome_is_read_against_erasures_from_a_margin_before(
    replayed: _Replay,
) -> None:
    out = await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    # Its log time is the writer's clock, an erasure's completion the service's.
    assert replayed.erasures_since == [AT + 5 * SECOND - restore.LOG_MARGIN]
    ended = replayed.inserted[-1][1][0]
    assert (ended["state"], ended["head_version"]) == ("erased", cb.head_version(3, 0))
    # The erased head counts as a row, not as a batch.
    assert out.rows == 5 and out.batches == 4


async def test_a_held_document_of_an_unknown_batch_waits_for_its_holds(
    replayed: _Replay,
) -> None:
    """Bob's erasure ran before his batch landed, on a document two active holds name: as
    its step would have, the run leaves his version and writes a wait per hold, which the
    release leg runs once no hold names the document. Fails when the run ends a held
    version, or leaves no wait for the release leg."""
    doc = b"d" * 16
    replayed.holds = ShardHolds(docs=((doc, 3), (doc, 4)))
    out = await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    table, waits = replayed.inserted[-1]
    assert table == "hold_waits"
    assert [(w["hold"], w["erasure"], w["doc_key"], w["user_id"], w["done"]) for w in waits] == [
        (3, BOBS_ERASURE, doc, "bob", 0),
        (4, BOBS_ERASURE, doc, "bob", 0),
    ]
    heads = [r for t, rows in replayed.inserted if t == "heads" for r in rows]
    assert [r["state"] for r in heads] == ["live"]
    assert out.rows == 6


async def test_a_run_whose_holds_cannot_be_read_fails_before_it_ends_an_unknown_batch(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holds of bob's namespace cannot be read: the run fails before it ends his version
    or writes a wait, and runs again. Fails when the run erases a version a hold it could
    not read may name."""

    async def unreadable(_entry: Entry) -> content_holds.Holds:
        raise content_holds.unreadable("docs")

    monkeypatch.setattr(content_holds, "read", unreadable)
    with pytest.raises(HoldsUnreadableError):
        await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    assert not [t for t, _ in replayed.inserted if t == "hold_waits"]
    heads = [r for t, rows in replayed.inserted if t == "heads" for r in rows]
    assert [r["state"] for r in heads] == ["live"]


# The ledger read itself, kept before the `replayed` fixture replaces it.
_ERASURES_SINCE = store.erasures_since


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_batch_of_unknown_outcome_ends_under_a_failed_erasure_that_ran_its_content_step(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bob's erasure ran its content step before his batch landed and then failed: resumed,
    it skips that step, so only the restore ends his version. An erasure that failed or
    completed more than the margin before the batch was logged is not read. Fails when the
    read leaves out failed erasures."""
    ledger = clickhouse_local.LocalCH(
        clickhouse_local.ddl("erasure_requests"),
        "INSERT INTO loom.erasure_requests (id, org, scope_type, scope_value, status, "
        "steps_completed, completed_at, version) VALUES "
        f"('{BOBS_ERASURE}', 'acme', 'user_id', 'bob', 'failed', "
        "['content_shards.erase_by_user'], '2026-06-01 12:00:10', 1), "
        "(generateUUIDv4(), 'acme', 'user_id', 'cy', 'failed', [], '2026-06-01 10:00:00', 1), "
        "(generateUUIDv4(), 'acme', 'user_id', 'dee', 'completed', "
        "['content_shards.erase_by_user'], '2026-06-01 10:00:00', 1)",
    )
    monkeypatch.setattr(store, "erasures_since", _ERASURES_SINCE)
    monkeypatch.setattr(ch, "get_client", lambda: ledger)
    await restore._replay(object(), _entry(), [0, 1], AT)  # type: ignore[arg-type]
    ended = replayed.inserted[-1][1][0]
    assert (ended["state"], ended["head_version"]) == ("erased", cb.head_version(3, 0))
    since = AT + 5 * SECOND - restore.LOG_MARGIN
    found = await store.erasures_since(ledger, "acme", since)  # type: ignore[arg-type]
    assert found == [(BOBS_ERASURE, "bob")]


async def test_a_replay_reads_from_the_flip_of_a_move_set_back_after_the_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[int, str, int, datetime, tuple[int, ...]]] = []
    flips: list[datetime | None] = [None]

    async def set_back_flip(
        shard: int, org: str, ns_id: int, since: datetime, placed: Sequence[int]
    ) -> datetime | None:
        asked.append((shard, org, ns_id, since, tuple(placed)))
        return flips[0]

    monkeypatch.setattr(content_moves, "set_back_flip", set_back_flip)
    run = _run()
    since = run.backup_started_at - restore.LOG_MARGIN
    spread = Entry("acme", "docs", 7, 9, (ShardRange(0, 1, 5), ShardRange(2, 3, 6)), "active", 3, 4)
    assert await restore._since(run, spread, 5) == since
    # A split still placed on its target was not set back.
    assert asked == [(5, "acme", 9, since, (5, 6))]
    # The backup holds the source copy as a flip before it left it: the logs since an hour
    # before the flip hold what the target took meanwhile.
    flipped = run.backup_started_at - 3 * restore.LOG_MARGIN
    flips[0] = flipped
    assert await restore._since(run, _entry(), 5) == flipped - restore.LOG_MARGIN
    # A flip at the backup's start moves nothing: the margin covers it.
    flips[0] = run.backup_started_at
    assert await restore._since(run, _entry(), 5) == since


@pytest.mark.parametrize("split", [False, True])
async def test_a_moves_replay_reads_the_logged_heads_shard_rows_for_a_split_alone(
    replayed: _Replay, monkeypatch: pytest.MonkeyPatch, split: bool
) -> None:
    """A split codes again the versions its logged heads moved to another group; a whole
    move copies its code rows, so its replay reads no head of the shard to find them."""
    read: list[int] = []

    async def head_rows_of(_c: Any, _org_id: int, _ns_id: int, docs: list[bytes]) -> list[Any]:
        read.append(len(docs))
        return []

    async def before_page() -> None:
        return None

    monkeypatch.setattr(shard_writes, "head_rows_of", head_rows_of)
    c: Any = object()
    out = await restore.replay_postings(c, _entry(), AT, before_page, range(2), recode=split)
    assert read == ([1] if split else [])
    assert out.recoded == set()


async def test_the_hold_rule_follows_the_epochs_and_the_recount_the_rebuilt_bitmaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The recount reads which chunks the bitmaps hold, so it comes after their rebuild. The
    hold rule's heads, which no batch log carries, go in on the replayed buckets once the
    replay and its epochs are in, before masking starts over, and count as rows. They go
    in before the queue is settled too: the settle deletes the rows of versions whose newest
    head is not `live`, the unembedded count reads live chunks and the document count live
    heads, so each must see the rule's `erased` heads."""
    order: list[str] = []
    ruled: list[tuple[Any, list[int]]] = []

    def step(name: str, value: Any = None) -> Any:
        async def run(*_a: Any, **_kw: Any) -> Any:
            order.append(name)
            return value

        return run

    leases = restore._Leases()
    monkeypatch.setattr(restore, "_since", step("since", AT))
    monkeypatch.setattr(restore, "_replay", step("replay", restore._Replayed()))
    monkeypatch.setattr(restore, "_next_epochs", step("epochs"))

    async def hold_rule(c: Any, _entry: Entry, buckets: Any) -> int:
        order.append("hold_rule")
        ruled.append((c, list(buckets)))
        return 2

    monkeypatch.setattr(restore.content_holds, "rule_after_restore", hold_rule)
    monkeypatch.setattr(restore.content_masking, "start_over", step("start_over"))
    monkeypatch.setattr(restore.mirrors, "stale_listings", step("listings"))
    monkeypatch.setattr(restore.permission_feeds, "mark_restored", step("feeds"))
    monkeypatch.setattr(restore, "spaces_whole", step("vectors"))
    monkeypatch.setattr(restore.content_recount, "recount_now", step("recount"))
    monkeypatch.setattr(restore, "settle_queue", step("queue"))
    monkeypatch.setattr(restore, "count_unembedded", step("unembedded"))
    monkeypatch.setattr(restore, "_count_documents", step("documents"))
    monkeypatch.setattr(restore.content_term_stats, "refresh_namespace", step("term_stats"))
    monkeypatch.setattr(restore.content_placement, "insert", step("placement"))

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "end_restore", step("serves"))
    report = restore.Report("r", 5)
    await restore._bring_back(
        "shard",  # type: ignore[arg-type]
        _run(),
        _entry(),
        leases,
        report,
        lost=5,
        into=5,
        slots=asyncio.Semaphore(1),
    )
    assert order.index("vectors") < order.index("recount") < order.index("serves")
    assert order.index("epochs") < order.index("unembedded") < order.index("serves")
    # The queue rows the drain has nothing to send for go before the counts are read.
    assert order.index("epochs") < order.index("queue") < order.index("unembedded")
    assert order.index("epochs") < order.index("documents") < order.index("serves")
    # The feeds take their gap with the listings, before the namespace serves again.
    assert order.index("listings") < order.index("feeds") < order.index("serves")
    assert order.index("epochs") < order.index("hold_rule") < order.index("start_over")
    assert order.index("hold_rule") < order.index("queue")
    assert order.index("hold_rule") < order.index("documents")
    assert ruled == [("shard", [0, 1])] and report.rows == 2


class _Steps:
    """A restore's namespaces brought back with every step faked, passed as the shard
    client: each replay, each recount's plan and each of its range reads is a statement,
    which `running` counts while it runs (`most`, the most at once). Statements can be held
    on an event (`holds`, by statement and namespace), and the nth of a namespace's can fail
    (`failing`, by statement, namespace and n). `log` records the statements, the recounts'
    inserts, each namespace's term statistics and when it serves, in order. A namespace has
    `ranges` term ranges, 1 by default, and each range writes one correction."""

    def __init__(self, entries: Sequence[Entry]) -> None:
        self.names = {e.ns_id: e.namespace for e in entries}
        self.ranges: dict[str, int] = {}
        self.holds: dict[tuple[str, str], asyncio.Event] = {}
        self.failing: set[tuple[str, str, int]] = set()
        self.log: list[tuple[str, str]] = []
        self.running = 0
        self.most = 0

    async def statement(self, what: str, namespace: str) -> None:
        self.running += 1
        self.most = max(self.most, self.running)
        try:
            self.log.append((what, namespace))
            nth = self.log.count((what, namespace))
            if (what, namespace) in self.holds:
                await self.holds[what, namespace].wait()
            for _ in range(3):
                await asyncio.sleep(0)
            if (what, namespace, nth) in self.failing:
                self.log.append(("failed", namespace))
                raise RuntimeError("MEMORY_LIMIT_EXCEEDED")
        finally:
            self.running -= 1

    async def plan(self, org_id: int, ns_id: int, span: int) -> postings_store.Plan:
        await self.statement("plan", self.names[ns_id])
        return postings_store.Plan(self.ranges.get(self.names[ns_id], 1) * span, {})

    async def recount(
        self, org_id: int, ns_id: int, lo: int, hi: int, heavy: Sequence[int]
    ) -> list[TermCount]:
        await self.statement("read", self.names[ns_id])
        return [TermCount(org_id, ns_id, lo + 1, 0, 1, 1)]

    async def insert_term_counts(self, rows: Sequence[TermCount], token: str) -> None:
        self.log.append(("insert", self.names[rows[0].ns_id]))

    def seen(self, what: str) -> list[str]:
        return [namespace for done, namespace in self.log if done == what]


def _at_once(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    concurrency: int,
    pool: int = 64,
    pg_pool: int = 20,
) -> tuple[_Steps, list[Entry], restore._Leases]:
    """`count` namespaces on shard 5, `n0` the smallest, each holding its writer leases,
    brought back `concurrency` statements at once within a ClickHouse pool of `pool` and a
    Postgres pool of `pg_pool`."""
    entries = [
        Entry("acme", f"n{i}", 7, 100 + i, (ShardRange(0, 1, 5),), "restoring", 3, 2)
        for i in range(count)
    ]
    steps = _Steps(entries)
    leases = restore._Leases()
    for e in entries:
        leases.held[e.org, e.namespace] = contextlib.AsyncExitStack()
    monkeypatch.setattr(settings, "knowledge_content_recount_now_concurrency", concurrency)
    monkeypatch.setattr(settings, "knowledge_content_recount_range_postings", 100)
    monkeypatch.setattr(settings, "ch_pool_maxsize", pool)
    monkeypatch.setattr(settings, "pg_pool_max_size", pg_pool)
    for name in ("plan", "recount", "insert_term_counts"):
        monkeypatch.setattr(postings_store, name, getattr(_Steps, name))

    async def sizes(_c: Any, pairs: Any) -> dict[tuple[int, int], int]:
        return {(e.org_id, e.ns_id): i for i, e in enumerate(entries)}

    async def replay(_c: Any, entry: Entry, *_a: Any) -> restore._Replayed:
        await steps.statement("replay", entry.namespace)
        return restore._Replayed()

    async def nothing(*_a: Any, **_kw: Any) -> int:
        await asyncio.sleep(0)
        return 0

    async def term_stats(_c: Any, entry: Entry, *_a: Any, **_kw: Any) -> None:
        steps.log.append(("term_stats", entry.namespace))

    async def end_restore(_w: Any, entry: Entry, *_a: Any, **_kw: Any) -> None:
        steps.log.append(("serves", entry.namespace))

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(store, "sizes", sizes)
    monkeypatch.setattr(restore, "_replay", replay)
    for name in ("_since", "_next_epochs", "spaces_whole", "settle_queue", "count_unembedded"):
        monkeypatch.setattr(restore, name, nothing)
    monkeypatch.setattr(restore, "_count_documents", nothing)
    monkeypatch.setattr(restore.content_holds, "rule_after_restore", nothing)
    monkeypatch.setattr(restore.content_masking, "start_over", nothing)
    monkeypatch.setattr(restore.mirrors, "stale_listings", nothing)
    monkeypatch.setattr(restore.permission_feeds, "mark_restored", nothing)
    monkeypatch.setattr(restore.content_term_stats, "refresh_namespace", term_stats)
    monkeypatch.setattr(restore.content_placement, "insert", nothing)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "end_restore", end_restore)
    return steps, entries, leases


def _bring_back_all(
    steps: _Steps, entries: Sequence[Entry], leases: restore._Leases
) -> asyncio.Task[None]:
    report = restore.Report("r", 5)
    c: Any = steps
    return asyncio.create_task(
        restore._bring_back_all(c, _run(), entries, leases, report, lost=5, into=5)
    )


async def _settle() -> None:
    """Let every task that can run do so until it waits on something the test holds."""
    for _ in range(300):
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("held", "concurrency", "pool", "at_once"),
    [
        ("read", 3, 64, 3),
        ("read", 8, 2, 2),
        ("replay", 3, 64, 3),
    ],
)
async def test_the_namespaces_of_a_restore_share_one_bound_of_statements(
    monkeypatch: pytest.MonkeyPatch, held: str, concurrency: int, pool: int, at_once: int
) -> None:
    """A shard of 10 namespaces of one range each runs as many statements at once as the
    setting, within a bounded pool: their recounts' range reads, or their replays."""
    steps, entries, leases = _at_once(monkeypatch, 10, concurrency, pool)
    release = asyncio.Event()
    steps.holds = {(held, e.namespace): release for e in entries}
    run = _bring_back_all(steps, entries, leases)
    await _settle()
    assert steps.running == at_once
    assert sorted(steps.seen(held)) == [e.namespace for e in entries[:at_once]]
    release.set()
    await run
    assert steps.most == at_once
    assert sorted(steps.seen("serves")) == sorted(e.namespace for e in entries)
    assert sorted(steps.seen("insert")) == sorted(steps.seen("read")) and leases.held == {}


@pytest.mark.parametrize(
    ("concurrency", "ranges", "held", "at_once"),
    [
        # 5 with n1's and n2's steps outside the slots.
        (3, 3, "replay", 3),
        # 3 with n1's plan outside them.
        (2, 2, "plan", 2),
    ],
)
async def test_a_namespaces_steps_hold_slots_another_namespaces_ranges_wait_for(
    monkeypatch: pytest.MonkeyPatch, concurrency: int, ranges: int, held: str, at_once: int
) -> None:
    """With as many namespaces as slots, n0's held range reads get only the one slot that
    the others' held replays, or n1's held plan, leave, so the run never sends more
    statements at once than the setting."""
    steps, entries, leases = _at_once(monkeypatch, concurrency, concurrency)
    steps.ranges["n0"] = ranges
    release = asyncio.Event()
    steps.holds = {("read", "n0"): release} | {(held, e.namespace): release for e in entries[1:]}
    run = _bring_back_all(steps, entries, leases)
    await _settle()
    assert steps.running == at_once and steps.seen("read") == ["n0"]
    release.set()
    await run
    assert steps.most == at_once and steps.seen("read").count("n0") == ranges
    assert sorted(steps.seen("serves")) == sorted(e.namespace for e in entries)


@pytest.mark.parametrize(("pg_pool", "under_way"), [(3, 3), (20, 8)])
async def test_a_restore_has_no_more_namespaces_under_way_than_the_postgres_pool(
    monkeypatch: pytest.MonkeyPatch, pg_pool: int, under_way: int
) -> None:
    """At 8 statements at once, 10 namespaces' held replays run as many at a time as the
    Postgres pool holds, up to the 8, since each namespace's steps hold a pooled connection
    one at a time."""
    steps, entries, leases = _at_once(monkeypatch, 10, 8, pg_pool=pg_pool)
    release = asyncio.Event()
    steps.holds = {("replay", e.namespace): release for e in entries}
    run = _bring_back_all(steps, entries, leases)
    await _settle()
    assert steps.running == under_way
    assert sorted(steps.seen("replay")) == [e.namespace for e in entries[:under_way]]
    release.set()
    await run
    assert steps.most == under_way
    assert sorted(steps.seen("serves")) == sorted(e.namespace for e in entries)


async def test_the_postgres_pool_leaves_a_namespaces_ranges_every_statement_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 8 statements at once and a Postgres pool of 3, one namespace's 8 held range reads
    still run at once: the pool bounds the namespaces, not the statements."""
    steps, entries, leases = _at_once(monkeypatch, 1, 8, pg_pool=3)
    steps.ranges["n0"] = 8
    release = asyncio.Event()
    steps.holds = {("read", "n0"): release}
    run = _bring_back_all(steps, entries, leases)
    await _settle()
    assert steps.running == 8
    release.set()
    await run
    assert steps.most == 8 and steps.seen("read").count("n0") == 8
    assert steps.seen("serves") == ["n0"]


async def test_a_namespace_serves_once_its_own_steps_end_while_others_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At 3 at a time, n1's two ranges read at once and wait, and n0 and n2 come back on the
    slot left and hand back their leases meanwhile."""
    steps, entries, leases = _at_once(monkeypatch, 3, 3)
    steps.ranges["n1"] = 2
    release = asyncio.Event()
    steps.holds[("read", "n1")] = release
    run = _bring_back_all(steps, entries, leases)
    await _settle()
    assert steps.seen("read").count("n1") == 2 and steps.running == 2
    assert sorted(steps.seen("serves")) == ["n0", "n2"] and not run.done()
    assert list(leases.held) == [("acme", "n1")]
    release.set()
    await run
    assert steps.seen("serves")[-1] == "n1" and steps.seen("insert").count("n1") == 2


async def test_a_failed_step_fails_only_its_own_namespace(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """At 3 at a time, the read of n1's 2nd range fails: no range of n1 starts after it, and
    n1 gets no term statistics and does not serve, while n0, n2 and n3, which starts only
    once a namespace has ended, come back; n1's failure is logged as it happens, and the run
    raises its error once they are back."""
    steps, entries, leases = _at_once(monkeypatch, 4, 3)
    steps.ranges = dict.fromkeys(("n0", "n1", "n2", "n3"), 3)
    steps.failing.add(("read", "n1", 2))
    with caplog.at_level(logging.WARNING, logger=restore.__name__):
        with pytest.raises(RuntimeError, match="MEMORY_LIMIT_EXCEEDED"):
            await _bring_back_all(steps, entries, leases)
    [logged] = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert logged == "content restore: 'acme/n1' failed: MEMORY_LIMIT_EXCEEDED"
    failed = steps.log.index(("failed", "n1"))
    assert ("read", "n1") not in steps.log[failed:]
    assert "n1" not in steps.seen("term_stats") + steps.seen("serves")
    assert sorted(steps.seen("serves")) == ["n0", "n2", "n3"]
    assert ("serves", "n3") in steps.log[failed:]
    for namespace in ("n0", "n2", "n3"):
        assert steps.seen("insert").count(namespace) == 3
    # Its leases go back when the run ends, the others' as each served.
    assert list(leases.held) == [("acme", "n1")]


async def test_queue_rows_the_drain_has_nothing_to_send_for_are_deleted_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [(1000 + i, bytes([i]) * 16, 5, 0, "m") for i in range(5)]
    # The second and fifth rows are still to embed; the others are settled.
    found = [(r, i not in (1, 4)) for i, r in enumerate(rows)]
    pages = [found[0:2], found[2:4], found[4:]]
    asked: list[tuple[Any, int]] = []
    settled: list[list[Any]] = []

    async def queue_page(_c: Any, org_id: int, ns_id: int, after: Any, limit: int) -> Any:
        assert (org_id, ns_id) == (7, 9)
        asked.append((after, limit))
        return pages[len(asked) - 1] if len(asked) <= len(pages) else []

    async def settle(_c: Any, org_id: int, ns_id: int, deleted: list[Any]) -> None:
        assert (org_id, ns_id) == (7, 9)
        settled.append(deleted)

    monkeypatch.setattr(store, "queue_page", queue_page)
    monkeypatch.setattr(restore.embed_queue, "settle", settle)
    monkeypatch.setattr(settings, "content_restore_queue_page_rows", 2)
    await restore.settle_queue(object(), _entry())  # type: ignore[arg-type]
    # Each read starts after the last row of the one before, whatever it found of it.
    assert asked == [(None, 2), (rows[1], 2), (rows[3], 2), (rows[4], 2)]
    assert settled == [[rows[0]], [rows[2], rows[3]], []]


async def test_each_queued_models_unembedded_count_is_moved_to_an_exact_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The batch logs' `metering` deltas are not replayed: the count is read again exactly
    # under the serving model and the one a switch moves to, and only a drift is written.
    exact = {"old": (4, 1), "new": (6, 6)}
    reads: list[tuple[str, str]] = []
    added: list[tuple[str, int, str]] = []

    async def backfill(_c: Any, org_id: int, ns_id: int, serving: str, model: str) -> Any:
        assert (org_id, ns_id) == (7, 9)
        reads.append((serving, model))
        unembedded, counted = exact[model]
        return restore.vector_store.Backfill(0, 0, unembedded, 0, 0, counted)

    async def count(
        _c: Any, _org_id: int, _ns_id: int, model: str, delta: int, *, org: str, namespace: str
    ) -> None:
        added.append((model, delta, f"{org}/{namespace}"))

    monkeypatch.setattr(restore.vector_store, "backfill", backfill)
    monkeypatch.setattr(restore.vector_store, "count_unembedded", count)
    entry = dataclasses.replace(_entry(), models=("old", "new"))
    await restore.count_unembedded(object(), entry)  # type: ignore[arg-type]
    assert reads == [("old", "old"), ("new", "new")]
    assert added == [("old", 3, "acme/docs")]


async def test_the_live_document_count_is_moved_to_an_exact_read_of_the_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The batch logs' `metering` deltas are not replayed: the count of live documents is
    # read again from the heads, and only a drift is written, under the run's own token.
    exact = [restore.content_postings.Count(5, 2), restore.content_postings.Count(5, 5)]
    inserted: list[tuple[list[dict[str, Any]], str]] = []

    async def documents(_c: Any, org_id: int, ns_id: int) -> Any:
        assert (org_id, ns_id) == (7, 9)
        return exact.pop(0)

    async def insert(_c: Any, rows: list[dict[str, Any]], token: str) -> None:
        inserted.append((rows, token))

    monkeypatch.setattr(restore.content_postings, "documents", documents)
    monkeypatch.setattr(restore.metering_store, "insert", insert)
    await restore._count_documents(object(), _run(), _entry())  # type: ignore[arg-type]
    ((row,), token) = inserted[0]
    assert (row["metric"], row["value"], row["org"], row["namespace"]) == (
        "documents",
        3,
        "acme",
        "docs",
    )
    assert row["hour"] == restore.metering_store.COUNT_HOUR
    assert token == f"metering:restore:{uuid.UUID(int=1)}:7:9:documents:3"
    # A count already right writes nothing.
    await restore._count_documents(object(), _run(), _entry())  # type: ignore[arg-type]
    assert len(inserted) == 1


# -- step 1: restoring, the leases and the state check ------------------------------------


async def test_a_namespace_whose_row_is_gone_is_left_out_of_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept, gone = _entry(), dataclasses.replace(_entry(), namespace="gone")

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[object]:
        yield object()

    async def start_restore(_w: Any, e: Entry) -> Entry | None:
        # Its org was deleted after the run read the shard's namespaces.
        return None if e.namespace == "gone" else e

    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "start_restore", start_restore)
    assert await restore._start([kept, gone], _run()) == [kept]


async def test_the_leases_of_buckets_a_change_of_count_added_are_taken_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken: list[list[int]] = []
    handed_back: list[list[int]] = []

    @contextlib.asynccontextmanager
    async def operation_leases(
        _org: str, _namespace: str, buckets: range, *, entry: Entry | None = None
    ) -> AsyncIterator[list[Any]]:
        taken.append(list(buckets))
        yield []
        handed_back.append(list(buckets))

    async def on(_shard: int, _org: str = "") -> list[Entry]:
        # The count went from 2 to 4 before the namespace was set restoring.
        return [_entry(4)]

    monkeypatch.setattr(content_writer, "operation_leases", operation_leases)
    monkeypatch.setattr(restore, "_on", on)
    leases = restore._Leases()
    await leases.take([_entry(2)])
    assert taken == [[0, 1], [2, 3]]
    await leases.close()
    assert sorted(handed_back) == [[0, 1], [2, 3]]


def test_a_namespace_a_move_or_a_drop_runs_on_is_refused_by_its_quoted_name() -> None:
    """A restore refuses a namespace in a state it cannot restore, and its text names the
    org and the namespace as one quoted name (`quoted_scope`)."""
    with pytest.raises(ShardRefused) as refused:
        restore._check_states([_entry(), _entry(state="dropping")])
    assert str(refused.value) == "namespace 'acme/docs' is dropping: retry after it"


def test_a_refused_namespace_whose_name_cannot_be_listed_is_named_by_its_ids() -> None:
    """The longest org name a cell records leaves `<org>/<namespace>` past the bound on a
    listed name. The refusal then writes the directory row's ids after `(name not shown)`,
    so it tells the namespace from the others on the shard."""
    unlisted = dataclasses.replace(_entry(state="dropping"), org="o" * ORG_MAX_BYTES)
    with pytest.raises(ShardRefused) as refused:
        restore._check_states([_entry(), unlisted])
    assert str(refused.value) == (
        "namespace (name not shown) with (org_id, ns_id) (7, 9) is dropping: retry after it"
    )


# -- a whole shard ------------------------------------------------------------------------

LOST = Shard(5, "pooled", "", "old", "shard_5", "closed", 1 << 40)


def _registry(shards: list[Shard], **clouds: str) -> content_directory._Registry:
    names = {"old", "new", "other", *clouds}
    return content_directory._Registry(
        1,
        0.0,
        {s.shard: s for s in shards},
        {w: Warehouse(w, f"{w}:9440", f"{w}:9440", (1, 1), clouds.get(w, "")) for w in names},
    )


@pytest.fixture
def warehouses(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The registry and each warehouse's databases a target check reads; the drops sent."""
    seen: dict[str, Any] = {
        "registry": _registry([LOST], old="svc-old", new="svc-new"),
        "databases": {"new": {"shard_5", "shard_6", "kept"}, "old": {"shard_5"}},
        "dropped": [],
    }

    async def registry() -> content_directory._Registry:
        return seen["registry"]

    async def get_warehouse(name: str) -> Warehouse:
        return seen["registry"].warehouses[name]

    async def get_shard(shard_id: int) -> Shard:
        return seen["registry"].shards[shard_id]

    async def warehouse_client(name: str, database: str = "default") -> str:
        return name

    async def databases(admin: str) -> set[str]:
        return set(seen["databases"].get(admin, set()))

    async def drop_database(admin: str, database: str) -> None:
        seen["dropped"].append((admin, database))

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "get_warehouse", get_warehouse)
    monkeypatch.setattr(content_directory, "get_shard", get_shard)
    monkeypatch.setattr(content_directory, "warehouse_client", warehouse_client)
    monkeypatch.setattr(store, "databases", databases)
    monkeypatch.setattr(store, "drop_database", drop_database)
    return seen


async def test_a_cloud_shards_target_is_checked_before_the_run_starts(
    warehouses: dict[str, Any],
) -> None:
    await restore._check_target(LOST, "new", "shard_5")
    with pytest.raises(ShardRefused, match="name it with --warehouse"):
        await restore._check_target(LOST, "old", "shard_5")
    with pytest.raises(ShardRefused, match="holds no database shard_9"):
        await restore._check_target(LOST, "new", "shard_9")
    live = Shard(2, "pooled", "", "new", "shard_5", "active", 1 << 40)
    warehouses["registry"] = _registry([LOST, live], old="svc-old", new="svc-new")
    with pytest.raises(ShardRefused, match="holds shards already"):
        await restore._check_target(LOST, "new", "shard_5")


async def test_a_resumed_run_restores_into_the_shard_it_registered(
    warehouses: dict[str, Any],
) -> None:
    target = Shard(9, "pooled", "", "new", "shard_5", "closed", 1 << 40)
    warehouses["registry"] = _registry([LOST, target], old="svc-old", new="svc-new")
    run = _run(target=9)
    assert await restore._target_of(run, LOST, "", "") == ("new", "shard_5")
    assert await restore._target_of(run, LOST, "new", "shard_5") == ("new", "shard_5")
    with pytest.raises(ShardRefused, match="registered shard 9 in new.shard_5"):
        await restore._target_of(run, LOST, "other", "")
    # A first attempt takes what it is given, on Cloud the lost shard's database only:
    # the restored service holds every database of the old one under its own name.
    assert await restore._target_of(None, LOST, "new", "") == ("new", "shard_5")
    assert await restore._target_of(None, LOST, "new", "shard_5") == ("new", "shard_5")
    with pytest.raises(ShardRefused, match="own database shard_5: run it again without"):
        await restore._target_of(None, LOST, "new", "shard_6")
    warehouses["registry"] = _registry([LOST])
    assert await restore._target_of(None, LOST, "", "") == ("old", "shard_5_r5")
    assert await restore._target_of(None, LOST, "", "copy") == ("old", "copy")


async def test_a_cloud_restore_drops_only_the_other_shards_it_brought(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    other = Shard(6, "pooled", "", "old", "shard_6", "active", 1 << 40)
    # A shard of the new warehouse registered in `kept`, a name the old one also uses.
    target = Shard(9, "pooled", "", "new", "shard_5", "closed", 1 << 40)
    beside = Shard(8, "pooled", "", "old", "kept", "active", 1 << 40)
    held = Shard(10, "pooled", "", "new", "kept", "active", 1 << 40)
    warehouses["registry"] = _registry(
        [LOST, other, target, beside, held], old="svc-old", new="svc-new"
    )
    fenced: list[list[Entry]] = []
    restored: list[list[Entry]] = []

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return 0

    async def no_rows(_c: Any) -> list[content_placement.Placed]:
        return []

    async def on(_shard: int, _org: str = "") -> list[Entry]:
        return [_entry(state="restoring"), _entry(state="dropping")]

    async def fence(_c: Any, entries: list[Entry]) -> None:
        fenced.append(entries)

    async def after_shard_restore(_orgs: Any, _c: Any, _shard: int, entries: list[Entry]) -> None:
        restored.append(entries)

    async def finish(run: store.Run, step: str) -> store.Run:
        return run

    async def held_pairs(_c: Any, _tables: Any) -> set[tuple[int, int]]:
        return set()

    monkeypatch.setattr(restore.content_migrate, "apply_shard", nothing)
    monkeypatch.setattr(store, "held_pairs", held_pairs)
    monkeypatch.setattr(content_directory, "writer_client", nothing)
    monkeypatch.setattr(restore, "_on", on)
    monkeypatch.setattr(content_placement, "every", no_rows)
    monkeypatch.setattr(org_lists, "after_shard_restore", after_shard_restore)
    monkeypatch.setattr(restore, "_keep_placed", nothing)
    monkeypatch.setattr(restore, "_fence", fence)
    monkeypatch.setattr(store, "finish", finish)
    report = restore.Report("r", 5)
    await restore._restore_database(_run(target=9), LOST, "new", "shard_5", report)
    assert warehouses["dropped"] == [("new", "shard_6")]
    # The namespaces it restores are fenced there, as on the lost shard, and lose their org
    # list rows on their other shards.
    assert [[e.state for e in f] for f in fenced] == [["restoring"]]
    assert [[e.state for e in r] for r in restored] == [["restoring"]]


def _replace_lost(warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Shard 5 replaced by shard 9 in a finished whole shard's restore."""
    replaced = dataclasses.replace(LOST, state=content_directory.REPLACED)
    target = Shard(9, "pooled", "", "old", "shard_5_r5", "active", 1 << 40)
    warehouses["registry"] = _registry([replaced, target], old="svc-old", new="svc-new")

    async def open_run(_shard: int, _org: str) -> store.Run | None:
        return None

    async def restores() -> store.Restores:
        return store.Restores(replaced={5: 9})

    monkeypatch.setattr(store, "open_run", open_run)
    monkeypatch.setattr(store, "restores", restores)


async def test_a_replaced_shard_is_not_restored_again(
    warehouses: dict[str, Any], lost_database: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _replace_lost(warehouses, monkeypatch)
    for given in ({"warehouse": "new"}, {"database": "copy"}, {"backup": "b1"}):
        with pytest.raises(ShardRefused, match="shard 5 was replaced by a restore already"):
            await restore.restore_shard(5, **given)
        # Its dry run answers as `--apply` would.
        with pytest.raises(ShardRefused, match="shard 5 was replaced by a restore already"):
            await restore.plan(5, **given)
    # A run with none of them does the finished run's last step again: its dry run names
    # what its database still holds, and the run drops it.
    found = await restore.plan(5)
    assert found["target"] == 9
    assert found["left_over"].endswith("`loom content restore --shard 5 --apply` drops it")
    assert warehouses["dropped"] == []
    report = await restore.restore_shard(5)
    assert (report.target, report.namespaces, report.left_over) == (9, 0, "")
    assert warehouses["dropped"] == [("old", "shard_5")]


async def test_a_claimed_move_onto_the_lost_shard_goes_on_from_the_new_one_as_it_is_replaced(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run started again once its database was restored into shard 9.
    target = Shard(9, "pooled", "", "old", "shard_5_r5", "closed", 1 << 40)
    warehouses["registry"] = _registry([LOST, target])
    sent: list[tuple[Any, ...]] = []

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[object]:
        w = type("W", (), {"conn": "conn"})()
        sent.append(("begin",))
        yield w
        sent.append(("commit",))

    async def open_run(_shard: int, _org: str) -> store.Run:
        return _run(target=9, step="restored")

    async def none_set_back(_shard: int, _org: str = "") -> int:
        return 0

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return None

    async def no_entries(*_a: Any) -> list[Entry]:
        return []

    async def no_sole_copies(*_a: Any) -> dict[int, str]:
        return {}

    async def nothing_left(_lost: Shard) -> str:
        return ""

    async def finish(run: store.Run, step: str) -> store.Run:
        return run

    async def set_shard_state(w: Any, shard: int, state: str) -> None:
        sent.append(("state", w.conn, shard, state))

    async def end_from(conn: Any, shard: int) -> None:
        sent.append(("end_from", conn, shard))

    async def retarget(conn: Any, lost: int, into: int) -> None:
        sent.append(("retarget", conn, lost, into))

    async def claimed_onto(shard: int) -> list[content_moves.Move]:
        sent.append(("claimed_onto", shard))
        return _claimed(shard)

    monkeypatch.setattr(store, "open_run", open_run)
    monkeypatch.setattr(store, "finish", finish)
    monkeypatch.setattr(restore, "set_back", none_set_back)
    monkeypatch.setattr(restore, "_sole_copies", no_sole_copies)
    monkeypatch.setattr(restore, "_on", no_entries)
    monkeypatch.setattr(restore, "_bring_back_all", nothing)
    monkeypatch.setattr(restore, "_drop_lost", nothing_left)
    monkeypatch.setattr(content_directory, "writer_client", nothing)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "set_shard_state", set_shard_state)
    monkeypatch.setattr(content_moves, "end_from", end_from)
    monkeypatch.setattr(content_moves, "retarget", retarget)
    monkeypatch.setattr(content_moves, "claimed_onto", claimed_onto)

    report = await restore.restore_shard(5)

    assert report.target == 9
    # The report names the namespaces whose moves still drop their source copies, and not
    # one whose move flipped onto the new shard after the backup started.
    assert report.moves_to_finish == ["acme/alpha", "acme/zeta"]
    # In the one transaction that replaces the lost shard: moves off it end, and a move onto
    # it whose drop was claimed points at the new shard, which holds what it copied. The
    # report reads them on the new shard after the commit, as a run started again does.
    assert sent == [
        ("begin",),
        ("state", "conn", 9, "active"),
        ("state", "conn", 5, content_directory.REPLACED),
        ("end_from", "conn", 5),
        ("retarget", "conn", 5, 9),
        ("commit",),
        ("claimed_onto", 9),
    ]


async def test_a_dry_run_names_the_claimed_moves_on_the_shard_a_committed_run_points_them_at(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    target = Shard(9, "pooled", "", "old", "shard_5_r5", "closed", 1 << 40)
    warehouses["registry"] = _registry([LOST, target])
    read: list[int] = []

    async def open_run(_shard: int, _org: str) -> store.Run:
        return _run(target=9, step="restored")

    async def none_onto(_shard: int) -> list[content_moves.Move]:
        return []

    async def claimed_onto(shard: int) -> list[content_moves.Move]:
        read.append(shard)
        return _claimed(shard)

    async def no_sole_copies(*_a: Any) -> dict[int, str]:
        return {}

    async def no_entries(*_a: Any) -> list[Entry]:
        return []

    monkeypatch.setattr(store, "open_run", open_run)
    monkeypatch.setattr(content_moves, "flipped_onto", none_onto)
    monkeypatch.setattr(content_moves, "claimed_onto", claimed_onto)
    monkeypatch.setattr(restore, "_sole_copies", no_sole_copies)
    monkeypatch.setattr(restore, "_on", no_entries)

    # Until the run's transaction sets the lost shard `replaced`, the moves point at it.
    assert (await restore.plan(5))["moves_to_finish"] == ["acme/alpha", "acme/zeta"]
    # A run stopped once that transaction committed: they point at its target, where a move
    # that flipped after the backup started is not one the run pointed.
    replaced = dataclasses.replace(LOST, state=content_directory.REPLACED)
    warehouses["registry"] = _registry([replaced, target])
    assert (await restore.plan(5))["moves_to_finish"] == ["acme/alpha", "acme/zeta"]
    assert read == [5, 9]
    # A run of one org points none of them.
    assert (await restore.plan(5, "acme"))["moves_to_finish"] == []
    assert read == [5, 9]


def _claimed(shard: int) -> list[content_moves.Move]:
    """Claimed moves onto `shard`: alpha's and zeta's flipped by the start of `_run()`'s
    backup, zeta's as it started, and beta's a second after."""
    started = _run().backup_started_at
    return [
        _move("zeta", shard, started),
        _move("beta", shard, started + SECOND),
        _move("alpha", shard, started - timedelta(hours=1)),
    ]


def _move(namespace: str = "docs", target: int = 5, flipped: datetime = AT) -> content_moves.Move:
    """A move of acme's `namespace` from shard 4 onto `target`, flipped at `flipped`."""
    return content_moves.Move(
        "acme", SOURCE, namespace, 9, (ShardRange(0, 1, 4),), target, "flipped", flipped_at=flipped
    )


@pytest.fixture
def source_read(monkeypatch: pytest.MonkeyPatch) -> list[BaseException]:
    """A set-back of `_move()` onto shard 5, whose drop is unclaimed and whose source shard
    4 no whole restore runs on, up to its read of the source, which raises what the test
    puts in the list."""
    failure: list[BaseException] = []

    async def org_entries(_org: str, _namespaces: Any) -> list[Entry]:
        return [_entry(state="active")]

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        yield "conn"

    async def nothing(*_a: Any) -> None:
        return None

    async def yes(*_a: Any) -> bool:
        return True

    async def no(*_a: Any) -> bool:
        return False

    async def writer_client(shard_id: int) -> ch.ContentShardClient:
        assert shard_id == 4
        raise failure[0]

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(content_directory, "lock_namespace", nothing)
    monkeypatch.setattr(content_moves, "unclaimed", yes)
    monkeypatch.setattr(content_directory, "restore_runs_on", no)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    return failure


@pytest.mark.parametrize("ended", [True, False], ids=["ended", "left_open"])
async def test_a_set_back_of_a_renumbered_namespace_only_ends_its_move(
    monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    """An erasure that gave the namespace a fresh id after the flip ended the move in that
    transaction: a set-back that read the move before it commits finds the fresh id and the
    move ended. One an older build's erasure left open it ends `dropped`. Either way it
    writes nothing on either copy."""
    calls: list[str] = []

    async def org_entries(_org: str, _namespaces: Any) -> list[Entry]:
        return [dataclasses.replace(_entry(state="active"), ns_id=10, generation=1)]

    async def finish(move: content_moves.Move, step: str, **_kw: Any) -> content_moves.Move:
        calls.append(f"finish:{step}")
        if ended:
            raise content_moves.MoveEnded("the move ended meanwhile")
        return move

    async def writer_client(shard_id: int) -> str:
        calls.append(f"client:{shard_id}")
        return f"shard{shard_id}"

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_moves, "finish", finish)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    assert not await restore._set_back(_move())
    assert calls == ["finish:dropped"]


async def test_a_set_back_whose_move_ended_meanwhile_still_counts_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace an earlier set-back placed back on its source, whose move an erasure
    ended after this set-back read the namespace's row: the `reverted` end finds the move
    ended and leaves it so, and the namespace counts as set back."""
    ends: list[str] = []

    async def org_entries(_org: str, _namespaces: Any) -> list[Entry]:
        # Back on the move's source, shard 4.
        return [dataclasses.replace(_entry(state="active"), shards=(ShardRange(0, 1, 4),))]

    async def finish(move: content_moves.Move, step: str, **_kw: Any) -> content_moves.Move:
        ends.append(step)
        raise content_moves.MoveEnded("the move ended meanwhile")

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_moves, "finish", finish)
    assert await restore._set_back(_move())
    assert ends == ["reverted"]


def _connect_failed(cause: BaseException) -> BackendUnavailableError:
    """`cause` as a content shard client's failed connect raises it (`connect_once`)."""
    wrapped = BackendUnavailableError("a content shard's ClickHouse service did not answer")
    wrapped.__cause__ = cause
    return wrapped


_NETWORK = "Code: 210. DB::NetOpException: lost (NETWORK_ERROR)"


@pytest.mark.parametrize(
    ("failure", "shown"),
    [
        (ConnectionError("the shard is lost"), "the shard is lost"),
        (OperationalError("Network Error: lost"), "Network Error: lost"),
        (DatabaseError(_NETWORK), _NETWORK),
        # A connect refused, and a caller queued behind a failed connect.
        (_connect_failed(ConnectionRefusedError(111, "refused")), "[Errno 111] refused"),
        (BackendUnavailableError("the shard did not answer"), "the shard did not answer"),
    ],
)
async def test_a_set_back_whose_source_does_not_answer_names_its_cause_and_whole_restore(
    source_read: list[BaseException], failure: BaseException, shown: str
) -> None:
    source_read.append(failure)
    with pytest.raises(ShardRefused) as refused:
        await restore._set_back(_move())
    assert str(refused.value) == (
        f"shard 4, the source of the move of 'acme/docs', does not answer ({shown}): run "
        "this restore again once it answers, or, if its service is lost, once a whole "
        "restore of it has started (`loom content restore --shard 4 --warehouse <another "
        "warehouse> --apply`, with --writer to register that warehouse and, on ClickHouse "
        "Cloud, --backup; docs/architecture/content-shards.md#restore)"
    )


@pytest.mark.parametrize(
    "failure",
    [
        DatabaseError("Code: 241. DB::Exception: Memory limit exceeded (MEMORY_LIMIT_EXCEEDED)"),
        DatabaseError("Code: 516. DB::Exception: loom: Authentication failed"),
        DatabaseError("Code: 60. DB::Exception: Table shard_4.placement does not exist"),
        BackendTimeoutError("a read ran past its deadline"),
        # A connect the source answered with an error of its own.
        _connect_failed(DatabaseError("Code: 516. DB::Exception: Authentication failed")),
    ],
)
async def test_a_set_back_whose_source_answers_with_an_error_fails_with_it(
    source_read: list[BaseException], failure: BaseException
) -> None:
    # A source that answers is not lost: a whole restore of it would delete its copy.
    source_read.append(failure)
    with pytest.raises(type(failure)) as raised:
        await restore._set_back(_move())
    assert raised.value is failure


async def test_a_set_back_whose_source_endpoint_is_not_host_port_fails_with_it(
    source_read: list[BaseException],
) -> None:
    # A registry row edited by hand to such an endpoint: the source was never asked, so
    # nothing shows it lost, and a whole restore of it would delete its copy.
    source = Shard(4, "pooled", "", "w1", "shard_4", "active", 1 << 40)
    with pytest.raises(BackendUnavailableError) as routed:
        content_directory.writer_route(source, Warehouse("w1", "no-port", "no-port"))
    source_read.append(routed.value)
    with pytest.raises(BackendUnavailableError) as raised:
        await restore._set_back(_move())
    assert raised.value is routed.value


def test_the_command_refuses_a_replaced_shards_flags_in_a_dry_run_too(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _replace_lost(warehouses, monkeypatch)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(content_cli, "run_connected", lambda work, **_: asyncio.run(work(None)))
    parser = argparse.ArgumentParser()
    content_cli._add_content_parser(parser.add_subparsers(dest="cmd"))
    for given in (["--warehouse", "new"], ["--database", "copy"], ["--backup", "b1"]):
        for mode in ("--dry-run", "--apply"):
            args = parser.parse_args(["content", "restore", "--shard", "5", *given, mode])
            assert args.func(args) == 1
            assert "shard 5 was replaced by a restore already" in capsys.readouterr().err
    assert warehouses["dropped"] == []


@pytest.fixture
def lost_database(warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The lost shard's database on warehouse `old`: its UUID as each warehouse's service
    reads it, its `placement` rows, and the deletes and drops sent there."""
    seen: dict[str, Any] = {
        "uuids": {("old", "shard_5"): "u-lost", ("old", "shard_5_r5"): "u-new"},
        "placed": [_placed(1, "restoring", 0)],
        "deleted": [],
        "finished": [],
    }

    async def database_uuid(admin: str, database: str) -> str | None:
        found: str | None = seen["uuids"].get((admin, database))
        return found

    async def every(c: str) -> list[content_placement.Placed]:
        assert c == "old.shard_5"
        placed: list[content_placement.Placed] = seen["placed"]
        return placed

    async def delete_pairs(c: str, tables: Any, pairs: set[tuple[int, int]], _p: Any) -> None:
        seen["deleted"].append((c, sorted(pairs)))

    async def finish_drops(
        c: str, shard: int, dropped: list[Any], *, cell_rows: bool = True
    ) -> None:
        seen["finished"].append((c, shard, [p.ns_id for p in dropped], cell_rows))

    async def warehouse_client(name: str, database: str = "default") -> str:
        return name if database == "default" else f"{name}.{database}"

    monkeypatch.setattr(store, "database_uuid", database_uuid)
    monkeypatch.setattr(store, "delete_pairs", delete_pairs)
    monkeypatch.setattr(content_placement, "every", every)
    monkeypatch.setattr(content_masking, "finish_drops", finish_drops)
    monkeypatch.setattr(content_directory, "warehouse_client", warehouse_client)
    monkeypatch.setattr(settings, "cell_number", 1)
    return seen


def _placed(cell: int, state: str, ns_id: int) -> content_placement.Placed:
    return content_placement.Placed(7, ns_id, 3, state, cell, "acme", f"ns{ns_id}")


async def test_the_lost_shards_database_is_dropped_where_its_service_answers(
    warehouses: dict[str, Any],
    lost_database: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    target = Shard(9, "pooled", "", "old", "shard_5_r5", "active", 1 << 40)
    warehouses["registry"] = _registry([LOST, target])
    assert await restore._drop_lost(LOST) == ""
    assert warehouses["dropped"] == [("old", "shard_5")]
    # A target given the lost database's name, which the loss of that database left free:
    # the lost one is gone, and the target, of another UUID, stays.
    warehouses["dropped"].clear()
    lost_database["uuids"] = {("old", "shard_5"): "u-new"}
    warehouses["registry"] = _registry([LOST, dataclasses.replace(target, database="shard_5")])
    assert await restore._drop_lost(LOST) == ""
    assert warehouses["dropped"] == []
    # The same, through another warehouse's row naming the same service: the UUIDs match.
    lost_database["uuids"][("new", "shard_5")] = "u-new"
    elsewhere = dataclasses.replace(target, warehouse="new", database="shard_5")
    warehouses["registry"] = _registry([LOST, elsewhere])
    await restore._drop_lost(LOST)
    assert warehouses["dropped"] == []
    assert lost_database["deleted"] == lost_database["finished"] == []
    # The same name on another service, as a Cloud shard's restore leaves it: another
    # database, which goes.
    lost_database["uuids"][("old", "shard_5")] = "u-lost"
    await restore._drop_lost(LOST)
    assert warehouses["dropped"] == [("old", "shard_5")]
    # A dry run names it and drops nothing.
    warehouses["dropped"].clear()
    assert "drops it" in await restore._drop_lost(LOST, remove=False)
    assert warehouses["dropped"] == []

    async def unreachable(_name: str, _database: str = "default") -> str:
        raise OSError("connection refused")

    # A service that does not answer: the run ends, and its report and log send the operator
    # to `loom doctor`, never to a drop of a database another cell may serve from.
    monkeypatch.setattr(content_directory, "warehouse_client", unreachable)
    with caplog.at_level(logging.WARNING, logger=restore.__name__):
        left = await restore._drop_lost(LOST)
    assert "database shard_5 of replaced content shard 5 on warehouse old not read" in left
    assert "`loom doctor` names what is left once its service answers" in left
    assert left in caplog.text and "DROP" not in caplog.text


async def test_a_database_a_later_shard_took_the_freed_name_of_is_that_shards(
    warehouses: dict[str, Any], lost_database: dict[str, Any]
) -> None:
    # Shard 5 was restored into shard 9 and its database dropped; then shard 9 was lost and
    # restored into shard 12 under the name the first drop left free.
    replaced = dataclasses.replace(LOST, state=content_directory.REPLACED)
    nine = Shard(9, "pooled", "", "old", "shard_5_r5", content_directory.REPLACED, 1 << 40)
    twelve = Shard(12, "pooled", "", "old", "shard_5", "active", 1 << 40)
    lost_database["uuids"] = {("old", "shard_5"): "u-12"}
    lost_database["placed"] = [_placed(1, "active", 1)]
    warehouses["registry"] = _registry([replaced, nine, twelve])
    # Shard 12's live database is no leftover of shard 5, through any warehouse row.
    assert await restore.leftover(replaced) is None
    assert await restore._drop_lost(replaced) == ""
    alias = dataclasses.replace(twelve, warehouse="new")
    lost_database["uuids"][("new", "shard_5")] = "u-12"
    warehouses["registry"] = _registry([replaced, nine, alias])
    assert await restore.leftover(replaced) is None
    assert warehouses["dropped"] == [] and lost_database["deleted"] == []
    # Once shard 12 is replaced too, its database is no shard's: it goes.
    gone = dataclasses.replace(twelve, state=content_directory.REPLACED)
    warehouses["registry"] = _registry([replaced, nine, gone])
    left = await restore.leftover(replaced)
    assert left is not None and not left.shared


async def test_a_lost_database_whose_placement_does_not_read_is_reported_and_kept(
    warehouses: dict[str, Any],
    lost_database: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warehouses["registry"] = _registry([LOST])

    async def damaged(_c: str) -> list[content_placement.Placed]:
        raise RuntimeError("Table shard_5.placement does not exist")

    monkeypatch.setattr(content_placement, "every", damaged)
    left = await restore.leftover(LOST)
    assert left is not None and left.unread == "Table shard_5.placement does not exist"
    # Whether another cell serves from it is not known: the run keeps it, and the report and
    # the doctor name the drop to run once no other cell does.
    text = await restore._drop_lost(LOST)
    assert text == left.describe()
    assert "whose placement table was not read (Table shard_5.placement does not exist)" in text
    assert "once no other cell's namespaces serve from it, run DROP DATABASE IF EXISTS" in text
    assert warehouses["dropped"] == [] and lost_database["deleted"] == []


async def test_the_restored_copy_keeps_only_the_namespaces_the_run_restores(
    warehouses: dict[str, Any], lost_database: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A Cloud restore into shard 9, the restored service's copy of the lost database.
    target = Shard(9, "pooled", "", "new", "shard_5", "closed", 1 << 40)
    warehouses["registry"] = _registry([LOST, target], old="svc-old", new="svc-new")
    entry = _entry()
    placed = [
        content_placement.Placed(7, 9, 3, "active", 1, "acme", "docs"),
        _placed(1, "active", 1),
        _placed(1, "active", 2),
        _placed(1, "dropped", 4),
        # Another cell's namespace, which that cell's directory places on the lost shard.
        _placed(2, "active", 3),
        # An erased namespace's old id of another org of this cell, another org's row an
        # earlier run turned `dropped`, and another cell's org.
        content_placement.Placed(8, 5, 3, "dropping", 1, "beta", "old"),
        content_placement.Placed(9, 6, 3, "dropped", 1, "", ""),
        content_placement.Placed(11, 7, 3, "active", 2, "gamma", "theirs"),
    ]
    named: list[set[int]] = []
    sets: list[dict[int, str]] = []

    async def after_shard_restore(
        orgs: dict[int, str], c: str, shard: int, restored: list[Entry]
    ) -> None:
        # Before any row of the copy changes, while each names its org; their org list
        # rows go from the copy, standing in for the lost shard, and the namespaces it
        # restores lose theirs on their other shards.
        assert lost_database["deleted"] == [] and lost_database["finished"] == []
        assert (c, shard, restored) == ("new.shard_5", 5, [entry])
        sets.append(orgs)

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[None]:
        yield None

    async def named_ns_ids(_conn: Any, ns_ids: set[int]) -> set[int]:
        named.append(ns_ids)
        return {2}

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    async def writer_client(shard: int) -> str:
        assert shard == 9
        return "new.shard_5"

    async def every(c: str) -> list[content_placement.Placed]:
        assert c == "new.shard_5"
        return placed

    async def on(_shard: int, _org: str = "") -> list[Entry]:
        return [entry]

    async def finish(run: store.Run, step: str) -> store.Run:
        return run

    async def held_pairs(c: str, tables: Any) -> set[tuple[int, int]]:
        assert (c, tables) == ("new.shard_5", content_masking.DROPPED_TABLES)
        # The namespace the run restores, an id `_keep_placed` deletes by its `placement`
        # row, and two of which the copy has no row: a move copied them before its flip,
        # and its row is gone with its org.
        return {(7, 9), (8, 5), (7, 20), (12, 30)}

    monkeypatch.setattr(store, "held_pairs", held_pairs)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(content_directory, "named_ns_ids", named_ns_ids)
    monkeypatch.setattr(org_lists, "after_shard_restore", after_shard_restore)
    monkeypatch.setattr(restore.content_migrate, "apply_shard", nothing)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_placement, "every", every)
    monkeypatch.setattr(restore, "_on", on)
    monkeypatch.setattr(restore, "_fence", nothing)
    monkeypatch.setattr(store, "finish", finish)
    report = restore.Report("r", 5)
    await restore._restore_database(_run(target=9), LOST, "new", "shard_5", report)
    # The copy is the target's own database: the run keeps it.
    assert warehouses["dropped"] == []
    assert report.dropped == 7
    # The org lists' sets of this cell's orgs with rows in the backup go; another cell's
    # org's set is that cell's.
    assert sets == [{7: "acme", 8: "beta"}]
    assert lost_database["deleted"] == [
        ("new.shard_5", [(7, 1), (7, 2), (7, 3), (7, 4), (8, 5), (9, 6), (11, 7)]),
        ("new.shard_5", [(7, 20), (12, 30)]),
    ]
    assert named == [{1, 2, 5}]
    # An id no directory row names loses this cell's rows of it; one placed elsewhere in
    # this cell, and another cell's, keep theirs.
    assert lost_database["finished"] == [
        ("new.shard_5", 5, [1, 5], True),
        ("new.shard_5", 5, [2, 3, 7], False),
    ]


async def test_a_lost_database_another_cell_serves_from_loses_only_this_cells_rows(
    warehouses: dict[str, Any],
    lost_database: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    target = Shard(9, "pooled", "", "old", "shard_5_r5", "active", 1 << 40)
    warehouses["registry"] = _registry([LOST, target])
    lost_database["placed"] = [
        _placed(1, "restoring", 1),
        _placed(1, "dropped", 2),
        _placed(2, "active", 3),
        _placed(1, "active", 4),
    ]
    left = await restore.leftover(LOST)
    assert left is not None and left.shared
    assert left.describe().endswith(
        "with this cell's (org_id, ns_id) (7, 1), (7, 4) beside another cell's namespaces: "
        "`loom content restore --shard 5 --apply` deletes their rows there"
    )
    with caplog.at_level(logging.WARNING, logger=restore.__name__):
        assert await restore._drop_lost(LOST) == ""
    assert warehouses["dropped"] == []
    assert lost_database["deleted"] == [("old.shard_5", [(7, 1), (7, 4)])]
    # Their namespaces serve on the target: their batch logs, statistics and leases stay.
    assert lost_database["finished"] == [("old.shard_5", 5, [1, 4], False)]
    assert "kept: another cell's namespaces serve from it" in caplog.text
    # Once this cell's rows there are `dropped`, nothing of it is left.
    lost_database["placed"] = [_placed(1, "dropped", 1), _placed(2, "dropping", 3)]
    assert await restore.leftover(LOST) is None
    # Another cell's `dropped` rows hold nothing back: the database goes.
    lost_database["placed"] = [_placed(1, "restoring", 1), _placed(2, "dropped", 3)]
    left = await restore.leftover(LOST)
    assert left is not None and not left.shared
    assert left.describe() == (
        "warehouse old still holds database shard_5 of replaced content shard 5: "
        "`loom content restore --shard 5 --apply` drops it"
    )
    # A database the service no longer holds leaves nothing.
    lost_database["uuids"] = {}
    assert await restore.leftover(LOST) is None


async def test_a_restored_copy_loses_the_rows_of_the_buckets_other_shards_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backup taken before a split's drop holds the moved buckets' rows: the restore
    deletes them, as the drop does, from each namespace spread over shards. A namespace
    whose every bucket the shard holds keeps its rows."""
    spread = dataclasses.replace(
        _entry(4), ns_id=10, shards=(ShardRange(0, 1, 5), ShardRange(2, 2, 6), ShardRange(3, 3, 7))
    )
    tables = [object()]
    dropped: list[tuple[str, str, int, int, Any]] = []
    read: list[str] = []

    async def read_tables(c: str, _source: str, names: Any) -> list[object]:
        assert names == content_masking.DROPPED_TABLES
        read.append(c)
        return tables

    async def now(c: str) -> datetime:
        read.append(f"clock {c}")
        return AT

    async def drop_blobs(c: str, org_id: int, ns_id: int, buckets: Any, before: Any) -> None:
        assert before == AT
        dropped.append(("originals", c, org_id, ns_id, (buckets.lo, buckets.hi)))

    async def drop_buckets(
        c: str, found: Any, org_id: int, ns_id: int, buckets: Any, patched: Any
    ) -> None:
        assert found is tables and patched == content_masking.PATCHED_TABLES
        dropped.append(("rows", c, org_id, ns_id, (buckets.lo, buckets.hi)))

    monkeypatch.setattr(restore.content_moves, "now", now)
    monkeypatch.setattr(restore.content_moves, "tables", read_tables)
    monkeypatch.setattr(restore.content_moves, "drop_blobs", drop_blobs)
    monkeypatch.setattr(restore.content_moves, "drop_buckets", drop_buckets)
    await restore._drop_unowned("shard_5", 5, [_entry(), spread])  # type: ignore[arg-type]
    # The copy's clock, read once under the leases, bounds each range's originals.
    assert read == ["clock shard_5", "shard_5"]
    quarter = 1 << 62
    third, fourth = (2 * quarter, 3 * quarter - 1), (3 * quarter, (1 << 64) - 1)
    # Each range's originals go while the heads that name them are there to read.
    assert dropped == [
        ("originals", "shard_5", 7, 10, third),
        ("rows", "shard_5", 7, 10, third),
        ("originals", "shard_5", 7, 10, fourth),
        ("rows", "shard_5", 7, 10, fourth),
    ]
    # Nothing spread: no table is read.
    read.clear()
    await restore._drop_unowned("shard_5", 5, [_entry()])  # type: ignore[arg-type]
    assert read == []


@pytest.mark.parametrize("flipped", [True, False])
async def test_a_split_is_set_back_only_while_its_drop_is_unclaimed(
    monkeypatch: pytest.MonkeyPatch, flipped: bool
) -> None:
    """The source copy of a split serves its kept buckets `active`, which is set back as a
    `draining` one is. Once a run claimed the drop its copy may lack the moved buckets'
    rows: the target's restore from the backup the claim waited for brings them back, and
    the namespace is not set back."""
    spread = dataclasses.replace(
        _entry(state="active"), shards=(ShardRange(0, 0, 5), ShardRange(1, 1, 6))
    )
    move = content_moves.Move(
        "acme", uuid.UUID(int=3), "docs", 9, (ShardRange(1, 1, 5),), 6, "flipped", flipped_at=AT
    )
    calls: list[str] = []

    async def org_entries(_org: str, _names: Any) -> list[Entry]:
        return [spread]

    async def writer_client(shard: int) -> str:
        return f"shard{shard}"

    async def rows(c: str, _org_id: int, _ns_ids: Any) -> dict[int, Any]:
        assert c == "shard5"
        return {9: content_placement.Placed(7, 9, 3, "active", 0, "acme", "docs")}

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        yield "conn"

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[Any]:
        yield content_directory.Writing("conn")

    async def lock_namespace(conn: Any, org: str, namespace: str) -> None:
        assert (conn, org, namespace) == ("conn", "acme", "docs")
        calls.append("locked")

    async def unclaimed(conn: Any, found: content_moves.Move) -> bool:
        assert (conn, found) == ("conn", move)
        calls.append("read")
        return flipped

    async def restore_runs_on(conn: Any, shard_id: int, org: str) -> bool:
        assert (conn, shard_id, org) == ("conn", 5, "")
        calls.append("no whole restore")
        return False

    async def check_set_back(conn: Any, shard_id: int) -> None:
        assert (conn, shard_id) == ("conn", 5)
        calls.append("source open")

    async def start_restore(_w: Any, _e: Entry) -> Entry | None:
        calls.append("restoring")
        return None

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_placement, "rows", rows)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(content_directory, "lock_namespace", lock_namespace)
    monkeypatch.setattr(content_moves, "unclaimed", unclaimed)
    monkeypatch.setattr(content_directory, "restore_runs_on", restore_runs_on)
    monkeypatch.setattr(content_directory, "check_set_back", check_set_back)
    monkeypatch.setattr(content_directory, "start_restore", start_restore)
    assert not await restore._set_back(move)
    assert calls == (
        ["locked", "read", "no whole restore", "locked", "read", "source open", "restoring"]
        if flipped
        else ["locked", "read"]
    )


# -- one org ------------------------------------------------------------------------------


def test_each_per_org_run_has_a_scratch_database_of_its_own() -> None:
    a, b = _run(), store.Run("acme", uuid.UUID(int=2), 5, "fenced", AT, "b1", AT)
    names = {restore._scratch_name(LOST, a), restore._scratch_name(LOST, b)}
    assert len(names) == 2
    assert all(n.startswith("shard_5_restore_") and n != "shard_5_restore" for n in names)


def test_a_per_org_run_keeps_the_orgs_epochs_and_usage_rows() -> None:
    # Its `metering` rows count the usage since the backup too, which the backup's would
    # lose; the running counts among them are moved to exact reads after the replay. Its
    # org list rows are not copied back: the restore deletes them once its sets go.
    assert set(restore._COPIED) == set(content_masking.DROPPED_TABLES) - {
        "writer_epochs",
        "metering",
        "vector_codes_org",
    }


async def test_a_per_org_run_hands_the_org_lists_every_namespace_it_restores(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run resumed once fenced copies back each namespace but the sole copy, and hands
    `after_shard_restore` the shard and every namespace it restores, the sole copy
    included."""
    warehouses["registry"] = _registry([LOST])
    run = store.Run("acme", uuid.UUID(int=2), 5, "fenced", AT, "b1", AT - timedelta(hours=2))
    docs = _entry()
    split = Entry(
        "acme", "split", 7, 10, (ShardRange(0, 0, 5), ShardRange(1, 1, 6)), "restoring", 3, 2
    )
    sole = Entry("acme", "moved", 7, 11, (ShardRange(0, 1, 5),), "restoring", 3, 2)
    copied: list[list[Entry]] = []
    dropped: list[tuple[dict[int, str], str, int, list[Entry]]] = []

    async def open_run(_shard: int, _org: str) -> store.Run:
        return run

    async def on(_shard: int, _org: str = "") -> list[Entry]:
        return [docs, split, sole]

    async def sole_copies(_shard: int, _org: str, _started: datetime) -> dict[int, str]:
        return {sole.ns_id: "acme/moved"}

    async def writer_client(shard: int) -> str:
        return f"shard_{shard}"

    async def copy_back(_c: str, _shard: Shard, _run: store.Run, entries: list[Entry]) -> None:
        copied.append(entries)

    async def after_shard_restore(
        orgs: dict[int, str], c: str, shard: int, restored: list[Entry]
    ) -> None:
        dropped.append((orgs, c, shard, restored))

    async def nothing(*_a: Any, **_kw: Any) -> Any:
        return 0

    async def finish(run: store.Run, step: str) -> store.Run:
        return dataclasses.replace(run, step=step)

    monkeypatch.setattr(store, "open_run", open_run)
    monkeypatch.setattr(store, "finish", finish)
    monkeypatch.setattr(restore, "_on", on)
    monkeypatch.setattr(restore, "set_back", nothing)
    monkeypatch.setattr(restore, "_sole_copies", sole_copies)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(restore._Leases, "take", nothing)
    monkeypatch.setattr(restore, "_copy_back", copy_back)
    monkeypatch.setattr(restore, "_drop_unowned", nothing)
    monkeypatch.setattr(org_lists, "after_shard_restore", after_shard_restore)
    monkeypatch.setattr(restore, "_bring_back_all", nothing)
    report = await restore.restore_org(5, "acme")
    assert report.sole_copies == ["acme/moved"]
    assert copied == [[docs, split]]
    assert dropped == [({7: "acme"}, "shard_5", 5, [docs, split, sole])]


async def test_an_org_with_no_namespace_on_the_shard_is_refused_by_its_quoted_name(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A per-org run on a shard that holds none of the org's namespaces is refused before
    it starts, and the text names the org as a quoted name (`quoted_name`)."""
    warehouses["registry"] = _registry([LOST])

    async def open_run(_shard: int, _org: str) -> store.Run | None:
        return None

    async def on(_shard: int, _org: str = "") -> list[Entry]:
        return []

    monkeypatch.setattr(store, "open_run", open_run)
    monkeypatch.setattr(restore, "_on", on)
    with pytest.raises(ShardRefused) as refused:
        await restore.restore_org(5, "acme")
    assert str(refused.value) == "org 'acme' has no namespace on shard 5"


# -- the backup a run restores ------------------------------------------------------------


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> dict[int, datetime]:
    """When each shard's last restore ended, as the backups read it."""
    found: dict[int, datetime] = {}

    async def restores() -> store.Restores:
        return store.Restores(ended=found)

    monkeypatch.setattr(store, "restores", restores)
    return found


async def test_a_backup_taken_before_the_shards_last_restore_ended_is_refused(
    ended: dict[int, datetime], warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    dest = content_backups.destination("https://bkt.s3.eu-west-1.amazonaws.com/loom")
    early = AT - timedelta(hours=3)
    late = AT + timedelta(hours=1)
    listing = [
        Backup(content_backups.backup_name(early, full=True), early, True, True),
        Backup(content_backups.backup_name(late, full=False), late, False, True),
    ]

    async def listed(_dest: Any, _path: str) -> list[Backup]:
        return listing

    monkeypatch.setattr(backup_store, "listed", listed)
    monkeypatch.setattr(settings, "content_backup_destination", dest.url)
    shard = Shard(5, "pooled", "", "other", "shard_5", "active", 1 << 40)
    ended[5] = AT
    assert await restore._backup_of(shard, "") == (listing[1].name, late)
    with pytest.raises(ShardRefused, match="started before shard 5's last restore ended"):
        await restore._backup_of(shard, listing[0].name)
    ended[5] = late + SECOND
    with pytest.raises(ShardRefused, match="restore from a backup taken since"):
        await restore._backup_of(shard, "")

    async def backup(_service: str, backup_id: str) -> clickhouse_cloud.Backup:
        return clickhouse_cloud.Backup(backup_id, "done", AT)

    monkeypatch.setattr(clickhouse_cloud, "backup", backup)
    ended[5] = AT + SECOND
    with pytest.raises(ShardRefused, match="backup bk-1 started before"):
        await restore._backup_of(LOST, "bk-1")
    ended[5] = AT
    assert await restore._backup_of(LOST, "bk-1") == ("bk-1", AT)


async def test_a_backup_taken_before_the_cutover_copy_ended_is_refused(
    ended: dict[int, datetime],
    warehouses: dict[str, Any],
    cutover: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a restore takes a backup that started before the content tier's cutover
    copy ended: the copied rows went through no batch, so neither the backup nor the
    replay holds them, and the restored namespaces would serve without them."""
    dest = content_backups.destination("https://bkt.s3.eu-west-1.amazonaws.com/loom")
    early = AT - timedelta(hours=3)
    listing = [Backup(content_backups.backup_name(early, full=True), early, True, True)]

    async def listed(_dest: Any, _path: str) -> list[Backup]:
        return listing

    monkeypatch.setattr(backup_store, "listed", listed)
    monkeypatch.setattr(settings, "content_backup_destination", dest.url)
    shard = Shard(5, "pooled", "", "other", "shard_5", "active", 1 << 40)
    cutover["copied"] = (early + SECOND).isoformat()
    with pytest.raises(ShardRefused) as refused:
        await restore._backup_of(shard, "")
    assert str(refused.value).startswith(
        f"backup {listing[0].name} started before the content cutover's copy ended "
        f"({cutover['copied']}), so it lacks the rows the copy wrote: "
    )
    cutover["copied"] = early.isoformat()
    assert await restore._backup_of(shard, "") == (listing[0].name, early)

    async def backup(_service: str, backup_id: str) -> clickhouse_cloud.Backup:
        return clickhouse_cloud.Backup(backup_id, "done", AT)

    monkeypatch.setattr(clickhouse_cloud, "backup", backup)
    cutover["copied"] = (AT + SECOND).isoformat()
    with pytest.raises(ShardRefused, match="backup bk-1 started before the content cutover"):
        await restore._backup_of(LOST, "bk-1")
    cutover["copied"] = AT.isoformat()
    assert await restore._backup_of(LOST, "bk-1") == ("bk-1", AT)


async def test_a_run_started_again_refuses_another_source_than_its_own(
    warehouses: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a run started again takes no notice of the source it is given: it would
    restore its own backup and replay from that backup's start while the operator named
    another, or restore a rebuild's copy from main's tables as a backup no destination
    holds. The dry run refuses as the run does."""
    warehouses["registry"] = _registry([Shard(5, "pooled", "", "other", "shard_5", "closed", 1)])
    opened = {"run": _run(step="fenced")}

    async def open_run(_shard: int, _org: str) -> store.Run:
        return opened["run"]

    async def copy(_target: int, _entries: Sequence[Entry]) -> None:
        raise AssertionError("copied")

    monkeypatch.setattr(store, "open_run", open_run)
    base = restore.Base(AT, copy)
    other = f"shard 5's open restore run {uuid.UUID(int=1)} restores backup b1, not b2: "
    for call in (
        lambda: restore.restore_shard(5, backup="b2"),
        lambda: restore.restore_org(5, "acme", backup="b2"),
        lambda: restore.plan(5, backup="b2"),
    ):
        with pytest.raises(ShardRefused, match=re.escape(other)):
            await call()
    with pytest.raises(ShardRefused, match="restores backup b1: run the restore again$"):
        await restore.restore_shard(5, base=base)
    restore._check_resumed(opened["run"], "b1")
    restore._check_resumed(opened["run"], "")

    opened["run"] = dataclasses.replace(opened["run"], backup=restore.BASE_NAME)
    rebuilt = "copies the shard from main's tables: run it again with `content_cutover_run"
    for call in (
        lambda: restore.restore_shard(5),
        lambda: restore.restore_shard(5, backup="b2"),
        lambda: restore.plan(5),
    ):
        with pytest.raises(ShardRefused, match=re.escape(rebuilt)):
            await call()
    restore._check_resumed(opened["run"], "", base)


async def test_the_runs_mark_the_shards_backups_skip_and_when_each_was_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        # An unfinished whole shard's run on 1 into 7, and a per-org one on 4.
        {"org": "", "shard": 1, "target": 7, "step": "restored", "ended_at": None},
        {"org": "acme", "shard": 4, "target": 0, "step": "fenced", "ended_at": None},
        # A finished whole shard's run replaced 2 with 8.
        {"org": "", "shard": 2, "target": 8, "step": "done", "ended_at": AT},
        # Two finished per-org runs on 3.
        {"org": "acme", "shard": 3, "target": 0, "step": "done", "ended_at": AT},
        {"org": "beta", "shard": 3, "target": 0, "step": "done", "ended_at": AT + SECOND},
    ]

    async def fetch(sql: str, *_args: Any) -> list[dict[str, Any]]:
        assert "loom.content_restores" in sql
        return rows

    monkeypatch.setattr(pg, "fetch", fetch)
    found = await store.restores()
    # Shard 2 is `replaced` in the registry, which leaves it out of every pass.
    assert found.skipped == {1, 7, 4}
    assert found.ended == {8: AT, 3: AT + SECOND}


@pytest.mark.parametrize("own_first", [True, False])
async def test_a_shard_both_cells_restored_is_replaced_by_this_cells_own_run(
    monkeypatch: pytest.MonkeyPatch, own_first: bool
) -> None:
    """Pooled shard 2, which cells 1 and 2 hold, was restored at each: cell 2's run into a
    shard it drew, and cell 1's run into its own one, which came to cell 2 with an org's
    move. Cell 2's backups of 2 wait on the shard its own run restored them into, in
    whichever order the runs are read; each target keeps its run's end."""
    own, theirs = (2 << content_directory.ID_BITS) | 8, (1 << content_directory.ID_BITS) | 9
    runs = [
        {"org": "", "shard": 2, "target": own, "step": "done", "ended_at": AT},
        {"org": "", "shard": 2, "target": theirs, "step": "done", "ended_at": AT + SECOND},
    ]

    async def fetch(_sql: str, *_args: Any) -> list[dict[str, Any]]:
        return runs if own_first else runs[::-1]

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(settings, "cell_number", 2)
    found = await store.restores()
    assert found.replaced == {2: own}
    assert found.ended == {own: AT, theirs: AT + SECOND}


# -- a restore's status and the postings' presence read -------------------------------------


class _Admin:
    def __init__(self, answers: list[dict[str, Any] | None]) -> None:
        self.answers = answers
        self.sent: list[tuple[str, Any]] = []

    async def execute(self, sql: str, *, settings: Any) -> None:
        self.sent.append((sql, settings))

    async def query_one(self, _sql: str, _params: Any) -> dict[str, Any] | None:
        return self.answers.pop(0)


async def test_a_restore_waits_while_it_runs_and_returns_once_restored() -> None:
    admin = _Admin([{"status": "RESTORING", "error": ""}, {"status": "RESTORED", "error": ""}])
    await store.restore_database(admin, "shard_5", "shard_5_r5", "S3('x')", 0.0)  # type: ignore[arg-type]
    [(sql, sent)] = admin.sent
    assert admin.answers == [] and "RESTORE DATABASE" in sql
    # ClickHouse would count the client's read deadline over the whole restore.
    assert sent == {"max_execution_time": 0}


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (None, "no longer in system.backups"),
        ({"status": "RESTORE_FAILED", "error": "disk full"}, "failed: disk full"),
    ],
)
async def test_a_restore_whose_row_is_gone_or_failed_raises(
    answer: dict[str, Any] | None, text: str
) -> None:
    admin = _Admin([{"status": "RESTORING", "error": ""}, answer])
    with pytest.raises(RuntimeError, match=text):
        await store.restore_database(admin, "shard_5", "shard_5_r5", "S3('x')", 0.0)  # type: ignore[arg-type]


async def test_a_presence_read_sends_the_leads_as_given_and_keys_rows_as_present_key() -> None:
    """The leads come sorted (`content_replay.leads`) and go as they are, and each key the
    read returns is the one `present_key` makes of its row. Fails when the read sorts the
    leads again on the loop or keys a row apart from the replay's rows."""
    table = restore.content_replay.TABLES["heads"]
    row = _head(b"d" * 16, cb.head_version(1, 1))
    sent: list[Any] = []

    def text(value: Any) -> str:
        # `hex(toString(column))`, as ClickHouse answers it.
        raw = value if isinstance(value, bytes) else str(value).encode()
        return raw.hex().upper()

    class Shard:
        async def query_all(self, _sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
            sent.append(params["leads"])
            columns = [*table.key, "head_version"]
            return [{f"k{i}": text(row[c]) for i, c in enumerate(columns)}]

    leads = [b"z" * 16, b"d" * 16]
    found = await store.present(Shard(), table, 7, 9, leads)  # type: ignore[arg-type]
    assert sent == [leads]
    assert found == {restore.content_replay.present_key(table, row)}


def test_the_postings_presence_read_filters_by_a_prefix_of_their_key() -> None:
    sql = store.present_sql(restore.content_replay.TABLES["postings"])
    assert "AND (term, level, doc_key8) IN {leads:Array(Tuple(UInt64, UInt16, UInt64))}" in sql
    assert "content_version IN" not in sql


async def test_a_delete_of_many_namespaces_binds_its_pairs_a_field_at_a_time() -> None:
    """Fails when the delete binds every (org_id, ns_id) pair in one parameter: ClickHouse
    refuses a field past `http_max_field_value_size` (128 KiB), about 3,600 pairs of a cell's
    ids, so the rows of an org with more namespaces on one shard could never be deleted."""
    sent: list[tuple[str, list[tuple[int, int]]]] = []

    class Shard:
        async def execute(self, sql: str, params: dict[str, Any]) -> None:
            sent.append((sql, params["pairs"]))

    cell = 1 << 48
    pairs = {(cell + 1, cell + n) for n in range(5_000)}
    await store.delete_pairs(Shard(), ("document_anchors", "heads"), pairs, {"heads"})  # type: ignore[arg-type]
    for table in ("document_anchors", "heads"):
        parts = [part for sql, part in sent if f"DELETE FROM {table} " in sql]
        assert len(parts) > 1, table
        assert [p for part in parts for p in part] == sorted(pairs)
        assert max(len(format_bind_value(part).encode()) for part in parts) < 128 * 1024
