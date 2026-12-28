"""A content namespace's writer (server/knowledge/app/content_writer.py) without stores: the
head version, step 1's and step 2's refusals, the batch's order and rows, the lease's
waits, renewal and re-check, unanswered sends, the batch log's insert and service check,
the placement guard, the forwarding codec and the writer listener's secret.
tests/integration/test_content_writers_pg.py runs the writer on Postgres and ClickHouse."""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server import boot
from server.core import ch, content_placement, leases, pg, rmt_carry
from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange
from server.core.errors import BackendUnavailableError, ErasureRunningError
from server.knowledge.app import content_writer as cw
from server.knowledge.app import writer_listener
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_postings as cp
from server.knowledge.domain.access_groups import namespace_group
from server.knowledge.domain.content_batch import Entry, Op, Read, Refusal, StoredHead
from server.knowledge.domain.content_seal import DIRECT, SourceKey, doc_address
from server.knowledge.domain.legal_holds import (
    MAX_ACTIVE_HOLDS,
    HeldSet,
    held_set_in,
    hold_from_row,
)
from server.knowledge.domain.segments import Segment
from server.knowledge.store import batch_logs, shard_writes, source_keys
from server.settings import settings
from tests.unit.claims_fake import FakeLeaseRows

NS_ID = 11
DIRECTORY = Directory(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=NS_ID,
    shards=(ShardRange(0, 0, 1),),
    state="active",
    generation=3,
    writer_buckets=1,
)
URI = "doc://a"
KEY = doc_address(URI)
GROUP = namespace_group(NS_ID, DIRECT)


def _segment(text: str = "quarterly numbers went up") -> Segment:
    return Segment(chunk=0, chunk_count=1, window_start=0, window_end=len(text), text=text)


def _write(uri: str = URI, *, over: Read | None = None, **extra: Any) -> Entry:
    return Entry(
        source_uri=uri,
        op=Op.WRITE,
        over=over,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
        revision=extra.pop("revision", 1),
        content_sha256=extra.pop("content_sha256", "h1"),
        **extra,
    )


def _head(version: int, at: int, state: str = "live", *, uri: str = URI, **row: Any) -> StoredHead:
    values: dict[str, Any] = {
        "doc_key": doc_address(uri),
        "content_version": version,
        "head_version": at,
        "state": state,
        "org": "acme",
        "namespace": "team",
        "writer_bucket": 0,
        "source_uri": uri,
        "source_id": DIRECT,
        "access_group": GROUP.id,
        "revision": row.pop("revision", 1),
        "content_sha256": row.pop("content_sha256", "h1"),
        "erased_hashes": row.pop("erased_hashes", []),
        "tags": row.pop("tags", []),
        "wrapped_key": b"",
        "key_no": 1,
        "enc": "",
        **row,
    }
    return cb.stored_head(values)


# -- the head version ---------------------------------------------------------------------


def test_a_head_version_is_the_epoch_above_the_batch_and_orders_by_both() -> None:
    v = cb.head_version(3, 9)
    assert (cb.epoch_of(v), cb.batch_of(v)) == (3, 9)
    assert cb.head_version(3, cb.LAST_BATCH) < cb.head_version(4, 0) < cb.head_version(4, 1)
    with pytest.raises(ValueError):
        cb.head_version(1, cb.LAST_BATCH + 1)


def test_a_new_version_is_past_the_clock_and_the_version_it_read() -> None:
    assert cb.version_past(10, now_ns=5) == 11
    assert cb.version_past(10, now_ns=50) == 50


# -- step 1 and step 2 ----------------------------------------------------------------------


