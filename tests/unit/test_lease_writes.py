"""An uncertain send keeps its durable fence until its server deadline passes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import clickhouse_connect
import pytest
import pytest_asyncio
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

import server.core.ch as ch_mod
from server.core import lease_writes as writes
from server.core.ch_errors import error_code, refused_before_it_ran
from server.core.errors import BackendTimeoutError
from server.transport._common import _busy_lease
from tests.unit.ch_fake import no_connection, server_error
from tests.unit.claims_fake import FakeLockTable, keys_one_by_one, lease_rows
from tests.unit.clock_fake import ManualClock, idle_time, needs_session_loop


@pytest.fixture(autouse=True)
def _keys_one_by_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The multi-key tests here stub `leases.take`; a one-key fence takes no wave."""
    keys_one_by_one(monkeypatch)


@pytest_asyncio.fixture
async def idle_loop(request: pytest.FixtureRequest) -> AsyncIterator[ManualClock]:
    """The test's loop on a clock that moves only while every task waits
    (`clock_fake.idle_time`). An admission ends its wait on the module's clock or on the
    loop's, whichever is first: a test that sets the module's clock for an admission that
    waits takes this fixture, so the time its own steps take on the host ends no wait."""
    needs_session_loop(request)
    loop = asyncio.get_running_loop()
    with idle_time(loop, ManualClock(t=loop.time())) as clock:
        yield clock


def _within_its_wait(elapsed: float, wait_s: float) -> None:
    """Fail a fake pause that ran the module's clock a pause past `wait_s`. A fake pause
    never lets the loop go idle, so the loop's timer cannot end a wait there: an admission
    that stopped reading the module's clock would retry without end, and the suite has no
    timeout for a test."""
    assert elapsed < wait_s + 0.1, f"an admission of {wait_s} s paused to {elapsed} s"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, TimeoutError, asyncio.CancelledError])
async def test_fence_retains_only_uncertain_holder(
    monkeypatch: pytest.MonkeyPatch, failure: type[BaseException] | None
) -> None:
    state = SimpleNamespace(expired=False, deadline=0.0)

    def expire() -> None:
        state.expired = True

    lease = SimpleNamespace(name="scope", let_expire=expire)
    take = AsyncMock(return_value=lease)
    release = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)

    @contextmanager
    def deadline(value: float):
        state.deadline = value
        yield

    monkeypatch.setattr(writes.rmt_carry, "under_lease", deadline)

    async def work() -> None:
        async with writes.fenced("scope") as uncertain:
            uncertain(True)
            if failure:
                raise failure()
            uncertain(False)

    if failure:
        with pytest.raises(failure):
            await work()
    else:
        await work()
    assert state.expired == bool(failure)
    assert state.deadline > writes.time.monotonic()
    ttl = take.call_args.kwargs["ttl_s"]
    assert 0.4 * ttl + 30 + 5 <= ttl
    release.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_unavailable_fence_never_enters_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=None))
    with pytest.raises(writes.BackendUnavailableError):
        async with writes.fenced("scope"):
            pytest.fail("writer admitted without fence")


def test_nested_fences_keep_the_earliest_send_deadline() -> None:
    from server.core import rmt_carry

    with rmt_carry.under_lease(10):
        with rmt_carry.under_lease(20):
            assert rmt_carry.lease_end() == 10
        with rmt_carry.under_lease(5):
            assert rmt_carry.lease_end() == 5
        assert rmt_carry.lease_end() == 10


def test_a_renewed_lease_moves_the_end_each_send_reads() -> None:
    from server.core import rmt_carry

    end = [5.0]
    with rmt_carry.under_lease(lambda: end[0]):
        with rmt_carry.under_lease(20):
            assert rmt_carry.lease_end() == 5
            end[0] = 30.0  # a renewal
            assert rmt_carry.lease_end() == 20
        assert rmt_carry.lease_end() == 30
    assert rmt_carry.lease_end() is None and not rmt_carry.sent_under_lease()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_batch_admission_failure_releases_successful_peers(monkeypatch, cancel):
    entered = asyncio.Event()
    lease = SimpleNamespace(let_expire=lambda: None)
    released = AsyncMock()

    async def take(name, **kw):
        if name == "a":
            return lease
        entered.set()
        if cancel:
            await asyncio.Event().wait()
        raise RuntimeError("control store failed")

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", released)

    async def write():
        async with writes.fenced_many(["a", "b"]):
            pytest.fail("a partial admission cannot write")

    task = asyncio.create_task(write())
    await entered.wait()
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await task
    released.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_batch_checks_the_earliest_holder_before_sending(monkeypatch):
    first, second = SimpleNamespace(), SimpleNamespace()
    take = AsyncMock(side_effect=[first, second])
    release = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda lease, ttl: 0 if lease is first else 24)
    with pytest.raises(writes.FenceUnavailableError, match="expired"):
        async with writes.fenced_many(["a", "b"]):
            pytest.fail("batch admission exhausted its earliest holder")
    assert release.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pool", [0, 1, 8, 64])
async def test_batch_release_does_not_overload_its_own_pool(monkeypatch, pool):
    names = [f"k{i}" for i in range(1000)]
    remaining = set(names)
    active = 0
    peak = 0

    async def take(name, **kw):
        return SimpleNamespace(name=name)

    async def release(lease):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if active > (pool or 64):
                return  # a refused release leaves its durable holder in place
            await asyncio.sleep(0)
            remaining.remove(lease.name)
        finally:
            active -= 1

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.settings, "ch_pool_maxsize", pool)
    monkeypatch.setattr(writes.settings, "ch_write_fence_concurrency", 3)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    async with writes.fenced_many(names):
        pass
    assert not remaining, "cleanup cannot strand keys by exceeding the connection pool"
    assert peak == min(3, pool or 3)


@pytest.mark.asyncio
async def test_waiting_batch_releases_partial_admission_before_retry(monkeypatch, idle_loop):
    held = set()
    attempts = iter(["a", None, "a", "b"])
    elapsed = 0.0

    async def take(name, **kw):
        result = next(attempts)
        if result is None:
            return None
        held.add(result)
        return SimpleNamespace(name=result)

    async def release(lease):
        held.remove(lease.name)

    async def pause(delay):
        nonlocal elapsed
        assert held == set()
        elapsed += delay

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    async with writes.fenced_many(["a", "b"], wait_s=1):
        assert held == {"a", "b"}
    assert not held


@pytest.mark.asyncio
async def test_admission_wait_stops_at_its_deadline(monkeypatch, idle_loop):
    elapsed = 0.0

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay
        _within_its_wait(elapsed, 0.25)

    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=None))
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    with pytest.raises(writes.FenceUnavailableError):
        async with writes.fenced_many(["busy"], wait_s=0.25):
            pytest.fail("a busy holder was admitted")
    assert elapsed == pytest.approx(0.25)


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [0.0, 6.0, 100.0])
async def test_holder_deadline_does_not_move_after_process_suspension(monkeypatch, pause):
    now = 100.0
    deadlines = []

    class Timeout:
        async def __aenter__(self):
            nonlocal now
            now += pause
            return self

        async def __aexit__(self, *args):
            return False

        def expired(self):
            return False

    @contextmanager
    def under(deadline):
        deadlines.append(deadline)
        yield

    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 10.0)
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.asyncio, "timeout", lambda *args: Timeout())
    monkeypatch.setattr(writes.asyncio, "timeout_at", lambda *args: Timeout())
    monkeypatch.setattr(writes.rmt_carry, "under_lease", under)
    async with writes.fenced_many(["key"]):
        pass
    assert deadlines == [110.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("sending", [False, True])
async def test_fence_deadline_is_typed_and_preserves_unknown_outcome(monkeypatch, sending):
    from unittest.mock import Mock

    from server.core.errors import BackendUnavailableError

    lease = SimpleNamespace(name="key", let_expire=Mock())
    release = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=lease))
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 0.001)
    with pytest.raises(BackendUnavailableError) as failed:
        async with writes.fenced_many(["key"]) as uncertain:
            uncertain(sending)
            await asyncio.Event().wait()
    assert failed.value.status_code == 503
    assert failed.value.extra["outcome_unknown"] is sending
    assert failed.value.extra["retry_after_s"] > 0
    assert lease.let_expire.call_count == int(sending)
    release.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_inner_timeout_keeps_its_original_error(monkeypatch):
    from unittest.mock import Mock

    lease = SimpleNamespace(name="key", let_expire=Mock())
    release = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=lease))
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24)
    inner = TimeoutError("client insert outcome unknown")
    with pytest.raises(TimeoutError) as failed:
        async with writes.fenced_many(["key"]) as uncertain:
            uncertain(True)
            raise inner
    assert failed.value is inner
    lease.let_expire.assert_called_once()
    release.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_admission_deadline_cancels_acquisition_and_waits_for_cleanup(monkeypatch):
    entered = asyncio.Event()
    releasing = asyncio.Event()
    finish_release = asyncio.Event()
    lease = SimpleNamespace()
    deadlines = []
    timeout_at = asyncio.timeout_at

    def deadline(when):
        result = timeout_at(when)
        deadlines.append(result)
        return result

    async def take(name, **kw):
        if name == "a":
            return lease
        entered.set()
        await asyncio.Event().wait()

    async def release(held):
        assert held is lease
        releasing.set()
        await finish_release.wait()

    async def write():
        async with writes.fenced_many(["a", "b"], wait_s=60):
            pytest.fail("the expired admission cannot enter the writer")

    monkeypatch.setattr(writes.asyncio, "timeout_at", deadline)
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    task = asyncio.create_task(write())
    try:
        await entered.wait()
        assert len(deadlines) == 1, "acquisition must have an absolute timeout"
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        await releasing.wait()
        assert not task.done(), "the caller must wait for shielded holder cleanup"
        finish_release.set()
        with pytest.raises(writes.FenceUnavailableError):
            await task
    finally:
        finish_release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, asyncio.CancelledError])
