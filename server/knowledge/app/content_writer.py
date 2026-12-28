"""Content namespaces' writers (docs/architecture/content-writers.md). Postgres mode only:
ClickHouse-only and Loom Lite never import this module.

Every change to a content namespace's documents, a write, a deletion, a take-back or an
erasure step, is made by the one writer of its (namespace, writer bucket): the process
that holds the bucket's lease, a row of `loom.leases` named `content-writer:<org_id>:
<ns_id>:<bucket>`. A process that does not hold it forwards the change to the holder over
the writer listener (`writer_listener`), or, with no live holder, takes the lease itself.

A take that follows a holder it did not hear from waits the lease's TTL plus the send
bound before its first insert, so the old holder's last insert has ended; a handover, or a
released row under synchronous Postgres durability, needs no wait. The new holder starts
an epoch above the bucket's last, so every head it writes sorts above the old holder's,
and writes the closing record of the old epoch when its holder could not. A holder renews
every lease it holds in one statement a tick, releases one it ran no batch under for an
idle hour, and releases them all at shutdown.

A batch: (1) reads the heads of its documents and refuses what an erasure removed, what
moved past the head an entry read and a stale `expected_revision`; (2) reads its keys and
its namespace's holds in one Postgres statement and refuses what a hold keeps; (3) writes
its batch log, waited, on the cell's service; (4) inserts every row a version needs, in
parallel, then (5) its heads, guarded by the namespace's placement, the commit point; (6)
re-checks its lease, answering `outcome_unknown` when it was lost; (7) inserts its sync
entries. Every insert is sent under the lease (`rmt_carry.under_lease`), and a send left
unanswered keeps the bucket from running anything else until it can no longer run.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from server.core import ch, content_directory, content_placement, leases, pg, rmt_carry
from server.core.ch_errors import is_throw_if_refusal
from server.core.content_directory import WRITER_LEASE
from server.core.errors import (
    BackendUnavailableError,
    HoldsUnreadableError,
    LegalHoldError,
    NotFoundError,
)
from server.knowledge.app import content_vectors
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_postings, content_seal, segments
from server.knowledge.domain.access_groups import Group, intern
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_batch import Entry, Op, Refusal, StoredHead
from server.knowledge.domain.hidden_text import ChunkMark
from server.knowledge.domain.legal_holds import (
    MAX_ACTIVE_HOLDS,
    HeldSet,
    HoldsUnreadable,
    held_set_in,
    hold_from_row,
)
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import batch_logs, shard_writes, source_keys
from server.knowledge.store.content_postings import mark_recount
from server.knowledge.store.legal_holds import hold_owners
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved
from server.settings import settings

log = logging.getLogger(__name__)

# The lease kinds this module takes (the fault gate's census).
LEASE_KINDS: Final = ("content-writer",)


class WriterStarting(BackendUnavailableError):
    """503 `writer_starting`: the bucket's writer is starting, or an operation holds its
    lease; nothing was written. Retry after `retry_after_s`."""

    def __init__(self, wait_s: float) -> None:
        super().__init__(
            "this namespace's writer is starting: retry shortly",
            operation="content_writer",
            reason="writer_starting",
            retry_after_s=max(1, math.ceil(wait_s)),
        )


class OutcomeUnknown(BackendUnavailableError):
    """503 `outcome_unknown`: the writer lost its lease during the batch, whose heads may
    or may not have landed. Read the documents back before sending them again."""

    def __init__(self) -> None:
        super().__init__(
            "this namespace's writer lost its lease during the write, which may or may not "
            "have landed: read the documents back before sending them again",
            operation="content_writer",
            reason="outcome_unknown",
            outcome_unknown=True,
            retry_after_s=None,
        )


class NotHolder(Exception):
    """Another live process holds the bucket's lease, at `pod_address` (None: unknown)."""

    def __init__(self, name: str, pod_address: str | None) -> None:
        super().__init__(f"{name} is held by another process")
        self.name = name
        self.pod_address = pod_address


def lease_name(org_id: int, ns_id: int, bucket: int) -> str:
    return f"{WRITER_LEASE}:{org_id}:{ns_id}:{bucket}"


def _ttl() -> int:
    return int(settings.content_writer_lease_ttl_seconds)


def take_wait_s(found: leases.WriterRow | None) -> float:
    """How long a take of the row `found` waits before its first insert: none for a row
    its holder released, under synchronous durability, where no failover loses the
    release; else the TTL plus the send bound, past any insert a holder that stopped
    unheard could still have running."""
    if found is not None and found.released and settings.pg_durability == "synchronous":
        return 0.0
    return _ttl() + rmt_carry.send_bound_s()


@dataclass
class _Unanswered:
    """Sends a batch left with no answer from the server, and when that was found."""

    ids: list[str]
    noticed: float


