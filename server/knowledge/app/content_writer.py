"""Content namespaces' writers (docs/architecture/content-writers.md). Postgres mode only:
ClickHouse-only and Loom Lite never import this module.

Every change to a content namespace's documents, a write, a deletion, a take-back or an
erasure step, is made by the one writer of its (namespace, writer bucket): the process
that holds the bucket's lease, a row of `loom.leases` named `content-writer:<org_id>:
<ns_id>:<bucket>`. A process that does not hold it forwards the change to the holder over
the writer listener (`writer_client`), or, with no live holder, takes the lease itself,
when it runs a listener that other processes can forward to.

A take that follows a holder it did not hear from waits the lease's TTL plus the send
bound before its first insert, so the old holder's last insert has ended; a handover, or a
released row under synchronous Postgres durability, needs no wait. The new holder starts
an epoch above the bucket's last, so every head it writes sorts above the old holder's,
and closes the last batch a holder before it left unclosed. A holder renews every lease it
holds in one statement a tick, releases one it ran no batch under for an idle hour, and
releases them all at shutdown.

A batch: (1) reads the heads of its documents and refuses what an erasure removed, what
moved past the head an entry read and a stale `expected_revision`; (2) reads its keys and
its namespace's holds in one Postgres statement and refuses what a hold keeps; (3) writes
its batch log, waited, on the cell's service, while its lease is held; (4) inserts the
marker of each deleted version it restores, then every row a version needs, in parallel,
then (5) its heads, guarded by the namespace's placement, the commit point; (6) re-checks
its lease, answering `outcome_unknown` when it was lost; (7) inserts its sync entries, whose
failure is logged: the batch is committed by then. Every insert is sent under the lease
(`rmt_carry.under_lease`), and a send left unanswered keeps the bucket from running
anything else until it can no longer run. A batch whose heads did not land is closed by the
holder before its next batch or release.

The embedder returns each vector to its bucket's writer (`submit_vectors`), whose next
batch inserts it as a `vectors` row while its version's head, read in step 1, is `live`,
and drops it otherwise. Step 4 inserts a `vector_codes` row for each `vectors` row of the
batch and for each stored vector of a version it narrows, widens or restores, whose list is
assigned against the slice's centres read just before it is sent, and a bitmap row for
each principal and source its groups name (`content_vectors`), and, for an org that holds
a set, a `vector_codes_org` row under its org list (`org_lists`); the close of a batch that
did not land codes such a version again under its head's group. The writer of a
namespace's lowest bucket on a shard trains the slice's IVF centres under its lease, in a
check a batch starts, at most one every `content_training_check_seconds`, which a release
or a lost lease stops (`vector_training`), and starts its org's check beside it
(`org_lists.start_check`). A change of a namespace's bucket count (`change_buckets`) stops
every writer of the namespace first, and an operation that holds every writer lease, a
namespace erasure under a legal hold, writes its rows as batches under those leases
(`write_as_operation`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, NamedTuple, NoReturn

from server.core import (
    background,
    ch,
    content_directory,
    content_placement,
    embed_controls,
    leases,
    org_registry,
    pg,
    rmt_carry,
)
from server.core.ch_errors import is_throw_if_refusal, retry_may_pass
from server.core.content_directory import WRITER_LEASE
from server.core.errors import BackendUnavailableError, LoomServerError, NamespaceRestoring
from server.knowledge.app import (
    content_quotas,
    content_vectors,
    model_switch,
    org_lists,
    vector_training,
    writer_client,
)
from server.knowledge.app.writer_client import NamespaceMoved, OutcomeUnknown, WriterStarting
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_postings, content_seal, segments, vector_lists
from server.knowledge.domain.access_groups import Group, Interned, bitmap_rows, intern
from server.knowledge.domain.chunking import embedding_text
from server.knowledge.domain.content_batch import Embedded, Entry, Op, Refusal, StoredHead
from server.knowledge.domain.content_metering import (
    DOCUMENTS,
    WRITTEN_BYTES,
    entry_bytes,
    live_delta,
)
from server.knowledge.domain.legal_holds import (
    MAX_ACTIVE_HOLDS,
    HeldSet,
    HoldsUnreadable,
    held_set_in,
    hold_from_row,
)
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import (
    batch_logs,
    content_metering,
    content_moves,
    shard_holds,
    shard_writes,
    source_keys,
)
from server.knowledge.store import content_vectors as vector_store
from server.knowledge.store import vector_codes as code_store
from server.knowledge.store.content_postings import mark_recount
from server.knowledge.store.legal_holds import hold_owners
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)

# The lease kinds this module takes (the fault gate's census).
LEASE_KINDS: Final = ("content-writer",)
# Not a setting: one shutdown step, well inside the lifespan drains' budget. A lease still
# being released then expires on its own.
SHUTDOWN_RELEASE_S: Final = 10.0
# The writer's own answers, which `_unsent` passes as they are though their class is a
# store failure's: the lease's refusal, and a placement refusal or a restoring namespace.
_OWN_ANSWERS: Final = (WriterStarting, NamespaceMoved, NamespaceRestoring)
# Builds every bucket's batches off the event loop (`_off_loop`), one step at a time in a
# process: the GIL runs one anyway, and a burst of batches queues here instead of building
# every batch's rows at once.
_BUILDS: Final = ThreadPoolExecutor(max_workers=1, thread_name_prefix="loom-content-build")


class NotHolder(Exception):
    """Another live process holds the bucket's lease, at `pod_address` (None: unknown, or
    a process with no listener)."""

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


def operation_take_bound_s() -> float:
    """How long `take_for_operation` tries for a lease before WriterStarting, which is as
    long as its take runs for a holder that stopped before it: the row goes stale within a
    TTL of the last renewal, then the take waits what it owes (`take_wait_s`)."""
    return _ttl() + take_wait_s(None)


def operation_wait_bound_s() -> float:
    """The longest `take_for_operation` runs when no holder hands over, as with a move run:
    its tries (`operation_take_bound_s`), then one more take's wait (`take_wait_s`) for a
    row whose holder stopped just as they end. A move abort is admitted only with this much
    time left."""
    return operation_take_bound_s() + take_wait_s(None)


# Not a setting: the sends, one after another, around a bucket's last batch and in its
# release: the wait for an unanswered one before each; then the close of a batch that did
# not land, its mark, log, heads and second mark, the wait for them, and the closing record.
# What they leave out: docs/architecture/cells.md, "Deleting an org", the stop wait.
_LAST_SENDS: Final = 8


def last_log_bound_s() -> float:
    """How long after the last change queued for a bucket its writer may still append a row
    to the batch log: the batch's delay, the idle time before the release, the renewal tick
    that starts it, and `_LAST_SENDS` sends."""
    return (
        float(settings.content_writer_batch_seconds)
        + settings.content_writer_idle_release_seconds
        + _ttl() / 6
        + _LAST_SENDS * rmt_carry.send_bound_s()
    )


# A writer bucket: (org, namespace, bucket).
Key = tuple[str, str, int]


class Unclosed(NamedTuple):
    """A batch whose log was written and whose heads, or recount mark, did not land."""

    at: int  # its head version
    heads: list[dict[str, Any]]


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
    # Closed (`_close_own`) before the next batch or the release.
    unclosed: Unclosed | None = None
    used_at: float = field(default_factory=time.monotonic)
    holds_of: str = ""
    largest: int | None = None
    unanswered: _Unanswered | None = None
    stopping: bool = False
    queue: list[tuple[Entry, asyncio.Future[Refusal | None]]] = field(default_factory=list)
    vectors: list[tuple[Embedded, asyncio.Future[bool]]] = field(default_factory=list)
    # Its slice's centres, which its batches assign their code rows' lists against.
    lists: content_vectors.SliceLists = field(default_factory=content_vectors.SliceLists)
    # Its slice's training check, waiting for its time or running with the training it
    # starts, when it is its namespace's lowest bucket on the shard; when the last check
    # started (monotonic); and whether a batch landed while one ran, which another follows.
    training: asyncio.Task[None] | None = None
    training_checked: float = float("-inf")
    training_again: bool = False
    flusher: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def name(self) -> str:
        return self.lease.name

    @property
    def key(self) -> Key:
        return (self.entry.org, self.entry.namespace, self.bucket)

    def end(self) -> float:
        """The latest an insert under the lease may start (monotonic), moved by each
        renewal: a take that replaces the row waits past it."""
        return self.lease.renewed_at + self.lease.ttl_s

    def ids(self) -> dict[str, Any]:
        return {"org_id": self.entry.org_id, "ns_id": self.entry.ns_id}

    def names(self) -> dict[str, Any]:
        return {"org": self.entry.org, "namespace": self.entry.namespace}


@dataclass
class _Writers:
    """This process's writers."""

    # The buckets it holds.
    buckets: dict[Key, Bucket] = field(default_factory=dict)
    # The leases operations hold (`take_for_operation`): forwarded writes are refused.
    operations: dict[Key, leases.RowLease] = field(default_factory=dict)
    # The takes running, one per bucket.
    taking: dict[Key, asyncio.Task[Bucket]] = field(default_factory=dict)
    # An event for each running take, by lease name, set when the take ends: a handover
    # request that finds no bucket for the row waits for it (`hand_over`).
    taking_names: dict[str, asyncio.Event] = field(default_factory=dict)
    # Its address on the writer listener: without one it takes no lease.
    pod_address: str = ""
    holder: str = field(default_factory=leases.default_holder)
    renewer: asyncio.Task[None] | None = None
    # The idle releases running.
    releasing: set[asyncio.Task[None]] = field(default_factory=set)


_writers = _Writers()


def set_pod_address(address: str) -> None:
    """This process's address on its writer listener, set when the listener starts."""
    _writers.pod_address = address


def operation_holds(org: str, namespace: str, bucket: int) -> bool:
    return (org, namespace, bucket) in _writers.operations


def held_bucket(org: str, namespace: str, bucket: int) -> Bucket | None:
    """The bucket this process holds, None when it holds none or is releasing it. A lease
    whose renewal is late is still held: its batches wait for a renewal to land."""
    b = _writers.buckets.get((org, namespace, bucket))
    return b if b is not None and not b.lease.lost and not b.stopping else None


def _forget(b: Bucket) -> None:
    if _writers.buckets.get(b.key) is b:
        del _writers.buckets[b.key]
    if b.training is not None:
        # A training check, waiting for its time or running, stops with the lease.
        b.training.cancel()


# -- leases ---------------------------------------------------------------------------------


def _start_renewer() -> None:
    w = _writers
    if w.renewer is None or w.renewer.done():
        w.renewer = asyncio.create_task(_renew_loop(), name="content-writer-renewal")