async def test_admission_keeps_the_original_backend_error(monkeypatch, failure):
    error = failure("control store interrupted")
    monkeypatch.setattr(writes.leases, "take", AsyncMock(side_effect=error))
    with pytest.raises(failure) as failed:
        async with writes.fenced_many(["key"], wait_s=60):
            pytest.fail("failed admission cannot enter the writer")
    assert failed.value is error


@pytest.mark.asyncio
async def test_zero_wait_refuses_after_one_attempt(monkeypatch):
    take = AsyncMock(return_value=None)
    sleep = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.asyncio, "sleep", sleep)
    with pytest.raises(writes.FenceUnavailableError):
        async with writes.fenced_many(["key"], wait_s=0):
            pytest.fail("busy admission cannot enter the writer")
    take.assert_awaited_once()
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_writer_can_finish_after_its_admission_budget(monkeypatch, idle_loop):
    loop = asyncio.get_running_loop()
    deadlines = []
    native_timeout = asyncio.timeout_at
    complete = asyncio.Event()
    lease = SimpleNamespace()
    release = AsyncMock()

    def timeout_at(when):
        result = native_timeout(when)
        deadlines.append(result)
        return result

    monkeypatch.setattr(writes.asyncio, "timeout_at", timeout_at)
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=lease))
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    # The admission's two clocks are one, which moves only for the wait in the block.
    monkeypatch.setattr(writes, "time", idle_loop)
    async with writes.fenced_many(["key"], wait_s=0.05):
        admission_end = deadlines[0].when()
        handle = loop.call_at(admission_end + 0.001, complete.set)
        try:
            await complete.wait()
            assert loop.time() > admission_end
        finally:
            handle.cancel()
    release.assert_awaited_once_with(lease)
    assert len(deadlines) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [0, 1, 2])
@pytest.mark.parametrize("backend_cancelled", [False, True])
async def test_admission_settlement_records_every_holder_before_cancellation(
    monkeypatch, cancellations, backend_cancelled
):
    settling, finish = asyncio.Event(), asyncio.Event()
    leases = {name: SimpleNamespace(name=name) for name in ("a", "b")}
    release = AsyncMock()
    insert = AsyncMock()
    original = asyncio.CancelledError("backend admission cancelled")
    native_gather = asyncio.gather
    gathers = 0

    async def take(name, **kw):
        if backend_cancelled and name == "b":
            raise original
        return leases[name]

    async def gather(*tasks, **kw):
        nonlocal gathers
        gathers += 1
        if gathers == 2:
            settling.set()
            await finish.wait()
        return await native_gather(*tasks, **kw)

    async def write():
        async with writes.fenced_many(["a", "b"], wait_s=60):
            await insert()

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24)
    monkeypatch.setattr(writes.asyncio, "gather", gather)
    task = asyncio.create_task(write())
    try:
        await settling.wait()
        for index in range(cancellations):
            task.cancel("admission-cancel" if index == 0 else "again")
            await asyncio.sleep(0)
        finish.set()
        if cancellations or backend_cancelled:
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            if backend_cancelled:
                assert caught.value is original
            else:
                assert caught.value.args == ("admission-cancel",)
            insert.assert_not_awaited()
        else:
            await task
            insert.assert_awaited_once()
        assert sorted(call.args[0].name for call in release.await_args_list) == (
            ["a"] if backend_cancelled else ["a", "b"]
        )
    finally:
        finish.set()
        task.cancel()
        await native_gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [0, 1, 2])
async def test_acquisition_cancellation_waits_for_real_take_cleanup(monkeypatch, cancellations):
    from server.core import leases
    from tests.unit.claims_fake import FakeLockTable

    accepted, finish_take = asyncio.Event(), asyncio.Event()
    releasing, finish_release = asyncio.Event(), asyncio.Event()
    insert = AsyncMock()

    class Keeper(FakeLockTable):
        async def execute(self, sql, params=None, **kw):
            if sql == leases.LOCK_RELEASE:
                releasing.set()
                await finish_release.wait()
            await super().execute(sql, params=params, **kw)
            if sql == leases.LOCK_INSERT:
                accepted.set()
                await finish_take.wait()

    keeper = Keeper()

    async def write():
        async with writes.fenced_many(["key"], ch=keeper, wait_s=60):
            await insert()

    task = asyncio.create_task(write())
    try:
        await accepted.wait()
        assert keeper.holder("key") is not None
        if cancellations:
            task.cancel("first")
        else:
            finish_take.set()
        await releasing.wait()
        if cancellations > 1:
            task.cancel("second")
            await asyncio.sleep(0)
        finish_release.set()
        if cancellations:
            with pytest.raises(asyncio.CancelledError) as caught:
                await task
            insert.assert_not_awaited()
        else:
            await task
            insert.assert_awaited_once()
        assert keeper.keys == {}, "accepted acquisition must be released before returning"
        if cancellations:
            assert caught.value.args == ("first",)
    finally:
        finish_take.set()
        finish_release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
@pytest.mark.parametrize("cancellations", [0, 1, 2])
async def test_backend_failure_cleanup_finishes_before_caller_cancellation(
    monkeypatch, failure, cancellations
):
    from server.core import leases
    from tests.unit.claims_fake import FakeLockTable

    releasing, finish_release, settling = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = failure("backend failed after accepting the holder")
    insert = AsyncMock()
    completed, interrupted = 0, False
    settle = writes._settle_tasks

    class Keeper(FakeLockTable):
        async def execute(self, sql, params=None, **kw):
            nonlocal completed, interrupted
            if sql == leases.LOCK_RELEASE:
                releasing.set()
                try:
                    await finish_release.wait()
                except BaseException:
                    interrupted = True
                    raise
                completed += 1
            await super().execute(sql, params=params, **kw)
            if sql == leases.LOCK_INSERT:
                raise original

    async def observe_settle(tasks, held):
        settling.set()
        await settle(tasks, held)

    keeper = Keeper()
    monkeypatch.setattr(writes, "_settle_tasks", observe_settle)

    async def write():
        try:
            async with writes.fenced_many(["key"], ch=keeper, wait_s=60):
                await insert()
        except (asyncio.CancelledError, leases.LeaseUnavailable) as error:
            return error
        pytest.fail("failed acquisition cannot enter the writer")

    task = asyncio.create_task(write())
    try:
        async with asyncio.timeout(60):
            await releasing.wait()
            assert keeper.holder("key") is not None
            if cancellations:
                task.cancel("caller-first")
                await settling.wait()
                await asyncio.sleep(0)
            if cancellations > 1:
                task.cancel("caller-second")
                await asyncio.sleep(0)
            finish_release.set()
            result = await task
        assert keeper.keys == {}, "backend failure must release its accepted holder"
        assert not interrupted
        assert completed == 1
        insert.assert_not_awaited()
        if cancellations:
            assert isinstance(result, asyncio.CancelledError)
            assert result.args == ("caller-first",)
        elif failure is asyncio.CancelledError:
            assert result is original
        else:
            assert isinstance(result, leases.LeaseUnavailable)
            assert result.__cause__ is original
    finally:
        finish_release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# What a fence refusal and a lease left to expire say in the logs.

_TAKE_FREE = writes.leases.take_free  # before the module's fixture stubs it


def _fence(scope: str, stripe: int) -> str:
    import hashlib

    return f"memory_refusal/{hashlib.sha256(scope.encode()).hexdigest()}/{stripe}"


def _short(name: str) -> str:
    digest, stripe = name.split("/")[1:]
    return f"{digest[:8]}/{stripe}"


def test_a_fence_id_is_a_digest_prefix_and_never_a_plain_name() -> None:
    name = _fence("org", 7)
    assert writes.fence_id(name) == _short(name)
    assert writes.fence_id("definition.writer/acme") == ""
    assert writes.fence_id("memory_refusal/not-a-digest/3") == ""


def test_a_gate_fence_id_names_the_gate() -> None:
    from server.memory.store import refusals

    scope = refusals._scope("user_id", "acme", "-")
    gate = refusals._gate(scope)
    assert writes.fence_id(gate) == f"{_fence(scope, 0).split('/')[1][:8]}/gate"
    assert writes.fence_id("memory_gate/acme") == ""


@pytest.mark.asyncio
async def test_a_busy_fence_names_the_key_found_busy(monkeypatch) -> None:
    from tests.unit.claims_fake import FakeLockTable

    store = FakeLockTable()
    a, b = _fence("org", 1), _fence("ns", 1)
    store.seed(b, "another-writer")
    monkeypatch.setattr(writes.leases, "take_free", _TAKE_FREE)
    with pytest.raises(writes.FenceUnavailableError) as wave:  # take_free's LeaseBusy
        async with writes.fenced_many([a, b], ch=store):
            pytest.fail("a busy key was admitted")
    assert (wave.value.kind, wave.value.fence) == ("busy", _short(b))
    with pytest.raises(writes.FenceUnavailableError) as alone:  # a take that returned None
        async with writes.fenced_many([b], ch=store):
            pytest.fail("a busy key was admitted")
    assert (alone.value.kind, alone.value.fence) == ("busy", _short(b))