@dataclass(eq=False)
class Bucket:
    """One writer bucket this process holds the lease of."""

    entry: content_directory.Entry
    bucket: int
    lease: leases.RowLease
    # No insert before this (monotonic): a take's wait.
    starts_at: float = 0.0
    started: bool = False
    epoch: int = 0
    batch: int = 0
    # Whether the bucket's last batch reached its head insert.
    prev_landed: bool = True
    used_at: float = field(default_factory=time.monotonic)
    holds_of: str = ""
    largest: int | None = None
    unanswered: _Unanswered | None = None
    stopping: bool = False
    queue: list[tuple[Entry, asyncio.Future[Refusal | None]]] = field(default_factory=list)
    flusher: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def name(self) -> str:
        return self.lease.name

    def end(self) -> float:
        """The latest an insert under the lease may start (monotonic), moved by each
        renewal: a take that replaces the row waits past it."""
        return self.lease.renewed_at + self.lease.ttl_s

    def ids(self) -> dict[str, Any]:
        return {"org_id": self.entry.org_id, "ns_id": self.entry.ns_id}

    def names(self) -> dict[str, Any]:
        return {"org": self.entry.org, "namespace": self.entry.namespace}


# The buckets this process holds, by lease name; the leases operations hold
# (`take_for_operation`), which forwarded writes are refused under; this process's pod
# address on the writer listener, set when the listener starts.
_buckets: dict[str, Bucket] = {}
_operations: dict[tuple[str, str, int], leases.RowLease] = {}
_holder = leases.default_holder()
_pod_address = ""
_renewer: asyncio.Task[None] | None = None
# One take at a time in a process, so two writes of one bucket take its lease once.
_taking = asyncio.Lock()
_releasing: set[asyncio.Task[None]] = set()


def set_pod_address(address: str) -> None:
    global _pod_address
    _pod_address = address


def pod_address() -> str:
    return _pod_address


def operation_holds(org: str, namespace: str, bucket: int) -> bool:
    return (org, namespace, bucket) in _operations


# -- leases ---------------------------------------------------------------------------------


def _start_renewer() -> None:
    global _renewer
    if _renewer is None or _renewer.done():
        _renewer = asyncio.create_task(_renew_loop(), name="content-writer-renewal")


async def renew_once() -> None:
    """One tick: renew every writer lease this process holds in one statement, drop the
    ones it lost, and release the ones idle past `content_writer_idle_release_seconds`."""
    held_leases = [b.lease for b in _buckets.values()] + list(_operations.values())
    renewed = await leases.renew_writer_rows([h for h in held_leases if not h.lost])
    for name, b in list(_buckets.items()):
        if name not in renewed:
            b.lease.lost = True
            _buckets.pop(name, None)
            log.warning("content writer lease %s was taken over", name)
    for lease in _operations.values():
        if lease.name not in renewed:
            lease.lost = True
    idle = time.monotonic() - settings.content_writer_idle_release_seconds
    for b in list(_buckets.values()):
        if b.used_at < idle and not b.queue and not b.stopping:
            # Apart from the renewals, which a release that waits for a send must not hold.
            task = asyncio.create_task(_release_quietly(b), name=f"content-writer-idle:{b.name}")
            _releasing.add(task)
            task.add_done_callback(_releasing.discard)


async def _release_quietly(b: Bucket) -> None:
    try:
        await release(b)
    except Exception as e:  # noqa: BLE001 — an unreleased lease expires on its own
        log.warning("content writer %s: release failed: %s", b.name, type(e).__name__)


async def _renew_loop() -> None:
    ch.set_query_tag("content_writer_renewal")
    while _buckets or _operations:
        try:
            await renew_once()
        except Exception as e:  # noqa: BLE001 — a failed tick must not stop the renewals
            log.warning("content writer renewal failed: %s", type(e).__name__)
        await asyncio.sleep(_ttl() / 6)


async def take(org: str, namespace: str, bucket: int) -> Bucket:
    """Take bucket `bucket` of `namespace`'s writer lease: NotHolder when another live
    process holds it. The bucket starts once its take's wait has passed (`ready`)."""
    entry = await content_directory.read_for_write(org, namespace)
    name = lease_name(entry.org_id, entry.ns_id, bucket)
    found = await leases.writer_row(name)
    if found is not None and not found.stale:
        raise NotHolder(name, found.pod_address)
    lease = leases.RowLease(name, ttl_s=_ttl(), holder=_holder)
    if not await leases.take_writer_row(lease, found, _pod_address):
        now = await leases.writer_row(name)
        raise NotHolder(name, None if now is None else now.pod_address)
    b = Bucket(entry, bucket, lease, starts_at=time.monotonic() + take_wait_s(found))
    _buckets[name] = b
    _start_renewer()
    return b


async def hand_over(name: str, holder: str, nonce: uuid.UUID, address: str) -> int | None:
    """Hand bucket `name` to the successor `holder` with `nonce` at `address`, once no
    batch runs and no send is unanswered, after its closing record: the successor's
    fencing token, None when this process does not hold it."""
    b = _buckets.get(name)
    if b is None:
        return None
    return await release(b, to=(holder, nonce, address))


