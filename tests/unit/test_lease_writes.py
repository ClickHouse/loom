"""An uncertain send keeps its durable fence until its server deadline passes."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from server.core import lease_writes as writes

_take_free = writes.leases.take_free


@pytest.fixture(autouse=True)
def _keys_one_by_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests stub `leases.take`; a wave goes to it, not to a lock table."""
    monkeypatch.setattr(writes.leases, "take_free", AsyncMock(return_value=None))


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, TimeoutError, asyncio.CancelledError])
async def test_fence_retains_only_uncertain_holder(
    monkeypatch: pytest.MonkeyPatch, failure: type[BaseException] | None
) -> None:
    state = SimpleNamespace(expired=False, deadline=0.0)

    def expire() -> None:
        state.expired = True

    lease = SimpleNamespace(let_expire=expire)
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
            assert rmt_carry._lease_end.get() == 10
        with rmt_carry.under_lease(5):
            assert rmt_carry._lease_end.get() == 5
        assert rmt_carry._lease_end.get() == 10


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
async def test_waiting_batch_releases_partial_admission_before_retry(monkeypatch):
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
async def test_admission_wait_stops_at_its_deadline(monkeypatch):
    elapsed = 0.0

    async def pause(delay):
        nonlocal elapsed
        elapsed += delay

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

    lease = SimpleNamespace(let_expire=Mock())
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

    lease = SimpleNamespace(let_expire=Mock())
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
async def test_writer_can_finish_after_its_admission_budget(monkeypatch):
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
        async with asyncio.timeout(3):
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


def _waves_of_16(monkeypatch) -> None:
    """Fix the wave size the wave tests count statements by (`_wave_size`)."""
    monkeypatch.setattr(writes.settings, "ch_write_fence_concurrency", 16)
    monkeypatch.setattr(writes.settings, "ch_pool_maxsize", 64)


class _WaveStore:
    """The lock table as the batched path sees it: which names are held, and every
    statement sent, by its first words."""

    def __init__(self, held: Iterable[str] = (), insert_error: str = "") -> None:
        self.held = set(held)
        self.insert_error = insert_error
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: dict) -> dict | None:
        self.sent.append("holders")
        held = self.held & set(params["names"])
        return {"name": min(held)} if held else None

    async def execute(self, sql: str, params: dict) -> None:
        if sql.startswith("INSERT"):
            self.sent.append("insert")
            self.held |= set(params["names"])
            if self.insert_error:  # the insert landed, and its retry found the keys
                raise RuntimeError(self.insert_error)
        else:
            self.sent.append("release")
            self.held -= set(params["names"])


@pytest.mark.asyncio
async def test_a_wave_of_free_keys_is_taken_and_released_in_three_statements(monkeypatch):
    store = _WaveStore()
    monkeypatch.setattr(writes.leases, "take_free", _take_free)
    take = AsyncMock()
    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(16)]
    async with writes.fenced_many(names, ch=store):
        assert store.held == set(names)
    # one read and one insert take the wave, one delete releases it; no per-key take
    assert store.sent == ["holders", "insert", "release"] and store.held == set()
    take.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "insert_error", "statements"),
    [
        ({"memory_insert/3"}, "", ["holders"]),
        (set(), "Node exists", ["holders", "insert", "release"]),
    ],
    ids=["a key is held", "the insert's retry found its own keys"],
)
async def test_a_wave_with_a_held_key_is_taken_key_by_key(
    monkeypatch, held, insert_error, statements
):
    store = _WaveStore(held=held, insert_error=insert_error)
    monkeypatch.setattr(writes.leases, "take_free", _take_free)
    taken: list[str] = []

    async def take(name: str, **kw):
        taken.append(name)
        return SimpleNamespace(name=name, holder=name, let_expire=lambda: None)

    monkeypatch.setattr(writes.leases, "take", take)
    monkeypatch.setattr(writes.leases, "release_shielded", AsyncMock())
    monkeypatch.setattr(writes.leases, "work_left", lambda *args: 24.0)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(4)]
    async with writes.fenced_many(names, ch=store):
        pass
    # every key goes through take; keys the wave's insert may have landed are deleted
    assert sorted(taken) == names and store.sent == statements
    assert store.held == held


class _SecondWaveFails(_WaveStore):
    """The first wave's insert lands; the second's raises `error` once sent."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    async def execute(self, sql: str, params: dict) -> None:
        await super().execute(sql, params)
        if sql.startswith("INSERT") and "memory_insert/0" not in params["names"]:
            raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "raised"),
    [
        (RuntimeError("Timeout exceeded"), writes.leases.LeaseUnavailable),
        (asyncio.CancelledError(), asyncio.CancelledError),
    ],
    ids=["the store fails", "the caller is cancelled"],
)
async def test_a_wave_insert_that_fails_releases_every_wave(monkeypatch, error, raised):
    store = _SecondWaveFails(error)
    monkeypatch.setattr(writes.leases, "take_free", _take_free)
    monkeypatch.setattr(writes.rmt_carry, "send_bound_s", lambda: 30)
    _waves_of_16(monkeypatch)
    names = [f"memory_insert/{n}" for n in range(20)]  # a wave of 16, then one of 4
    with pytest.raises(raised):
        async with writes.fenced_many(names, ch=store):
            pytest.fail("the fence was entered")
    # the failed wave deletes what it may have landed; the first wave is released too
    assert store.sent.count("release") == 2 and store.held == set()