def test_step_one_refuses_an_erased_read_a_moved_head_and_a_stale_revision_each_apart() -> None:
    live = _head(100, cb.head_version(1, 1))
    read = Read(100, cb.head_version(1, 1))
    erased = _head(90, cb.head_version(1, 2), "erased", content_sha256="gone")
    other = doc_address("doc://b")
    built = _head(5, 1, "erased", uri="doc://b")
    cases = [
        (_write(over=read), [live], None),
        (_write(over=read, content_sha256="gone"), [live, erased], Refusal.ERASED),
        (_write(over=read, built_from=((other, 5),)), [live, built], Refusal.ERASED),
        (_write(over=Read(100, cb.head_version(1, 0))), [live], Refusal.MOVED),
        (_write(over=read, expected_revision=4), [live], Refusal.CONFLICT),
        (_write(over=read, expected_revision=1), [live], None),
    ]
    for entry, heads, refusal in cases:
        assert cb.check([entry], heads) == [refusal]


def test_a_write_built_on_a_version_an_erasure_ended_is_refused_as_erased() -> None:
    ended = _head(100, cb.head_version(2, 1), "erased")
    assert cb.check([_write(over=Read(100, cb.head_version(1, 1)))], [ended]) == [Refusal.ERASED]


def test_two_writes_over_one_head_commit_once_and_an_erasure_step_is_never_moved() -> None:
    live = _head(100, cb.head_version(1, 1))
    read = Read(100, cb.head_version(1, 1))
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    absent = Entry(URI, Op.DELETE, content_version=55)
    found = cb.check([_write(over=read), _write(over=read), erase, absent], [live])
    assert found == [None, Refusal.MOVED, None, Refusal.ABSENT]


def _holds(*targets: tuple[str, str], namespace: str = "team") -> HeldSet:
    at = datetime(2026, 1, 1)
    row = {
        "org": "acme",
        "namespace": namespace,
        "hold_no": 1,
        "state": "active",
        "reason": "matter",
        "targets": [(k, v, "") for k, v in targets],
        "placed_by": "a",
        "placed_at": at,
        "updated_by": "a",
        "updated_at": at,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 1,
    }
    return held_set_in(namespace, [hold_from_row(row)])


def test_step_two_refuses_a_held_deletion_a_dropped_held_tag_and_any_deletion_unread() -> None:
    tagged = [_head(100, 1, tags=["source:crm"])]
    delete = Entry(URI, Op.DELETE, content_version=100)
    untag = Entry(URI, Op.METADATA, content_version=100, head={"tags": ["x"]})
    keep = Entry(URI, Op.METADATA, content_version=100, head={"tags": ["source:crm", "x"]})
    by_source = _holds(("source", "crm"))
    assert cb.held(delete, tagged, by_source) is Refusal.HELD
    assert cb.held(untag, tagged, by_source) is Refusal.HELD
    assert cb.held(keep, tagged, by_source) is None
    assert cb.held(delete, tagged, _holds(("document", URI))) is Refusal.HELD
    assert cb.held(delete, tagged, _holds(("source", "other"))) is None
    assert cb.held(delete, tagged, None) is Refusal.HOLDS_UNREADABLE
    assert cb.held(keep, tagged, None) is None
    # A mirror reads its namespace's holds projected: their source targets alone.
    mirror = "acl-" + "0" * 24
    assert cb.held(delete, tagged, _holds(("document", URI), namespace=mirror)) is None
    assert cb.held(delete, tagged, _holds(("source", "crm"), namespace=mirror)) is Refusal.HELD
    # An erasure step and a take-back are not a caller's deletion.
    erase = Entry(URI, Op.ERASE, content_version=100, erasure=True)
    assert cb.held(erase, tagged, None) is None


# -- the batch log's payload and the forwarding codec ---------------------------------------


def test_the_payload_and_the_wire_keep_every_value() -> None:
    rows = {
        "segments": [{"doc_key": KEY, "content_version": 5, "enc": b"\x00\xff", "chunk": 0}],
        "heads": [{"source_id": DIRECT, "hidden_visible_at": datetime(2026, 1, 2, 3)}],
        "vector_codes": [{"code": [1]}],
    }
    back = cb.rows_of(cb.payload(rows))
    assert back == {k: v for k, v in rows.items() if k != "vector_codes"}
    assert cb.created(back) == [(KEY, 5)]
    entry = _write(
        over=Read(1, 2),
        built_from=((KEY, 1),),
        head={"title": "t", "tags": ["a"]},
        sync=({"entry": "e"},),
        rows={"hold_waits": ({"hold": 1, "erasure": DIRECT},)},
    )
    assert cb.entry_from_wire(cb.entry_to_wire(entry)) == entry