async def release(b: Bucket, *, to: tuple[str, uuid.UUID, str] | None = None) -> int | None:
    """Stop `b`: no new batch starts, the running one ends, every unanswered send ends;
    then its closing record, and its row released (`to` None) or handed to `to`."""
    b.stopping = True
    async with b.lock:
        await _sends_over(b)
        if b.started:
            try:
                await _write_log(b, batch_logs.CLOSING, b.batch, b.prev_landed, "{}")
            except Exception as e:  # noqa: BLE001 — the next holder writes the record
                log.warning("content writer %s: closing record failed: %s", b.name, e)
        _buckets.pop(b.name, None)
        if to is None:
            await leases.release_writer_row(b.lease)
            return None
        return await leases.hand_over_writer_row(b.lease, *to)


async def shut_down() -> None:
    """Release every lease this process holds, at shutdown: the next take of each, under
    synchronous durability, waits for nothing."""
    for b in list(_buckets.values()):
        await _release_quietly(b)
    if _renewer is not None:
        _renewer.cancel()


async def take_for_operation(org: str, namespace: str, bucket: int) -> leases.RowLease:
    """The lease of bucket `bucket` for an operation that needs the namespace's writers
    stopped (a move, a restore, a bucket-count change, a namespace erasure): handed over
    by its live holder, with no wait, or taken after the full wait when it does not
    answer within the TTL. The operation hands it back with `hand_back`."""
    from server.knowledge.app import writer_listener

    entry = await content_directory.read_for_write(org, namespace)
    name = lease_name(entry.org_id, entry.ns_id, bucket)
    lease = leases.RowLease(name, ttl_s=_ttl(), holder=_holder)
    found = await leases.writer_row(name)
    if found is not None and not found.stale and found.pod_address:
        token = await writer_listener.ask_hand_over(found.pod_address, lease, _pod_address)
        if token is not None:
            lease.token = token
            lease.renewal_landed(time.monotonic())
            _operations[(org, namespace, bucket)] = lease
            _start_renewer()
            return lease
    deadline = time.monotonic() + 2 * _ttl() + rmt_carry.send_bound_s()
    while time.monotonic() < deadline:
        found = await leases.writer_row(name)
        if (found is None or found.stale) and await leases.take_writer_row(
            lease, found, _pod_address
        ):
            _operations[(org, namespace, bucket)] = lease
            _start_renewer()
            await asyncio.sleep(take_wait_s(found))
            return lease
        await asyncio.sleep(1)
    raise WriterStarting(_ttl())


async def hand_back(org: str, namespace: str, bucket: int) -> None:
    """An operation's lease of bucket `bucket` released: the next write takes it, under a
    new epoch."""
    lease = _operations.pop((org, namespace, bucket), None)
    if lease is not None:
        await leases.release_writer_row(lease)


# -- starting a bucket ---------------------------------------------------------------------


async def ready(b: Bucket, wait_s: float) -> None:
    """Wait out `b`'s take, then start its epoch: WriterStarting when that is more than
    `wait_s` away."""
    left = b.starts_at - time.monotonic()
    if left > wait_s:
        raise WriterStarting(left)
    if left > 0:
        await asyncio.sleep(left)
    if not b.started:
        await _start(b)


async def _start(b: Bucket) -> None:
    """The namespace's `placement` row, then the bucket's new epoch, above every epoch of
    the bucket, inserted before any other row; then the previous epoch's closing record
    when its holder did not write it."""
    shard = await _shard(b)
    if b.entry.state == "active":
        # The `placement` row its creation may have failed to insert: the same row again,
        # read from the directory at this take, changes nothing.
        await content_placement.insert(shard, [content_placement.placed_row(b.entry)])
    last = await shard_writes.last_epoch(shard, b.entry.org_id, b.entry.ns_id, b.bucket)
    epoch = last + 1
    with rmt_carry.under_lease(b.end):
        await shard_writes.insert(
            shard,
            "writer_epochs",
            [{**b.ids(), **b.names(), "writer_bucket": b.bucket, "epoch": epoch}],
        )
    b.epoch, b.batch, b.prev_landed = epoch, 0, True
    if last:
        await close_epoch(b, shard, last)
    owners = await hold_owners(b.entry.org, [b.entry.namespace])
    b.holds_of = owners.get(b.entry.namespace, b.entry.namespace)
    b.largest = await group_store.largest_index(shard, b.entry.org_id, b.entry.ns_id, b.bucket)
    b.started = True