@pytest.mark.asyncio
async def test_an_admission_past_its_wait_names_the_last_busy_fence(monkeypatch, idle_loop) -> None:
    elapsed = 0.0

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay
        _within_its_wait(elapsed, 0.25)

    name = _fence("org", 4)
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=None))
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    with pytest.raises(writes.FenceUnavailableError) as failed:
        async with writes.fenced_many([name], wait_s=0.25):
            pytest.fail("a busy holder was admitted")
    assert (failed.value.kind, failed.value.fence) == ("admission_deadline", _short(name))
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=None))
    with pytest.raises(writes.FenceUnavailableError) as busy:
        async with writes.fenced_many([name], wait_s=0):
            pytest.fail("a busy holder was admitted")
    assert (busy.value.kind, busy.value.fence) == ("busy", _short(name))


@pytest.mark.asyncio
async def test_a_busy_take_that_uses_up_the_wait_is_an_admission_deadline(
    monkeypatch, idle_loop
) -> None:
    elapsed = 0.0
    attempts = 0

    async def take(*_args, **_kw):
        nonlocal elapsed, attempts
        attempts += 1
        elapsed += 0.3
        return None

    name = _fence("org", 6)
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    # A pause fails at once: an admission that paused here would take without end.
    sleep = AsyncMock(side_effect=AssertionError("paused after a take that used up the wait"))
    monkeypatch.setattr(writes.asyncio, "sleep", sleep)
    with pytest.raises(writes.FenceUnavailableError) as failed:
        async with writes.fenced_many([name], wait_s=0.25):
            pytest.fail("a busy holder was admitted")
    assert (failed.value.kind, failed.value.fence) == ("admission_deadline", _short(name))
    assert attempts == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_admission_deadline_names_the_last_busy_fence(monkeypatch) -> None:
    name = _fence("org", 5)
    attempts = 0

    async def take(*_args, **_kw):
        nonlocal attempts
        attempts += 1
        return None

    deadlines = []
    timeout_at = asyncio.timeout_at

    def deadline(when):
        deadlines.append(timeout_at(when))
        return deadlines[-1]

    async def pause(delay):
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    monkeypatch.setattr(writes.asyncio, "timeout_at", deadline)
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    with pytest.raises(writes.FenceUnavailableError) as failed:
        async with writes.fenced_many([name], wait_s=60):
            pytest.fail("a busy holder was admitted")
    assert (failed.value.kind, failed.value.fence) == ("admission_deadline", _short(name))
    assert attempts == 1


HOLDER = "web-7:42:0a1b2c3d"


def _busy_lease_of(error: BaseException) -> tuple[str, str | None]:
    """The name and holder of the LeaseBusy on `error`'s chain, as the transport's
    op.refused line reads them."""
    busy = _busy_lease(error)
    assert busy is not None, "the refusal carries no LeaseBusy"
    return busy.name, busy.holder


async def _busy_take(name: str, *, raise_busy: bool = False, **_kw: Any) -> None:
    """`leases.take` of a key HOLDER keeps live: LeaseBusy under `raise_busy`, else None."""
    if raise_busy:
        raise writes.leases.LeaseBusy(name, HOLDER)


async def _admission_refused(
    names: list[str], *, wait_s: float, ch: Any = None
) -> writes.FenceUnavailableError:
    with pytest.raises(writes.FenceUnavailableError) as refused:
        async with writes.fenced_many(names, ch=ch, wait_s=wait_s):
            pytest.fail("a busy key was admitted")
    return refused.value


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [_fence("org", 3), "live_sources.writer/acme"])
@pytest.mark.parametrize("store", ["keeper", "rows"])
async def test_a_busy_one_key_fence_names_its_lease_and_holder(monkeypatch, store, name) -> None:
    keeper = FakeLockTable()
    if store == "rows":
        rows = lease_rows(monkeypatch)
        rows.seed(name, HOLDER)
    else:
        keeper.seed(name, HOLDER)
    with pytest.raises(writes.FenceUnavailableError) as refused:
        async with writes.fenced(name, ch=keeper):
            pytest.fail("a busy key was admitted")
    error = refused.value
    assert (error.message, error.kind) == (writes._SETTLING, "busy")
    assert error.fence == writes.fence_id(name)
    assert _busy_lease_of(error) == (name, HOLDER)
    assert HOLDER not in str(error.to_detail())
    # the refused take sends one holder read of the key, or one take of the row
    if store == "rows":
        assert rows.sent == ["take"] and keeper.statements == []
    else:
        assert [sql for sql, _ in keeper.statements] == [writes.leases.LOCK_HOLDER]


@pytest.mark.asyncio
async def test_the_first_failing_key_of_a_wave_decides_its_refusal(monkeypatch) -> None:
    async def take(name, **kw):
        if name == "down":
            raise writes.leases.LeaseUnavailable("the lease store did not answer", operation=name)
        return await _busy_take(name, **kw)

    monkeypatch.setattr(writes.leases, "take", take)
    refused = await _admission_refused(["busy", "down"], wait_s=0)
    assert _busy_lease_of(refused) == ("busy", HOLDER)
    with pytest.raises(writes.leases.LeaseUnavailable):
        async with writes.fenced_many(["down", "busy"]):
            pytest.fail("a failed admission was admitted")


@pytest.mark.asyncio
async def test_a_wait_refused_after_a_pause_names_the_busy_lease(monkeypatch, idle_loop) -> None:
    elapsed = 0.0
    takes = 0

    async def take(name, **kw):
        nonlocal takes
        takes += 1
        return await _busy_take(name, **kw)

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay
        _within_its_wait(elapsed, 0.2)

    name = _fence("org", 7)
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    refused = await _admission_refused([name], wait_s=0.2)
    # two refused takes, two pauses, then the loop's own check refused
    assert (takes, elapsed) == (2, 0.2)
    assert (refused.kind, refused.fence) == ("admission_deadline", _short(name))
    assert _busy_lease_of(refused) == (name, HOLDER)


@pytest.mark.asyncio
async def test_a_take_that_uses_up_the_wait_names_the_busy_lease(monkeypatch, idle_loop) -> None:
    elapsed = 0.0
    takes = 0

    async def take(name, **kw):
        nonlocal elapsed, takes
        takes += 1
        elapsed += 0.3
        return await _busy_take(name, **kw)

    name = _fence("org", 7)
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    refused = await _admission_refused([name], wait_s=0.25)
    # one refused take: a pause ends at once on the idle loop, so an admission that pauses
    # here takes more than once and is refused at the loop's deadline with the same lease
    assert takes == 1
    assert (refused.kind, refused.fence) == ("admission_deadline", _short(name))
    assert _busy_lease_of(refused) == (name, HOLDER)


@pytest.mark.asyncio
async def test_a_take_the_admission_timer_ends_names_the_busy_lease(monkeypatch) -> None:
    deadlines = []
    timeout_at = asyncio.timeout_at
    takes = 0

    def deadline(when):
        deadlines.append(timeout_at(when))
        return deadlines[-1]

    async def take(name, **kw):
        nonlocal takes
        takes += 1
        if takes == 1:
            return await _busy_take(name, **kw)
        # The admission's timer ends the next take, outside the refusal's except block.
        deadlines[0].reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    name = _fence("org", 7)
    monkeypatch.setattr(writes.asyncio, "timeout_at", deadline)
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.asyncio, "sleep", AsyncMock())
    refused = await _admission_refused([name], wait_s=60)
    assert takes == 2
    assert (refused.kind, refused.fence) == ("admission_deadline", _short(name))
    assert _busy_lease_of(refused) == (name, HOLDER)


@pytest.mark.asyncio
async def test_a_take_won_past_the_deadline_is_released_and_names_the_busy_lease(
    monkeypatch, idle_loop
) -> None:
    elapsed = 0.0
    takes = 0
    name = _fence("org", 7)
    lease = SimpleNamespace(name=name)

    async def take(name, **kw):
        nonlocal elapsed, takes
        takes += 1
        if takes == 1:
            return await _busy_take(name, **kw)
        elapsed += 1.0  # the next take wins only after the deadline
        return lease

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay

    release = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    refused = await _admission_refused([name], wait_s=0.25)
    assert (refused.kind, refused.fence) == ("admission_deadline", _short(name))
    assert _busy_lease_of(refused) == (name, HOLDER)
    release.assert_awaited_once_with(lease)


@pytest.mark.asyncio
async def test_a_waiting_wave_over_a_live_key_names_that_key_at_its_deadline(
    monkeypatch, idle_loop
) -> None:
    elapsed = 0.0

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay
        _within_its_wait(elapsed, 0.2)

    store = FakeLockTable()
    a, b = _fence("org", 8), _fence("ns", 8)
    store.seed(b, HOLDER)
    monkeypatch.setattr(writes.leases, "take_free", _TAKE_FREE)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    refused = await _admission_refused([a, b], wait_s=0.2, ch=store)
    assert (refused.kind, refused.fence) == ("admission_deadline", _short(b))
    assert _busy_lease_of(refused) == (b, None)  # the wave's read names no holder