def test_chunk_terms_keep_each_chunks_terms_counts_and_length() -> None:
    found = cp.postings(
        org_id=7,
        ns_id=NS_ID,
        doc_key=KEY,
        content_version=5,
        group_index=0,
        chunks=[cp.Chunk(0, "alpha beta alpha")],
    )
    [row] = cb.chunk_terms(KEY, found)
    assert row["doc_key"] == KEY and row["chunk_length"] == 3
    counts = dict(zip(row["terms"], row["tfs"], strict=True))
    assert counts == {cp.term_id("alpha") & 0xFFFFFFFF: 2, cp.term_id("beta") & 0xFFFFFFFF: 1}


# -- the batch, on fakes ---------------------------------------------------------------------


class _Fakes:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.heads: list[StoredHead] = []
        self.holds: list[dict[str, Any]] = []
        self.renewed: bool = True
        self.key = SourceKey(os.urandom(32))


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> _Fakes:
    f = _Fakes()

    async def shard(_b: Any) -> Any:
        return "shard"

    async def heads_of(_c: Any, _o: int, _n: int, keys: Any) -> list[StoredHead]:
        f.calls.append(("heads_of", sorted(keys)))
        return [h for h in f.heads if h.doc_key in set(keys)]

    async def batch_keys(_conn: Any, _org: str, addresses: Any, refs: Any, _ns: str) -> Any:
        f.calls.append(("keys", None))
        sealing = {a: (1, f.key) for a in addresses}
        read = {r: f.key for r in refs}
        return source_keys.BatchKeys(sealing, read, list(f.holds))

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[None]:
        yield None

    async def stored_indexes(*_a: Any) -> dict[bytes, int]:
        return {}

    async def write_log(_c: Any, log: batch_logs.Log) -> None:
        f.calls.append(("log", log))

    async def insert(_c: Any, table: str, rows: Any, token: str = "") -> None:
        assert rmt_carry.sent_under_lease()
        f.calls.append((table, list(rows)))

    async def renew(lease: leases.RowLease) -> bool:
        f.calls.append(("recheck", lease.name))
        lease.lost = not f.renewed
        return f.renewed

    async def mark(*_a: Any, **_k: Any) -> None:
        f.calls.append(("pass_marks", None))

    monkeypatch.setattr(cw, "_shard", shard)
    monkeypatch.setattr(shard_writes, "heads_of", heads_of)
    monkeypatch.setattr(source_keys, "batch_keys", batch_keys)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(cw.group_store, "stored_indexes", stored_indexes)
    monkeypatch.setattr(batch_logs, "write", write_log)
    monkeypatch.setattr(shard_writes, "insert", insert)
    monkeypatch.setattr(leases, "renew_writer_row", renew)
    monkeypatch.setattr(cw, "mark_recount", mark)
    monkeypatch.setattr(ch, "get_client", lambda: "cell")
    return f


def _bucket(models: tuple[str, ...] = ()) -> cw.Bucket:
    lease = leases.RowLease(cw.lease_name(7, NS_ID, 0), ttl_s=30)
    lease.renewal_landed(time.monotonic())
    entry = Directory(**{**DIRECTORY.__dict__, "models": models})
    b = cw.Bucket(entry, 0, lease, started=True, epoch=2)
    cw._buckets[b.name] = b
    return b


@pytest.fixture(autouse=True)
def _no_buckets() -> Any:
    yield
    cw._buckets.clear()
    cw._operations.clear()


def _inserted(f: _Fakes) -> dict[str, Any]:
    return {n: v for n, v in f.calls if n in cb.INSERT_ORDER}