async def renew_once() -> None:
    """One tick: renew every writer lease this process holds in one statement, drop the
    ones it lost, and release the ones idle past `content_writer_idle_release_seconds`, and
    those of an org a move fences (`org_registry.fenced`) once their queues are empty, which
    the move waits for before its ClickHouse fence. A lease taken while the statement runs
    is not in it, and the next tick judges it."""
    w = _writers
    buckets = list(w.buckets.values())
    operations = list(w.operations.values())
    held_leases = [b.lease for b in buckets] + operations
    renewed = await leases.renew_writer_rows([h for h in held_leases if not h.lost])
    for b in buckets:
        # A bucket released while the statement ran is no longer this process's.
        if b.name not in renewed and w.buckets.get(b.key) is b:
            b.lease.lost = True
            _forget(b)
            log.warning("content writer lease %s was taken over", b.name)
    for lease in operations:
        if lease.name not in renewed:
            lease.lost = True
    idle = time.monotonic() - settings.content_writer_idle_release_seconds
    for b in list(w.buckets.values()):
        # A fenced org's bucket goes once its queue is empty, a training of it waiting or
        # running included, which `release` stops: the move's write pause waits for it.
        due = org_registry.fenced(b.entry.org) or (b.used_at < idle and _idle(b))
        if due and not b.queue and not b.vectors and not b.stopping:
            # Apart from the renewals, which a release that waits for a send must not hold.
            task = asyncio.create_task(_release_quietly(b), name=f"content-writer-idle:{b.name}")
            w.releasing.add(task)
            task.add_done_callback(w.releasing.discard)


def _idle(b: Bucket) -> bool:
    """No training runs under `b`'s lease."""
    return b.training is None or b.training.done()


async def _release_quietly(b: Bucket) -> None:
    try:
        await release(b)
    except Exception as e:  # noqa: BLE001 — a failed release stops the renewals: the row expires
        log.warning("content writer %s: release failed: %s: %s", b.name, type(e).__name__, e)


async def _renew_loop() -> None:
    ch.set_query_tag("content_writer_renewal")
    while _writers.buckets or _writers.operations:
        try:
            await renew_once()
        except Exception as e:  # noqa: BLE001 — a failed tick must not stop the renewals
            log.warning("content writer renewal failed: %s: %s", type(e).__name__, e)
        await asyncio.sleep(_ttl() / 6)


async def take(org: str, namespace: str, bucket: int) -> Bucket:
    """Take bucket `bucket` of `namespace`'s writer lease: NotHolder when another live
    process holds it, or when this process has no listener to be forwarded to;
    WriterStarting when this process's own row outlived its bucket, a sixth of the TTL while
    the bucket is being released, else until the row expires; NamespaceMoved for a bucket
    past the namespace's count, which a sender that read the count before a change of it
    names, and for a count that changed before the row was taken. The bucket starts once its
    take's wait has passed (`ready`)."""
    entry = await content_directory.read_for_write(org, namespace)
    if bucket >= entry.writer_buckets:
        # Never taken: a held bucket past the count would refuse every write of the bucket
        # that a later change of count makes again.
        raise NamespaceMoved("this namespace's writer buckets changed: retry")
    name = lease_name(entry.org_id, entry.ns_id, bucket)
    ended = _writers.taking_names[name] = asyncio.Event()
    try:
        return await _take(entry, bucket, name)
    finally:
        ended.set()
        if _writers.taking_names.get(name) is ended:
            del _writers.taking_names[name]


async def _take(entry: content_directory.Entry, bucket: int, name: str) -> Bucket:
    """`take` of lease `name`, read from the directory row `entry`."""
    found = await leases.writer_row(name)
    if found is not None and not found.stale:
        if found.holder == _writers.holder:
            # A bucket this process is releasing, whose row goes within that release, or one
            # it let go with its row left to expire unrenewed, as a placement refusal does:
            # a write forwarded to this process would be refused.
            releasing = _bucket_named(name) is not None
            raise WriterStarting(_ttl() / 6 if releasing else found.expires_in_s)
        raise NotHolder(name, found.pod_address)
    if not _writers.pod_address:
        # No listener (content_writer_port 0): this process holds no writer lease.
        raise NotHolder(name, None)
    lease = leases.RowLease(name, ttl_s=_ttl(), holder=_writers.holder)
    if not await _take_row(lease, found):
        now = await leases.writer_row(name)
        raise NotHolder(name, None if now is None else now.pod_address)
    # A change of count may have committed and handed the row back since the first read.
    # Read while the row is held, the count is current: a change takes the lease first.
    try:
        held = await content_directory.read_for_write(entry.org, entry.namespace)
        if (held.ns_id, held.writer_buckets) != (entry.ns_id, entry.writer_buckets):
            raise NamespaceMoved("this namespace's writer buckets changed: retry")
    except BaseException:
        await _let_go(lease, found)
        raise
    b = Bucket(held, bucket, lease, starts_at=time.monotonic() + take_wait_s(found))
    _writers.buckets[b.key] = b
    _start_renewer()
    return b


async def _take_row(lease: leases.RowLease, found: leases.WriterRow | None) -> bool:
    """Take `lease`'s row over `found` (`leases.take_writer_row`). A take that raises may
    have committed, as when its answer is lost in a Postgres failover: the row is let go
    (`_let_go`) before the error is raised."""
    try:
        return await leases.take_writer_row(lease, found, _writers.pod_address)
    except BaseException:
        await _let_go(lease, found)
        raise


async def _let_go(lease: leases.RowLease, found: leases.WriterRow | None) -> None:
    """Let go of the row a take of `lease` may hold over `found`, or holds while an
    operation's take is cancelled inside its wait. Nothing ran under a row that was missing
    or released: it is released by the lease's nonce, so its next take needs no wait. A row
    taken from a holder that stopped unheard, or handed over, expires instead, keeping that
    wait."""
    if found is not None and not found.released:
        return
    try:
        await leases.release_writer_row(lease)
    except Exception as e:  # noqa: BLE001 — an unreleased row expires on its own
        log.warning(
            "content writer %s: release of an unfinished take failed: %s: %s",
            lease.name,
            type(e).__name__,
            e,
        )


async def _bucket(org: str, namespace: str, bucket: int) -> Bucket:
    """The bucket this process holds, or takes: one take at a time per bucket, which every
    write of it waits for, and none in the way of another bucket's writes."""
    key = (org, namespace, bucket)
    held = held_bucket(*key)
    if held is not None:
        return held
    task = _writers.taking.get(key)
    if task is None:
        task = asyncio.create_task(take(*key), name=f"content-writer-take:{key}")
        _writers.taking[key] = task
        task.add_done_callback(lambda _: _writers.taking.pop(key, None))
    # Shielded: a caller that gives up leaves the take to the others.
    return await asyncio.shield(task)


async def hand_over(
    name: str, holder: str, nonce: uuid.UUID, address: str
) -> tuple[int, float] | None:
    """Hand bucket `name` to the successor `holder` with `nonce` at `address`, once no batch
    runs and no send is unanswered, after its closing record: the successor's fencing token
    and what is left of the bucket's take wait, which the successor waits before its first
    insert; None when this process does not hold the bucket. A take of the row that has not
    made its bucket yet is waited for, at most half the TTL, inside the requester's wait of
    the TTL (`writer_client.ask_hand_over`)."""
    b = _bucket_named(name)
    taking = _writers.taking_names.get(name)
    if b is None and taking is not None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(taking.wait(), _ttl() / 2)
        b = _bucket_named(name)
    if b is None:
        return None
    token = await release(b, to=(holder, nonce, address))
    if token is None:
        return None
    return token, max(0.0, b.starts_at - time.monotonic())


def _bucket_named(name: str) -> Bucket | None:
    """This process's bucket of lease `name`, stopping or not."""
    return next((b for b in _writers.buckets.values() if b.name == name), None)


async def release(b: Bucket, *, to: tuple[str, uuid.UUID, str] | None = None) -> int | None:
    """Stop `b`: no new batch starts, the running one ends, every unanswered send ends; a
    batch that did not land is closed; then its closing record, and its row released (`to`
    None) or handed to `to`. One that raises first stops renewing the row all the same, so
    it expires and its next take waits the TTL plus the send bound (`take_wait_s`)."""
    b.stopping = True
    if b.training is not None and not b.training.done():
        # Stopped before the closing record: its unanswered inserts end with the batches'.
        b.training.cancel()
        await asyncio.gather(b.training, return_exceptions=True)
    async with b.lock:
        try:
            await _sends_over(b)
            if b.started:
                try:
                    if b.unclosed is not None:
                        await _close_own(b, await _shard(b))
                    await _write_log(b, batch_logs.CLOSING, b.batch, b.prev_landed, "{}")
                except WriterStarting:
                    log.warning(
                        "content writer %s: closing record not written: lease not held; "
                        "the next take writes it",
                        b.name,
                    )
                except Exception as e:  # noqa: BLE001 — the next holder writes the record
                    log.warning(
                        "content writer %s: closing record failed: %s: %s",
                        b.name,
                        type(e).__name__,
                        e,
                    )
                # The close's own inserts end before the row goes.
                await _sends_over(b)
        finally:
            _forget(b)
        if to is None:
            await leases.release_writer_row(b.lease)
            return None
        return await leases.hand_over_writer_row(b.lease, *to)


async def shut_down() -> None:
    """Release every lease this process holds, all at once, at shutdown, within
    `SHUTDOWN_RELEASE_S`: the next take of each, under synchronous durability, waits for
    nothing."""
    w = _writers
    releases = [_release_quietly(b) for b in w.buckets.values() if not b.stopping]
    if releases or w.releasing:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*releases, *w.releasing, return_exceptions=True),
                SHUTDOWN_RELEASE_S,
            )
    if w.renewer is not None:
        w.renewer.cancel()


async def take_for_operation(
    org: str,
    namespace: str,
    bucket: int,
    *,
    entry: content_directory.Entry | None = None,
    waited: bool = False,
) -> leases.RowLease:
    """The lease of bucket `bucket` for an operation that needs the namespace's writers
    stopped (a move, a restore, a bucket-count change, a namespace erasure): handed over by
    each live holder the row names, asked once each, or taken once the row expired or was
    released. Either way the operation then waits what is left of the wait the row's take
    owes (`hand_over`, `take_wait_s`), unless it has `waited` out every writer of the
    namespace already, as an org deletion past its stop wait has. Cancelled inside that
    wait, it stops renewing the lease and lets the row go as a failed take does
    (`_let_go`). WriterStarting when it got neither within twice the TTL plus the send
    bound. The operation hands it back with `hand_back`. `entry` is the namespace's row as
    the operation read it, which a restore that already set it `restoring` passes; without
    it the row is read for a write."""
    w = _writers
    if entry is None:
        entry = await content_directory.read_for_write(org, namespace)
    name = lease_name(entry.org_id, entry.ns_id, bucket)
    lease = leases.RowLease(name, ttl_s=_ttl(), holder=w.holder)
    # A row under the operation's own nonce is a handover whose answer was lost: it expires.
    asked = {lease.nonce}
    deadline = time.monotonic() + operation_take_bound_s()
    while time.monotonic() < deadline:
        found = await leases.writer_row(name)
        wait_s: float | None = None
        if found is None or found.stale:
            if await _take_row(lease, found):
                wait_s = take_wait_s(found)
        elif found.pod_address and found.nonce not in asked:
            # A write's take can win the row after the operation read it: its holder is
            # asked too.
            asked.add(found.nonce)
            handed = await writer_client.ask_hand_over(found.pod_address, lease, w.pod_address)
            if handed is not None:
                lease.token, wait_s = handed
                lease.renewal_landed(time.monotonic())
        if wait_s is not None:
            if waited:
                wait_s = 0.0
            key = (org, namespace, bucket)
            w.operations[key] = lease
            _start_renewer()
            try:
                await asyncio.sleep(wait_s)
            except BaseException:
                # Cancelled inside the wait, before the operation ran anything: the lease is
                # no longer renewed, and its row is let go as a failed take's is.
                if w.operations.get(key) is lease:
                    del w.operations[key]
                await _let_go(lease, found)
                raise
            return lease
        await asyncio.sleep(1)
    raise WriterStarting(_ttl())


