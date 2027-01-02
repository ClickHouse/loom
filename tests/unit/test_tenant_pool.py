"""The tenant reserve a `TenantPool` keeps (server/core/tenant_pool.py). With
LOOM_TENANT_POOL_RESERVE above 0 an org holding every unit outside the reserve takes no
more, an org holding little still enters it, a freed unit goes to the waiting org holding
the fewest, one body past the pool less its reserve gets 413 and an org's own request cap
is held to that much; at 0 every pool admits as a plain counter or semaphore does."""

from __future__ import annotations

import ast
import asyncio
import gc
import random
import threading
import time
import weakref
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator
from contextlib import AsyncExitStack, ExitStack, contextmanager, nullcontext
from pathlib import Path
from typing import Any

import pytest

from server.auth import attempts
from server.clients import embedding_route
from server.code.app import index_status
from server.core import admission, ch, object_store, pg, retirement, tenant_pool, tenant_slots
from server.core.admission import Admission, PayloadTooLargeError, ServerBusyError
from server.core.errors import OverloadedError, RateLimitedError
from server.core.tenant_pool import TenantPool
from server.identity.app import invites
from server.memory.api.models_curator import CuratorStatusInput
from server.memory.app import curator_status
from server.settings import settings
from tests.unit.pg_pool_fake import FakePool

ROOT = Path(__file__).resolve().parents[2]
MIB = admission.MIB


@pytest.fixture
def reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process serving requests, keeping a quarter of each pool in reserve."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    monkeypatch.setattr(settings, "tenant_pool_reserve", 0.25)


@pytest.fixture(autouse=True)
def _pools(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "max_in_flight_requests", 8)
    monkeypatch.setattr(settings, "max_in_flight_held", 8)
    monkeypatch.setattr(settings, "max_in_flight_body_bytes", 8 * MIB)
    monkeypatch.setattr(settings, "max_in_flight_upload_bytes", 64 * MIB)
    monkeypatch.setattr(settings, "max_in_flight_uploads", 4)
    monkeypatch.setattr(settings, "tenant_max_concurrent_requests", 0)
    monkeypatch.setattr(tenant_slots, "_IN_FLIGHT", {})
    monkeypatch.setattr(tenant_slots, "_HELD", {})
    monkeypatch.setattr(tenant_slots, "_inflight_overrides", {})
    monkeypatch.setattr(pg, "_pool_places_by_loop", weakref.WeakKeyDictionary())
    monkeypatch.setattr(pg, "_class_places_by_loop", weakref.WeakKeyDictionary())
    for registry in ("_TRANSFERS", "_STREAMS", "_LISTINGS"):
        monkeypatch.setattr(object_store, registry, weakref.WeakKeyDictionary())
    monkeypatch.setattr(attempts, "_SLOTS", weakref.WeakKeyDictionary())
    yield
    # Every request gave back what it held, however it ended.
    assert admission.reading()["in_use"] == dict.fromkeys(admission.POOLS, 0)
    assert all(not pool.held for pool in admission._POOLS.values())


# ---------------------------------------------------------------- the rule


def test_without_a_reserve_a_pool_admits_on_room_alone() -> None:
    pool = TenantPool(lambda: 4)
    assert all(pool.take("noisy") for _ in range(4))
    assert not pool.take("quiet") and not pool.take()
    pool.give("noisy")
    assert pool.take("quiet")


def test_a_light_key_enters_the_reserve_and_a_heavy_one_cannot() -> None:
    pool = TenantPool(lambda: 16, reserve=lambda _size: 8)  # f = 1
    assert all(pool.take("noisy") for _ in range(8))
    assert not pool.take("noisy")
    assert pool.take("quiet") and not pool.take("quiet")
    assert all(pool.take(f"light {i}") for i in range(7))
    assert not pool.take("late")  # light keys filled the reserve, heavy keys never did
    assert pool.held["noisy"] == 8 and pool.in_use == 16


def test_a_unit_taken_before_its_key_is_claimed_under_the_rule() -> None:
    pool = TenantPool(lambda: 4, reserve=lambda _size: 1)  # f = 1
    for _ in range(3):
        assert pool.take()
        assert pool.claimable("noisy", 1)
        pool.claim("noisy", 1)
    assert pool.take()  # room alone: the key is not known yet
    assert not pool.claimable("noisy", 1) and pool.claimable("quiet", 1)


async def test_a_freed_unit_goes_to_the_waiter_holding_the_fewest() -> None:
    pool = TenantPool(lambda: 4, reserve=lambda _size: 2, floor=2)
    assert pool.take("noisy") and pool.take("noisy")  # every unit outside the reserve
    assert pool.take("early") and pool.take("other")  # the reserve, by two light keys
    early = asyncio.create_task(pool.enter(None, "early"))  # holds 1, asks first
    noisy = asyncio.create_task(pool.enter(None, "noisy"))  # holds 2: not admitted
    quiet = asyncio.create_task(pool.enter(None, "quiet"))  # holds 0, asks last
    await asyncio.sleep(0)
    assert pool.waiters == 3
    pool.give("other")
    await asyncio.sleep(0)
    assert quiet.done() and not early.done()
    pool.give("noisy")  # noisy holds 1 now and is admitted too: early is older
    await asyncio.sleep(0)
    assert early.done() and not noisy.done()
    assert pool.held == {"noisy": 1, "early": 2, "quiet": 1}
    noisy.cancel()
    await asyncio.gather(noisy, return_exceptions=True)
    assert pool.waiters == 0


async def test_without_a_reserve_a_freed_unit_goes_to_the_oldest_waiter() -> None:
    pool = TenantPool(lambda: 2)
    assert pool.take("noisy") and pool.take("noisy")
    first = asyncio.create_task(pool.enter(None, "noisy"))
    second = asyncio.create_task(pool.enter(None, "quiet"))
    await asyncio.sleep(0)
    pool.give("noisy")
    await asyncio.sleep(0)
    assert first.done() and not second.done()
    second.cancel()
    await asyncio.gather(second, return_exceptions=True)
    assert pool.waiters == 0 and pool.held == {"noisy": 2}


async def test_a_wait_that_ends_gives_nothing_away() -> None:
    pool = TenantPool(lambda: 1)
    assert pool.take("noisy")
    assert not await pool.enter(0.01, "quiet")
    waiting = asyncio.create_task(pool.enter(None, "quiet"))
    await asyncio.sleep(0)
    pool.give("noisy")  # handed to the waiter, which is cancelled before it runs
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert pool.in_use == 0 and pool.held == {} and pool.waiters == 0


@pytest.mark.parametrize("reserve", [0, 2])
async def test_a_hand_off_reads_a_few_waiters_however_many_orgs_wait(
    monkeypatch: pytest.MonkeyPatch, reserve: int
) -> None:
    """An overloaded pool works on the event loop: an arrival at a full pool reads no
    waiter, and a freed unit reads the oldest, or with a reserve, once the heap is built,
    at most two keys' queues, never one per waiting key."""
    read: list[Any] = []

    def first_waiting(queue: Any) -> Any:
        read.append(queue)
        return next((w for w in queue if not w.future.done()), None)

    monkeypatch.setattr(tenant_pool, "_first_waiting", first_waiting)
    pool = TenantPool(lambda: 4, reserve=lambda _size: reserve)
    assert pool.take("noisy") and pool.take("noisy") and pool.take("a") and pool.take("b")
    noisy = [asyncio.create_task(pool.enter(None, "noisy")) for _ in range(100)]
    quiet = [asyncio.create_task(pool.enter(None, f"quiet {i}")) for i in range(100)]
    await asyncio.sleep(0)
    assert pool.waiters == 200 and not pool.take("late") and pool.full("late")
    assert read == []
    pool.give("a")  # with a reserve, the first hand-off builds the heap
    await asyncio.sleep(0)
    served = quiet if reserve else noisy
    assert served[0].done() and pool.waiters == 199
    for i in range(1, 50):
        read.clear()
        pool.give(f"quiet {i - 1}" if reserve else "noisy")
        await asyncio.sleep(0)
        assert served[i].done() and len(read) <= (2 if reserve else 1)
    for task in (*noisy, *quiet):
        task.cancel()
    await asyncio.gather(*noisy, *quiet, return_exceptions=True)
    assert pool.waiters == 0 and not pool._by_key and not pool._heap


def _by_reading_every_key(pool: TenantPool) -> Any:
    """The waiter a free unit goes to, by the rule applied to every waiting key's oldest."""
    bounds = pool.bounds()
    if bounds.size and pool.in_use >= bounds.size:
        return None
    heads = [next((w for w in q if not w.future.done()), None) for q in pool._by_key.values()]
    waiting = [w for w in heads if w is not None]
    if not bounds.reserve:
        return min(waiting, key=lambda w: w.order, default=None)
    admitted = [w for w in waiting if pool.admits(w.key)]
    return min(admitted, key=lambda w: (pool._held(w.key), w.order), default=None)