def _tables(f: _Fakes) -> list[str]:
    return [name for name, _ in f.calls if name not in ("heads_of", "keys", "recheck")]


async def test_a_batch_logs_first_inserts_before_its_heads_and_its_sync_entries_last(
    fakes: _Fakes,
) -> None:
    b = _bucket()
    entry = _write(
        rows={"held_keys": ({"hold_no": 1, "wrapped_key": "k"},)}, sync=({"entry": "e"},)
    )
    assert await cw.run(b, [entry]) == [None]
    order = _tables(fakes)
    assert order[0] == "log"
    heads = order.index("heads")
    before = set(order[1:heads])
    assert {"segments", "postings", "chunk_terms", "term_df", "held_keys"} <= before
    assert {"access_groups"} <= before and before <= set(cb.BEFORE_HEADS)
    assert order[heads + 1 :] == ["sync_entries"]
    assert [n for n, _ in fakes.calls].index("recheck") > [n for n, _ in fakes.calls].index("heads")
    # The batch's rows name no `ins_time`, and its heads carry its head version.
    inserted = [(n, v) for n, v in fakes.calls if n in cb.INSERT_ORDER]
    assert all("ins_time" not in r for _, found in inserted for r in found)
    rows = dict(inserted)
    [head] = rows["heads"]
    assert head["head_version"] == cb.head_version(2, 1) and head["state"] == "live"
    assert rows["held_keys"][0]["content_version"] == head["content_version"]
    [log] = [v for n, v in fakes.calls if n == "log"]
    assert log.kind == "batch" and log.head_version == head["head_version"]
    assert cb.created(cb.rows_of(log.payload)) == [(KEY, head["content_version"])]
    assert b.prev_landed and b.batch == 1


async def test_a_metadata_change_writes_one_head_and_no_segment_vector_or_posting(
    fakes: _Fakes,
) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket(models=("m",))
    change = Entry(
        URI,
        Op.METADATA,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        head={"hidden_visible": [7], "hidden_visible_by": "p", "title": "new"},
    )
    assert await cw.run(b, [change]) == [None]
    assert _tables(fakes) == ["log", "heads"]
    [head] = _inserted(fakes)["heads"]
    assert head["content_version"] == 100 and head["hidden_visible"] == [7]
    assert head["state"] == "live" and head["head_version"] == cb.head_version(2, 1)


async def test_a_restore_writes_a_live_head_and_indexes_its_version_again(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1), "deleted")]
    b = _bucket()
    restore = Entry(
        URI,
        Op.RESTORE,
        over=Read(100, cb.head_version(1, 1)),
        content_version=100,
        segments=(_segment(),),
        contexts=("",),
        group=GROUP,
    )
    assert await cw.run(b, [restore]) == [None]
    order = _tables(fakes)
    assert {"postings", "term_df", "chunk_terms"} <= set(order) and "segments" not in order
    assert _inserted(fakes)["heads"][0]["state"] == "live"


async def test_a_write_supersedes_the_live_version_and_marks_the_recount(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1))]
    b = _bucket()
    assert await cw.run(b, [_write(over=Read(100, cb.head_version(1, 1)))]) == [None]
    heads = _inserted(fakes)["heads"]
    assert sorted(h["state"] for h in heads) == ["live", "superseded"]
    assert all(h["head_version"] == cb.head_version(2, 1) for h in heads)
    assert "pass_marks" in _tables(fakes)