@pytest.mark.asyncio
async def test_an_expired_write_lease_is_its_own_kind(monkeypatch) -> None:
    lease = SimpleNamespace(name="key", let_expire=lambda: None)
    monkeypatch.setattr(writes.leases, "take", AsyncMock(return_value=lease))
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 0.0)
    with pytest.raises(writes.FenceUnavailableError) as failed:
        async with writes.fenced_many(["key"]):
            pytest.fail("an expired lease was admitted")
    assert failed.value.kind == "lease_expired"


@pytest.mark.asyncio
async def test_counting_admission_records_each_send_it_gathers(monkeypatch, idle_loop) -> None:
    from server.core import leases

    elapsed = 0.0
    busy_once = {"a": True}

    async def take(name, **_kw):
        if busy_once.pop(name, False):
            return None
        if name == "down":
            raise leases.LeaseUnavailable("the lease store did not answer", operation=name)
        return SimpleNamespace(name=name, let_expire=lambda: None)

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)
    monkeypatch.setattr(writes, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(writes.asyncio, "sleep", pause)
    a = _fence("org", 2)
    busy_once[a] = True

    async def send(name: str) -> None:
        async with writes.fenced_many([name], wait_s=5):
            pass

    async with writes.fenced_many(["outside"], wait_s=5):
        pass  # no list set: nothing recorded, nothing raised
    with writes.counting_admission() as waits:
        await asyncio.gather(send(a), send("b"))
        with pytest.raises(leases.LeaseUnavailable):
            await send("down")
    # b's, a's after one busy take, and the one the lease store did not answer
    assert sorted(waits, key=lambda w: w[1]) == [
        (0.0, ""),
        (0.0, ""),
        (pytest.approx(0.1), _short(a)),
    ]
    assert writes._admissions.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["take", "read", "wave_insert"])
async def test_a_lease_store_refusal_logs_its_fence_id_and_not_its_name(monkeypatch, where):
    from server.core import leases
    from tests.unit.claims_fake import FakeLockTable

    class Store(FakeLockTable):
        async def query_all(self, sql, params=None):
            if where == "read" and "WHERE name IN" in sql:
                raise RuntimeError("Code: 999. Coordination error: connection loss")
            return await super().query_all(sql, params)

        async def execute(self, sql, params=None, **kw):
            if sql.startswith("INSERT") and (where == "take") != ("arrayJoin" in sql):
                raise RuntimeError("Code: 999. Coordination error: connection loss")
            return await super().execute(sql, params, **kw)

    monkeypatch.setattr(writes.leases, "take_free", _TAKE_FREE)
    names = [_fence("org", 3)] if where == "take" else [_fence("org", 3), _fence("ns", 3)]
    with pytest.raises(leases.LeaseUnavailable) as failed:
        async with writes.fenced_many(names, ch=Store()):
            pytest.fail("an unanswered take was admitted")
    cause = writes.cause_summary(failed.value)
    assert cause == f"LeaseUnavailable status 503 kind=lease_store fence={_short(names[0])}"
    assert names[0].split("/")[1] not in cause and "operation=" not in cause
    plain = leases.LeaseUnavailable("x", operation="definition.writer/acme")
    assert writes.cause_summary(plain) == "LeaseUnavailable status 503 kind=lease_store fence="


def test_a_loom_error_logs_its_operation_unless_it_names_a_lease() -> None:
    from server.core.errors import BackendUnavailableError

    deadline = BackendUnavailableError("x", operation="leased_write")
    assert writes.cause_summary(deadline).endswith(" operation=leased_write")
    assert "operation" not in writes.cause_summary(BackendUnavailableError("x"))
    claim = BackendUnavailableError("x", operation="definition.writer/acme")
    assert "acme" not in writes.cause_summary(claim)


@pytest.mark.asyncio
async def test_admission_does_not_retry_an_unanswered_lease_store(monkeypatch) -> None:
    from server.core import leases
    from tests.unit.claims_fake import FakeLockTable

    store = FakeLockTable()
    store.down = True
    names = [_fence("org", 6), _fence("ns", 6)]
    monkeypatch.setattr(writes.leases, "take_free", _TAKE_FREE)
    sleep = AsyncMock()
    monkeypatch.setattr(writes.asyncio, "sleep", sleep)
    with pytest.raises(leases.LeaseUnavailable):
        async with writes.fenced_many(names, ch=store, wait_s=60):
            pytest.fail("an unanswered take was admitted")
    assert len(store.sql) == 1 and "WHERE name IN" in store.sql[0]  # one read, no retry
    sleep.assert_not_awaited()
    assert store.keys == {}


@pytest.mark.asyncio
async def test_a_take_whose_release_failed_leaves_its_key_busy(monkeypatch) -> None:
    from server.core import leases
    from tests.unit.claims_fake import FakeLockTable

    class Store(FakeLockTable):
        async def execute(self, sql, params=None, **kw):
            if "DELETE" not in sql:  # the insert lands, unanswered; the release fails
                await super().execute(sql, params, **kw)
            raise RuntimeError("Code: 999. Coordination error: operation timeout")

    store = Store()
    names = [_fence("org", 8), _fence("ns", 8)]
    monkeypatch.setattr(writes.leases, "take_free", _TAKE_FREE)
    with pytest.raises(leases.LeaseUnavailable):
        async with writes.fenced_many(names, ch=store):
            pytest.fail("an unanswered take was admitted")
    assert set(store.keys) == set(names)  # left to its TTL
    store.execute = FakeLockTable.execute.__get__(store)  # type: ignore[method-assign]
    with pytest.raises(writes.FenceUnavailableError) as busy:
        async with writes.fenced_many(names, ch=store):
            pytest.fail("a key left held was admitted")
    assert busy.value.kind == "busy" and busy.value.fence in {_short(n) for n in names}


def _named_leases(monkeypatch) -> list[SimpleNamespace]:
    from unittest.mock import Mock

    made: list[SimpleNamespace] = []

    async def take(name, **_kw):
        made.append(SimpleNamespace(name=name, let_expire=Mock()))
        return made[-1]

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)
    return made


def _late() -> BaseException:
    from server.core.ch import LateSendError

    return LateSendError("rmt carry: a write to loom.memory reached the server too late; retry")


def _refused() -> BaseException:
    from clickhouse_connect.driver.exceptions import DatabaseError

    return DatabaseError("Code: 241. DB::Exception: Memory limit exceeded. (MEMORY_LIMIT_EXCEEDED)")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (_late, "LateSendError status 503"),
        (lambda: TimeoutError("insert outcome unknown"), "TimeoutError"),
        (_refused, "DatabaseError code 241"),
        (asyncio.CancelledError, "CancelledError"),
    ],
)
async def test_an_uncertain_send_logs_the_fences_it_leaves_to_expire(
    monkeypatch, caplog, error, cause
) -> None:
    import logging

    made = _named_leases(monkeypatch)
    names = [_fence("org", 9), _fence("ns", 9), "memory_insert/acme/k"]
    failure = error()
    with caplog.at_level(logging.WARNING, logger=writes.__name__):
        with pytest.raises(type(failure)):
            async with writes.fenced_many(names) as mark:
                mark(True)
                raise failure
    lines = [r.getMessage() for r in caplog.records if "left to expire" in r.getMessage()]
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith(
        f"lease_writes: fences left to expire: fences=3 ids={_short(names[0])},{_short(names[1])}"
        " held_s="
    )
    assert " ttl_s=" in line and line.endswith(f" cause={cause}")
    assert "acme" not in line
    assert all(lease.let_expire.called for lease in made)


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", ["never", "cleared"])
async def test_a_send_that_is_not_uncertain_logs_no_fences_left(monkeypatch, caplog, marked):
    import logging

    made = _named_leases(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=writes.__name__):
        with pytest.raises(TimeoutError):
            async with writes.fenced_many([_fence("org", 10)]) as mark:
                if marked == "cleared":
                    mark(True)
                    mark(False)
                raise TimeoutError("after the send's answer")
    assert "left to expire" not in caplog.text
    assert not any(lease.let_expire.called for lease in made)


class _FenceReads:
    """The client a fence reads through: the key has no head and no deletion refuses it."""

    async def query_all(self, *_a: Any, **_k: Any) -> list[Any]:
        return []

    async def query_one(self, *_a: Any, **_k: Any) -> None:
        return None


class _Store(_FenceReads):
    """A memory client whose fence reads find nothing and whose inserts go through a real
    `CHClient`."""

    def __init__(self, client: ch_mod.CHClient) -> None:
        self.insert = client.insert


class _Resent:
    """The answer to a batch the driver sent again by itself: a peer close cut the send
    before it, which got no answer. With `built` False the answer came before the thread
    that builds the body of that send asked for its blocks."""

    def __init__(self, answer: BaseException | None, built: bool = True) -> None:
        self.answer = answer
        self.built = built