async def test_the_heap_picks_the_waiter_reading_every_key_would(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seeded random takes, waits, gives, cancels and reserve changes: each waiter the heap
    picks is the one the rule picks over every waiting key's oldest."""
    rng = random.Random(3)
    reserve = [2]
    pool = TenantPool(lambda: 6, reserve=lambda _size: reserve[0], floor=2)
    keys = [None, *(f"org {i}" for i in range(8))]
    next_waiter = pool._next_waiter

    def checked() -> Any:
        want = _by_reading_every_key(pool)
        got = next_waiter()
        assert got is want
        assert len(pool._heap) <= 2 * len(keys) + 1  # replaced entries are dropped
        return got

    monkeypatch.setattr(pool, "_next_waiter", checked)
    held: list[str | None] = []  # one key per unit held
    waiting: list[tuple[str | None, asyncio.Task[bool]]] = []
    for _ in range(3000):
        roll = rng.random()
        if roll < 0.4:
            key = rng.choice(keys)
            waiting.append((key, asyncio.create_task(pool.enter(None, key))))
        elif roll < 0.75 and held:
            pool.give(held.pop(rng.randrange(len(held))))
        elif roll < 0.85 and waiting:
            rng.choice(waiting)[1].cancel()
        elif roll < 0.9:
            reserve[0] = rng.choice([0, 2, 3])
        elif pool.take(key := rng.choice(keys)):
            held.append(key)
        await asyncio.sleep(0)
        for key, task in [item for item in waiting if item[1].done()]:
            waiting.remove((key, task))
            if not task.cancelled():
                held.append(key)
    for _, task in waiting:
        task.cancel()
    await asyncio.gather(*(task for _, task in waiting), return_exceptions=True)
    for key in held:
        pool.give(key)
    assert pool.in_use == 0 and pool.held == {} and pool.waiters == 0 and not pool._heap


@pytest.mark.parametrize(
    ("role", "serves_traffic", "fraction", "share", "places"),
    [
        ("server", True, 0.25, 2, 4),
        ("server", False, 0.0, 0, 2),
        ("worker", True, 0.0, 0, 2),
        ("command", True, 0.0, 0, 2),
        ("", True, 0.0, 0, 2),
    ],
    ids=["web", "workers-pod", "workers-child", "command", "no-role"],
)
def test_only_a_server_process_that_serves_traffic_keeps_the_reserve(
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    serves_traffic: bool,
    fraction: float,
    share: int,
    places: int,
) -> None:
    """Fails when a process of another role, or a server process with LOOM_SERVES_TRAFFIC
    false, keeps a share of a pool of eight, a reserved Postgres connection beside a pool of
    two, or a part of the request pool out of an org's own request cap."""
    monkeypatch.setattr(settings, "tenant_pool_reserve", 0.25)
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(retirement.get_gate(), "role", role)
    monkeypatch.setattr(settings, "serves_traffic", serves_traffic)
    assert tenant_pool.reserve_fraction() == fraction
    assert tenant_pool.share_reserve(8) == share
    assert pg._pool_size() == places
    assert admission.unreserved(admission.REQUESTS) == 8 - share


# ---------------------------------------------------------------- the admission pools


def _admit(key: str, slot: str) -> Admission:
    """A request that took `slot` on arrival and then learned its org."""
    adm = Admission()
    try:
        adm.take(slot)
        adm.identify(key)
    except ServerBusyError:
        adm.release()
        raise
    return adm


def _body(key: str, total: int, *, upload: bool = False) -> Admission:
    adm = Admission(upload=upload)
    adm.identify(key)
    try:
        adm.reserve(total)
    except ServerBusyError:
        adm.release()
        raise
    return adm


@pytest.mark.usefixtures("reserve")
@pytest.mark.parametrize("slot", [admission.REQUESTS, admission.HELD])
def test_a_quiet_org_enters_a_slot_pools_reserve_and_the_noisy_one_cannot(slot: str) -> None:
    with ExitStack() as held:
        for _ in range(6):  # a pool of 8 keeps 2
            held.callback(_admit("noisy", slot).release)
        with pytest.raises(ServerBusyError) as refused:
            _admit("noisy", slot)
        assert refused.value.status_code == 429 and refused.value.extra["reason"] == slot
        held.callback(_admit("quiet", slot).release)
        with pytest.raises(ServerBusyError):
            _admit("quiet", slot)  # the floor: one unit of the reserve
        held.callback(_admit("other", slot).release)


@pytest.mark.usefixtures("reserve")
def test_a_refusal_by_the_reserve_says_so_and_counts_apart() -> None:
    """A pool with room that turns an org away says it keeps the rest for light orgs, and
    counts as tenant_reserve, not as the pool being full."""
    before = dict(admission.reading()["refused_total"])
    with ExitStack() as held:
        for _ in range(6):
            held.callback(_admit("noisy", admission.REQUESTS).release)
            held.callback(_body("noisy", MIB).release)
        with pytest.raises(ServerBusyError) as slot:
            _admit("noisy", admission.REQUESTS)  # refused as it claims its slot
        with pytest.raises(ServerBusyError) as body:
            _body("noisy", MIB)  # refused as it takes its bytes
        for refused in (slot, body):
            assert "for orgs that hold little of them" in refused.value.message
        held.callback(_admit("a", admission.REQUESTS).release)
        held.callback(_admit("b", admission.REQUESTS).release)
        with pytest.raises(ServerBusyError) as full:
            _admit("c", admission.REQUESTS)
        assert full.value.message.startswith("this server is at its limit of in-flight requests")
    after = admission.reading()["refused_total"]
    assert after[admission.TENANT_RESERVE] - before[admission.TENANT_RESERVE] == 2
    assert after[admission.REQUESTS] - before[admission.REQUESTS] == 1


@pytest.mark.usefixtures("reserve")
def test_each_entry_of_a_batch_holds_its_slot_as_its_own_orgs() -> None:
    """A `POST /mcp` batch whose entries act in different orgs (a wildcard-org token): its
    body counts as its first entry's org's, and each entry's request slot as that entry's
    org's, so the reserve judges each entry by its own org."""
    with ExitStack() as held, admission.admitted(Admission()) as batch:
        batch.reserve(MIB)  # read before any entry's org is known
        with admission.entry():
            batch.identify("light")
        for _ in range(6):
            held.callback(_admit("noisy", admission.REQUESTS).release)
        held.callback(_admit("light", admission.REQUESTS).release)
        with admission.entry():
            batch.identify("quiet")  # as light's, which holds 1, it would be refused
            assert admission._POOLS[admission.REQUESTS].held == {
                "noisy": 6,
                "light": 1,
                "quiet": 1,
            }
        assert admission._POOLS[admission.BODY_BYTES].held == {"light": MIB}


@pytest.mark.parametrize("slot", [admission.REQUESTS, admission.HELD])
def test_without_a_reserve_the_noisy_org_fills_a_slot_pool(slot: str) -> None:
    with ExitStack() as held:
        for _ in range(8):
            held.callback(_admit("noisy", slot).release)
        with pytest.raises(ServerBusyError):
            _admit("quiet", slot)


@pytest.mark.usefixtures("reserve")
def test_a_long_poll_moves_to_the_held_pool_only_within_its_orgs_reserve() -> None:
    with ExitStack() as held:
        for _ in range(6):
            held.callback(_admit("noisy", admission.HELD).release)
        moving = _admit("noisy", admission.REQUESTS)
        held.callback(moving.release)
        assert not moving.hold() and moving.slot == admission.REQUESTS
        quiet = _admit("quiet", admission.REQUESTS)
        held.callback(quiet.release)
        assert quiet.hold() and quiet.slot == admission.HELD


@pytest.mark.usefixtures("reserve")
def test_a_quiet_org_enters_the_body_pools_reserve_and_the_noisy_one_cannot() -> None:
    with ExitStack() as held:
        for _ in range(6):  # 8 MiB keeps 2 MiB, and an org up to 256 KiB of them
            held.callback(_body("noisy", MIB).release)
        with pytest.raises(ServerBusyError) as refused:
            _body("noisy", MIB)
        assert refused.value.extra["reason"] == admission.BODY_BYTES
        held.callback(_body("quiet", 200 * 1024).release)
        with pytest.raises(ServerBusyError):
            _body("quiet", 100 * 1024)
        # A body read before its token, as a POST /mcp is, is claimed for its org later.
        early = Admission()
        held.callback(early.release)
        early.reserve(100 * 1024)
        with pytest.raises(ServerBusyError):
            early.identify("noisy")


@pytest.mark.usefixtures("reserve")
def test_a_quiet_org_enters_the_upload_pools_reserve_and_the_noisy_one_cannot() -> None:
    with ExitStack() as held:
        for _ in range(3):  # 4 uploads keep 1
            held.callback(_body("noisy", MIB, upload=True).release)
        with pytest.raises(ServerBusyError) as refused:
            _body("noisy", MIB, upload=True)
        assert refused.value.extra["reason"] == admission.UPLOADS
        held.callback(_body("quiet", MIB, upload=True).release)


@pytest.mark.usefixtures("reserve")
def test_upload_bytes_keep_no_reserve() -> None:
    """One full-size upload's peak is the whole pool, so the pool keeps none."""
    upload = _body("noisy", 64 * MIB, upload=True)
    upload.release()


@pytest.mark.usefixtures("reserve")
def test_one_body_past_the_pool_less_its_reserve_gets_413() -> None:
    with pytest.raises(PayloadTooLargeError) as caught:
        _body("quiet", 6 * MIB + 1)
    assert caught.value.status_code == 413 and caught.value.extra["limit_bytes"] == 6 * MIB
    _body("quiet", 6 * MIB).release()


def test_without_a_reserve_the_413_bound_is_the_whole_pool() -> None:
    with pytest.raises(PayloadTooLargeError) as caught:
        _body("quiet", 8 * MIB + 1)
    assert caught.value.extra["limit_bytes"] == 8 * MIB
    _body("quiet", 8 * MIB).release()


# ---------------------------------------------------------------- an org's own cap


@contextmanager
def _request(org: str) -> Iterator[None]:
    """One request: its arrival slot, then its org's tenant slot."""
    with admission.admitted(Admission()) as adm:
        adm.take(admission.REQUESTS)
        with tenant_slots.hold(org):
            yield


@pytest.mark.usefixtures("reserve")
def test_an_override_above_the_unreserved_pool_is_held_to_it_and_a_quiet_org_enters() -> None:
    tenant_slots.set_inflight_cap("noisy", 100)
    assert tenant_slots.inflight_cap("noisy") == 6  # 8 less a reserve of 2
    with ExitStack() as held:
        for _ in range(6):
            held.enter_context(_request("noisy"))
        with pytest.raises(RateLimitedError), _request("noisy"):
            pass
        with _request("quiet"):
            assert tenant_slots._IN_FLIGHT == {"noisy": 6}


def test_without_a_reserve_an_override_is_held_to_the_whole_pool() -> None:
    tenant_slots.set_inflight_cap("noisy", 100)
    assert tenant_slots.inflight_cap("noisy") == 8
    tenant_slots.set_inflight_cap("noisy", 3)
    assert tenant_slots.inflight_cap("noisy") == 3


# ---------------------------------------------------------------- ClickHouse slots


class _Result:
    column_names = ("value",)
    result_rows = [(1,)]


class _Driver:
    """A ClickHouse driver whose reads naming `hold` wait for `release`."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        if "hold" in sql:
            await self.release.wait()
        return _Result()

    async def close(self) -> None:
        return None


def _ch(monkeypatch: pytest.MonkeyPatch) -> tuple[ch.CHClient, _Driver]:
    monkeypatch.setattr(settings, "ch_pool_maxsize", 8)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 100)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 0.5)
    client = ch.CHClient()
    driver = _Driver()
    client._client = driver  # type: ignore[assignment]
    return client, driver


async def _read(client: ch.CHClient, org: str, sql: str, *, share: bool = False) -> Any:
    with tenant_slots.hold(org), ch.bulk_share() if share else nullcontext():
        return await client.query_all(sql)


@pytest.mark.usefixtures("reserve")
async def test_a_quiet_org_enters_the_clickhouse_pools_reserve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, driver = _ch(monkeypatch)
    noisy = [asyncio.create_task(_read(client, "noisy", "SELECT hold")) for _ in range(6)]
    await asyncio.sleep(0.01)
    assert client._slots is not None and client._slots.held == {"noisy": 6}
    with pytest.raises(OverloadedError):
        await _read(client, "noisy", "SELECT 1")  # waits out ch_pool_wait_ms, refused
    assert await asyncio.wait_for(_read(client, "quiet", "SELECT 1"), 0.05) == [{"value": 1}]
    driver.release.set()
    await asyncio.gather(*noisy)
    assert client._slots.in_use == 0 and client._slots.held == {}


async def test_without_a_reserve_the_noisy_org_fills_the_clickhouse_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, driver = _ch(monkeypatch)
    noisy = [asyncio.create_task(_read(client, "noisy", "SELECT hold")) for _ in range(8)]
    await asyncio.sleep(0.01)
    with pytest.raises(OverloadedError):
        await _read(client, "quiet", "SELECT 1")
    driver.release.set()
    await asyncio.gather(*noisy)


@pytest.mark.usefixtures("reserve")
async def test_a_quiet_org_enters_the_clickhouse_shares_reserve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, driver = _ch(monkeypatch)  # a share of 4 keeps 1
    noisy = [
        asyncio.create_task(_read(client, "noisy", "SELECT hold", share=True)) for _ in range(3)
    ]
    await asyncio.sleep(0.01)
    late = asyncio.create_task(_read(client, "noisy", "SELECT 1", share=True))
    quiet = await asyncio.wait_for(_read(client, "quiet", "SELECT 1", share=True), 0.05)
    assert quiet == [{"value": 1}] and not late.done()
    driver.release.set()
    await asyncio.gather(*noisy, late)


# ---------------------------------------------------------------- Postgres connections


@contextmanager
def _as(org: str) -> Iterator[None]:
    before = tenant_pool.set_key(org)
    try:
        yield
    finally:
        tenant_pool.set_key(before)


async def _connection(pool: FakePool, org: str, leave: asyncio.Event) -> None:
    with _as(org):
        async with pg._acquire(pool):
            await leave.wait()


async def _checkout(pool: FakePool, org: str) -> None:
    with _as(org):
        async with pg._acquire(pool):
            pass


@pytest.mark.usefixtures("reserve")
async def test_a_quiet_org_takes_the_two_reserved_postgres_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 100)
    pool, leave = FakePool(), asyncio.Event()
    noisy = [asyncio.create_task(_connection(pool, "noisy", leave)) for _ in range(2)]
    await asyncio.sleep(0.01)
    with pytest.raises(pg.PgPoolBusyError):
        await _checkout(pool, "noisy")
    quiet = [asyncio.create_task(_connection(pool, "quiet", leave)) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert pg.pool_reading()["in_use"] == 4 and pg.pool_reading()["max"] == 4
    with pytest.raises(pg.PgPoolBusyError):
        await _checkout(pool, "other")  # light orgs filled the reserve
    leave.set()
    await asyncio.gather(*noisy, *quiet)
    assert pg._pool_places().held == {}


async def test_without_a_reserve_the_noisy_org_fills_the_postgres_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 100)
    pool, leave = FakePool(), asyncio.Event()
    noisy = [asyncio.create_task(_connection(pool, "noisy", leave)) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert pg.pool_reading()["max"] == 2
    with pytest.raises(pg.PgPoolBusyError):
        await _checkout(pool, "quiet")
    leave.set()
    await asyncio.gather(*noisy)


# ---------------------------------------------------------------- the document bucket's slots

DOC = object_store.Location("made-up", "one")


def _busy(what: str) -> dict[str, Any]:
    """What a transfer or a stream that finds no slot answers, whichever org asks."""
    return {
        "code": "OVERLOADED",
        "message": f"every document bucket {what} of this process is busy; retry shortly",
        "retry_after_s": 1,
    }


class _OneChunk:
    def __init__(self) -> None:
        self.left = [b"x"]

    def read(self, n: int = -1) -> bytes:
        return self.left.pop() if self.left else b""

    def close(self) -> None:
        return None


class _Bucket:
    """A bucket client. `get_object` counts its calls and answers a body of one chunk once
    `served` is set, as it is unless a case clears it; `list_objects_v2` blocks its bucket
    thread until `answer` is set."""

    def __init__(self) -> None:
        self.served = threading.Event()  # a case clears it to hold the gets
        self.served.set()
        self.answer = threading.Event()
        self.lock = threading.Lock()
        self.gets = self.getting = self.peak = self.listing = 0

    def get_object(self, **kwargs: object) -> dict[str, object]:
        with self.lock:
            self.gets += 1
            self.getting += 1
            self.peak = max(self.peak, self.getting)
        self.served.wait(10)
        with self.lock:
            self.getting -= 1
        return {"Body": _OneChunk()}

    def list_objects_v2(self, **kwargs: object) -> dict[str, object]:
        with self.lock:
            self.listing += 1
        self.answer.wait(10)
        with self.lock:
            self.listing -= 1
        return {}


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> _Bucket:
    client = _Bucket()
    monkeypatch.setattr(object_store, "_client", lambda: client)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 100)
    return client


async def _until(check: Callable[[], bool]) -> None:
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def _open(org: str) -> AsyncGenerator[bytes, None]:
    """A bucket stream of `org` read to its first chunk: it holds a stream slot until it
    is closed."""
    with _as(org):
        chunks = object_store.stream(DOC)
        await chunks.__anext__()
    return chunks


async def _transfers(held: AsyncExitStack, org: str, n: int) -> None:
    """`n` transfer slots of `org`, held until `held` closes."""
    with _as(org):
        for _ in range(n):
            await held.enter_async_context(object_store.transfer())


async def _bucket_read(org: str) -> bytes | None:
    with _as(org):
        return await object_store.read(DOC)


async def _count(org: str) -> int:
    with _as(org):
        return await object_store.count_under("made-up", "one/")


@pytest.mark.usefixtures("reserve")
async def test_a_quiet_org_opens_the_bucket_stream_the_reserve_keeps(bucket: _Bucket) -> None:
    """A quarter keeps one of the four stream slots. Fails when an org opens a fourth
    stream, when the refusal is not the 503 of a busy bucket or comes after a bucket call,
    when an org that holds no stream cannot open the fourth, or when a closed stream leaves
    its slot counted."""
    opened = [await _open("org-a") for _ in range(3)]
    t0 = time.perf_counter()
    with pytest.raises(OverloadedError) as refused:
        await _open("org-a")
    assert time.perf_counter() - t0 >= 0.05  # after its wait
    assert refused.value.status_code == 503 and refused.value.to_detail() == _busy("stream")
    assert bucket.gets == 3  # refused before its bucket call
    opened.append(await _open("org-b"))  # no stream closed meanwhile: its slot was free
    with pytest.raises(OverloadedError):
        await _open("org-b")
    for chunks in opened:
        await chunks.aclose()
    streams = object_store._slots(object_store._STREAMS, object_store.STREAM_SLOTS)
    assert streams.in_use == 0 and streams.held == {}


@pytest.mark.usefixtures("reserve")
async def test_a_quiet_org_takes_the_bucket_transfers_the_reserve_keeps(bucket: _Bucket) -> None:
    """A quarter keeps two of the eight transfer slots. Fails when an org holding six
    takes a seventh, when an org that holds none is refused one of the two, or when a
    fourth org gets a slot of the full pool."""
    async with AsyncExitStack() as held:
        await _transfers(held, "org-a", 6)
        with pytest.raises(OverloadedError) as refused:
            await _bucket_read("org-a")
        assert refused.value.status_code == 503
        assert refused.value.to_detail() == _busy("transfer")
        assert bucket.gets == 0  # refused before its bucket call
        assert await _bucket_read("org-b") == b"x"
        await _transfers(held, "org-b", 1)
        await _transfers(held, "org-c", 1)
        with pytest.raises(OverloadedError):
            await _bucket_read("org-d")
        transfers = object_store._slots(object_store._TRANSFERS, object_store._TRANSFER_SLOTS)
        assert transfers.held == {"org-a": 6, "org-b": 1, "org-c": 1}
    assert transfers.in_use == 0 and transfers.held == {}


@pytest.mark.usefixtures("reserve")
async def test_a_freed_bucket_transfer_goes_to_the_waiting_org_that_holds_none(
    bucket: _Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a freed transfer slot goes to the oldest waiter, an org that holds six,
    and not to the waiting org that holds none."""
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 300)
    took: list[str] = []
    leave = {org: asyncio.Event() for org in ("org-a", "org-b", "org-c", "org-d")}

    async def hold(org: str) -> None:
        with _as(org):
            async with object_store.transfer():
                took.append(org)
                await leave[org].wait()

    holders = [asyncio.create_task(hold(org)) for org in ["org-a"] * 6 + ["org-b", "org-c"]]
    await _until(lambda: len(took) == 8)
    waiting = asyncio.create_task(hold("org-a"))  # the older waiter
    late = asyncio.create_task(hold("org-d"))
    await asyncio.sleep(0.01)
    leave["org-c"].set()
    await _until(lambda: len(took) == 9)
    assert took[-1] == "org-d"
    with pytest.raises(OverloadedError):
        await asyncio.wait_for(waiting, 2)
    for left in leave.values():
        left.set()
    await asyncio.gather(*holders, late)