async def test_a_refused_batch_writes_nothing(fakes: _Fakes) -> None:
    fakes.heads = [_head(100, cb.head_version(1, 1), tags=["source:crm"])]
    fakes.holds = [
        {
            "org": "acme",
            "namespace": "team",
            "hold_no": 1,
            "state": "active",
            "reason": "r",
            "targets": [("source", "crm", "")],
            "placed_by": "a",
            "placed_at": datetime(2026, 1, 1),
            "updated_by": "a",
            "updated_at": datetime(2026, 1, 1),
            "released_by": "",
            "released_at": None,
            "erased_at": None,
            "version": 1,
        }
    ]
    b = _bucket()
    delete = Entry(URI, Op.DELETE, over=Read(100, cb.head_version(1, 1)), content_version=100)
    assert await cw.run(b, [delete]) == [Refusal.HELD]
    assert _tables(fakes) == [] and b.batch == 0
    fakes.holds = fakes.holds * (MAX_ACTIVE_HOLDS + 1)
    assert await cw.run(b, [delete]) == [Refusal.HOLDS_UNREADABLE]


async def test_a_lost_lease_answers_outcome_unknown_after_the_head(fakes: _Fakes) -> None:
    fakes.renewed = False
    b = _bucket()
    with pytest.raises(cw.OutcomeUnknown) as e:
        await cw.run(b, [_write()])
    assert e.value.extra["reason"] == "outcome_unknown" and e.value.extra["outcome_unknown"]
    assert b.name not in cw._buckets and "heads" in _tables(fakes)
    assert [s for n, s in fakes.calls if n == "recheck"] == [b.name] and b.lease.lost


async def test_one_writer_row_renews_by_its_own_nonce(lease_row_table: FakeLeaseRows) -> None:
    lease = leases.RowLease(cw.lease_name(7, NS_ID, 0), ttl_s=30)
    lease_row_table.seed(lease.name, lease.holder)
    lease_row_table.rows[lease.name]["nonce"] = lease.nonce
    assert await leases.renew_writer_row(lease) and not lease.lost
    # Another take replaced the row: the renewal finds nothing and the lease is lost.
    lease_row_table.seed(lease.name, "other:1:x")
    assert not await leases.renew_writer_row(lease) and lease.lost
    assert lease_row_table.sent == ["renew", "renew"]


async def test_a_failed_log_writes_nothing_and_burns_its_number(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_a: Any) -> None:
        raise BackendUnavailableError("the cell's ClickHouse refused the insert")

    monkeypatch.setattr(batch_logs, "write", refused)
    b = _bucket()
    with pytest.raises(BackendUnavailableError):
        await cw.run(b, [_write()])
    assert _tables(fakes) == [] and b.batch == 1 and not b.prev_landed