async def close_epoch(b: Bucket, shard: ch.ContentShardClient, epoch: int) -> None:
    """Write epoch `epoch`'s closing record when its holder did not. Its last batch landed
    when the shard holds a head of its head version; one that did not gets a `withdrawn`
    head, under `b`'s epoch, for each version it created that has no head, and the
    namespace's recount mark, since its `term_df` deltas may have landed."""
    cell = ch.get_client()
    last = await batch_logs.last_of_epoch(cell, b.entry.org_id, b.entry.ns_id, b.bucket, epoch)
    if last is None or last.kind == batch_logs.CLOSING:
        return
    rows = cb.rows_of(last.payload)
    heads = rows.get("heads", [])
    wanted = [(bytes(h["doc_key"]), int(h["content_version"])) for h in heads]
    found = await shard_writes.versions_held(shard, b.entry.org_id, b.entry.ns_id, wanted)
    landed = any(found.get(v) == last.head_version for v in wanted)
    withdrawn: list[dict[str, Any]] = []
    if not landed:
        missing = {v for v in cb.created(rows) if v not in found}
        withdrawn = [
            cb.head_row({**h, "head_version": cb.head_version(b.epoch, 0), "state": "withdrawn"})
            for h in heads
            if (bytes(h["doc_key"]), int(h["content_version"])) in missing
        ]
        with rmt_carry.under_lease(b.end):
            await shard_writes.insert(shard, "heads", withdrawn)
            await mark_recount(shard, **b.ids(), **b.names())
    closing = batch_logs.Log(
        b.entry.org_id,
        b.entry.ns_id,
        b.bucket,
        last.head_version,
        batch_logs.CLOSING,
        landed,
        cb.payload({"heads": withdrawn}),
        datetime.now(UTC).replace(tzinfo=None),
    )
    await batch_logs.write(cell, closing)


async def _shard(b: Bucket) -> ch.ContentShardClient:
    """The client of `b`'s shard, on the service its warehouse's row names now."""
    return await content_directory.client(b.entry.shard_of_bucket(b.bucket))


async def _sends_over(b: Bucket) -> None:
    """Wait until every send `b` left unanswered can no longer run."""
    while b.unanswered is not None:
        u = b.unanswered
        shard = await _shard(b)
        if await rmt_carry.unanswered_over(shard, u.ids, u.noticed):
            b.unanswered = None
            return
        await asyncio.sleep(1)


async def _write_log(b: Bucket, kind: str, batch: int, prev_landed: bool, text: str) -> None:
    await batch_logs.write(
        ch.get_client(),
        batch_logs.Log(
            b.entry.org_id,
            b.entry.ns_id,
            b.bucket,
            cb.head_version(b.epoch, batch),
            kind,
            prev_landed,
            text,
            datetime.now(UTC).replace(tzinfo=None),
        ),
    )


# -- writing ---------------------------------------------------------------------------------


async def write(
    org: str, namespace: str, bucket: int, entries: Sequence[Entry], *, sync: bool = True
) -> list[Refusal | None]:
    """Write `entries`, every one of writer bucket `bucket` of `namespace`, on this process:
    each one's refusal, or None for written. A synchronous write, or an erasure step, is a
    batch of its own at once, ahead of the queued entries, which wait for the bucket's next
    batch. NotHolder when another live process holds the bucket's lease: the caller
    forwards the entries there (`submit`). WriterStarting while an operation holds the
    lease, or while this process's take still waits more than
    `content_writer_start_wait_seconds`."""
    if operation_holds(org, namespace, bucket):
        raise WriterStarting(_ttl())
    async with _taking:
        b = held_bucket(org, namespace, bucket) or await take(org, namespace, bucket)
    async with b.lock:
        await ready(b, float(settings.content_writer_start_wait_seconds))
    if not sync and not any(e.erasure for e in entries):
        return await _queued(b, entries)
    async with b.lock:
        return await run(b, list(entries))


def held_bucket(org: str, namespace: str, bucket: int) -> Bucket | None:
    for b in _buckets.values():
        if (b.entry.org, b.entry.namespace, b.bucket) == (org, namespace, bucket):
            return b if b.lease.held and not b.stopping else None
    return None


async def _queued(b: Bucket, entries: Sequence[Entry]) -> list[Refusal | None]:
    """`entries` written by the bucket's next batch, run `content_writer_batch_seconds`
    after the first entry queued since the last one."""
    loop = asyncio.get_running_loop()
    futures: list[asyncio.Future[Refusal | None]] = [loop.create_future() for _ in entries]
    b.queue.extend(zip(entries, futures, strict=True))
    if b.flusher is None or b.flusher.done():
        b.flusher = asyncio.create_task(_flush(b), name=f"content-writer-batch:{b.name}")
    return list(await asyncio.gather(*futures))


async def _flush(b: Bucket) -> None:
    await asyncio.sleep(float(settings.content_writer_batch_seconds))
    async with b.lock:
        queued, b.queue = b.queue, []
        if not queued:
            return
        try:
            results = await run(b, [e for e, _ in queued])
        except Exception as e:  # noqa: BLE001 — every queued caller gets the batch's error
            for _, f in queued:
                f.set_exception(e)
            return
        for (_, f), r in zip(queued, results, strict=True):
            f.set_result(r)