async def hand_back(org: str, namespace: str, buckets: Iterable[int]) -> None:
    """An operation's leases of `buckets` released: the next write takes each, under a new
    epoch. Every lease stops being renewed before the first release: a cancel among the
    releases leaves the rest to expire, not renewed for as long as the process lives. A
    release that fails is logged, and its row expires."""
    held = [_writers.operations.pop((org, namespace, b), None) for b in buckets]
    for lease in held:
        if lease is None:
            continue
        try:
            await leases.release_writer_row(lease)
        except Exception as e:  # noqa: BLE001 — an unreleased lease expires on its own
            log.warning(
                "content writer %s: hand-back failed: %s: %s", lease.name, type(e).__name__, e
            )


@contextlib.asynccontextmanager
async def operation_leases(
    org: str,
    namespace: str,
    buckets: Iterable[int],
    *,
    entry: content_directory.Entry | None = None,
    waited: bool = False,
) -> AsyncIterator[list[leases.RowLease]]:
    """The leases of `buckets` of `namespace`, in their order, all taken at once for an
    operation (`take_for_operation`, which takes `entry` and `waited`), so it waits for its
    slowest take alone, and handed back when the block ends. Every take ends before any
    failure is raised, so each lease taken is handed back."""
    taken: list[int] = []

    async def take_one(bucket: int) -> leases.RowLease:
        lease = await take_for_operation(org, namespace, bucket, entry=entry, waited=waited)
        taken.append(bucket)
        return lease

    try:
        found = await asyncio.gather(*map(take_one, buckets), return_exceptions=True)
        _raise_first(found)
        yield [f for f in found if isinstance(f, leases.RowLease)]
    finally:
        await hand_back(org, namespace, taken)


async def write_as_operation(
    entry: content_directory.Entry, held: Sequence[leases.RowLease], entries: Sequence[Entry]
) -> list[Refusal | None]:
    """Write `entries` of namespace `entry` while an operation holds every writer lease of
    it, `held` in bucket order (`operation_leases`): each bucket's part is one batch under
    the operation's lease, in an epoch it opens as a take does, which the bucket's next
    holder closes. So its rows reach the batch log a restore replays. Each entry's refusal,
    or None for written."""
    parts: dict[int, list[int]] = defaultdict(list)
    for i, e in enumerate(entries):
        parts[content_directory.doc_bucket(e.doc_key, entry.writer_buckets)].append(i)
    out: list[Refusal | None] = [None] * len(entries)
    for bucket, part in sorted(parts.items()):
        b = Bucket(entry, bucket, held[bucket])
        try:
            await _open_epoch(b, await _shard(b))
            results, _, plan = await _plan(b, [entries[i] for i in part], [])
            if plan is not None:
                await _commit(b, plan.shard, plan.built, plan.version, erasure=plan.erasure)
        finally:
            # Every send ends before the lease is handed back, a failed one's included.
            await _sends_over(b)
        for i, r in zip(part, results, strict=True):
            out[i] = r
    return out


async def change_buckets(org: str, namespace: str, count: int) -> content_directory.Entry:
    """Change `namespace`'s writer-bucket count to `count`. Every writer lease of the
    namespace is handed to this operation (`take_for_operation`), all at once, so the
    namespace waits for its slowest take alone; then each old bucket's last epoch is
    closed, as a take closes it; then one Postgres transaction writes the new count and a
    released lease row for each new bucket (`set_writer_buckets`), and only then are the
    old buckets' leases released. Each bucket's next holder starts above the namespace's
    highest epoch (`_open_epoch`). The row as written; ShardRefused for a count the
    namespace cannot take, or while a move of it is unfinished, before any lease is
    taken (`bucket_plan`)."""
    entry = await content_directory.read_for_write(org, namespace)
    await content_directory.bucket_plan(entry, count)

    async def close(bucket: int, lease: leases.RowLease) -> None:
        stopped = Bucket(entry, bucket, lease)
        try:
            await _open_epoch(stopped, await _shard(stopped))
        finally:
            # The close's own inserts end before the lease is handed back, a failed
            # close's too.
            await _sends_over(stopped)

    async with operation_leases(org, namespace, range(entry.writer_buckets)) as held:
        # Every close ends before a lease is handed back, a failed one's included.
        closes = map(close, range(entry.writer_buckets), held)
        _raise_first(await asyncio.gather(*closes, return_exceptions=True))
        async with content_directory.writing() as w:
            changed = await content_directory.set_writer_buckets(w, entry, count)
    return changed


def _raise_first(answers: Iterable[object]) -> None:
    """Raise the first error of `answers`."""
    for a in answers:
        if isinstance(a, BaseException):
            raise a


# -- starting a bucket ---------------------------------------------------------------------


async def ready(b: Bucket, wait_s: float) -> None:
    """Wait out `b`'s take, then start its epoch: WriterStarting when that is more than
    `wait_s` away, once `b`'s release began, which may already have let the row go to a
    holder that waits for nothing, or when its lease was lost before it started. A start
    that fails sent none of the batch: a store's failure answers as `_unsent` says, and the
    next call starts the bucket again."""
    if b.stopping:
        raise WriterStarting(_ttl() / 6)
    left = b.starts_at - time.monotonic()
    if left > wait_s:
        raise WriterStarting(left)
    if left > 0:
        await asyncio.sleep(left)
    if not b.started:
        if not b.lease.held:
            raise WriterStarting(_ttl() / 6)
        with _unsent(b, "start"), ch.without_quota_key():
            await _sends_over(b)
            await _start(b)


async def _start(b: Bucket) -> None:
    """The namespace's `placement` row, then the bucket's new epoch (`_open_epoch`)."""
    shard = await _shard(b)
    if b.entry.state == "active":
        # The `placement` row its creation may have failed to insert: the same row again,
        # read from the directory at this take, changes nothing.
        await content_placement.insert(shard, [content_placement.placed_row(b.entry)])
    await _open_epoch(b, shard)
    owners = await hold_owners(b.entry.org, [b.entry.namespace])
    b.holds_of = owners.get(b.entry.namespace, b.entry.namespace)
    # The org's usage, which its batches check their quotas against (`content_quotas`).
    await content_quotas.prime(b.entry.org)
    b.started = True


async def _open_epoch(b: Bucket, shard: ch.ContentShardClient) -> None:
    """The bucket's new epoch, inserted before any other row of it, above every epoch of
    every bucket of the namespace on the shard: a change of bucket count gives a bucket
    documents whose heads another bucket wrote, and the new holder's heads sort above
    them. Around it, what the holders before it left open is closed (`close_epoch`,
    `close_batch`). The bucket's largest index, which the holder interns above, is read
    before `close_batch`, which interns too."""
    last = await shard_writes.epochs(shard, b.entry.org_id, b.entry.ns_id, b.bucket)
    epoch = last.top + 1
    unclosed = await close_epoch(b, shard, last.own, epoch) if last.own else None
    with _sending(b):
        await shard_writes.insert(
            shard,
            "writer_epochs",
            [{**b.ids(), **b.names(), "writer_bucket": b.bucket, "epoch": epoch}],
        )
    b.epoch, b.batch, b.prev_landed = epoch, 0, True
    b.largest = await group_store.largest_index(shard, b.entry.org_id, b.entry.ns_id, b.bucket)
    if unclosed is not None:
        await close_batch(b, shard, unclosed, last.own)


async def close_epoch(
    b: Bucket, shard: ch.ContentShardClient, own: int, epoch: int
) -> batch_logs.Log | None:
    """Close the bucket's newest epoch, `own`, before `b` inserts its own, `epoch`, by the
    bucket's newest batch log row below `epoch`:

    - a batch row: a holder stopped before it closed that batch, which is returned for
      `close_batch` once `epoch` is in;
    - a closing row of `own`: nothing is open;
    - a closing row of an older epoch, or none: `own` holds no row, and gets a closing row
      at its batch 0 (`_end_epoch`). With none, the rows expired (the table's TTL), so
      whether the last batch landed is unknown, and the namespace is first marked for the
      recount: that batch's `term_df` deltas may have landed without its heads, or its heads
      without its mark.

    Before `epoch` is in, so a take that fails reads the same epochs again."""
    cell = ch.get_client()
    below = cb.head_version(epoch, 0)
    last = await batch_logs.newest_below(cell, b.entry.org_id, b.entry.ns_id, b.bucket, below)
    if last is not None and last.kind == batch_logs.BATCH:
        return last
    if last is None:
        with _sending(b):
            await mark_recount(shard, **b.ids(), **b.names())
    if last is None or cb.epoch_of(last.head_version) < own:
        await _end_epoch(b, own)
    return None


async def close_batch(
    b: Bucket, shard: ch.ContentShardClient, last: batch_logs.Log, own: int
) -> None:
    """Close the batch of `last`, which a holder before `b` left open: mark the namespace
    for the recount, as `close_epoch` does with no row; when the batch did not land, code
    again the versions it left coded under another group (`_recode_unlanded`) and give it
    its `withdrawn` heads at batch 0 of `b`'s epoch; then write its closing record, and when
    `last` is older than `own`, the bucket's epoch before `b`'s, the closing row of `own`
    (`_end_epoch`)."""
    close_at = cb.head_version(b.epoch, 0)
    heads = await _off_loop(cb.heads_of, last.payload)
    outcome = await _outcome(b, shard, heads, last.head_version, close_at)
    with _sending(b):
        await mark_recount(shard, **b.ids(), **b.names())
    await _recode_unlanded(b, shard, outcome.live)
    with _sending(b):
        if await _insert_heads(b, shard, outcome.withdrawn):
            await _placement_refused(b)
    text = cb.payload({"heads": outcome.withdrawn})
    closing = _log_row(b, last.head_version, batch_logs.CLOSING, outcome.landed, text)
    await _send_log(b, closing)
    if cb.epoch_of(last.head_version) < own:
        await _end_epoch(b, own)