class _Answers:
    """The driver behind a real `CHClient`: each insert it is sent gets the next of
    `answers` (an error, or None for rows written), and the last one again once they run
    out. With `refuses`, only an insert into that table does: any other is written. For an
    insert handed no column types it reads them first (`_read_types`). The client has read
    them itself before the answers began, unless `cached` is False: its read is then
    answered as the driver's is."""

    def __init__(
        self, *answers: BaseException | _Resent | None, refuses: str = "", cached: bool = True
    ) -> None:
        self.answers = answers
        self.refuses = refuses
        self.cached = cached
        self.sends = 0
        self.written: list[str] = []

    async def query(self, sql: str, parameters: Any = None, settings: Any = None, **_k: Any) -> Any:
        if "AS ms" in sql:  # the receiving server's clock, read before a guarded send
            return SimpleNamespace(column_names=["ms"], result_rows=[(1000,)], summary={})
        if sql.startswith("DESCRIBE TABLE"):
            if not self.cached:
                self._read_types(sql.split()[-1])
            described = [("org", "String"), ("namespace", "String")]
            return SimpleNamespace(column_names=["name", "type"], result_rows=described, summary={})
        return SimpleNamespace(column_names=[], result_rows=[], summary={})  # nothing found

    async def create_insert_context(
        self, table: str, columns: Any, column_type_names: Any = None, settings: Any = None
    ) -> Any:
        from clickhouse_connect.datatypes.registry import get_from_name
        from clickhouse_connect.driver.insert import InsertContext

        if column_type_names is None:
            self._read_types(table)
        types = [get_from_name(t) for t in column_type_names or ["String"] * len(columns)]
        return InsertContext(table, columns, types, settings=settings)

    async def insert(self, table: str, *_a: Any, **_k: Any) -> Any:
        """An insert as the client sends it outside a lease."""
        return self._answer(table, lambda: None, lambda built: None)

    async def data_insert(self, ctx: Any) -> Any:
        """An insert as the client sends it under a lease or into a carried table, behind
        its guard. As the driver does, it sets the context back to its first block before
        a send it makes again, whose body a thread builds once it asks for the blocks."""

        def body() -> None:
            for _block in ctx.next_block():
                pass

        def again(built: bool) -> None:
            ctx.current_row = ctx.current_block = 0
            if built:
                body()

        return self._answer(ctx.table, body, again)

    def _next(self, table: str) -> BaseException | _Resent | None:
        """What the next insert into `table` is answered with."""
        if self.refuses and table != self.refuses:
            return None
        return self.answers[min(self.sends, len(self.answers) - 1)]

    def _read_types(self, table: str) -> None:
        """A `DESCRIBE TABLE`, which a server refuses as it would the insert after it,
        unless with a 497: that one names the insert's own grant, which no read needs."""
        answer = self._next(table)
        answer = answer.answer if isinstance(answer, _Resent) else answer
        if answer is not None and error_code(answer) != 497:
            raise answer

    def _answer(self, table: str, body: Callable[[], None], again: Callable[[bool], None]) -> Any:
        body()
        answer = self._next(table)
        if not self.refuses or table == self.refuses:
            self.sends += 1
        if isinstance(answer, _Resent):
            again(answer.built)
            answer = answer.answer
        if answer is not None:
            raise answer
        self.written.append(table)
        return SimpleNamespace(summary={})


class _Unanswered(_Answers):
    """`_Answers` whose guarded batch is sent and gets no answer while the client waits."""

    async def data_insert(self, ctx: Any) -> Any:
        self.sends += 1
        await asyncio.Event().wait()


@pytest.fixture
def no_cached_column_types() -> Iterator[None]:
    """The client's column types are read from the test's driver, and not kept after it."""
    ch_mod.describe_cache_clear()
    yield
    ch_mod.describe_cache_clear()


def _client(
    monkeypatch: pytest.MonkeyPatch,
    driver: _Answers,
    reconnect: Callable[[], BaseException] | None = None,
) -> ch_mod.CHClient:
    """A real `CHClient` whose statements reach `driver`, behind no schema guard. Its
    reconnect after a send that got no answer passes, or raises `reconnect()`."""

    async def unguarded(*_a: Any, **_k: Any) -> None:
        return None

    async def reconnected(seen: int | None = None) -> None:
        if reconnect is not None:
            raise reconnect()

    client = ch_mod.CHClient()
    monkeypatch.setattr(type(client), "client", property(lambda self: driver))
    monkeypatch.setattr(ch_mod, "guard_pending_schema", unguarded)
    monkeypatch.setattr(client, "_reconnect", reconnected)
    return client


_USAGE = "loom.agent_turn_usage"  # the table the cases insert into


def _missing_grant(grant: str) -> str:
    """What the server's 497 says, after its code, to a user without `grant`."""
    return (
        "writer: Not enough privileges. To execute this query, it's necessary to have the "
        f"grant {grant}. (ACCESS_DENIED)"
    )


def _denied(grant: str = f"INSERT(org, namespace) ON {_USAGE}") -> BaseException:
    """The server's 497 for a user without `grant`, as the driver relays it: unless a case
    names another, the `INSERT` grant on the table it inserts into, checked before the
    statement runs."""
    return server_error(_missing_grant(grant), 497)


def _denied_by_a_view() -> BaseException:
    """The 497 of a view's read of the block the insert wrote: the row is in the table."""
    return _denied(f"SELECT(org, namespace) ON {_USAGE}: while pushing to view {_USAGE}_mv")


def _no_answer() -> BaseException:
    return OperationalError("Network Error: Server disconnected")


def _sign_in_refused() -> BaseException:
    return server_error(
        "writer: Authentication failed: password is incorrect, or there is no user with such "
        "name. (AUTHENTICATION_FAILED)",
        516,
    )


def _read_only() -> BaseException:
    return server_error("Table is in readonly mode. (TABLE_IS_READ_ONLY)", 242)


def _timed_out() -> BaseException:
    return server_error("Timeout exceeded: elapsed 30.5 seconds. (TIMEOUT_EXCEEDED)", 159)


def _denied_at_a_resend() -> _Resent:
    return _Resent(_denied())


def _denied_before_a_resent_body() -> _Resent:
    return _Resent(_denied(), built=False)


def _cancelled() -> BaseException:
    return asyncio.CancelledError("the caller was cancelled at a send")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "reconnect", "raised", "released"),
    [
        pytest.param([_denied], None, DatabaseError, True, id="every send refused its grant"),
        pytest.param(
            [_sign_in_refused],
            None,
            DatabaseError,
            True,
            id="every send and the read of the column types refused its sign-in",
        ),
        pytest.param(
            [_sign_in_refused, _timed_out],
            None,
            DatabaseError,
            True,
            id="an attempt that ended at a read of the column types after a refused send",
        ),
        pytest.param(
            [_sign_in_refused, _cancelled],
            None,
            asyncio.CancelledError,
            False,
            id="cancelled at a read of the column types after a refused send",
        ),
        pytest.param(
            [_denied_by_a_view], None, DatabaseError, False, id="refused at a view's read"
        ),
        pytest.param([], None, RuntimeError, True, id="failed before any send"),
        pytest.param([], None, asyncio.CancelledError, True, id="cancelled before any send"),
        pytest.param(
            [_no_answer, _denied], None, DatabaseError, False, id="refused after a send unanswered"
        ),
        pytest.param(
            [_denied_at_a_resend],
            None,
            DatabaseError,
            False,
            id="refused at a send the driver made again",
        ),
        pytest.param(
            [_denied_before_a_resent_body],
            None,
            DatabaseError,
            False,
            id="refused at a resend before its body was built",
        ),
        pytest.param([_no_answer], None, writes.BackendUnavailableError, False, id="no answer"),
        pytest.param(
            [_no_answer],
            _sign_in_refused,
            DatabaseError,
            False,
            id="reconnect refused after a send unanswered",
        ),
        pytest.param([_refused], None, DatabaseError, False, id="refused once it ran"),
        pytest.param([_cancelled], None, asyncio.CancelledError, False, id="cancelled at a send"),
    ],
)
async def test_a_failed_memory_write_keeps_its_fences_only_while_a_send_may_land(
    monkeypatch,
    caplog,
    memory_insert_keeper,
    no_cached_column_types,
    answers,
    reconnect,
    raised,
    released,
) -> None:
    """A write under `checked_write` whose body sends one insert through the real client.
    Fails when a write whose every attempt wrote nothing leaves its fences to expire, so
    the key's next write is refused busy until they do: one ClickHouse refused before the
    statement ran at every send, one whose attempt after a refused send ended at the
    driver's read of the column types, whatever that read was answered (the client sends a
    refused batch again once the driver has read them), or one that started no attempt.
    Fails too when a refusal releases them while a send may have landed: one that follows
    a send with no answer, the client's or the driver's own, the 497 of a view's read,
    which ClickHouse checks once the row is in the table, or a refused send whose next
    attempt was cancelled at its read of the column types, which the count does not tell
    from one cancelled at its send."""
    import logging

    from server.memory import store as memory_store
    from server.memory.store import write_fence
    from server.memory.store.rows import identity_key
    from tests.unit.test_memory_verify import _row

    client = _client(monkeypatch, _Answers(*(answer() for answer in answers)), reconnect)
    row = memory_store.build_memory_version_row(_row())

    def write() -> Any:
        return write_fence.checked_write([row], expected_heads=None, ch=_FenceReads())

    with caplog.at_level(logging.WARNING, logger=writes.__name__), pytest.raises(raised):
        async with write():
            if not answers:
                raise raised("the write ended before it sent a statement")
            await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    left = [r.getMessage() for r in caplog.records if "left to expire" in r.getMessage()]
    assert len(left) == (0 if released else 1), left
    key_fence = write_fence.lease_name(identity_key(row))
    if released:
        assert not memory_insert_keeper.keys
        async with write():  # the key's next write is admitted at once
            assert key_fence in memory_insert_keeper.keys
    else:
        assert key_fence in memory_insert_keeper.keys
        with pytest.raises(writes.FenceUnavailableError):
            async with write():
                pytest.fail("a key whose send may still land was admitted")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "keep_resent", "unanswered"),
    [
        pytest.param([None], True, 0, id="written at the first send"),
        pytest.param([_Resent(None)], True, 1, id="written at the driver's resend"),
        pytest.param([_Resent(None)], False, 0, id="a claim that takes the resend's answer"),
        pytest.param([_no_answer(), None], True, 1, id="written at the client's resend"),
        pytest.param(
            [_Resent(_read_only()), None], True, 1, id="written after the driver's resend failed"
        ),
        pytest.param(
            [_Resent(_read_only()), None], False, 0, id="a claim that takes the resend's error"
        ),
        pytest.param([_read_only(), None], True, 0, id="written after a refused send"),
    ],
)
async def test_a_claim_holds_a_send_the_server_never_answered_though_a_resend_landed(
    monkeypatch, no_cached_column_types, answers, keep_resent, unanswered
) -> None:
    """Fails when the answer to a batch sent again clears the send before it, which may
    still run on another replica, from a claim that keeps it: a held job would then be
    deleted as if nothing of it could land. Fails too when a claim that did not ask keeps a
    send whose rows are written: its op would answer an unknown outcome."""
    client = _client(monkeypatch, _Answers(*answers))
    rmt_carry = writes.rmt_carry
    with rmt_carry.claim_writes(time.monotonic() + 60, keep_resent=keep_resent) as pending:
        await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert len(pending) == unanswered