@pytest.mark.usefixtures("reserve")
async def test_the_listings_of_one_org_run_three_at_a_time_and_another_orgs_starts(
    bucket: _Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quarter keeps one of the four listing and delete slots. Fails when the listings
    one org asks at once take all four, when another org's listing does not start beside
    them, or when a listing is refused where it waits."""
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 10)
    asked = [asyncio.create_task(_count("org-a")) for _ in range(6)]
    await _until(lambda: bucket.listing >= 3)
    await asyncio.sleep(0.05)  # a fourth, were it let through, would have started
    assert bucket.listing == 3
    asked.append(asyncio.create_task(_count("org-b")))
    await _until(lambda: bucket.listing == 4)
    await asyncio.sleep(0.2)  # twenty times the wait a transfer is refused at
    assert bucket.listing == 4 and not any(task.done() for task in asked)
    bucket.answer.set()
    assert await asyncio.wait_for(asyncio.gather(*asked), 5) == [0] * 7


@pytest.mark.parametrize(("share", "at_once"), [(0.25, 6), (0.5, 4)])
async def test_nine_bucket_reads_of_one_org_run_under_its_share(
    bucket: _Bucket, monkeypatch: pytest.MonkeyPatch, share: float, at_once: int
) -> None:
    """Fails when one org's reads run more at once than the transfer slots outside the
    reserve, or when a read that waits for one of its org's own to end is refused."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: True)
    monkeypatch.setattr(settings, "tenant_pool_reserve", share)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 5000)
    bucket.served.clear()
    reads = [asyncio.create_task(_bucket_read("org-a")) for _ in range(9)]
    await _until(lambda: bucket.getting >= at_once)
    await asyncio.sleep(0.05)  # one more, were it let through, would have started
    assert bucket.getting == at_once
    bucket.served.set()
    assert await asyncio.wait_for(asyncio.gather(*reads), 5) == [b"x"] * 9
    assert bucket.peak == at_once