async def _end_epoch(b: Bucket, own: int) -> None:
    """A closing row at batch 0 of epoch `own`, which holds no row: a batch row its holder
    lands there past its lease sits above it, and a replay skips it."""
    await _send_log(b, _log_row(b, cb.head_version(own, 0), batch_logs.CLOSING, True, "{}"))


class _Outcome(NamedTuple):
    """What a close finds of a batch it closes (`_outcome`)."""

    landed: bool
    # The heads that close a batch that did not land.
    withdrawn: list[dict[str, Any]]
    # Its live heads of versions that have a head of their own, whose code rows it may
    # have moved (`_recode_unlanded`).
    live: list[Mapping[str, Any]]


async def _outcome(
    b: Bucket,
    shard: ch.ContentShardClient,
    heads: Sequence[Mapping[str, Any]],
    batch_at: int,
    close_at: int,
) -> _Outcome:
    """Whether the batch at head version `batch_at`, whose head rows were `heads`, landed:
    the shard holds a head of `batch_at`, read under sequential consistency, or it wrote no
    head (returned vectors of versions that were live, or carries, alone, which a replay may
    insert again). One that did not comes with the `withdrawn` heads, at head version
    `close_at`, that close it, and with its live heads."""
    wanted = [cb.version_of(h) for h in heads]
    if not wanted:
        return _Outcome(True, [], [])
    found = await shard_writes.versions_held(shard, b.entry.org_id, b.entry.ns_id, wanted)
    if any(found.get(v) == batch_at for v in wanted):
        return _Outcome(True, [], [])
    live = [h for h in heads if h["state"] == "live" and cb.version_of(h) in found]
    return _Outcome(False, cb.withdrawn(heads, found, close_at), live)


async def _close_own(b: Bucket, shard: ch.ContentShardClient) -> None:
    """Close `b`'s unclosed batch once its sends can no longer run: mark the namespace for
    the recount, since its `term_df` deltas may have landed; then, when it did not land,
    code again the versions it left coded under another group (`_recode_unlanded`) and
    commit its `withdrawn` heads as a batch of their own."""
    unclosed = b.unclosed
    assert unclosed is not None
    version = await _next_version(b, shard)
    outcome = await _outcome(b, shard, unclosed.heads, unclosed.at, version)
    # The mark first: a re-check that raises once the withdrawn heads landed leaves no
    # unclosed batch to send it.
    with _sending(b):
        await mark_recount(shard, **b.ids(), **b.names())
    # Before the withdrawn heads: until they land the batch stays unclosed, and a close
    # that fails here runs again whole.
    await _recode_unlanded(b, shard, outcome.live)
    if outcome.withdrawn:
        await _commit(b, shard, _Built(rows={"heads": outcome.withdrawn}), version)
    b.unclosed = None
    b.prev_landed = b.prev_landed or outcome.landed


async def _shard(b: Bucket) -> ch.ContentShardClient:
    """The client of `b`'s shard, on its warehouse's writer service as the warehouse's row
    names it now."""
    return await content_directory.writer_client(b.entry.shard_of_bucket(b.bucket))


async def _sends_over(b: Bucket) -> None:
    """Wait until every send `b` left unanswered can no longer run."""
    while b.unanswered is not None:
        u = b.unanswered
        shard = await _shard(b)
        if await rmt_carry.unanswered_over(shard, u.ids, u.noticed):
            b.unanswered = None
            return
        await asyncio.sleep(1)


@contextlib.contextmanager
def _unsent(b: Bucket, step: str) -> Iterator[None]:
    """A store failure (`_store_failed`) of `step`, which runs before the batch's log and
    so has sent none of its entries, answers WriterStarting with the store's own wait, at
    least 1 s, and the next call runs the step again. Any other failure, a refusal or a
    bug, raises as it is, as do the writer's own answers (`_OWN_ANSWERS`)."""
    try:
        yield
    except _OWN_ANSWERS:
        raise
    except Exception as e:
        if not _store_failed(e):
            raise
        # The error is logged here: the answer names only writer_starting.
        log.warning("content writer %s: %s failed: %s: %s", b.name, step, type(e).__name__, e)
        wait = e.extra.get("retry_after_s") if isinstance(e, LoomServerError) else None
        raise WriterStarting(wait or 1) from e


def _store_failed(e: Exception) -> bool:
    """Whether `e` says a store could not answer now, which a retry may pass: ClickHouse
    past a deadline, unreachable, busy or in a state of its own that clears
    (`retry_may_pass`), a Postgres outage, or a close whose own outcome is unknown."""
    return (
        retry_may_pass(e)
        or isinstance(e, (OutcomeUnknown, pg.PostgresUnavailableError))
        or pg.is_outage(e)
    )


@contextlib.contextmanager
def _sending(b: Bucket) -> Iterator[None]:
    """Inserts under `b`'s lease (`rmt_carry.claim_writes`): a send the server left
    unanswered keeps the bucket from running anything else until it can no longer run
    (`_sends_over`)."""
    pending: set[str] = set()
    try:
        with rmt_carry.claim_writes(b.end) as pending:
            yield
    finally:
        if pending:
            earlier = [] if b.unanswered is None else b.unanswered.ids
            b.unanswered = _Unanswered([*earlier, *sorted(pending)], time.monotonic())


async def _write_log(b: Bucket, kind: str, batch: int, prev_landed: bool, text: str) -> None:
    await _send_log(b, _log_row(b, cb.head_version(b.epoch, batch), kind, prev_landed, text))


def _log_row(b: Bucket, at: int, kind: str, prev_landed: bool, text: str) -> batch_logs.Log:
    """`b`'s batch log row at head version `at`."""
    now = datetime.now(UTC).replace(tzinfo=None)
    e = b.entry
    return batch_logs.Log(e.org_id, e.ns_id, e.org, b.bucket, at, kind, prev_landed, text, now)


async def _send_log(b: Bucket, row: batch_logs.Log) -> None:
    """Write `row` on the cell's batch log, each attempt, a retry's included, only while
    `b`'s lease is held (`_refuse_unless_held`)."""
    with ch.checked_attempts(lambda: _refuse_unless_held(b)):
        await batch_logs.write(ch.get_client(), row)