@pytest.mark.asyncio
@pytest.mark.parametrize(("keep_resent", "unanswered"), [(True, 1), (False, 0)])
async def test_an_uncovered_driver_release_leaves_a_claim_that_keeps_resends_each_send(
    monkeypatch, no_cached_column_types, keep_resent, unanswered
) -> None:
    """Fails when a release whose resend could go unseen reads as one send to a claim that
    must know, or holds the writes of a claim that did not ask."""
    monkeypatch.setattr(ch_mod, "_RESEND_COVERED_DRIVERS", ())
    client = _client(monkeypatch, _Answers(None))
    with writes.rmt_carry.claim_writes(time.monotonic() + 60, keep_resent=keep_resent) as pending:
        await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert len(pending) == unanswered


_ACKS = [writes.rmt_carry.ACK_TABLE] * 2  # a renewal publishes before and after it reads the lists


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refuses", "forget", "written", "released"),
    [
        pytest.param("loom.memory", False, _ACKS, True, id="a write refused at its insert"),
        pytest.param(
            "loom.memory_refusals", True, [], True, id="a forget refused at its refusal record"
        ),
        pytest.param(
            "loom.memory",
            True,
            ["loom.memory_refusals", *_ACKS],
            False,
            id="a forget whose refusal record landed",
        ),
    ],
)
async def test_a_memory_write_refused_at_one_table_counts_the_sends_of_its_own_rows(
    monkeypatch,
    caplog,
    memory_insert_keeper,
    no_cached_column_types,
    refuses,
    forget,
    written,
    released,
) -> None:
    """`insert_memory_versions` by a user without `INSERT` on one table, in a process whose
    carry acknowledgement is not current, so its insert into `loom.memory` renews it first.
    Fails when the acknowledgement's inserts, which land, count as sends of the write: its
    fences are then left to expire though ClickHouse refused every send of its rows. Fails
    too when a forget whose refusal record landed releases them."""
    import logging

    from server.memory import store as memory_store
    from server.memory.store.inserts import insert_memory_versions
    from tests.unit.test_memory_verify import _row

    driver = _Answers(_denied(f"INSERT ON {refuses}"), refuses=refuses)
    store = _Store(_client(monkeypatch, driver))
    row = memory_store.build_memory_version_row(_row())
    writes.rmt_carry.reset_for_tests()
    try:
        with caplog.at_level(logging.WARNING, logger=writes.__name__):
            with pytest.raises(DatabaseError):
                await insert_memory_versions([row], ch=store, refuse_values=forget)
    finally:
        writes.rmt_carry.reset_for_tests()  # stops the watcher the write started
    assert driver.written == written
    left = [r.getMessage() for r in caplog.records if "left to expire" in r.getMessage()]
    assert len(left) == (0 if released else 1), left
    assert bool(memory_insert_keeper.keys) is not released


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", ["SELECT 1", "GRANT SELECT ON loom.memory TO reader"])
async def test_a_read_its_own_check_refused_counts_in_no_write_tally(monkeypatch, sql) -> None:
    """Fails when a statement of the read class sent through `execute`, whose attempt its
    own check refused before the send, counts as an attempt that wrote nothing. Its start
    is not counted, so the count would pass the attempts started and offset a write
    attempt of the block that may have landed: the write would release its fences."""
    driver = _Answers(None)
    client = _client(monkeypatch, driver)

    def refuse() -> None:
        raise RuntimeError("the attempt's check refused it")

    with ch_mod.write_attempts() as attempts:
        ch_mod._count_attempt("write")  # an attempt of the block that may have landed
        with ch_mod.checked_attempts(refuse), pytest.raises(RuntimeError):
            await client.execute(sql)
    assert (attempts.started, attempts.wrote_nothing) == (1, 0)
    assert not attempts.none_may_land()


@pytest.mark.asyncio
async def test_a_write_its_own_check_refused_before_the_send_releases_its_fences(
    monkeypatch, caplog, memory_insert_keeper, no_cached_column_types
) -> None:
    """An attempt the block's check (`checked_attempts`) ends before it is sent counts as
    started and as having written nothing: no byte of it left. Fails when such a write
    keeps its fences to expire, as one whose send may land, or when the attempt is not
    counted."""
    import logging

    from server.memory import store as memory_store
    from server.memory.store import write_fence
    from tests.unit.test_memory_verify import _row

    driver = _Answers(None)
    client = _client(monkeypatch, driver)
    row = memory_store.build_memory_version_row(_row())

    def refuse() -> None:
        raise RuntimeError("the attempt's check refused it")

    with (
        caplog.at_level(logging.WARNING, logger=writes.__name__),
        ch_mod.write_attempts() as attempts,
        pytest.raises(RuntimeError),
    ):
        async with write_fence.checked_write([row], expected_heads=None, ch=_FenceReads()):
            with ch_mod.checked_attempts(refuse):
                await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert (attempts.started, attempts.wrote_nothing, driver.sends) == (1, 1, 0)
    assert not [r for r in caplog.records if "left to expire" in r.getMessage()]
    assert not memory_insert_keeper.keys


@pytest.mark.asyncio
async def test_a_write_refused_at_its_first_read_of_the_column_types_releases_its_fences(
    monkeypatch, memory_insert_keeper, no_cached_column_types
) -> None:
    """A write refused its sign-in at every request, by a process that has not read the
    table's column types: the client's read of them fails, so the driver reads them for
    the one attempt, which ends there with no batch sent. Fails when that attempt reads
    as one whose send may land, and the write leaves its fences to expire, or when the
    block around the write's own does not count it."""
    from server.memory import store as memory_store
    from server.memory.store import write_fence
    from tests.unit.test_memory_verify import _row

    driver = _Answers(_sign_in_refused(), cached=False)
    client = _client(monkeypatch, driver)
    row = memory_store.build_memory_version_row(_row())
    with ch_mod.write_attempts() as attempts, pytest.raises(DatabaseError):
        async with write_fence.checked_write([row], expected_heads=None, ch=_FenceReads()):
            await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert (attempts.started, attempts.wrote_nothing, driver.sends) == (1, 1, 0)
    assert not memory_insert_keeper.keys