@pytest.mark.parametrize(
    ("share", "server", "traffic"), [(0.0, True, True), (0.25, False, True), (0.25, True, False)]
)
async def test_without_a_reserve_the_bucket_slots_admit_on_room_alone(
    bucket: _Bucket, monkeypatch: pytest.MonkeyPatch, share: float, server: bool, traffic: bool
) -> None:
    """At a reserve of 0, in a process that is no server process and in one that serves no
    traffic, each bucket pool admits on room alone up to its size. Fails when a pool keeps a
    slot back there."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: server)
    monkeypatch.setattr(settings, "serves_traffic", traffic)
    monkeypatch.setattr(settings, "tenant_pool_reserve", share)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 60)
    opened = [await _open("org-a") for _ in range(4)]
    async with AsyncExitStack() as held:
        await _transfers(held, "org-a", 8)
        streams = object_store._slots(object_store._STREAMS, object_store.STREAM_SLOTS)
        transfers = object_store._slots(object_store._TRANSFERS, object_store._TRANSFER_SLOTS)
        assert streams.held == {"org-a": 4} and transfers.held == {"org-a": 8}
        with pytest.raises(OverloadedError):
            await _open("org-b")
        with pytest.raises(OverloadedError):
            await _bucket_read("org-b")
    asked = [asyncio.create_task(_count("org-a")) for _ in range(6)]
    await _until(lambda: bucket.listing == 4)
    bucket.answer.set()
    assert await asyncio.wait_for(asyncio.gather(*asked), 5) == [0] * 6
    for chunks in opened:
        await chunks.aclose()
    assert bucket.gets == 4


async def test_a_bucket_call_outside_a_request_counts_under_the_key_of_such_work(
    bucket: _Bucket,
) -> None:
    """Fails when a slot taken with no tenant key set counts under no key, which the pool
    could not give back by name."""
    async with object_store.transfer():
        transfers = object_store._slots(object_store._TRANSFERS, object_store._TRANSFER_SLOTS)
        assert transfers.held == {"-": 1}
    assert transfers.in_use == 0 and transfers.held == {}


async def test_a_listing_waits_past_the_wait_a_transfer_is_refused_at(
    bucket: _Bucket, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a listing that finds no slot is refused after `ch_pool_wait_ms`: an
    erasure step or the sweep waits for its slot."""
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 10)
    stalled = [asyncio.create_task(_count("org-a")) for _ in range(4)]
    await _until(lambda: bucket.listing == 4)
    fifth = asyncio.create_task(_count("org-a"))
    await asyncio.sleep(0.2)
    assert bucket.listing == 4 and not fifth.done()
    bucket.answer.set()
    assert await asyncio.wait_for(asyncio.gather(*stalled, fifth), 5) == [0] * 5


# ---------------------------------------------------------------- status computations

STATUS_BUSY = "every code index status slot of this process is busy; retry shortly"


async def _statuses(held: AsyncExitStack, org: str, n: int) -> None:
    """A status slot for each of `org`'s namespaces `code-0` to `code-<n - 1>`, held until
    `held` closes. Each status has a key of its own: two of one key wait on the key's turn."""
    for i in range(n):
        key = (org, f"code-{i}")
        await held.enter_async_context(index_status._status_slot(key, time.monotonic()))


async def _computed(key: tuple[str, str], wait_s: float) -> None:
    """The slot of a status of `key` that would be a TTL old in `wait_s` seconds, taken
    and given back."""
    began = time.monotonic() - settings.code_status_ttl_s + wait_s
    async with index_status._status_slot(key, began):
        pass


async def _status_refused(key: tuple[str, str]) -> OverloadedError:
    """The refusal of a status of `key` that waits a tenth of a second for its slot."""
    t0 = time.perf_counter()
    with pytest.raises(OverloadedError) as refused:
        await _computed(key, 0.1)
    assert time.perf_counter() - t0 >= 0.05  # after its wait
    return refused.value