def _refuse_unless_held(b: Bucket) -> None:
    """WriterStarting unless `b`'s last renewal landed within half the TTL. A late renewal
    keeps the bucket: its next batch runs once one lands."""
    if not b.lease.held:
        raise WriterStarting(_ttl() / 6)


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
    `content_writer_start_wait_seconds`. NamespaceMoved for an entry of another bucket."""
    b = await _ready(org, namespace, bucket, [e.doc_key for e in entries])
    return await _write_on(b, entries, sync=sync)


async def take_vectors(
    org: str, namespace: str, bucket: int, vectors: Sequence[Embedded]
) -> list[bool]:
    """Insert `vectors`, every one of writer bucket `bucket` of `namespace`, in the bucket's
    next batch on this process: whether each landed, False for one whose version's head
    was no longer `live`. Raises as `write` does."""
    b = await _ready(org, namespace, bucket, [v.doc_key for v in vectors])
    return await _vectors_on(b, vectors)


async def hold(org: str, namespace: str, bucket: int) -> Bucket:
    """Writer bucket `bucket` of `namespace` taken and started on this process before
    anything is written to it. Raises as `write` does."""
    return await _ready(org, namespace, bucket, ())


async def _ready(org: str, namespace: str, bucket: int, doc_keys: Sequence[bytes]) -> Bucket:
    """The bucket's writer on this process, started, for changes to `doc_keys` (`write`
    says what it raises)."""
    if operation_holds(org, namespace, bucket):
        raise WriterStarting(_ttl())
    b = await _bucket(org, namespace, bucket)
    _check_bucket(b, doc_keys)
    async with b.lock:
        await ready(b, float(settings.content_writer_start_wait_seconds))
    return b


def _check_bucket(b: Bucket, doc_keys: Iterable[bytes]) -> None:
    """Refuse a change to a document of another bucket: its sender placed it by a bucket
    count read before a change of it. A holder's count is current: a change takes every
    lease of the namespace from its holder first, and a take reads the count again once it
    holds the row (`take`)."""
    count = b.entry.writer_buckets
    if any(content_directory.doc_bucket(k, count) != b.bucket for k in doc_keys):
        raise NamespaceMoved("this namespace's writer buckets changed: retry")


async def _write_on(b: Bucket, entries: Sequence[Entry], *, sync: bool) -> list[Refusal | None]:
    if not sync and not any(e.erasure for e in entries):
        return await _queued(b, entries)
    async with b.lock:
        return await run(b, list(entries))


async def _queued(b: Bucket, entries: Sequence[Entry]) -> list[Refusal | None]:
    """`entries` written by the bucket's next batch, run `content_writer_batch_seconds`
    after the first entry queued since the last one."""
    loop = asyncio.get_running_loop()
    futures: list[asyncio.Future[Refusal | None]] = [loop.create_future() for _ in entries]
    b.queue.extend(zip(entries, futures, strict=True))
    _schedule(b)
    return list(await asyncio.gather(*futures))


async def _vectors_on(b: Bucket, vectors: Sequence[Embedded]) -> list[bool]:
    """`vectors` inserted by the bucket's next batch, as queued entries are: whether each
    landed."""
    loop = asyncio.get_running_loop()
    futures: list[asyncio.Future[bool]] = [loop.create_future() for _ in vectors]
    b.vectors.extend(zip(vectors, futures, strict=True))
    _schedule(b)
    return list(await asyncio.gather(*futures))


def _schedule(b: Bucket) -> None:
    if b.flusher is None or b.flusher.done():
        b.flusher = asyncio.create_task(_flush(b), name=f"content-writer-batch:{b.name}")


async def _flush(b: Bucket) -> None:
    # A change queued while a batch runs finds this task running (`_schedule`), so it runs
    # the next batch too: nothing else would start it.
    while b.queue or b.vectors:
        await asyncio.sleep(float(settings.content_writer_batch_seconds))
        async with b.lock:
            queued, b.queue = b.queue, []
            returned, b.vectors = b.vectors, []
            try:
                results, landed = await _batch(b, [e for e, _ in queued], [v for v, _ in returned])
            except Exception as e:  # noqa: BLE001 — every queued caller gets the batch's error
                for f in [f for _, f in queued] + [v for _, v in returned]:
                    if not f.done():
                        f.set_exception(e)
                continue
            # A caller that gave up cancelled its future.
            for (_, f), r in zip(queued, results, strict=True):
                if not f.done():
                    f.set_result(r)
            for (_, v), lands in zip(returned, landed, strict=True):
                if not v.done():
                    v.set_result(lands)


async def run(b: Bucket, entries: list[Entry]) -> list[Refusal | None]:
    """One batch of `entries` under `b`'s lock (`_batch`): each entry's refusal, or None
    for written."""
    results, _ = await _batch(b, entries, [])
    return results


async def _batch(
    b: Bucket, entries: list[Entry], vectors: list[Embedded]
) -> tuple[list[Refusal | None], list[bool]]:
    """One batch of `entries` and of the returned `vectors` under `b`'s lock, erasure steps
    first: each entry's refusal, or None for written, and whether each vector landed.
    Before its log is written it has sent none of its entries (`_plan`), and a store's
    failure answers as `_unsent` says. Raises, having written nothing, when the batch log
    is not written; OutcomeUnknown when the lease was lost by the head insert."""
    order = sorted(range(len(entries)), key=lambda i: not entries[i].erasure)
    # The writer's statements are its own work, though a synchronous write's batch runs in
    # its caller's task: with no quota key, a shard whose search service is its writer's
    # meters none of them as the caller's search CPU.
    with ch.without_quota_key():
        with _unsent(b, "batch"):
            results, landed, plan = await _plan(b, [entries[i] for i in order], vectors)
        if plan is not None:
            # A read of the org's usage that lands from here on may count the batch.
            read_before = content_quotas.last_read(b.entry.org)
            await _commit(b, plan.shard, plan.built, plan.version, erasure=plan.erasure)
            content_quotas.committed(
                b.entry.org, plan.documents, plan.wrote, read_before=read_before
            )
            _observe_vectors(b, plan.kept)
            _check_training(b, plan.shard)
    out: list[Refusal | None] = [None] * len(entries)
    for i, r in zip(order, results, strict=True):
        out[i] = r
    return out, landed


class _Plan(NamedTuple):
    """What a batch commits once its log is written: its rows at head version `version`,
    whether it is an erasure step's alone, the returned vectors that land, and what it adds
    to its namespace's live documents and the text bytes it writes, its `metering` rows'."""

    shard: ch.ContentShardClient
    built: _Built
    version: int
    erasure: bool
    kept: list[Embedded]
    documents: int
    wrote: int


async def _plan(
    b: Bucket, ordered: list[Entry], vectors: list[Embedded]
) -> tuple[list[Refusal | None], list[bool], _Plan | None]:
    """A batch's steps before its log, none of which sends its entries: the close of the
    bucket's unclosed batch, the directory refresh, steps 1 and 2 and the rows. Each
    entry's refusal, whether each vector lands, and what to commit, None for nothing."""
    await _sends_over(b)
    if b.stopping:
        raise WriterStarting(_ttl() / 6)
    _refuse_unless_held(b)
    b.used_at = time.monotonic()
    shard = await _shard(b)
    if b.unclosed is not None:
        await _close_own(b, shard)
    await _refresh(b)
    # Step 1: the heads, of the returned vectors' documents too.
    wanted = {e.doc_key for e in ordered} | {k for e in ordered for k, _ in e.built_from}
    heads = await _heads(b, shard, wanted | {v.doc_key for v in vectors})
    docs = cb.by_document(heads)
    results = cb.check(ordered, heads)
    # Step 2: the keys and the holds, in one statement.
    keys, holds = await _keys(
        b, shard, [e for e, r in zip(ordered, results, strict=True) if r is None], docs
    )
    for i, e in enumerate(ordered):
        if results[i] is None:
            results[i] = cb.held(e, docs.get(e.doc_key, []), holds)
        if results[i] is None and _key_gone(b, e, docs.get(e.doc_key, []), keys):
            results[i] = Refusal.ERASED  # its source's keys were deleted
    # Before any insert: what would take the org past a quota.
    for i, refusal in content_quotas.refused(b.entry.org, ordered, results, docs).items():
        results[i] = refusal
    todo = [e for e, r in zip(ordered, results, strict=True) if r is None]
    # The models of the row `_refresh` just read: a switch narrows them within the
    # directory cache's bound.
    landed = cb.landing(vectors, heads, b.entry.models)
    if not todo and not any(landed):
        return results, landed, None
    version = await _next_version(b, shard)
    landing = [v for v, k in zip(vectors, landed, strict=True) if k]
    built = await _build(b, shard, todo, docs, keys, version, landing)
    written = built.rows["heads"]
    landed = cb.landing(vectors, heads, b.entry.models, written)
    kept = [v for v, k in zip(vectors, landed, strict=True) if k]
    built.rows["vectors"] += [_vector_row(b, v) for v in kept]
    built.unembedded.subtract(v.model for v in kept)
    documents = live_delta(heads, written)
    wrote = sum(entry_bytes(e) for e in todo)
    built.rows["metering"] += _metering(b, built.unembedded, documents, wrote)
    built.metering_token = f"metering:{b.entry.org_id}:{b.entry.ns_id}:{b.bucket}:{version}"
    again = vector_lists.recoded(written, heads)
    await _code(b, shard, built, again, vector_lists.group_of(written, heads))
    erasure = bool(todo) and all(e.erasure for e in todo)
    return results, landed, _Plan(shard, built, version, erasure, kept, documents, wrote)


def check_training_now(b: Bucket, shard: ch.ContentShardClient) -> None:
    """Start a training check of `b`'s slice as a batch starts one, without waiting out
    `content_training_check_seconds` since the last (`_check_training`)."""
    b.training_checked = float("-inf")
    _check_training(b, shard)


def _check_training(b: Bucket, shard: ch.ContentShardClient) -> None:
    """Start a training check of `b`'s slice (`_training_check`) when `b` is its namespace's
    lowest bucket on the shard; a check that waits for its time reads this batch's rows,
    and one that runs is followed by another."""
    shard_id = b.entry.shard_of_bucket(b.bucket)
    if b.bucket != vector_training.lowest_bucket(b.entry, shard_id):
        return
    if not _idle(b):
        b.training_again = True
        return
    # A task of the process's own: a training belongs to no request.
    b.training = background.detached_task(
        _training_check(b, shard, shard_id), name=f"content-writer-training:{b.name}"
    )


async def _training_check(b: Bucket, shard: ch.ContentShardClient, shard_id: int) -> None:
    """`b`'s training check (`vector_training.run`), once `content_training_check_seconds`
    have passed since the last one started, and once more after a check during which a
    batch landed. A batch inside that window leaves its check for the window's end, so the
    rows that landed then are looked at though no batch follows."""
    while True:
        interval = float(settings.content_training_check_seconds)
        wait = b.training_checked + interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        b.training_again = False
        b.training_checked = time.monotonic()
        trainer = vector_training.Trainer(
            b.entry,
            shard_id,
            shard,
            b.lease.nonce,
            lambda: _sending(b),
            lambda: b.lease.held and not b.stopping,
        )
        await vector_training.run(trainer)
        # The org's lists are checked beside its slices, under the org's own lease.
        org_lists.start_check(b.entry)
        if not b.training_again:
            return


def _metering(
    b: Bucket, unembedded: Mapping[str, int], documents: int, wrote: int
) -> list[dict[str, Any]]:
    """The batch's `metering` rows, each a measure it moves: its namespace's running counts
    of chunks without a vector, one a model
    (docs/architecture/content-shards.md#unembedded-chunks), and of its live documents,
    signed deltas; and the text bytes it writes in the hour
    (docs/architecture/content-shards.md#metering)."""
    e = b.entry
    counts = [
        *((vector_store.unembedded_metric(model), n) for model, n in sorted(unembedded.items())),
        (DOCUMENTS, documents),
    ]
    rows = [
        content_metering.count_row(e.org_id, e.ns_id, e.org, e.namespace, metric, n)
        for metric, n in counts
        if n
    ]
    if wrote:
        rows.append(
            content_metering.row(e.org_id, e.ns_id, e.org, e.namespace, WRITTEN_BYTES, wrote)
        )
    return rows


def _vector_row(b: Bucket, v: Embedded) -> dict[str, Any]:
    return vector_store.vector_row(
        b.entry.org_id,
        b.entry.ns_id,
        v.doc_key,
        v.content_version,
        v.chunk,
        v.model,
        v.values,
        v.scale,
        v.input_hmac,
        hidden=v.hidden,
        hidden_passage=v.hidden_passage,
    )


def _observe_vectors(b: Bucket, landed: Sequence[Embedded]) -> None:
    """Time each version whose vectors under the serving model a batch committed, from its
    write: its content version is the writer's clock then. One sample a version a batch, so
    a version whose vectors come back over several batches gives one each: a batch's lag,
    not a document's visibility, which is the newest `ins_time` of its `vectors` rows."""
    serving = b.entry.models[:1]
    now = time.time_ns()
    for _, content_version in {v.version for v in landed if v.model in serving}:
        metrics.record_content_vector_lag((now - content_version) / 1e9)


async def _refresh(b: Bucket) -> None:
    """`b`'s directory row as this process caches it now, so a change of model that
    started or flipped since the take reaches its queued chunks within the cache's bound.
    A row of another `ns_id` or generation leaves the take's: the head guard decides. A row
    of another writer-bucket count, which only a stale cache holds, leaves it too: the take
    read its count while it held the row, and a change of count takes every lease first."""
    found = (await content_directory.resolve(b.entry.org, [b.entry.namespace])).placed
    entry = found.get(b.entry.namespace)
    if entry is not None and (entry.ns_id, entry.generation, entry.writer_buckets) == (
        b.entry.ns_id,
        b.entry.generation,
        b.entry.writer_buckets,
    ):
        b.entry = entry


async def _next_version(b: Bucket, shard: ch.ContentShardClient) -> int:
    """The head version of `b`'s next batch: past the last batch number, in a new epoch."""
    if b.batch >= cb.LAST_BATCH:
        await _next_epoch(b, shard)
    return cb.head_version(b.epoch, b.batch + 1)


async def _next_epoch(b: Bucket, shard: ch.ContentShardClient) -> None:
    """A holder past the last batch number closes its epoch and starts the next."""
    await _write_log(b, batch_logs.CLOSING, b.batch, b.prev_landed, "{}")
    with _sending(b):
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
        c = shard if shard_id == own else await content_directory.writer_client(shard_id)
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
    b: Bucket,
    shard: ch.ContentShardClient,
    entries: Sequence[Entry],
    docs: Mapping[bytes, list[StoredHead]],
) -> tuple[source_keys.BatchKeys, HeldSet | None]:
    """Step 2: the key that seals each write's new version, the keys of the stored versions
    the batch opens (the live version a write reuses vectors from, the version a sealed
    metadata change or a carry of per-document rows seals under), the namespace's active
    holds and, for a batch whose chunks hold keys, the org's speaker key, in one statement;
    a new address's key, made by Postgres, in one more. A stored version whose source key is
    gone opens through a legal hold's `held_keys` row on the shard, read only when there is
    one. Holds None: more were active than a build takes, or one did not parse, so every
    document is held."""
    addresses = {_address(b, e) for e in entries if e.op is Op.WRITE}
    opened: list[StoredHead] = []
    for e in entries:
        own = docs.get(e.doc_key, [])
        if e.op is Op.WRITE and (live := _live(own)) is not None:
            opened.append(live)
        elif e.op is not Op.WRITE and (e.sealed or cb.carries_document_rows(e)):
            opened.append(_version(own, e.content_version))
    if not entries:
        return source_keys.BatchKeys({}, {}, []), None
    async with pg.connection() as conn:
        found = await source_keys.batch_keys(
            conn,
            b.entry.org,
            addresses,
            {_key_ref(b, h) for h in opened},
            b.holds_of or b.entry.namespace,
            speaker=any(s.keys for e in entries for s in e.segments),
        )
    missing = addresses - found.sealing.keys()
    if missing:
        async with pg.transaction() as conn:
            found.sealing.update(await source_keys.writer_keys(conn, b.entry.org, missing))
    gone = {
        (h.doc_key, h.content_version)
        for h in opened
        if h.row["wrapped_key"] and _key_ref(b, h) not in found.read
    }
    if gone:
        found.held.update(await shard_holds.held_document_keys(b.entry, shard, gone))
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
    """The document key of stored version `h`: under its source key, or kept by a legal
    hold's `held_keys` row; None when neither was read."""
    if not h.row["wrapped_key"]:
        return None
    source = keys.read.get(_key_ref(b, h))
    if source is None:
        return keys.held.get((h.doc_key, h.content_version))
    wrap_key, _ = content_seal.subkeys(source)
    return content_seal.unwrap(wrap_key, bytes(h.row["wrapped_key"]))