async def test_a_placement_guard_refusal_reads_the_directory_again(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def guarded(_c: Any, table: str, rows: Any, token: str = "") -> None:
        if table == "heads":
            assert content_placement.GUARD_MESSAGE in ch._insert_guard_var.get()
            raise RuntimeError("refused")

    async def dropping(_org: str, _ns: str) -> Any:
        raise ErasureRunningError("dropping")

    monkeypatch.setattr(shard_writes, "insert", guarded)
    monkeypatch.setattr(
        cw, "is_throw_if_refusal", lambda e, m: m == content_placement.GUARD_MESSAGE
    )
    monkeypatch.setattr(cw.content_directory, "read_for_write", dropping)
    b = _bucket()
    with pytest.raises(ErasureRunningError):
        await cw.run(b, [_write()])
    assert b.name not in cw._buckets


def test_the_head_guard_admits_only_an_active_row_at_the_writers_generation() -> None:
    plain = content_placement.head_guard(DIRECTORY)
    erasure = content_placement.head_guard(DIRECTORY, erasure=True)
    assert "state IN ('active')" in plain and "generation = 3" in plain
    assert "state IN ('active', 'draining')" in erasure
    assert content_placement.GUARD_MESSAGE in plain
    with ch.insert_guard(plain):
        assert ch._fenced_condition("t", None, 1.0).endswith(f" AND {plain}")
    assert plain not in ch._fenced_condition("t", None, 1.0)


async def test_an_unanswered_send_blocks_the_bucket_until_it_can_no_longer_run(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers = iter([False, False, True])
    asked: list[list[str]] = []

    async def over(_c: Any, ids: list[str], noticed: float) -> bool:
        asked.append(ids)
        return next(answers)

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(rmt_carry, "unanswered_over", over)
    monkeypatch.setattr(cw.asyncio, "sleep", no_sleep)
    b = _bucket()
    b.unanswered = cw._Unanswered(["q1"], time.monotonic())
    await cw.run(b, [_write()])
    assert asked == [["q1"]] * 3 and b.unanswered is None
    assert _tables(fakes)[0] == "log"


# -- leases ---------------------------------------------------------------------------------


def test_a_take_waits_the_ttl_and_send_bound_unless_a_holder_released_under_sync() -> None:
    full = settings.content_writer_lease_ttl_seconds + rmt_carry.send_bound_s()
    released = leases.WriterRow("", uuid.uuid4(), None, True)
    lost = leases.WriterRow("h:1:x", uuid.uuid4(), "10.0.0.1:9", True)
    assert cw.take_wait_s(released) == 0
    assert cw.take_wait_s(lost) == full
    assert cw.take_wait_s(None) == full


def test_a_take_of_a_released_row_waits_under_local_durability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pg_durability", "local")
    released = leases.WriterRow("", uuid.uuid4(), None, True)
    assert cw.take_wait_s(released) > settings.content_writer_lease_ttl_seconds


async def test_a_write_held_past_the_start_wait_answers_writer_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_start_wait_seconds", 5.0)
    b = _bucket()
    b.started, b.starts_at = False, time.monotonic() + 60
    with pytest.raises(cw.WriterStarting) as e:
        await cw.write("acme", "team", 0, [_write()])
    assert e.value.extra["reason"] == "writer_starting" and e.value.extra["retry_after_s"] >= 55
    assert not b.started


async def test_queued_writes_share_the_batch_run_the_batch_seconds_after_the_first(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    b = _bucket()
    first = cw.write("acme", "team", 0, [_write()], sync=False)
    second = cw.write("acme", "team", 0, [_write("doc://b")], sync=False)
    assert await asyncio.gather(first, second) == [[None], [None]]
    [log] = [v for n, v in fakes.calls if n == "log"]
    assert log.head_version == cb.head_version(2, 1) and b.batch == 1
    assert len(_inserted(fakes)["heads"]) == 2


async def test_one_renewal_statement_renews_every_lease_and_a_missing_one_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[list[str]] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        sent.append([h.name for h in held])
        return {h.name for h in held[1:]}

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    first = _bucket()
    second = cw.Bucket(DIRECTORY, 1, leases.RowLease(cw.lease_name(7, NS_ID, 1), ttl_s=30))
    cw._buckets[second.name] = second
    await cw.renew_once()
    assert sent == [[first.name, second.name]]
    assert first.lease.lost and first.name not in cw._buckets and second.name in cw._buckets


async def test_an_idle_bucket_is_released_off_the_renewals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[str] = []

    async def renew(held: list[leases.RowLease]) -> set[str]:
        return {h.name for h in held}

    async def release(b: cw.Bucket, **_k: Any) -> None:
        released.append(b.name)

    monkeypatch.setattr(leases, "renew_writer_rows", renew)
    monkeypatch.setattr(cw, "release", release)
    b = _bucket()
    b.used_at = time.monotonic() - settings.content_writer_idle_release_seconds - 1
    await cw.renew_once()
    await cw.asyncio.gather(*cw._releasing)
    assert released == [b.name]


def test_the_sweep_keeps_writer_rows_and_the_release_writes_the_released_form() -> None:
    assert f"NOT starts_with(name, '{leases.WRITER_PREFIX}')" in leases.ROW_SWEEP
    assert leases.WRITER_PREFIX == f"{cw.WRITER_LEASE}:"
    assert "holder = ''" in leases.WRITER_RELEASE and "pod_address = NULL" in leases.WRITER_RELEASE
    assert "unnest($1::text[], $2::uuid[])" in leases.WRITER_RENEW


# -- the batch log ---------------------------------------------------------------------------


def _log() -> batch_logs.Log:
    return batch_logs.Log(
        7, NS_ID, 0, cb.head_version(2, 1), "batch", True, "{}", datetime.now(UTC)
    )


async def test_the_log_insert_is_waited_on_the_cells_table_under_its_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, dict[str, Any]]] = []

    class Cell:
        async def insert(self, table: str, rows: Any, settings: Mapping[str, Any]) -> None:
            sent.append((table, dict(settings)))

    await batch_logs.write(Cell(), _log())  # type: ignore[arg-type]
    [(table, used)] = sent
    assert table == "loom.content_batch_logs"
    assert used["async_insert"] == 1 and used["wait_for_async_insert"] == 1
    assert used["insert_deduplication_token"] == _log().token()


@pytest.mark.parametrize(
    ("engine", "replicas", "starts"),
    [
        ("SharedMergeTree", 0, True),
        ("ReplicatedMergeTree", 2, True),
        ("ReplicatedMergeTree", 1, False),
        ("MergeTree", 0, False),
    ],
)
async def test_a_writer_starts_only_on_a_log_that_outlives_a_server(
    engine: str, replicas: int, starts: bool
) -> None:
    class Cell:
        async def query_all(self, sql: str, params: Any) -> list[dict[str, Any]]:
            return [{"engine": engine, "replicas": replicas}]

    if starts:
        assert await batch_logs.check_replicated(Cell()) == engine  # type: ignore[arg-type]
    else:
        with pytest.raises(batch_logs.LogNotReplicated):
            await batch_logs.check_replicated(Cell())  # type: ignore[arg-type]


# -- forwarding ------------------------------------------------------------------------------


async def test_the_listener_refuses_a_request_without_its_secret_and_a_bucket_it_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_secret", "s3cret")
    transport = httpx.ASGITransport(app=writer_listener.listener_app())
    body = {"org": "acme", "namespace": "team", "bucket": 0, "sync": True, "entries": []}
    path = writer_listener.WRITE_PATH
    async with httpx.AsyncClient(transport=transport, base_url="http://writer") as client:
        assert (await client.post(path, json=body)).status_code == 401
        wrong = {"authorization": "Bearer extractor-token"}
        assert (await client.post(path, json=body, headers=wrong)).status_code == 401
        ok = {"authorization": "Bearer s3cret"}
        answer = await client.post(path, json=body, headers=ok)
        assert answer.status_code == 409
        assert answer.json()["detail"]["code"] == writer_listener.NOT_HOLDER
        hand = await client.post(
            writer_listener.HAND_OVER_PATH,
            json={"name": "x", "holder": "h", "nonce": str(uuid.uuid4()), "pod_address": "a:1"},
        )
        assert hand.status_code == 401


async def test_no_listener_starts_without_a_port_and_one_binds_the_first_free_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "content_writer_port", 0)
    assert await boot.start_content_writers(None) is None
    with writer_listener.bind(0, 1) as held:
        port = held.getsockname()[1]
        with pytest.raises(OSError):
            writer_listener.bind(port, 1)
        with writer_listener.bind(port, settings.content_writer_ports) as next_free:
            assert port < next_free.getsockname()[1] < port + settings.content_writer_ports


def test_a_holders_answer_is_raised_as_its_error() -> None:
    starting = writer_listener._error(
        503, {"code": "BACKEND_UNAVAILABLE", "reason": "writer_starting", "retry_after_s": 7}
    )
    assert isinstance(starting, cw.WriterStarting) and starting.extra["retry_after_s"] == 7
    assert isinstance(writer_listener._error(503, {"reason": "outcome_unknown"}), cw.OutcomeUnknown)
    assert isinstance(
        writer_listener._error(409, {"code": "ERASURE_RUNNING", "message": "m"}),
        writer_listener.ErasureRunningError,
    )
    assert isinstance(writer_listener._error(409, {"code": "NOT_HOLDER"}), cw.WriterStarting)