def _held_calls(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], asyncio.Event]:
    """`curator.status` computed by a stand-in that waits for the event: the org of each
    call that computes, in the order they took their turns."""
    computing: list[str] = []
    leave = asyncio.Event()

    async def computed(input: CuratorStatusInput, *, served: object) -> str:
        computing.append(input.org)
        await leave.wait()
        return input.org

    monkeypatch.setattr(curator_status, "_status", computed)
    return computing, leave


async def _curator_status(org: str) -> Any:
    with _as(org):
        return await curator_status.handle_curator_status(
            CuratorStatusInput(org=org, namespace="a")
        )


@pytest.mark.usefixtures("reserve")
async def test_an_org_computes_six_code_statuses_at_once_and_a_quiet_org_the_next() -> None:
    """A quarter keeps two of the eight status slots. Fails when an org computing six
    statuses takes a seventh slot, when the refusal is not the 503 of busy status slots
    after the status's wait, when an org that holds none is refused the next slot or takes
    a second, or when a status that ended leaves its slot counted."""
    async with AsyncExitStack() as held:
        await _statuses(held, "org-a", 6)
        refused = await _status_refused(("org-a", "code-6"))
        assert refused.status_code == 503 and refused.message == STATUS_BUSY
        assert refused.extra == {"retry_after_s": 1, "reason": "status_busy"}
        await _statuses(held, "org-b", 1)  # no status ended meanwhile: its slot was free
        assert (await _status_refused(("org-b", "code-1"))).message == STATUS_BUSY
        slots = index_status._status_slots
        assert slots.held == {"org-a": 6, "org-b": 1}
    assert slots.in_use == 0 and slots.held == {}


@pytest.mark.usefixtures("reserve")
async def test_a_freed_status_slot_goes_to_the_waiting_org_that_holds_none() -> None:
    """Fails when a freed status slot goes to the oldest waiter, a status of an org that
    holds six, and not to the waiting status of an org that holds none."""
    computing: list[str] = []
    leave = {org: asyncio.Event() for org in ("org-a", "org-b", "org-c", "org-d")}

    async def compute(org: str, i: int, wait_s: float = settings.code_status_ttl_s) -> None:
        began = time.monotonic() - settings.code_status_ttl_s + wait_s
        async with index_status._status_slot((org, f"code-{i}"), began):
            computing.append(org)
            await leave[org].wait()

    holders = [asyncio.create_task(compute("org-a", i)) for i in range(6)]
    holders += [asyncio.create_task(compute(org, 0)) for org in ("org-b", "org-c")]
    await _until(lambda: len(computing) == 8)
    waiting = asyncio.create_task(compute("org-a", 6, 0.4))  # the older waiter
    late = asyncio.create_task(compute("org-d", 0, 2.0))
    await _until(lambda: index_status._status_slots.waiters == 2)
    assert not waiting.done()
    leave["org-c"].set()
    await _until(lambda: len(computing) == 9)
    assert computing[-1] == "org-d"
    with pytest.raises(OverloadedError) as refused:
        await asyncio.wait_for(waiting, 2)
    assert refused.value.message == STATUS_BUSY
    for left in leave.values():
        left.set()
    await asyncio.gather(*holders, late)
    assert index_status._status_slots.held == {}


async def test_a_status_counts_under_the_org_of_its_key_whatever_key_the_caller_holds() -> None:
    """Fails when a status slot counts under the tenant key of the call that started the
    computation: the callers of one computation share it, and it runs in a copy of its
    first caller's context."""
    with _as("org-b"):
        async with index_status._status_slot(("org-a", "code-0"), time.monotonic()):
            assert index_status._status_slots.held == {"org-a": 1}
    assert index_status._status_slots.held == {}


@pytest.mark.parametrize(
    ("share", "server", "traffic"), [(0.0, True, True), (0.25, False, True), (0.25, True, False)]
)
async def test_without_a_reserve_eight_statuses_and_two_calls_run_at_once(
    monkeypatch: pytest.MonkeyPatch, share: float, server: bool, traffic: bool
) -> None:
    """At a reserve of 0, in a process that is no server process and in one that serves no
    traffic, one org takes every status slot and both `curator.status` turns. Fails when a
    pool keeps a slot or a turn back there."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: server)
    monkeypatch.setattr(settings, "serves_traffic", traffic)
    monkeypatch.setattr(settings, "tenant_pool_reserve", share)
    async with AsyncExitStack() as held:
        await _statuses(held, "org-a", 8)
        assert index_status._status_slots.held == {"org-a": 8}
        assert (await _status_refused(("org-b", "code-0"))).message == STATUS_BUSY
    computing, leave = _held_calls(monkeypatch)
    calls = [asyncio.create_task(_curator_status("org-a")) for _ in range(2)]
    await _until(lambda: len(computing) == 2)
    assert curator_status._computing.held == {"org-a": 2}
    leave.set()
    assert await asyncio.wait_for(asyncio.gather(*calls), 5) == ["org-a", "org-a"]
    assert curator_status._computing.held == {}


async def test_a_curator_status_call_counts_under_its_tenant_key_whatever_org_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `curator.status` turn counts under the org the call names and not
    under the tenant key of the request that makes it."""
    computing, leave = _held_calls(monkeypatch)
    with _as("org-b"):
        call = asyncio.create_task(
            curator_status.handle_curator_status(CuratorStatusInput(org="org-a", namespace="a"))
        )
    await _until(lambda: computing == ["org-a"])
    assert curator_status._computing.held == {"org-b": 1}
    leave.set()
    assert await asyncio.wait_for(call, 5) == "org-a"
    assert curator_status._computing.held == {}


@pytest.mark.usefixtures("reserve")
async def test_a_cancelled_wait_for_a_status_slot_holds_nothing() -> None:
    """Fails when a status cancelled in its wait for a slot stays queued for one, or is
    counted as holding one."""
    slots = index_status._status_slots
    async with AsyncExitStack() as held:
        await _statuses(held, "org-a", 6)
        waiting = asyncio.create_task(_computed(("org-a", "code-6"), settings.code_status_ttl_s))
        await _until(lambda: slots.waiters == 1)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert slots.in_use == 6 and slots.waiters == 0
    assert slots.in_use == 0 and slots.held == {}


@pytest.mark.usefixtures("reserve")
async def test_a_status_a_ttl_old_takes_a_free_slot_and_is_refused_where_its_org_may_take_none() -> (
    None
):
    """Fails when a status already a TTL old is refused a free slot its org may take, or
    when it waits for a slot, or takes one, where its org may take none."""
    slots = index_status._status_slots
    await _computed(("org-a", "code-0"), 0)
    assert slots.in_use == 0 and slots.held == {}
    async with AsyncExitStack() as held:
        await _statuses(held, "org-a", 6)
        with pytest.raises(OverloadedError) as refused:
            await asyncio.wait_for(_computed(("org-a", "code-6"), 0), 2)
        assert refused.value.message == STATUS_BUSY
        assert slots.held == {"org-a": 6} and slots.waiters == 0
    assert slots.in_use == 0 and slots.held == {}


# ---------------------------------------------------------------- auth check slots


async def _check(key: str | None, leave: asyncio.Event, inside: list[str | None]) -> None:
    """An auth check handed `key`, which holds its slot until `leave` is set."""
    async with attempts.slot(key):
        inside.append(key)
        await leave.wait()


@contextmanager
def _after_its_wait() -> Iterator[None]:
    """Fails when its block ends before an auth check's wait for a slot could have."""
    t0 = time.perf_counter()
    yield
    assert time.perf_counter() - t0 >= attempts._SLOT_WAIT_S / 2


async def _no_check_slot(key: str | None = None) -> None:
    """An auth check handed `key` gets no slot, and is refused after its wait."""
    with _after_its_wait(), pytest.raises(attempts.Busy):
        async with attempts.slot(key):
            pass


def _check_slots() -> tuple[int, dict[str, int], int]:
    """The running loop's auth check slots: how many are in use, how many each key holds
    and how many checks wait for one."""
    pool = attempts._slots()
    return pool.in_use, dict(pool.held), pool.waiters


def _held_at_each_count(monkeypatch: pytest.MonkeyPatch, table: Any) -> list[dict[str, int]]:
    """What the auth check slots hold at each count of `loom.auth_attempts` in memory, in
    the order the counts are sent."""
    seen: list[dict[str, int]] = []
    count = table.query_all

    async def counted(sql: str, params: Any = None) -> list[dict[str, Any]]:
        seen.append(dict(attempts._slots().held))
        return await count(sql, params)

    monkeypatch.setattr(table, "query_all", counted)
    return seen