def _key_gone(b: Bucket, e: Entry, own: Sequence[StoredHead], keys: source_keys.BatchKeys) -> bool:
    """Whether a key `e` needs was not read, its source's keys deleted: the key that seals a
    write's new version, or the key of the stored version a sealed head change or a carry of
    per-document rows seals under. A carry's per-document rows go onto a version whose key
    opens, sealed columns or not: they belong to its text. An erasure step needs none."""
    if e.op is Op.WRITE:
        return _address(b, e) not in keys.sealing
    if e.erasure or not (e.sealed or cb.carries_document_rows(e)):
        return False
    return _document_key(b, _version(own, e.content_version), keys) is None


def _sealed_head(b: Bucket, e: Entry, key: content_seal.DocumentKey, content_version: int) -> str:
    if not e.sealed:
        return ""
    at = content_seal.place(
        "heads", "enc", b.entry.org_id, b.entry.ns_id, e.doc_key, content_version
    )
    return content_seal.seal(dict(e.sealed), key, at)


async def _off_loop[T](build: Callable[..., T], *args: Any) -> T:
    """`build(*args)` on the build thread, awaited: one step of a batch's build, a
    document's rows, the log's payload, the grouping of its inserts or the heads of a batch
    a take closes. Pure Python there hands the GIL back to the loop within the interpreter's
    switch interval, and no step makes a long call that holds it (`cb.payload` encodes its
    rows in slices, `cb.heads_of` parses a row a call). Nothing on the loop touches the rows
    a step builds until it is awaited. A cancelled awaiter leaves its step running on the
    thread; the rows it builds belong to the cancelled batch, which nothing reads again."""
    return await asyncio.get_running_loop().run_in_executor(_BUILDS, build, *args)


@dataclass
class _Built:
    """A batch's rows by table, its `term_df` deltas by deduplication token, whether it ends
    a version or moves one between access groups, which marks the namespace for the
    recount of its counts, and what it codes."""

    rows: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))
    counts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    recount: bool = False
    # The groups it interned, and the chunk versions it inserts code rows for, whose lists
    # are assigned just before they are sent.
    interned: Interned | None = None
    coded: list[content_vectors.ToCode] = field(default_factory=list)
    # The markers of the deleted versions it restores, sent before every other row.
    restoring: list[dict[str, Any]] = field(default_factory=list)
    # By model, the chunks it inserts without a vector less the returned vectors it inserts:
    # its delta to the namespace's `metering` count of chunks without one (`_metering`).
    unembedded: Counter[str] = field(default_factory=Counter)
    # The deduplication token of its `metering` rows, the batch's own: a retry of their
    # insert inside the table's window adds nothing.
    metering_token: str = ""

    def add(self, other: _Built) -> None:
        for table, found in other.rows.items():
            self.rows[table] += found
        self.counts.update(other.counts)
        self.recount |= other.recount
        self.unembedded.update(other.unembedded)

    def payload(self) -> str:
        """Its batch log's payload (`cb.payload`): its rows, and every `term_df` row with
        its delta's deduplication token, which a replay inserts it under."""
        deltas = [
            {**c, cb.TERM_DF_TOKEN: token} for token, found in self.counts.items() for c in found
        ]
        return cb.payload({**self.rows, "term_df": deltas})


async def _build(
    b: Bucket,
    shard: ch.ContentShardClient,
    entries: Sequence[Entry],
    docs: Mapping[bytes, list[StoredHead]],
    keys: source_keys.BatchKeys,
    version: int,
    vectors: Sequence[Embedded],
) -> _Built:
    """Every row the batch inserts but its code rows and its returned vectors' rows, its
    heads at head version `version`. Besides its entries' groups, it interns the stored
    group of each version it may code whose group no entry sets: a version of `vectors`,
    the returned vectors it may insert, or one a restore that names no group acts on. So
    each code row takes its bucket's index for its group. The writes' reads of their live
    versions' vectors go out at once."""
    built = _Built()
    groups = [e.group for e in entries if e.group is not None]
    uncarried = _uncarried_groups(entries, vectors, docs) - {g.id for g in groups}
    indexes = await _intern(b, shard, built, groups, uncarried)
    writes = [e for e in entries if e.op is Op.WRITE]
    # Raises for a row that names no model, rather than queue a chunk under none.
    models = model_switch.queued_models(b.entry) if writes else ()
    written = iter(
        await asyncio.gather(
            *(
                _new_version(b, shard, e, docs.get(e.doc_key, []), keys, indexes, version, models)
                for e in writes
            )
        )
    )
    for e in entries:
        if e.op is Op.WRITE:
            built.add(next(written))
        elif e.op is Op.CARRY:
            own = docs.get(e.doc_key, [])
            key = _document_key(b, _version(own, e.content_version), keys)
            await _off_loop(_carry, b, built, e, e.content_version, key)
        elif e.op is not Op.SYNC:
            await _head_change(b, built, e, docs.get(e.doc_key, []), keys, indexes, version)
        built.rows["sync_entries"] += [{**r, **b.ids(), **b.names()} for r in e.sync]
    return built


async def _intern(
    b: Bucket,
    shard: ch.ContentShardClient,
    built: _Built,
    groups: Sequence[Group],
    stored: set[bytes],
) -> Mapping[bytes, int]:
    """Intern `groups` and the namespace's stored groups `stored` names in `b`'s bucket,
    adding their `access_groups` and `access_members` rows to `built`: each group's index.
    A stored group the namespace does not hold is left out."""
    if not groups and not stored:
        return {}
    org_id, ns_id = b.entry.org_id, b.entry.ns_id
    indexes, read = await asyncio.gather(
        group_store.stored_indexes(shard, org_id, ns_id, b.bucket, {g.id for g in groups} | stored),
        group_store.stored_groups(shard, org_id, ns_id, stored),
    )
    interned = intern([*groups, *read.values()], bucket=b.bucket, stored=indexes, largest=b.largest)
    # Never issued twice, whether or not this batch lands.
    b.largest = interned.largest
    built.interned = interned
    built.rows["access_groups"] = group_store.group_rows(
        org_id, ns_id, b.bucket, interned, **b.names()
    )
    built.rows["access_members"] = group_store.member_rows(org_id, ns_id, interned, **b.names())
    return interned.indexes


def _uncarried_groups(
    entries: Sequence[Entry], vectors: Sequence[Embedded], docs: Mapping[bytes, list[StoredHead]]
) -> set[bytes]:
    """The stored groups of the versions a batch may code whose group no entry of it sets:
    the returned vectors' versions and those a restore acts on, but a version an entry
    moves to a group of its own, which takes that one."""
    wanted = {v.version for v in vectors}
    wanted |= {(e.doc_key, e.content_version) for e in entries if e.op is Op.RESTORE}
    wanted -= {
        (e.doc_key, e.content_version)
        for e in entries
        if e.op is not Op.WRITE and e.group is not None
    }
    groups = vector_lists.groups_before(h for heads in docs.values() for h in heads)
    return {groups[v] for v in wanted if v in groups}


async def _code(
    b: Bucket,
    shard: ch.ContentShardClient,
    built: _Built,
    again: Collection[tuple[bytes, int]],
    groups: Mapping[tuple[bytes, int], bytes],
) -> None:
    """What `built` codes: its `vectors` rows and the stored vectors of the versions
    `again`, each under the index `built` gives its version's group in `groups`; and its
    bitmap rows, one for each (principal, source) its groups name, whether or not stored,
    each with the code rows it inserts under its indexes."""
    org_id, ns_id = b.entry.org_id, b.entry.ns_id
    built.coded = await content_vectors.to_code(
        shard, org_id, ns_id, b.entry.models, built.rows, again, groups
    )
    if built.interned is not None:
        coded = Counter(c.group_index for c in built.coded)
        built.rows["access_principal_groups"] = [
            code_store.bitmap_row(org_id, ns_id, r)
            for r in bitmap_rows(built.interned.entries(), coded)
        ]


async def _recode_unlanded(
    b: Bucket, shard: ch.ContentShardClient, written: Sequence[Mapping[str, Any]]
) -> None:
    """Code each version a batch that did not land coded under another group again, under
    its newest head's group (`vector_lists.miscoded`). `written` are the batch's live head
    rows of versions that have a head of their own. A narrowing's rows would otherwise keep
    the version from the vector leg of its group's readers until the version is coded
    again. Its rows go out under the lease and are not logged: a replay codes the version
    from the batches that landed."""
    if not written:
        return
    before = await _heads(b, shard, {bytes(h["doc_key"]) for h in written})
    again = vector_lists.miscoded(written, before)
    if not again:
        return
    groups = vector_lists.groups_before(before)
    built = _Built()
    await _intern(b, shard, built, [], {groups[v] for v in again})
    await _code(b, shard, built, again, groups)
    built.rows["vector_codes"] = await content_vectors.code_rows(
        b.lists, shard, b.entry.org_id, b.entry.ns_id, built.coded
    )
    built.rows["vector_codes_org"] = await org_lists.code_rows(
        b.entry.org_id, b.entry.ns_id, built.coded
    )
    with _sending(b):
        await _send_before_heads(shard, built)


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
    speaker: content_seal.SpeakerKey | None,
) -> None:
    """The postings, pairs, `chunk_terms` rows and `term_df` deltas of version
    `content_version` of `e`'s document, from `e`'s segments and contexts, under its group's
    `index`, each chunk's keys hashed under the org's `speaker` key. `chunk_terms` and
    `term_df` count words alone."""
    postings, pairs = cb.postings_and_pairs(
        org_id=b.entry.org_id,
        ns_id=b.entry.ns_id,
        doc_key=e.doc_key,
        content_version=content_version,
        group_index=index,
        segments=e.segments,
        contexts=e.contexts,
    )
    built.rows["postings"] += [p._asdict() for p in postings]
    built.rows["pair_postings"] += [p._asdict() for p in pairs]
    ident = {**b.ids(), "doc_key": e.doc_key, "content_version": content_version}
    keys = cb.chunk_keys(e.segments, lambda found: _hmacs(b, speaker, found))
    built.rows["chunk_terms"] += cb.chunk_terms(ident, postings, keys)
    counted = group.namespace_wide and not e.head.get("label_set_id")
    token = content_postings.dedup_token(
        b.entry.org_id, b.entry.ns_id, e.doc_key, content_version, operation
    )
    counts = content_postings.term_counts(postings, chunk_sign=int(counted), posting_sign=1)
    built.counts[token] = [c._asdict() for c in counts]