def test_the_body_of_a_memory_version_write_awaits_one_insert_and_starts_no_task() -> None:
    """`checked_write` reads the count when its block fails, which holds for a block that
    awaits each statement it sends and starts no task. Fails when the block
    `insert_memory_versions` runs under it, or the fence's own send in that block
    (`refusals.record_clickhouse`), gains a second await, or a task."""
    import ast
    import inspect

    from server.memory.store import inserts, refusals

    def awaited(block: ast.AST) -> list[str]:
        """The calls `block` awaits, which starts no task."""
        named = {n.id for n in ast.walk(block) if isinstance(n, ast.Name)}
        named |= {n.attr for n in ast.walk(block) if isinstance(n, ast.Attribute)}
        assert not named & {"create_task", "ensure_future", "gather", "TaskGroup"}
        calls = [n.value for n in ast.walk(block) if isinstance(n, ast.Await)]
        return [ast.unparse(call.func) for call in calls]

    function = ast.parse(inspect.getsource(inserts.insert_memory_versions))
    [block] = [n for n in ast.walk(function) if isinstance(n, ast.AsyncWith | ast.AsyncFor)]
    assert [ast.unparse(item) for item in block.items] == ["guard"]
    assert awaited(block) == ["ch.insert"]
    record = ast.parse(inspect.getsource(refusals.record_clickhouse))
    assert awaited(record) == ["insert_clickhouse"]
    assert awaited(ast.parse(inspect.getsource(refusals.insert_clickhouse))) == ["ch.insert"]


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded", [True, False], ids=["under a lease", "outside a lease"])
async def test_an_insert_refused_for_its_grant_reads_as_refused_only_behind_its_guard(
    monkeypatch, no_cached_column_types, guarded
) -> None:
    """Fails when the batch the client sends again after it re-reads the column types is
    not counted, when a guarded send ClickHouse refused does not read as refused, or when
    an unguarded one does: the driver can send that one again unseen, so the refusal may
    answer a resend that followed a send with no answer."""
    driver = _Answers(_denied())
    client = _client(monkeypatch, driver)
    lease = writes.rmt_carry.under_lease(time.monotonic() + 60) if guarded else nullcontext()
    with lease, ch_mod.write_attempts() as attempts, pytest.raises(DatabaseError):
        await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert attempts.started == driver.sends == 2
    assert attempts.wrote_nothing == (2 if guarded else 0)
    assert attempts.none_may_land() is guarded


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "ran_none"),
    [
        pytest.param(
            # ClickHouse answers 202 with HTTP 503, raised as `OperationalError`.
            lambda: server_error(
                "Too many simultaneous queries. (TOO_MANY_SIMULTANEOUS_QUERIES)", 202, status=503
            ),
            True,
            id="too busy to admit it",
        ),
        pytest.param(
            lambda: server_error(f"{ch_mod.FENCE_MESSAGE}. (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"),
            True,
            id="its fence",
        ),
        pytest.param(
            lambda: server_error(
                f"{ch_mod.DEADLINE_MESSAGE}. (FUNCTION_THROW_IF_VALUE_IS_NON_ZERO)"
            ),
            True,
            id="its deadline",
        ),
        pytest.param(no_connection, True, id="no connection"),
        pytest.param(
            lambda: server_error(f"{ch_mod.FENCE_MESSAGE}. ", with_header=False),
            False,
            id="its fence, no exception code",
        ),
        pytest.param(
            lambda: server_error(f"{ch_mod.FENCE_MESSAGE}. ", status=503),
            False,
            id="its fence, a status the driver retries",
        ),
        pytest.param(_no_answer, False, id="no answer"),
        pytest.param(
            lambda: server_error("Timeout exceeded: elapsed 30 s. (TIMEOUT_EXCEEDED)", 159),
            False,
            id="timed out as it ran",
        ),
    ],
)
async def test_a_guarded_insert_none_of_which_could_run_reads_as_having_written_nothing(
    monkeypatch, answer, ran_none
) -> None:
    """Fails when an attempt of a guarded insert that nothing of could run does not count
    as having written nothing: the server too busy to admit it, its guard's `throwIf`
    (which gives every block the same verdict, so the first is refused before any reaches
    the table), or a connection never opened to send it on. Fails too when an attempt
    that was sent and may have run counts so, and when a refusal counts from any form but
    the server's own answer with its exception-code header."""
    driver = _Answers(answer())
    client = _client(monkeypatch, driver)
    lease = writes.rmt_carry.under_lease(time.monotonic() + 60)
    with lease, ch_mod.write_attempts() as attempts, pytest.raises(Exception):  # noqa: B017
        await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert driver.sends >= 1
    assert attempts.none_may_land() is ran_none


async def _http_body(reader: asyncio.StreamReader, head: bytes) -> bytes:
    """The body of the HTTP request whose head was read: chunked, or of a stated length."""
    headers = dict(line.lower().split(b": ", 1) for line in head.split(b"\r\n")[1:] if line)
    if headers.get(b"transfer-encoding") == b"chunked":
        body = b""
        while size := int(await reader.readline(), 16):
            body += (await reader.readexactly(size + 2))[:-2]
        await reader.readline()
        return body
    return await reader.readexactly(int(headers.get(b"content-length", b"0")))


class _Peer:
    """A ClickHouse HTTP endpoint on a socket of the test's own, for the real driver. It
    answers the driver's sign-on and writes every insert but those into `table`: of these
    it reads the first `unanswered` and closes their connections with no answer, and
    refuses each later one the `INSERT` grant on `columns` of the table."""

    def __init__(self, table: str, columns: Iterable[str], unanswered: int = 0) -> None:
        grant = f"INSERT({', '.join(columns)}) ON {table}"
        text = f"Code: 497. DB::Exception: {_missing_grant(grant)}\n".encode()
        self.refusal = (
            b"HTTP/1.1 403 Forbidden\r\nX-ClickHouse-Exception-Code: 497\r\n"
            b"Connection: close\r\nContent-Length: %d\r\n\r\n%b"
        ) % (len(text), text)
        self.statement = f"INSERT INTO {table} (".encode()
        self.unanswered = unanswered
        self.inserts: list[bytes] = []  # the body of each insert into the table

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                body = await _http_body(reader, head)
                if body.startswith(self.statement):
                    self.inserts.append(body)
                    if len(self.inserts) > self.unanswered:
                        writer.write(self.refusal)
                    return  # closes: an insert it did not refuse got no answer
                answer = b"26.12.4.14\tUTC\n" if b"version()" in head + body else b""
                ok = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%b"
                writer.write(ok % (len(answer), answer))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # the driver closed its connection
        finally:
            writer.close()


class _SentByTheDriver(_Answers):
    """`_Answers` for the client's reads, with each guarded batch sent by the real driver."""

    def __init__(self, driver: Any) -> None:
        super().__init__(None)
        self.driver = driver
        self.data_insert = driver.data_insert  # type: ignore[method-assign]

    async def create_insert_context(
        self, table: str, columns: Any, column_type_names: Any = None, settings: Any = None
    ) -> Any:
        # Given no types, the real driver asks the server for them.
        types = column_type_names or ["String"] * len(columns)
        return await self.driver.create_insert_context(
            table, columns, column_type_names=types, settings=settings
        )