@pytest.mark.usefixtures("reserve")
async def test_the_mail_limits_of_an_op_take_a_check_slot_under_the_org_of_its_request(
    monkeypatch: pytest.MonkeyPatch, auth_attempts: Any
) -> None:
    """A quarter keeps two of the eight auth check slots. Fails when the checks that run
    before a token is verified, which count under "-", hold a seventh slot, or when a mail
    limit of an op takes its slot under another key than the tenant key of its request."""
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 0.05)
    held_at = _held_at_each_count(monkeypatch, auth_attempts)
    leave = asyncio.Event()
    inside: list[str | None] = []

    async def before_a_token() -> bool:
        try:
            async with attempts.slot():
                inside.append(None)
                await leave.wait()
        except attempts.Busy:
            return False
        return True

    with _after_its_wait():
        checks = [asyncio.create_task(before_a_token()) for _ in range(8)]
        await _until(lambda: sum(check.done() for check in checks) == 2)
    assert len(inside) == 6 and [check.done() for check in checks] == [False] * 6 + [True] * 2
    with _as("org-a"):
        assert await invites._may_mail("org-a", "u1", "u2@example.com") is True
    assert len(auth_attempts.rows) == 3
    assert held_at and all(held == {"-": 6, "org-a": 1} for held in held_at), held_at
    leave.set()
    assert await asyncio.gather(*checks) == [True] * 6 + [False] * 2
    assert _check_slots() == (0, {}, 0)


@pytest.mark.usefixtures("reserve")
@pytest.mark.parametrize(
    ("heavy", "light"),
    [(None, ("org-a", "org-b")), ("org-a", (None, "org-b"))],
    ids=["before-a-token", "one-org"],
)
async def test_a_key_runs_six_auth_checks_at_once_and_each_slot_past_that_goes_to_a_key_that_holds_none(
    monkeypatch: pytest.MonkeyPatch, heavy: str | None, light: tuple[str | None, str]
) -> None:
    """A quarter keeps two of the eight auth check slots. Fails when the checks of one key,
    "-" for those that run before a token is verified or an org, take a seventh slot, when
    the seventh is refused before its wait, when a key that holds none is refused the next
    slot or takes a second, or when a check that ended leaves its slot counted."""
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 0.05)
    leave = asyncio.Event()
    inside: list[str | None] = []
    checks = [asyncio.create_task(_check(heavy, leave, inside)) for _ in range(6)]
    await _until(lambda: len(inside) == 6)
    await _no_check_slot(heavy)
    checks.append(asyncio.create_task(_check(light[0], leave, inside)))
    await _until(lambda: len(inside) == 7)
    await _no_check_slot(light[0])  # with one slot free: its key holds one already
    checks.append(asyncio.create_task(_check(light[1], leave, inside)))
    await _until(lambda: len(inside) == 8)
    held = {heavy or "-": 6} | {key or "-": 1 for key in light}
    assert _check_slots() == (8, held, 0)
    await _no_check_slot(light[0])
    await _no_check_slot("org-c")
    leave.set()
    await asyncio.gather(*checks)
    assert _check_slots() == (0, {}, 0)


async def test_an_auth_check_counts_under_the_key_it_is_handed_else_under_the_tenant_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an auth check handed a key counts under another, when one handed none,
    or an empty one, counts under anything but the tenant key of its request, "-" for a
    request that holds no tenant slot, or when a check gives its slot back under another
    key than the one it took it under."""
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 0.05)
    async with attempts.slot():
        assert _check_slots() == (1, {"-": 1}, 0)
    async with attempts.slot(""):
        assert _check_slots() == (1, {"-": 1}, 0)
    with _as("org-a"):
        async with attempts.slot():
            assert _check_slots() == (1, {"org-a": 1}, 0)
        async with attempts.slot(""):
            assert _check_slots() == (1, {"org-a": 1}, 0)
        async with attempts.slot("org-b"):
            assert _check_slots() == (1, {"org-b": 1}, 0)
        async with attempts.slot():
            tenant_pool.set_key("org-b")
            assert _check_slots() == (1, {"org-a": 1}, 0)
        assert _check_slots() == (0, {}, 0)
    assert _check_slots() == (0, {}, 0)


def test_each_running_loop_has_auth_check_slots_of_its_own() -> None:
    """Fails when two loops share their auth check slots, as slots kept for the process
    would be, or when a pool refers to its loop, which keeps the slots of a loop that
    ended in the registry."""

    async def one_check() -> tuple[TenantPool, dict[str, int]]:
        async with attempts.slot("org-a"):
            pool = attempts._slots()
            return pool, dict(pool.held)

    (first, held_first), (second, held_second) = asyncio.run(one_check()), asyncio.run(one_check())
    assert first is not second
    assert held_first == held_second == {"org-a": 1}
    gc.collect()
    assert len(attempts._SLOTS) == 0


@pytest.mark.parametrize(
    ("share", "server", "traffic"), [(0.0, True, True), (0.25, False, True), (0.25, True, False)]
)
async def test_without_a_reserve_eight_auth_checks_run_at_once_in_arrival_order(
    monkeypatch: pytest.MonkeyPatch, share: float, server: bool, traffic: bool
) -> None:
    """At a reserve of 0, in a process that is no server process and in one that serves no
    traffic, the checks of one key take all eight auth check slots and a freed slot goes to
    the oldest waiter. Fails when the pool keeps a slot back there, when a freed slot goes
    to another waiter than the oldest, or when a check is refused before its wait."""
    monkeypatch.setattr(tenant_pool, "serving", lambda: server)
    monkeypatch.setattr(settings, "serves_traffic", traffic)
    monkeypatch.setattr(settings, "tenant_pool_reserve", share)
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 2.0)  # each waiter enters well inside it
    leave = [asyncio.Event() for _ in range(4)]  # the first three holders, then the rest
    inside: list[str | None] = []
    checks = [asyncio.create_task(_check(None, leave[min(i, 3)], inside)) for i in range(8)]
    await _until(lambda: len(inside) == 8)
    assert _check_slots() == (8, {"-": 8}, 0)
    for n, key in enumerate((None, "org-a", "org-b"), 1):
        checks.append(asyncio.create_task(_check(key, leave[3], inside)))
        await _until(lambda n=n: attempts._slots().waiters == n)
    for n, left in enumerate(leave[:3], 1):
        left.set()
        await _until(lambda n=n: len(inside) == 8 + n)
    assert inside[8:] == [None, "org-a", "org-b"]
    assert _check_slots() == (8, {"-": 6, "org-a": 1, "org-b": 1}, 0)
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 0.05)
    await _no_check_slot()
    leave[3].set()
    await asyncio.gather(*checks)
    assert _check_slots() == (0, {}, 0)


async def test_an_auth_check_that_raises_or_is_cancelled_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a check whose block raised or was cancelled leaves its slot counted, or
    when a check cancelled in its wait for a slot stays queued for one or is counted as
    holding one."""
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 0.05)
    with pytest.raises(RuntimeError, match="made up"):
        async with attempts.slot("org-a"):
            raise RuntimeError("made up")
    assert _check_slots() == (0, {}, 0)
    leave = asyncio.Event()
    inside: list[str | None] = []
    holder = asyncio.create_task(_check("org-a", leave, inside))
    await _until(lambda: inside == ["org-a"])
    assert _check_slots() == (1, {"org-a": 1}, 0)
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder
    assert _check_slots() == (0, {}, 0)
    full = [asyncio.create_task(_check("org-b", leave, inside)) for _ in range(8)]
    await _until(lambda: len(inside) == 9)
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 5.0)  # cancelled long before it ends
    waiting = asyncio.create_task(_check("org-a", leave, inside))
    await _until(lambda: attempts._slots().waiters == 1)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert _check_slots() == (8, {"org-b": 8}, 0)
    leave.set()
    await asyncio.gather(*full)
    assert _check_slots() == (0, {}, 0)


@pytest.mark.usefixtures("reserve")
async def test_a_mail_limit_that_gets_no_check_slot_for_its_org_sends_no_mail_and_counts_nothing(
    monkeypatch: pytest.MonkeyPatch, auth_attempts: Any
) -> None:
    """Fails when a mail limit whose org is handed no check slot answers that the mail may
    be sent, sends a statement or records a row."""
    monkeypatch.setattr(attempts, "_SLOT_WAIT_S", 0.05)
    held_at = _held_at_each_count(monkeypatch, auth_attempts)
    leave = asyncio.Event()
    inside: list[str | None] = []
    checks = [asyncio.create_task(_check("org-a", leave, inside)) for _ in range(6)]
    await _until(lambda: len(inside) == 6)
    with _as("org-a"):
        with _after_its_wait():
            assert await attempts.Attempts("k", 1, 60).blocked("x") is True
        with _after_its_wait():
            assert await invites._may_mail("org-a", "u1", "u2@example.com") is False
    assert auth_attempts.rows == [] and held_at == []
    assert _check_slots() == (6, {"org-a": 6}, 0)
    leave.set()
    await asyncio.gather(*checks)
    assert _check_slots() == (0, {}, 0)


# ---------------------------------------------------------------- census