def _hmacs(b: Bucket, speaker: content_seal.SpeakerKey | None, keys: Sequence[str]) -> list[str]:
    """`keys` hashed under the org's speaker key, which a batch whose chunks hold keys reads
    (`_keys`), and which every org with a directory row has."""
    if speaker is None:
        raise RuntimeError(f"content writer {b.name}: the org has no speaker key")
    return content_seal.speaker_hmacs(speaker, keys)


async def _new_version(
    b: Bucket,
    shard: ch.ContentShardClient,
    e: Entry,
    own: Sequence[StoredHead],
    keys: source_keys.BatchKeys,
    indexes: Mapping[bytes, int],
    version: int,
    models: Sequence[str],
) -> _Built:
    """A write's rows: its version's segments, postings, pairs, `chunk_terms` rows and
    counts, the vectors it reuses from the live version and the queue rows of the others,
    under each of `models`, the rows it carries, its `live` head and the live version's
    `superseded` one.

    Its content version is past every version of the document with a head row in `own`,
    withdrawn, taken-back and erased ones too, so a write retried after a close withdrew its
    version takes a version of its own (docs/architecture/content-writers.md, the batch,
    step 4)."""
    assert e.group is not None
    built = _Built()
    org_id, ns_id = b.entry.org_id, b.entry.ns_id
    cv = cb.version_past(max((h.content_version for h in own), default=0))
    key_no, source = keys.sealing[_address(b, e)]
    wrap_key, _ = content_seal.subkeys(source)
    ident = {**b.ids(), "doc_key": e.doc_key, "content_version": cv}
    who = {**b.names(), **_who(e)}
    group, index = e.group, indexes[e.group.id]

    def version_rows() -> tuple[content_seal.DocumentKey, list[content_vectors.NewChunk], str]:
        # Run on the build thread. Adds to `built` the rows of the new version that no read
        # changes: its segments sealed under a new document key, its postings, pairs,
        # `chunk_terms` rows and counts, and the rows it carries. Returns the key, the
        # chunks the vector reuse reads and the head's sealed metadata.
        doc = content_seal.new_document_key()
        sealed = segments.seal(e.segments, doc, org_id, ns_id, e.doc_key, cv, e.contexts)
        built.rows["segments"] += [{**ident, **who, **r} for r in sealed]
        _index(b, built, e, cv, group, index, f"write:{version}", keys.speaker)
        chunks = [
            content_vectors.NewChunk(
                s.chunk,
                embedding_text(e.contexts[i], segments.window_text(e.segments, i)),
                bool(s.hidden),
                s.hidden_passage,
            )
            for i, s in enumerate(e.segments)
        ]
        _carry(b, built, e, cv, doc)
        return doc, chunks, _sealed_head(b, e, doc, cv)

    doc, chunks, enc = await _off_loop(version_rows)
    live = _live(own)
    live_key = None if live is None else _document_key(b, live, keys)
    reused_by_model = await asyncio.gather(
        *(
            content_vectors.reuse(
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
            for model in models
        )
    )
    queued = _embeds(b, e)
    # One time for every model's row of a chunk, which the queue's key holds side by side,
    # in milliseconds as the column holds it; a retry or a replay inserts the same rows.
    now = datetime.now(UTC).replace(tzinfo=None)
    at = {"ins_time": now.replace(microsecond=now.microsecond // 1000 * 1000)}
    for model, reused in zip(models, reused_by_model, strict=True):
        built.rows["vectors"] += [r for r in reused if r is not None]
        unembedded = [c for c, r in zip(chunks, reused, strict=True) if r is None]
        built.unembedded[model] += len(unembedded)
        if queued:
            built.rows["embed_queue"] += [
                {**ident, **who, "chunk": c.chunk, "model": model, **at} for c in unembedded
            ]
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
        "enc": enc,
    }
    built.rows["heads"].append(cb.head_row(head))
    if live is not None:
        built.rows["heads"].append(_moved(b, live, version, "superseded"))
        built.recount = True
    return built


def _embeds(b: Bucket, e: Entry) -> bool:
    """Whether `e`'s chunks are within its org's embedding cap, so they are queued for a
    vector; outside it they stay lexical and are never sent to the embedder."""
    now = datetime.now(UTC)
    return embed_controls.of(b.entry.org).embeds(e.changed_at or now, e.source_id, now)


def _carry(
    b: Bucket,
    built: _Built,
    e: Entry,
    content_version: int,
    key: content_seal.DocumentKey | None,
) -> None:
    """The rows `e` carries, each with the version columns of `content_version` that its
    table takes (`cb.CARRIED`), their sealed columns sealed under the version's document key
    `key` (`cb.seal_carried`; step 2 refused a carry whose key was not read)."""
    ident = {"doc_key": e.doc_key, "content_version": content_version}
    org_id, ns_id = b.entry.org_id, b.entry.ns_id
    for table, carried in e.rows.items():
        filled = {c: ident[c] for c in cb.CARRIED[table]}
        built.rows[table] += [
            cb.seal_carried(table, {**r, **b.ids(), **b.names(), **filled}, key, org_id, ns_id)
            for r in carried
        ]


def _moved(
    b: Bucket, h: StoredHead, version: int, state: str, extra: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """A new head row of stored version `h`: its columns, as `extra` changes them, in
    `state`, at head version `version`."""
    return cb.head_row(
        {**h.row, **(extra or {}), **b.ids(), "head_version": version, "state": state}
    )


async def _head_change(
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
    that carries its segments indexes them again. An erasure's head keeps no key, group
    or person (`cb.ERASED_COLUMNS`), and a scrub's sets the person columns it names."""
    h = _version(own, e.content_version)
    extra: dict[str, Any] = dict(e.head)
    reindexes = e.op is Op.RESTORE and bool(e.segments)
    if e.group is not None:
        moved = e.group.id != bytes(h.row["access_group"])
        extra["access_group"] = e.group.id
        built.recount |= moved
        if moved or reindexes:
            # Its group index, on the head and on the postings it re-inserts, is this
            # bucket's: a change of bucket count may have given the document to it.
            extra["writer_bucket"] = b.bucket
    if e.op is Op.ERASE:
        extra.update(cb.ERASED_COLUMNS)
        extra["erased_hashes"] = sorted({*h.erased_hashes, *e.erased_hashes})
    if e.sealed and (key := _document_key(b, h, keys)) is not None:
        # Step 2 refused a head change whose key was not read.
        extra["enc"] = _sealed_head(b, e, key, e.content_version)
    state = cb.STATE_OF[e.op] or h.state
    # Only an erasure step acts on a withdrawn version, and it stays withdrawn: an `erased`
    # row of it would sort above the head its batch left in place.
    if h.state == cb.WITHDRAWN:
        state = cb.WITHDRAWN
    built.rows["heads"].append(_moved(b, h, version, state, extra))
    if h.state == "live" and state != "live":
        built.recount = True
    if e.op is Op.RESTORE and h.state == "deleted":
        built.restoring.append(cb.restore_marker(b.ids(), b.names(), h))
    if reindexes and e.group is not None:
        index = indexes[e.group.id]
        restored = f"restore:{version}"
        await _off_loop(
            _index, b, built, e, e.content_version, e.group, index, restored, keys.speaker
        )


async def _commit(
    b: Bucket, shard: ch.ContentShardClient, built: _Built, version: int, *, erasure: bool = False
) -> None:
    """Steps 3 to 7 of a batch at head version `version` whose rows are `built`: its log,
    acknowledged before any shard insert, then its inserts. Raises, having inserted
    nothing, when the log is not written."""
    text = await _off_loop(built.payload)
    # Refused before any attempt, the batch leaves the bucket's batch number and its last
    # batch's outcome to its next batch's row.
    _refuse_unless_held(b)
    prev_landed = b.prev_landed
    # A log whose write failed may still be stored: its number is never used again.
    b.batch, b.prev_landed = cb.batch_of(version), False
    await _write_log(b, batch_logs.BATCH, b.batch, prev_landed, text)
    b.unclosed = Unclosed(version, built.rows["heads"])
    await _insert(b, shard, built, erasure=erasure)


async def _insert(b: Bucket, shard: ch.ContentShardClient, built: _Built, *, erasure: bool) -> None:
    """Steps 4 to 7: the restore markers, then the rows a version needs, in parallel, every
    one answered before the heads, the commit point; the recount mark; the lease re-check;
    the sync entries. Every send goes under the lease, and one left unanswered blocks the
    bucket (`_sends_over`). A head insert that fails other than by the placement guard
    raises OutcomeUnknown. A sync entries insert that fails is logged, the batch committed by
    then, or raised when the batch sent nothing else (`_sync_alone`)."""
    rows = built.rows
    # The generations read just before the code rows go out: a batch that codes into one
    # generation alone was sent before the next one's centres were visible.
    rows["vector_codes"] = await content_vectors.code_rows(
        b.lists, shard, b.entry.org_id, b.entry.ns_id, built.coded
    )
    # Each chunk's row under its org list, in every generation of the org's set writers
    # code into, none where the org has no set (`org_lists.code_rows`).
    rows["vector_codes_org"] = await org_lists.code_rows(b.entry.org_id, b.entry.ns_id, built.coded)
    with _sending(b):
        # The markers go first: a masking delete that could take a restored version's rows
        # then reads its marker or its head.
        await shard_writes.insert(shard, "pass_sets", built.restoring)
        # Before the namespace's own rows: a step that fails there runs again whole.
        await _send_to_source_copies(b, rows.get("held_keys", []), rows["heads"] if erasure else [])
        await _send_before_heads(shard, built)
        try:
            # A batch of returned vectors or carries alone has no head: nothing is sent.
            refused = await _insert_heads(b, shard, rows["heads"], erasure=erasure)
        except Exception as e:
            # A cut connection or a driver error: the heads may have landed.
            log.warning(
                "content writer %s: head insert failed: %s: %s", b.name, type(e).__name__, e
            )
            raise OutcomeUnknown() from e
        if refused:
            await _placement_refused(b)
        b.prev_landed = True
        try:
            if built.recount:
                # Before the re-check: the heads landed, whatever it finds.
                await mark_recount(shard, **b.ids(), **b.names())
            b.unclosed = None
        except Exception as e:  # noqa: BLE001 — the heads landed; the batch's close marks it
            log.warning(
                "content writer %s: recount mark failed: %s: %s", b.name, type(e).__name__, e
            )
        await _recheck(b)
        try:
            for group in cb.same_columns(rows.get("sync_entries", [])):
                await shard_writes.insert(shard, "sync_entries", group)
        except Exception as e:
            if _sync_alone(built):
                # Nothing else of the batch was sent: its turn writes its cursor head only
                # once the entries landed (`content_documents.put_sync`).
                raise
            # The batch committed: the next sync sends them again.
            log.warning(
                "content writer %s: sync entries insert failed: %s: %s",
                b.name,
                type(e).__name__,
                e,
            )


def _sync_alone(built: _Built) -> bool:
    """Whether `built` holds nothing but sync entries: a turn that changed only its maps."""
    return not (built.restoring or built.counts) and not any(
        found for table, found in built.rows.items() if table != "sync_entries"
    )


async def _send_before_heads(shard: ch.ContentShardClient, built: _Built) -> None:
    """Send `built`'s rows that go before its heads, every one at once, and raise the first
    failure once all have answered. Run under the lease (`_sending`)."""
    inserts = await _off_loop(_before_heads, built)
    sends = [shard_writes.insert(shard, table, rows, token) for table, rows, token in inserts]
    _raise_first(await asyncio.gather(*sends, return_exceptions=True))


def _before_heads(built: _Built) -> list[tuple[str, Sequence[Mapping[str, Any]], str]]:
    """The inserts that go before `built`'s heads, each a table, its rows and their
    deduplication token: each table's rows in groups that share their columns, then each
    version's `term_df` delta under its own token. Run on the build thread."""
    inserts: list[tuple[str, Sequence[Mapping[str, Any]], str]] = [
        (table, group, _token(built, table, i))
        for table in cb.BEFORE_HEADS
        if table != "term_df"
        for i, group in enumerate(cb.same_columns(built.rows.get(table, [])))
    ]
    inserts += [("term_df", rows, token) for token, rows in built.counts.items() if rows]
    return inserts


def _token(built: _Built, table: str, group: int) -> str:
    """The deduplication token of `built`'s rows of `table` in their `group`th insert: the
    batch's own for its `metering` rows, none for the rest."""
    if table != "metering" or not built.metering_token:
        return ""
    return f"{built.metering_token}:{group}"


async def _insert_heads(
    b: Bucket,
    shard: ch.ContentShardClient,
    heads: Sequence[Mapping[str, Any]],
    *,
    erasure: bool = False,
) -> bool:
    """Insert `heads` under the namespace's placement guard, and return whether the guard
    refused them. No head row lands once the namespace is dropping or moving away."""
    return await _insert_guarded(b, shard, "heads", heads, erasure=erasure)


async def _insert_guarded(
    b: Bucket,
    shard: ch.ContentShardClient,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    erasure: bool,
) -> bool:
    """Insert `rows` of `table` under the namespace's placement guard
    (`content_placement.head_guard`), and return whether the guard refused them."""
    try:
        with ch.insert_guard(content_placement.head_guard(b.entry, erasure=erasure)):
            await shard_writes.insert(shard, table, rows)
    except Exception as e:
        if is_throw_if_refusal(e, content_placement.GUARD_MESSAGE):
            return True
        raise
    return False


async def _send_to_source_copies(
    b: Bucket, held: Sequence[Mapping[str, Any]], heads: Sequence[Mapping[str, Any]]
) -> None:
    """A legal hold's kept keys (`held_keys`) and an erasure step's heads on the source copy
    of the namespace's flipped move too, when the move took the bucket, until its drop,
    ahead of the namespace's own: a namespace erasure under a hold and the hold rule after
    it run on both copies, as every erasure step does
    (docs/architecture/content-shards.md#moving-a-namespace). Only a hold's step carries
    `held_keys` rows, and a write that has neither reads no move. A copy whose guard refuses
    them because its drop began is left (`refuse_unless_drop_began`). Any other failure
    fails the batch before its rows land on the namespace's shard, so the step runs again
    on both copies; a second kept key or `erased` head on the source copy changes nothing."""
    if not held and not heads:
        return
    e = b.entry
    own = e.shard_of_bucket(b.bucket)
    for moved in await content_moves.draining(e.org, e.namespace, e.ns_id):
        if not moved.first <= b.bucket <= moved.last or moved.shard == own:
            continue
        source = await content_directory.writer_client(moved.shard)
        # The `or` sends no heads to a copy that refused the kept keys.
        if await _insert_guarded(b, source, "held_keys", held, erasure=True) or (
            await _insert_guarded(b, source, "heads", heads, erasure=True)
        ):
            await refuse_unless_drop_began(source, e, moved.shard)


async def refuse_unless_drop_began(
    source: ch.ContentShardClient, entry: content_directory.Entry, shard_id: int
) -> None:
    """Raise BackendUnavailableError unless the source copy of `entry`'s flipped move on
    `shard_id`, behind `source`, reads `dropping` or `dropped`, as the masking pass then
    drops it whole. Called once that copy's guard refused a step's rows: a refusal before
    its drop means a flip cut short left it without its `draining` row, and the move runs
    again first."""
    found = (await content_placement.rows(source, entry.org_id, [entry.ns_id])).get(entry.ns_id)
    if found is None or found.state not in ("dropping", "dropped"):
        raise BackendUnavailableError(
            f"the source copy of a moved namespace on shard {shard_id} refused a step's "
            "rows: its move runs again first",
            reason="namespace_moved",
            retry_after_s=5,
        )


async def _recheck(b: Bucket) -> None:
    """Step 6: the lease renewed by its name and nonce, which finds nothing once another
    take replaced the row: the batch's outcome is then unknown, and so it is when the
    renewal is not answered."""
    try:
        held = await leases.renew_writer_row(b.lease)
    except Exception as e:
        raise OutcomeUnknown() from e
    if not held:
        _forget(b)
        raise OutcomeUnknown()


async def _placement_refused(b: Bucket) -> NoReturn:
    """A head insert the placement guard refused: the namespace is dropping, restoring or
    moved. Its directory row, read again, says which; this process lets the lease go."""
    b.stopping = True
    _forget(b)
    await content_directory.read_for_write(b.entry.org, b.entry.namespace)
    raise NamespaceMoved("this namespace moved while the write ran: retry")


# -- forwarding ------------------------------------------------------------------------------


async def submit(
    entry: content_directory.Entry, entries: Sequence[Entry], *, sync: bool = True
) -> list[Refusal | None]:
    """Write `entries` of namespace `entry`, each by its bucket's writer (`_each_bucket`).
    The (org, namespace) are the caller's, from its token. A synchronous write's time to
    its answer, an error's included, is the write latency probe's."""

    async def local(b: Bucket, part: list[Entry]) -> list[Refusal | None]:
        return await _write_on(b, part, sync=sync)

    async def forward(address: str, bucket: int, part: list[Entry]) -> list[Refusal | None]:
        return await writer_client.forward(
            address, entry.org, entry.namespace, bucket, part, sync=sync
        )

    started = time.monotonic()
    outcome = "error"
    try:
        out = await _each_bucket(entry, entries, [e.doc_key for e in entries], local, forward)
        outcome = "answered"
        return out
    finally:
        if sync:
            metrics.record_content_sync_write(time.monotonic() - started, outcome)


async def submit_vectors(entry: content_directory.Entry, vectors: Sequence[Embedded]) -> list[bool]:
    """Insert `vectors`, which the embedder returned for namespace `entry`, each by its
    bucket's writer in its next batch (`_each_bucket`). Whether each landed: a vector whose
    version's head was no longer `live` is dropped."""

    async def forward(address: str, bucket: int, part: list[Embedded]) -> list[bool]:
        return await writer_client.forward_vectors(
            address, entry.org, entry.namespace, bucket, part
        )

    return await _each_bucket(entry, vectors, [v.doc_key for v in vectors], _vectors_on, forward)


async def _each_bucket[T, R](
    entry: content_directory.Entry,
    items: Sequence[T],
    doc_keys: Sequence[bytes],
    local: Callable[[Bucket, list[T]], Awaitable[list[R]]],
    forward: Callable[[str, int, list[T]], Awaitable[list[R]]],
) -> list[R]:
    """Each item's answer from its writer bucket's part of `items`, every part at once: on
    this process when it holds the bucket's lease or takes it (`local`), else forwarded
    to the holder (`forward`). The writers on this process start before any bucket writes;
    a forwarded bucket answers only when its holder runs it, so once a bucket wrote,
    another bucket's error, WriterStarting included, answers OutcomeUnknown. A holder that
    let the lease go since the row was read answers NotHeld: the row is read once more."""
    by_bucket: dict[int, list[int]] = defaultdict(list)
    for i, k in enumerate(doc_keys):
        by_bucket[content_directory.doc_bucket(k, entry.writer_buckets)].append(i)
    keys = {bucket: [doc_keys[i] for i in positions] for bucket, positions in by_bucket.items()}
    reached = await asyncio.gather(
        *(_target(entry, bucket, keys[bucket]) for bucket in by_bucket), return_exceptions=True
    )
    _raise_first(reached)
    targets = [t for t in reached if not isinstance(t, BaseException)]

    async def send(target: Bucket | str, bucket: int, part: list[T]) -> list[R]:
        if isinstance(target, str):
            try:
                return await forward(target, bucket, part)
            except writer_client.NotHeld:
                target = await _target(entry, bucket, keys[bucket])
        if isinstance(target, Bucket):
            return await local(target, part)
        return await forward(target, bucket, part)

    answers = await asyncio.gather(
        *(
            send(target, bucket, [items[i] for i in positions])
            for target, (bucket, positions) in zip(targets, by_bucket.items(), strict=True)
        ),
        return_exceptions=True,
    )
    failed = [a for a in answers if isinstance(a, BaseException)]
    if failed:
        if len(failed) < len(answers) or any(isinstance(a, OutcomeUnknown) for a in failed):
            raise OutcomeUnknown() from failed[0]
        raise failed[0]
    out: dict[int, R] = {}
    for positions, found in zip(by_bucket.values(), answers, strict=True):
        assert not isinstance(found, BaseException)
        out.update(zip(positions, found, strict=True))
    return [out[i] for i in range(len(items))]


async def _target(
    entry: content_directory.Entry, bucket: int, doc_keys: Sequence[bytes]
) -> Bucket | str:
    """Where bucket `bucket`'s changes to `doc_keys` go: this process's started writer, or
    the address of the process that holds the bucket's lease."""
    try:
        return await _ready(entry.org, entry.namespace, bucket, doc_keys)
    except NotHolder as e:
        if not e.pod_address:
            raise WriterStarting(1) from None
        return e.pod_address