async def run(b: Bucket, entries: list[Entry]) -> list[Refusal | None]:
    """One batch of `entries` under `b`'s lock, erasure steps first: each entry's refusal,
    or None for written. Raises, having written nothing, when the batch log is not
    written; OutcomeUnknown when the lease was lost by the head insert."""
    await _sends_over(b)
    if not b.lease.held or b.stopping:
        _buckets.pop(b.name, None)
        raise WriterStarting(_ttl())
    b.used_at = time.monotonic()
    order = sorted(range(len(entries)), key=lambda i: not entries[i].erasure)
    ordered = [entries[i] for i in order]
    shard = await _shard(b)
    if b.batch >= cb.LAST_BATCH:
        await _next_epoch(b, shard)
    # Step 1: the heads.
    wanted = {e.doc_key for e in ordered} | {k for e in ordered for k, _ in e.built_from}
    heads = await _heads(b, shard, wanted)
    docs = cb.by_document(heads)
    results = cb.check(ordered, heads)
    # Step 2: the keys and the holds, in one statement.
    keys, holds = await _keys(
        b, [e for e, r in zip(ordered, results, strict=True) if r is None], docs
    )
    for i, e in enumerate(ordered):
        if results[i] is None:
            results[i] = cb.held(e, docs.get(e.doc_key, []), holds)
        if results[i] is None and e.op is Op.WRITE and _address(b, e) not in keys.sealing:
            results[i] = Refusal.ERASED  # its source's keys were deleted
    todo = [e for e, r in zip(ordered, results, strict=True) if r is None]
    if todo:
        batch, prev_landed = b.batch + 1, b.prev_landed
        built = await _build(b, shard, todo, docs, keys, cb.head_version(b.epoch, batch))
        # A log whose write failed may still be stored: its number is never used again.
        b.batch, b.prev_landed = batch, False
        # Step 3: the batch log, acknowledged before any shard insert.
        await _write_log(b, batch_logs.BATCH, batch, prev_landed, cb.payload(built.rows))
        await _insert(b, shard, built, erasure=all(e.op is Op.ERASE for e in todo))
    out: list[Refusal | None] = [None] * len(entries)
    for i, r in zip(order, results, strict=True):
        out[i] = r
    return out


async def _next_epoch(b: Bucket, shard: ch.ContentShardClient) -> None:
    """A holder past the last batch number closes its epoch and starts the next."""
    await _write_log(b, batch_logs.CLOSING, b.batch, b.prev_landed, "{}")
    with rmt_carry.under_lease(b.end):
        await shard_writes.insert(
            shard,
            "writer_epochs",
            [{**b.ids(), **b.names(), "writer_bucket": b.bucket, "epoch": b.epoch + 1}],
        )
    b.epoch, b.batch = b.epoch + 1, 0


async def _heads(
    b: Bucket, shard: ch.ContentShardClient, doc_keys: Iterable[bytes]
) -> list[StoredHead]:
    """Step 1's read of `doc_keys`' heads, on the shard of each: an entry's `built_from`
    may name a document of another bucket."""
    by_shard: dict[int, list[bytes]] = defaultdict(list)
    for k in doc_keys:
        by_shard[b.entry.shard_of(k)].append(k)
    own = b.entry.shard_of_bucket(b.bucket)
    found: list[StoredHead] = []
    for shard_id, keys in by_shard.items():
        c = shard if shard_id == own else await content_directory.client(shard_id)
        found += await shard_writes.heads_of(c, b.entry.org_id, b.entry.ns_id, keys)
    return found


def _address(b: Bucket, e: Entry) -> source_keys.Address:
    return (b.entry.namespace, e.source_id)


def _key_ref(b: Bucket, h: StoredHead) -> source_keys.SourceKeyRef:
    return (b.entry.namespace, h.row["source_id"], int(h.row["key_no"]))


def _version(heads: Sequence[StoredHead], content_version: int) -> StoredHead:
    return max(
        (h for h in heads if h.content_version == content_version),
        key=lambda h: h.head_version,
    )


def _live(heads: Sequence[StoredHead]) -> StoredHead | None:
    live = [h for h in heads if h.state == "live"]
    return max(live, key=lambda h: h.content_version, default=None)