@asynccontextmanager
async def _driver_to(peer: _Peer, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real driver, connected to `peer` on a socket of the test's own."""
    monkeypatch.setenv("no_proxy", "*")
    async with await asyncio.start_server(peer.serve, "127.0.0.1", 0) as server:
        driver = await clickhouse_connect.get_async_client(
            host="127.0.0.1", port=server.sockets[0].getsockname()[1], compress=False
        )
        try:
            yield driver
        finally:
            await driver.close()


@pytest.mark.asyncio
async def test_the_drivers_resend_after_a_peer_close_is_counted_before_its_answer(
    monkeypatch, no_cached_column_types
) -> None:
    """A guarded insert through the real driver, whose first send the peer closes with no
    answer: the driver sends the batch again by itself and that send is refused its
    grant, then the client sends it once more after it re-reads the column types. Fails
    when the driver's resend is not counted (the driver no longer sends again, or no
    longer sets the context back to its first block before it does), when the answer to
    the resend reads as the refusal of its attempt, though the send before it got none
    and may have landed, or when a batch the driver sent once does not read as refused."""
    peer = _Peer(_USAGE, ["org", "namespace"], unanswered=1)
    async with _driver_to(peer, monkeypatch) as driver:
        client = _client(monkeypatch, _SentByTheDriver(driver))
        lease = writes.rmt_carry.under_lease(time.monotonic() + 60)
        with lease, ch_mod.write_attempts() as attempts, pytest.raises(DatabaseError):
            async with asyncio.timeout(60):
                await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    # Two attempts of the client's. The first is not refused: its answer came to the
    # driver's resend, after a send that got none. The second, sent once, is.
    assert (attempts.started, attempts.wrote_nothing) == (2, 1)
    assert not attempts.none_may_land()
    # Three sends: the driver made the first attempt's twice. Each carried the guarded
    # statement: the driver asked the context for its blocks.
    assert len(peer.inserts) == 3
    assert all(b" FROM input(" in b for b in peer.inserts)


@pytest.mark.asyncio
async def test_a_memory_write_a_server_refuses_its_insert_grant_releases_its_fences(
    monkeypatch, memory_insert_keeper, no_cached_column_types
) -> None:
    """`insert_memory_versions` through the real driver, by a user without `INSERT` on
    `loom.memory`. The 497 lists every column of the version row before it names the
    table, more text than the driver's `max_error_size`. Fails when the driver hands the
    client less than the whole answer, or in a shape `refused_before_it_ran` does not
    read, and the write leaves its fences to expire."""
    from server.memory import store as memory_store
    from server.memory.store.inserts import insert_memory_versions
    from tests.unit.test_memory_verify import _row

    def as_text(rows: Any, columns: Any, _types: Any) -> list[list[str]]:
        """The driver is told every column is a String, so each value goes as its text."""
        return [[str(r[c]) for c in columns] for r in rows]

    row = memory_store.build_memory_version_row(_row())
    peer = _Peer("loom.memory", row)
    body = peer.refusal.partition(b"\r\n\r\n")[2]
    assert body.index(b" ON loom.memory.") > 1024  # the driver's `max_error_size`
    monkeypatch.setattr(ch_mod, "_insert_data", as_text)
    writes.rmt_carry.reset_for_tests()
    try:
        async with _driver_to(peer, monkeypatch) as driver:
            store = _Store(_client(monkeypatch, _SentByTheDriver(driver)))
            with pytest.raises(DatabaseError, match=r" ON loom\.memory\. \(ACCESS_DENIED\)"):
                async with asyncio.timeout(60):
                    await insert_memory_versions([row], ch=store)
    finally:
        writes.rmt_carry.reset_for_tests()  # stops the watcher the write started
    # Both attempts reached the server: the client sends a refused batch a second time.
    assert len(peer.inserts) == 2
    assert not memory_insert_keeper.keys


@pytest.mark.asyncio
async def test_write_attempts_skip_reads_and_the_statements_of_an_uncounted_block() -> None:
    """Fails when a read counts, when a statement of an `uncounted_attempts` block does,
    or when a refused statement that is no guarded insert reads as refused: the driver
    can send it again unseen."""
    client = ch_mod.CHClient.__new__(ch_mod.CHClient)
    client._client = None

    async def refused() -> None:
        raise _sign_in_refused()

    async def answered() -> None:
        return None

    with ch_mod.write_attempts() as attempts:
        with pytest.raises(DatabaseError):
            await client._with_retry("query_all", refused, cls="read")
        with ch_mod.uncounted_attempts():
            await client._with_retry("execute", answered, cls="write")
        assert (attempts.started, attempts.wrote_nothing) == (0, 0) and attempts.none_may_land()
        with pytest.raises(DatabaseError):
            await client._with_retry("execute", refused, cls="write")
    assert (attempts.started, attempts.wrote_nothing) == (1, 0) and not attempts.none_may_land()


@pytest.mark.asyncio
async def test_a_block_counts_the_attempts_of_a_block_inside_it() -> None:
    """Fails when a `write_attempts` block does not count an attempt that a block inside
    it started, as that attempt starts: read while the inner block is open, it would read
    as one that sent nothing while a send of it may land. Fails too when either block
    counts one of an `uncounted_attempts` block."""
    client = ch_mod.CHClient.__new__(ch_mod.CHClient)
    client._client = None

    async def answered() -> None:
        return None

    with ch_mod.write_attempts() as outer:
        with ch_mod.uncounted_attempts(), ch_mod.write_attempts() as apart:
            await client._with_retry("execute", answered, cls="write")
        assert apart.started == 1 and outer.none_may_land()
        with ch_mod.write_attempts() as inner:
            await client._with_retry("execute", answered, cls="write")
            assert (inner.started, outer.started) == (1, 1) and not outer.none_may_land()
            with ch_mod.uncounted_attempts():
                await client._with_retry("execute", answered, cls="write")
            assert (inner.started, outer.started) == (1, 1)
    assert (inner.started, inner.wrote_nothing) == (outer.started, outer.wrote_nothing) == (1, 0)


@pytest.mark.asyncio
async def test_a_write_a_task_of_shared_context_sends_inside_a_block_counts_in_it() -> None:
    """Fails when `shared_context()` drops the tally of the `write_attempts` block around
    it: a write that a task started there sends while the block is open would be left out
    of the count, and the block would read as one that sent nothing while it may land."""
    client = ch_mod.CHClient.__new__(ch_mod.CHClient)
    client._client = None

    async def answered() -> None:
        return None

    with ch_mod.write_attempts() as attempts:
        deferred = ch_mod.shared_context().run(
            asyncio.ensure_future, client._with_retry("execute", answered, cls="write")
        )
        await deferred
        assert attempts.started == 1 and not attempts.none_may_land()


def test_the_installed_driver_is_a_release_whose_resend_the_count_covers() -> None:
    """Fails when the installed driver is a release that `ch._RESEND_COVERED_DRIVERS` does
    not name: the count then trusts no refused batch, since a resend that release makes
    another way would go unseen."""
    from importlib.metadata import version

    installed = version("clickhouse-connect")
    assert ch_mod._DRIVER_RELEASE == installed
    assert installed in ch_mod._RESEND_COVERED_DRIVERS, (
        f"clickhouse-connect {installed} is not in ch._RESEND_COVERED_DRIVERS, so no refused "
        "batch counts and the cases of this file that send through the real driver fail. "
        "Read how `AsyncClient.data_insert` of that release sends a batch again, add the "
        "release to the constant, and keep it there only if those cases pass on it."
    )


@pytest.mark.asyncio
async def test_on_a_driver_release_the_count_does_not_cover_a_refused_write_keeps_its_fences(
    monkeypatch, memory_insert_keeper, no_cached_column_types
) -> None:
    """A write ClickHouse refuses its grant at each send, on a driver release whose resend
    path was not read. Fails when its refused batches count: a resend that release makes
    another way would go unseen, and the refusal that answers it would read as that of a
    batch sent once."""
    from server.memory import store as memory_store
    from server.memory.store import write_fence
    from server.memory.store.rows import identity_key
    from tests.unit.test_memory_verify import _row

    monkeypatch.setattr(ch_mod, "_RESEND_COVERED_DRIVERS", ())
    driver = _Answers(_denied())
    client = _client(monkeypatch, driver)
    row = memory_store.build_memory_version_row(_row())
    with ch_mod.write_attempts() as attempts, pytest.raises(DatabaseError):
        async with write_fence.checked_write([row], expected_heads=None, ch=_FenceReads()):
            await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert (attempts.started, attempts.wrote_nothing, driver.sends) == (2, 0, 2)
    assert write_fence.lease_name(identity_key(row)) in memory_insert_keeper.keys


@pytest.mark.asyncio
async def test_a_send_that_ends_at_the_clients_deadline_keeps_its_fences(
    monkeypatch, memory_insert_keeper, no_cached_column_types
) -> None:
    """A guarded insert that outlasts the client's class deadline: the client stops
    waiting, and the server may still run the batch it was sent. Fails when that attempt
    counts as one that wrote nothing, and the write releases its fences."""
    from server.memory import store as memory_store
    from server.memory.store import write_fence
    from server.memory.store.rows import identity_key
    from tests.unit.test_memory_verify import _row

    driver = _Unanswered()
    client = _client(monkeypatch, driver)
    row = memory_store.build_memory_version_row(_row())
    with ch_mod.write_attempts() as attempts, pytest.raises(BackendTimeoutError):
        async with write_fence.checked_write([row], expected_heads=None, ch=_FenceReads()):
            monkeypatch.setattr(ch_mod.settings, "ch_timeout_write_s", 0.05)
            await client.insert(_USAGE, [{"org": "o", "namespace": "n"}])
    assert (attempts.started, attempts.wrote_nothing, driver.sends) == (1, 0, 1)
    assert write_fence.lease_name(identity_key(row)) in memory_insert_keeper.keys


@pytest.mark.asyncio
async def test_the_client_tells_the_driver_to_keep_a_servers_error_text_whole(monkeypatch) -> None:
    """A 497 lists the insert's columns before it names the table, which can be more text
    than the driver's `max_error_size`. Fails when the client connects without telling the
    driver to cut no error text: from a driver that cuts it, a refusal of the insert's own
    grant reaches `refused_before_it_ran` without its table, and is not read as one."""
    from clickhouse_connect import common

    async def connected(**_k: Any) -> Any:
        return SimpleNamespace()

    refusal = f"INSERT({', '.join(f'column_{n}' for n in range(200))}) ON {_USAGE}"
    monkeypatch.setattr(ch_mod.settings, "storage", "clickhouse")
    monkeypatch.setattr(clickhouse_connect, "get_async_client", connected)
    before = common.get_setting("max_error_size")
    common.set_setting("max_error_size", 1000)  # a driver that cuts a server's text
    try:
        assert not refused_before_it_ran(_denied(refusal), insert_into=_USAGE)
        await ch_mod._make_driver({"database": "loom"}, connector_limit=1)
        assert refused_before_it_ran(_denied(refusal), insert_into=_USAGE)
    finally:
        common.set_setting("max_error_size", before)


@pytest.mark.asyncio
async def test_a_client_built_on_a_driver_release_the_count_does_not_cover_says_so(
    monkeypatch, caplog
) -> None:
    """On a driver release outside `_RESEND_COVERED_DRIVERS` no refused batch counts, so a
    refused memory write keeps its fences until they expire. Fails when a client built on
    such a release logs nothing, and an operator sees only writes refused as busy."""
    import logging

    from clickhouse_connect import common

    async def connected(**_k: Any) -> Any:
        return SimpleNamespace()

    def warned() -> list[str]:
        return [r.getMessage() for r in caplog.records if "resend of a batch" in r.getMessage()]

    monkeypatch.setattr(ch_mod.settings, "storage", "clickhouse")
    monkeypatch.setattr(clickhouse_connect, "get_async_client", connected)
    before = common.get_setting("max_error_size")
    try:
        with caplog.at_level(logging.WARNING, logger=ch_mod.__name__):
            await ch_mod._make_driver({"database": "loom"}, connector_limit=1)
            assert not warned()  # the installed release is covered
            monkeypatch.setattr(ch_mod, "_RESEND_COVERED_DRIVERS", ())
            await ch_mod._make_driver({"database": "loom"}, connector_limit=1)
            # A coordination channel sends no guarded batch, so it repeats nothing.
            await ch_mod._make_driver({"database": "loom"}, connector_limit=1, coordination=True)
        [line] = warned()
        assert ch_mod._DRIVER_RELEASE in line
    finally:
        common.set_setting("max_error_size", before)


@pytest.mark.asyncio
@pytest.mark.parametrize("in_step", [False, True])
async def test_admission_and_release_are_timed_for_the_write_trace(monkeypatch, in_step):
    """loom.write_trace reads the fence's admission and release as spans of the request that
    took it, or of the step that did."""
    from server.core import request_work

    async def take(name, **kw):
        await asyncio.sleep(0.01)
        return SimpleNamespace(name=name)

    async def release(lease):
        await asyncio.sleep(0.01)

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", release)
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)

    async def write() -> tuple[request_work.RequestWork, request_work.StepWork | None]:
        bag = request_work.begin()
        step = request_work.begin_step() if in_step else None
        async with writes.fenced_many(["key"]):
            pass
        return bag, step

    with request_work.http_owner({}):
        bag, step = await asyncio.create_task(write())  # a context of its own
    timed = step.span_ms if step is not None else bag.span_ms
    assert set(timed) == {"fence.admit", "fence.release"}
    assert min(timed.values()) >= 10
    assert step is None or bag.span_ms == {}