# The per-process gates outside the reserve, and why each stays outside it: a file and
# words that stand on that semaphore's line alone among the kept lines of the file, then
# what the gate bounds and why it keeps no reserve.
OUTSIDE_RESERVE = {
    ("server/code/app/index_status.py", "_status_turns"): "one key's turn to compute its "
    "status: a permit a key, shared by no org",
    ("server/core/ch.py", "_heartbeat_slots"): "the process's own liveness statements: no org's",
    ("server/core/ch.py", "_proof_slots"): "a coordination proof is shared by every request "
    "waiting on it",
    ("server/core/pg.py", "self.connections"): "the places of a connection a server process "
    "opens beside its pool (`pg._OwnConnection`), each named in OWN_CONNECTIONS",
    # One request's, job's, pass's or command's own gate.
    ("server/auth/namespace_labels.py", "_GATE_CHECKS_AT_ONCE"): "the gate checks one "
    "request's label scopes share (`GateChecks`): one request's own gate",
    ("server/core/scan_slots.py", "self.permits"): "the statements of one request's claim on "
    "its org's scan slots (`Account`): one request's own gate",
    ("server/knowledge/app/search.py", "self._gate ="): (
        "one audience count's concurrent statements. Each _cut_nearest call builds its "
        "own _AtOnce and still takes its slots from the tenant pool"
    ),
    ("server/knowledge/app/composite_run.py", "_SLOTS[reach]"): "the parts one live.query "
    "request runs at once, kept under the request's reach: one request's own gate",
    ("server/knowledge/app/embed_drain.py", "calls_at_once()"): "one content drain turn's "
    "routed parts, bounded by the number of reply buffers a process holds",
    ("server/knowledge/app/embed_drain.py", "self.slots[key]"): "one content drain turn's "
    "calls for a single org and role, shared with no other org",
    ("server/knowledge/app/search.py", "self._gate"): "the statements of one request's "
    "audience count (`_AtOnce` in `_cut_nearest`): one request's own gate",
    ("server/memory/app/handlers.py", "width="): "the width of one request's best-effort "
    "claim: one request's own gate",
    ("server/code/app/index/egress.py", "self._slots"): "the tunnels of one repository job's "
    "proxy (`EgressProxy`): one job's own gate",
    ("server/code/app/index/egress_relay.py", "MAX_BRIDGES"): "the bridges of the relay "
    "process inside one job's sandbox: one job's own gate, in a process of its own",
    ("server/knowledge/app/decision_mining.py", "gate = gate or"): "the places of a "
    "`mine_batch` call handed no gate; the pass hands its own, a local of `_mine_orgs`, and "
    "no request waits on either",
    ("server/memory/workers/conflict_resolver.py", "self.slots"): "the rows one resolver "
    "pass judges at once (`_Pass`): one worker pass's own gate",
    ("server/cli/code_backfill.py", "args.concurrency"): "the files one process of a "
    "backfill command ingests at once: one command's own gate",
    # Taken before an org is verified.
    ("server/router/directory.py", "_lookups"): "the directory lookups a router replica runs "
    "at once (LOOKUP_SLOTS): a lookup carries no verified org",
    # Held to a part by an org's own cap.
    ("server/knowledge/app/grep.py", "GREP_SLOTS"): "the knowledge.grep calls a process runs "
    "at once: an org's own cap holds it to GREP_ORG_SLOTS of them (`org_shared_slot`)",
    ("server/insights/app/cost.py", "_GROUP_READS"): "the group reads of cost.summary a "
    "process runs at once (`cost_group_reads_max_concurrent`): an org's own cap holds it "
    "to half of them, at least one (`org_shared_slot`)",
    ("server/memory/app/blacklist_guard.py", "_thread_slots"): "the blacklist matcher "
    "threads: an org's own turns hold it to MATCHERS_PER_ORG of them",
    ("server/memory/app/blacklist_guard.py", "_org_slots[org]"): "one org's turns on the "
    "matcher threads: one org's own gate",
    # A pool of one.
    ("server/identity/app/ontology_plan_apply.py", "PARSE_SLOT"): "one YAML parse a process: "
    "a pool of one has no share to keep",
    ("server/knowledge/app/archive_leg.py", "_LEG_SLOT"): "one archive leg a process, taken "
    "without waiting: a pool of one has no share to keep, and nothing waits on it",
    ("server/embedding/local_rerank.py", "self.slot"): "one local rerank inference a "
    "process: a pool of one, with its own rule for the next org's turn (`_Turns.seat`)",
    # Never waited on, or held for one step.
    ("server/knowledge/app/catalog_sets.py", "SETS_AT_ONCE"): "the set counts a replica runs "
    "at once: never waited on; a refresh that finds no slot is dropped, and its "
    "namespace's next read starts it again",
    ("server/live/app/cards.py", "_STEPS"): "the cards steps a process makes at once: a "
    "cards run is a task of its own that no request waits on; it takes a slot for one step "
    "and gives it back between steps",
    ("server/code/app/index/cpu_gate.py", "held = (size,"): "the extractor walks of the code "
    "ingest that run in threads at once (`code_ingest_cpu_threads`): a turn at the "
    "interpreter for one walk, given back when its thread ends; the walks of every pass "
    "take turns in arrival order",
    # Behind its client's slots.
    ("server/core/chdb.py", "self._gate"): "the statements the embedded engine runs at once: "
    "as many as the slots of the client that owns it, which admit a statement first, while "
    "the pool gate is on (`LOOM_CH_POOL_MAXSIZE` and `LOOM_CH_POOL_WAIT_MS` above 0)",
    # The builder of the semaphores a loop keeps.
    ("server/core/slots.py", "loop_value(registry"): "nothing by itself: the builder "
    "`loop_semaphore`, each call of which is named at its own line",
}
# Each connection a server process opens beside its pool, and why it stays outside the
# reserve.
OWN_CONNECTIONS = {
    "_LATCH_PROOF": "a Postgres session-protection proof is shared by every request waiting on it",
    "_HEARTBEAT": "the process's own liveness statements: no org's",
}
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _builder(call: ast.Call) -> str:
    """The name `call` calls when it builds a semaphore ('' when it builds none): one that
    ends in `Semaphore`, or `slots.loop_semaphore`, which builds one for each event loop."""
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
    return name if name.endswith("Semaphore") or name == "loop_semaphore" else ""


def _kept(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> bool:
    """False for a semaphore that is the whole value of a function's plain local, or one
    of the two values an `if` expression gives it: a gate that belongs to one call of its
    function."""
    if _builder(call) == "loop_semaphore":
        return True  # it reads a registry kept for the loop
    value: ast.expr = call
    parent = parents[call]
    while isinstance(parent, ast.IfExp) and value is not parent.test:
        value, parent = parent, parents[parent]
    scope: ast.AST | None = parent
    while scope is not None and not isinstance(scope, _SCOPES):
        scope = parents.get(scope)
    if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
        return True  # bound by a module, a class body or a lambda
    if isinstance(parent, ast.Assign) and parent.value is value:
        targets = parent.targets
    elif isinstance(parent, ast.AnnAssign) and parent.value is value:
        targets = [parent.target]
    else:
        return True  # an argument, an entry, a part of a larger value
    names = [target.id for target in targets if isinstance(target, ast.Name)]
    if len(names) != len(targets):
        return True  # an attribute or a subscript
    shared = {
        name
        for node in ast.walk(scope)
        if isinstance(node, ast.Global | ast.Nonlocal)
        for name in node.names
    }
    return not shared.isdisjoint(names)


def _kept_semaphores(root: Path = ROOT / "server") -> list[tuple[str, int, str]]:
    """Each semaphore under `root` that is kept past one call, in file and line order: its
    file from `root`'s parent, its line number and the line's text."""
    found = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "emaphore" not in text:
            continue  # only a file that holds the word is parsed
        tree = ast.parse(text, filename=str(path))
        parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _builder(node) and _kept(node, parents)
        ]
        file, lines = path.relative_to(root.parent).as_posix(), text.splitlines()
        found += [
            (file, call.lineno, lines[call.lineno - 1])
            for call in sorted(calls, key=lambda call: (call.lineno, call.col_offset))
        ]
    return found


def _misnamed(found: list[tuple[str, int, str]], entries: Iterable[tuple[str, str]]) -> list[str]:
    """What is wrong between the kept lines `found` and the `entries` that name them, one
    message each: a line no entry names or more than one names, the entries that name no
    line, and an entry that names more than one. Empty when they pair one to one."""
    wrong, lines = [], {entry: [] for entry in entries}
    for path, lineno, line in found:
        named = [entry for entry in lines if entry[0] == path and entry[1] in line]
        for entry in named:
            lines[entry].append(f"{path}:{lineno}")
        if not named:
            wrong.append(
                f"{path}:{lineno} keeps a semaphore past one call: make it a TenantPool, or name "
                f"it in OUTSIDE_RESERVE with what it bounds and why it keeps no reserve: {line}"
            )
        elif len(named) > 1:
            wrong.append(f"{path}:{lineno} is named by more than one entry, {named}: {line}")
    if stale := {entry for entry, at in lines.items() if not at}:
        wrong.append(f"stale entries: {stale}")
    wrong += [
        f"{entry} names more than one kept line: give each line words of its own: {at}"
        for entry, at in lines.items()
        if len(at) > 1
    ]
    return wrong