async def _keys(
    b: Bucket, entries: Sequence[Entry], docs: Mapping[bytes, list[StoredHead]]
) -> tuple[source_keys.BatchKeys, HeldSet | None]:
    """Step 2: the key that seals each write's new version, the keys of the stored
    versions the batch opens (the live version a write reuses vectors from, the version a
    sealed metadata change seals again) and the namespace's active holds, in one
    statement; a new address's key, made by Postgres, in one more. Holds None: more were
    active than a build takes, or one did not parse, so every document is held."""
    addresses = {_address(b, e) for e in entries if e.op is Op.WRITE}
    refs: set[source_keys.SourceKeyRef] = set()
    for e in entries:
        own = docs.get(e.doc_key, [])
        if e.op is Op.WRITE and (live := _live(own)) is not None:
            refs.add(_key_ref(b, live))
        elif e.op is not Op.WRITE and e.sealed:
            refs.add(_key_ref(b, _version(own, e.content_version)))
    if not entries:
        return source_keys.BatchKeys({}, {}, []), None
    async with pg.connection() as conn:
        found = await source_keys.batch_keys(
            conn, b.entry.org, addresses, refs, b.holds_of or b.entry.namespace
        )
    missing = addresses - found.sealing.keys()
    if missing:
        async with pg.transaction() as conn:
            found.sealing.update(await source_keys.writer_keys(conn, b.entry.org, missing))
    holds: HeldSet | None = None
    if len(found.holds) <= MAX_ACTIVE_HOLDS:
        try:
            holds = held_set_in(b.entry.namespace, [hold_from_row(r) for r in found.holds])
        except HoldsUnreadable:
            holds = None
    return found, holds


def _document_key(
    b: Bucket, h: StoredHead, keys: source_keys.BatchKeys
) -> content_seal.DocumentKey | None:
    """The document key of stored version `h`, None when its source key was not read."""
    source = keys.read.get(_key_ref(b, h))
    if source is None or not h.row["wrapped_key"]:
        return None
    wrap_key, _ = content_seal.subkeys(source)
    return content_seal.unwrap(wrap_key, bytes(h.row["wrapped_key"]))


def _sealed_head(b: Bucket, e: Entry, key: content_seal.DocumentKey, content_version: int) -> str:
    if not e.sealed:
        return ""
    at = content_seal.place(
        "heads", "enc", b.entry.org_id, b.entry.ns_id, e.doc_key, content_version
    )
    return content_seal.seal(dict(e.sealed), key, at)


@dataclass
class _Built:
    """A batch's rows by table, its `term_df` deltas by deduplication token, and whether
    it ends a version or moves one between access groups, which marks the namespace for
    the recount of its counts."""

    rows: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    counts: dict[str, list[content_postings.TermCount]] = field(default_factory=dict)
    recount: bool = False


async def _build(
    b: Bucket,
    shard: ch.ContentShardClient,
    entries: Sequence[Entry],
    docs: Mapping[bytes, list[StoredHead]],
    keys: source_keys.BatchKeys,
    version: int,
) -> _Built:
    """Every row the batch inserts, its heads at head version `version`."""
    built = _Built()
    groups = [e.group for e in entries if e.group is not None]
    indexes: Mapping[bytes, int] = {}
    if groups:
        org_id, ns_id = b.entry.org_id, b.entry.ns_id
        stored = await group_store.stored_indexes(
            shard, org_id, ns_id, b.bucket, {g.id for g in groups}
        )
        interned = intern(groups, bucket=b.bucket, stored=stored, largest=b.largest)
        # Never issued twice, whether or not this batch lands.
        b.largest, indexes = interned.largest, interned.indexes
        built.rows["access_groups"] = group_store.group_rows(
            org_id, ns_id, b.bucket, interned, **b.names()
        )
        built.rows["access_members"] = group_store.member_rows(org_id, ns_id, interned, **b.names())
    for e in entries:
        own = docs.get(e.doc_key, [])
        if e.op is Op.WRITE:
            await _new_version(b, shard, built, e, own, keys, indexes, version)
        else:
            _head_change(b, built, e, own, keys, indexes, version)
        built.rows["sync_entries"] += [{**r, **b.ids(), **b.names()} for r in e.sync]
    return built


def _who(e: Entry) -> dict[str, Any]:
    return {c: e.head.get(c, "-") for c in ("agent", "user_id", "session_id")}


def _index(
    b: Bucket,
    built: _Built,
    e: Entry,
    content_version: int,
    group: Group,
    index: int,
    operation: str,
) -> None:
    """The postings, `chunk_terms` rows and `term_df` deltas of version `content_version`
    of `e`'s document, from `e`'s segments and contexts, under its group's `index`."""
    chunks = [
        content_postings.Chunk(
            s.chunk,
            segments.window_text(e.segments, i),
            e.contexts[i],
            ChunkMark(reason=s.hidden_reason, hidden=s.hidden),
        )
        for i, s in enumerate(e.segments)
    ]
    passages = {s.chunk: s.hidden_passage for s in e.segments}
    found = [
        p._replace(hidden_passage=passages[p.chunk])
        for p in content_postings.postings(
            org_id=b.entry.org_id,
            ns_id=b.entry.ns_id,
            doc_key=e.doc_key,
            content_version=content_version,
            group_index=index,
            chunks=chunks,
        )
    ]
    built.rows["postings"] += [p._asdict() for p in found]
    built.rows["chunk_terms"] += cb.chunk_terms(e.doc_key, found)
    counted = group.namespace_wide and not e.head.get("label_set_id")
    token = content_postings.dedup_token(
        b.entry.org_id, b.entry.ns_id, e.doc_key, content_version, operation
    )
    built.counts[token] = content_postings.term_counts(
        found, chunk_sign=int(counted), posting_sign=1
    )


async def _new_version(
    b: Bucket,
    shard: ch.ContentShardClient,
    built: _Built,
    e: Entry,
    own: Sequence[StoredHead],
    keys: source_keys.BatchKeys,
    indexes: Mapping[bytes, int],
    version: int,
) -> None:
    """A write's rows: its version's segments, postings, `chunk_terms` rows and counts,
    the vectors it reuses from the live version and the queue rows of the others, the
    rows it carries, its `live` head and the live version's `superseded` one."""
    assert e.group is not None
    org_id, ns_id = b.entry.org_id, b.entry.ns_id
    cv = cb.version_past(0 if e.over is None else e.over.content_version)
    key_no, source = keys.sealing[_address(b, e)]
    wrap_key, _ = content_seal.subkeys(source)
    doc = content_seal.new_document_key()
    ident = {**b.ids(), "doc_key": e.doc_key, "content_version": cv}
    who = {**b.names(), **_who(e)}
    sealed = segments.seal(e.segments, doc, org_id, ns_id, e.doc_key, cv)
    built.rows["segments"] += [{**ident, **who, **r} for r in sealed]
    _index(b, built, e, cv, e.group, indexes[e.group.id], f"write:{version}")
    live = _live(own)
    live_key = None if live is None else _document_key(b, live, keys)
    chunks = [
        content_vectors.NewChunk(
            s.chunk,
            embedding_text(e.contexts[i], segments.window_text(e.segments, i)),
            bool(s.hidden),
            s.hidden_passage,
        )
        for i, s in enumerate(e.segments)
    ]
    for model in b.entry.models:
        reused = await content_vectors.reuse(
            shard,
            org_id,
            ns_id,
            e.doc_key,
            model,
            live=None
            if live is None or live_key is None
            else content_vectors.Version(live.content_version, live_key),
            new=content_vectors.Version(cv, doc),
            chunks=chunks,
        )
        built.rows["vectors"] += [r for r in reused if r is not None]
        built.rows["embed_queue"] += [
            {**ident, **who, "chunk": c.chunk, "model": model}
            for c, r in zip(chunks, reused, strict=True)
            if r is None
        ]
    for table, carried in e.rows.items():
        filled = {c: ident[c] for c in cb.CARRIED[table]}
        built.rows[table] += [{**r, **b.ids(), **b.names(), **filled} for r in carried]
    head = {
        **e.head,
        **ident,
        **b.names(),
        "head_version": version,
        "state": "live",
        "writer_bucket": b.bucket,
        "source_uri": e.source_uri,
        "source_id": e.source_id,
        "access_group": e.group.id,
        "revision": e.revision,
        "content_sha256": e.content_sha256,
        "wrapped_key": content_seal.wrap(wrap_key, doc),
        "key_no": key_no,
        "enc": _sealed_head(b, e, doc, cv),
    }
    built.rows["heads"].append(cb.head_row(head))
    if live is not None:
        built.rows["heads"].append(_moved(b, live, version, "superseded"))
        built.recount = True