def _own_connections() -> list[str]:
    """The name each `_OwnConnection(...)` in pg.py is bound to ('' when none)."""
    tree = ast.parse((ROOT / "server/core/pg.py").read_text())
    bound = {
        id(node.value): ast.unparse(node.targets[0])
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
    }
    return [
        bound.get(id(node), "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "_OwnConnection"
    ]


def test_every_per_process_pool_keeps_the_reserve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on a pool a request takes from that bypasses `TenantPool`: an admission pool,
    the ClickHouse slots, their share or the stream slots, the Postgres places, the
    document bucket's transfer, stream or listing slots, the code index status slots, the
    turns of `curator.status` or the auth check slots; on a semaphore kept past one call
    anywhere under `server/` that OUTSIDE_RESERVE does not name with its reason, on an
    entry that names no such line or more than one, and on a line two entries name; and on
    a connection beside the Postgres pool that OWN_CONNECTIONS does not name with its
    reason. The finder does not see a semaphore built as a function's plain local and
    stored or returned afterwards, one built from the class handed uncalled as a factory
    (`defaultdict(asyncio.Semaphore)`) or called under another name, nor a bound that is
    not a semaphore (a counter, a lock, a queue, a thread pool)."""
    monkeypatch.setattr(settings, "ch_pool_maxsize", 8)
    client = ch.CHClient()
    pools: dict[str, Any] = {name: admission._POOLS[name] for name in admission.POOLS}
    pools["clickhouse slots"] = client._slots
    pools["clickhouse share"] = client._share_slots
    pools["clickhouse streams"] = client._stream_slots
    pools["code status slots"] = index_status._status_slots
    pools["curator.status turns"] = curator_status._computing

    async def of_a_loop() -> None:
        pools["postgres pool"] = pg._pool_places()
        for name in pg._class_caps():
            pools[f"postgres {name} sessions"] = pg._class_places(name)
        for name, registry, size in (
            ("transfers", object_store._TRANSFERS, object_store._TRANSFER_SLOTS),
            ("streams", object_store._STREAMS, object_store.STREAM_SLOTS),
            ("listings", object_store._LISTINGS, object_store.LISTING_SLOTS),
        ):
            pools[f"bucket {name}"] = object_store._slots(registry, size)
        pools["auth check slots"] = attempts._slots()
        pools["embedding reply buffers"] = embedding_route._buffer()

    asyncio.run(of_a_loop())
    for name, pool in pools.items():
        assert isinstance(pool, TenantPool), name
    wrong = _misnamed(_kept_semaphores(), OUTSIDE_RESERVE)
    assert not wrong, "\n".join(wrong)
    owned = _own_connections()
    assert sorted(owned) == sorted(OWN_CONNECTIONS), f"connections beside the pool: {owned}"
    # `_acquire` takes no request place only for those in `pg._OWN_CONNECTIONS`.
    assert set(pg._OWN_CONNECTIONS) == {getattr(pg, name) for name in OWN_CONNECTIONS}


# A module that builds a semaphore in each form the finder reads as kept past one call,
# and in the three it leaves out.
FORMS = """\
import asyncio
import threading
from asyncio import Semaphore
from dataclasses import dataclass, field

from server.core.slots import loop_semaphore

SLOTS = asyncio.Semaphore(2)  # kept: at module level
_by_key, _registry, _pair, _gate = {}, {}, None, None


@dataclass
class Checks:
    slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))  # kept


class Pass:
    def __init__(self, gate=None):
        self.slots = asyncio.Semaphore(2)  # kept: an attribute
        _by_key["pass"] = asyncio.Semaphore(2)  # kept: a dict entry
        self.claim = dict(width=asyncio.Semaphore(1))  # kept: a keyword argument
        self.relay = run(threading.BoundedSemaphore(2))  # kept: an argument
        self.gate = gate if gate else asyncio.Semaphore(2)  # kept: an attribute
        gate = gate or asyncio.Semaphore(2)  # kept: not the whole value


def of_the_loop():
    global _pair, _gate
    _pair = (asyncio.get_running_loop(), asyncio.Semaphore(2))  # kept: in a tuple
    _gate = Semaphore(2)  # kept: a name declared global
    slots = loop_semaphore(_registry, 2)  # kept: the loop's registry
    turn = None

    class Turns:
        slot = asyncio.Semaphore(1)  # kept: a class attribute

    def later():
        nonlocal turn
        turn = asyncio.Semaphore(2)  # kept: a name declared nonlocal

    return slots, Turns, later


async def fan_out(work, shared=None):
    gate = asyncio.Semaphore(2)  # local
    gate = shared if shared is not None else asyncio.Semaphore(2)  # local
    turns: threading.Semaphore = threading.Semaphore(2)  # local
    async with gate:
        with turns:
            await work()
"""


def test_the_census_finds_a_semaphore_kept_past_one_call(tmp_path: Path) -> None:
    """Fails when the finder misses a semaphore kept past one call in a form of FORMS,
    lists a function's plain local, skips a file in a subfolder, or lists a line of a
    file that builds no semaphore."""
    root = tmp_path / "pkg"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "forms.py").write_text(FORMS)
    (root / "none.py").write_text("import asyncio\n\nLOCK = asyncio.Lock()\n")
    (root / "word.py").write_text("# A Semaphore would bound this.\nSLOTS = 2\n")
    lines = FORMS.splitlines()
    kept = [(n, line) for n, line in enumerate(lines, 1) if "# kept" in line]
    assert len(kept) == 13 and sum("# local" in line for line in lines) == 3
    assert _kept_semaphores(root) == [("pkg/sub/forms.py", n, line) for n, line in kept]


def test_an_entry_of_the_census_names_one_kept_line() -> None:
    """`_misnamed` answers nothing when each kept line has one entry and each entry one
    line, and one message for a line no entry names, a line two entries name, an entry
    that names no line and an entry that names two lines."""
    slots, gate = ("pkg/a.py", "SLOTS"), ("pkg/a.py", "_gate")
    first = ("pkg/a.py", 3, "SLOTS = asyncio.Semaphore(2)")
    second = ("pkg/a.py", 7, "_gate = asyncio.Semaphore(2)")
    assert _misnamed([first, second], [slots, gate]) == []
    [unnamed] = _misnamed([first, second], [slots])
    assert unnamed.startswith("pkg/a.py:7 keeps a semaphore past one call")
    assert unnamed.endswith(second[2])
    both = ("pkg/a.py", 9, "_gate = SLOTS.setdefault(key, asyncio.Semaphore(2))")
    [twice] = _misnamed([both], [slots, gate])
    assert twice == f"pkg/a.py:9 is named by more than one entry, {[slots, gate]}: {both[2]}"
    assert _misnamed([first], [slots, gate]) == ["stale entries: " + str({gate})]
    more = ("pkg/a.py", 5, "MORE_SLOTS = asyncio.Semaphore(2)")
    [wide] = _misnamed([first, more], [slots])
    assert wide.startswith(f"{slots} names more than one kept line: give each line words")
    assert wide.endswith(str(["pkg/a.py:3", "pkg/a.py:5"]))


@pytest.mark.usefixtures("reserve")
def test_optional_work_counts_only_the_unreserved_slots_as_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Taken-up reads start only with free slots (`ch.pool_has_room`): the reserve is not
    theirs to fill."""
    monkeypatch.setattr(settings, "ch_pool_maxsize", 8)
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 100)
    assert ch.pool_has_room(6) and not ch.pool_has_room(7)


async def test_optional_work_finds_room_in_the_postgres_pool_only_with_a_free_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Optional work beside a request's reads starts only when a pooled connection is
    free. Fails when it is told there is room in a pool whose places are all taken,
    where its wait would stand ahead of the reads sent after it, or none in a pool with
    a free place."""
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 100)
    pool, leave = FakePool(), asyncio.Event()
    assert pg.pool_has_room(2) and not pg.pool_has_room(3)
    held = [asyncio.create_task(_connection(pool, "busy", leave))]
    await asyncio.sleep(0.01)
    assert pg.pool_has_room(1) and not pg.pool_has_room(2)
    held.append(asyncio.create_task(_connection(pool, "busy", leave)))
    await asyncio.sleep(0.01)
    assert not pg.pool_has_room(1)
    leave.set()
    await asyncio.gather(*held)
    assert pg.pool_has_room(2)


@pytest.mark.usefixtures("reserve")
async def test_optional_work_leaves_the_reserved_postgres_connections_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reserve is kept for the orgs that hold little. Fails when optional work is
    told there is room once only reserved connections are free."""
    monkeypatch.setattr(settings, "pg_pool_max_size", 2)
    monkeypatch.setattr(settings, "pg_statement_timeout_ms", 100)
    pool, leave = FakePool(), asyncio.Event()
    noisy = [asyncio.create_task(_connection(pool, "noisy", leave)) for _ in range(2)]
    await asyncio.sleep(0.01)
    assert pg.pool_reading()["in_use"] == 2 and pg.pool_reading()["max"] == 4
    assert not pg.pool_has_room(1)
    leave.set()
    await asyncio.gather(*noisy)
    assert pg.pool_has_room(1)