def _moved(
    b: Bucket, h: StoredHead, version: int, state: str, extra: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """A new head row of stored version `h`: its columns, as `extra` changes them, in
    `state`, at head version `version`."""
    return cb.head_row(
        {**h.row, **(extra or {}), **b.ids(), "head_version": version, "state": state}
    )


def _head_change(
    b: Bucket,
    built: _Built,
    e: Entry,
    own: Sequence[StoredHead],
    keys: source_keys.BatchKeys,
    indexes: Mapping[bytes, int],
    version: int,
) -> None:
    """A head change of a stored version: one head row, in the state its op writes. A
    metadata change keeps the version's rows, an access-group move included; a restore
    that carries its segments indexes them again."""
    h = _version(own, e.content_version)
    extra: dict[str, Any] = dict(e.head)
    if e.group is not None:
        extra["access_group"] = e.group.id
        built.recount |= e.group.id != bytes(h.row["access_group"])
    if e.op is Op.ERASE:
        extra["erased_hashes"] = sorted({*h.erased_hashes, *e.erased_hashes})
    if e.sealed:
        key = _document_key(b, h, keys)
        if key is None:
            raise BackendUnavailableError(
                "a document's key was not read; retry", operation="content_writer"
            )
        extra["enc"] = _sealed_head(b, e, key, e.content_version)
    state = cb.STATE_OF[e.op] or h.state
    built.rows["heads"].append(_moved(b, h, version, state, extra))
    if h.state == "live" and state != "live":
        built.recount = True
    if e.op is Op.RESTORE and e.segments and e.group is not None:
        _index(b, built, e, e.content_version, e.group, indexes[e.group.id], f"restore:{version}")


def _same_columns(rows: Sequence[Mapping[str, Any]]) -> list[list[Mapping[str, Any]]]:
    """`rows` in groups that share their columns: one insert's rows do."""
    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        groups[tuple(sorted(r))].append(r)
    return list(groups.values())


async def _insert(b: Bucket, shard: ch.ContentShardClient, built: _Built, *, erasure: bool) -> None:
    """Steps 4 to 7: the rows a version needs, in parallel, every one answered before the
    heads, the commit point; the lease re-check; the sync entries. Every send goes under
    the lease, and one left unanswered blocks the bucket (`_sends_over`)."""
    rows = built.rows
    pending: set[str] = set()
    try:
        with rmt_carry.claim_writes(b.end) as pending:
            sends = [
                shard_writes.insert(shard, table, group)
                for table in cb.BEFORE_HEADS
                if table != "term_df"
                for group in _same_columns(rows.get(table, []))
            ]
            sends += [
                shard_writes.insert(shard, "term_df", [c._asdict() for c in counts], token)
                for token, counts in built.counts.items()
                if counts
            ]
            answers = await asyncio.gather(*sends, return_exceptions=True)
            for a in answers:
                if isinstance(a, BaseException):
                    raise a
            try:
                with ch.insert_guard(content_placement.head_guard(b.entry, erasure=erasure)):
                    await shard_writes.insert(shard, "heads", rows["heads"])
            except Exception as e:
                if is_throw_if_refusal(e, content_placement.GUARD_MESSAGE):
                    await _placement_refused(b)
                raise
            b.prev_landed = True
            await _recheck(b)
            if built.recount:
                await mark_recount(shard, **b.ids(), **b.names())
            for group in _same_columns(rows.get("sync_entries", [])):
                await shard_writes.insert(shard, "sync_entries", group)
    finally:
        if pending:
            b.unanswered = _Unanswered(sorted(pending), time.monotonic())


async def _recheck(b: Bucket) -> None:
    """Step 6: the lease renewed by its name and nonce, which finds nothing once another
    take replaced the row: the batch's outcome is then unknown, and so it is when the
    renewal is not answered."""
    try:
        held = await leases.renew_writer_row(b.lease)
    except Exception as e:
        raise OutcomeUnknown() from e
    if not held:
        _buckets.pop(b.name, None)
        raise OutcomeUnknown()


async def _placement_refused(b: Bucket) -> None:
    """A head insert the placement guard refused: the namespace is dropping, restoring or
    moved. Its directory row, read again, says which; this process lets the lease go."""
    b.stopping = True
    _buckets.pop(b.name, None)
    await content_directory.read_for_write(b.entry.org, b.entry.namespace)
    raise BackendUnavailableError(
        "this namespace moved while the write ran: retry",
        operation="content_writer",
        reason="namespace_moved",
    )


def raise_for(refusal: Refusal, source_uri: str) -> None:
    """The error a caller of one document answers for `refusal`; a stale
    `expected_revision` (`conflict`) is an outcome, which raises nothing."""
    if refusal is Refusal.ERASED:
        raise DocumentErased()
    if refusal is Refusal.MOVED:
        raise HeadMoved(source_uri)
    if refusal is Refusal.HELD:
        raise LegalHoldError("a legal hold preserves this document", held=[source_uri])
    if refusal is Refusal.HOLDS_UNREADABLE:
        raise HoldsUnreadableError("this namespace's legal holds could not be read")
    if refusal is Refusal.ABSENT:
        raise NotFoundError("no such version of this document")


# -- forwarding ------------------------------------------------------------------------------


async def submit(
    entry: content_directory.Entry, entries: Sequence[Entry], *, sync: bool = True
) -> list[Refusal | None]:
    """Write `entries` of namespace `entry`, each by its bucket's writer: on this process
    when it holds the bucket's lease or takes it, else forwarded to the holder. The
    (org, namespace) are the caller's, from its token."""
    from server.knowledge.app import writer_listener

    by_bucket: dict[int, list[int]] = defaultdict(list)
    for i, e in enumerate(entries):
        by_bucket[content_directory.doc_bucket(e.doc_key, entry.writer_buckets)].append(i)
    out: list[Refusal | None] = [None] * len(entries)
    for bucket, positions in by_bucket.items():
        part = [entries[i] for i in positions]
        try:
            found = await write(entry.org, entry.namespace, bucket, part, sync=sync)
        except NotHolder as e:
            if e.pod_address is None:
                raise WriterStarting(1) from None
            found = await writer_listener.forward(
                e.pod_address, entry.org, entry.namespace, bucket, part, sync=sync
            )
        for i, r in zip(positions, found, strict=True):
            out[i] = r
    return out
