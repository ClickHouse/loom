"""Session-content admission uses global durable state before reading payloads."""

from __future__ import annotations

import asyncio
from functools import partial
from unittest.mock import AsyncMock

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError, OperationalError

from server.auth.session_protection import request_declaration
from server.core.ch import acquire_slot
from server.core.errors import (
    BackendUnavailableError,
    OverloadedError,
    SessionProtectionRequiredError,
    classified,
)
from server.knowledge.store import mirror_latch
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.mirror_latch_fake import HeldHeads


@pytest.fixture
def kept_clock(monkeypatch):
    """The clock `mirror_latch` reads for its window, from 1000."""
    clock = ManualClock(t=1000)
    monkeypatch.setattr(mirror_latch, "monotonic", clock.monotonic)
    return clock


# What the gate answers for a proof that was not read, on every transport.
UNREADABLE = {
    "code": "BACKEND_UNAVAILABLE",
    "message": "Session protection state could not be confirmed; retry shortly",
    "operation": "session_protection",
    "outcome_unknown": False,
    "retry_after_s": 5,
    "category": "dependency",
    "retryable": True,
}


@pytest.mark.parametrize(
    "operation",
    [op for op in OPERATIONS_BY_NAME.values() if op.session_content],
    ids=lambda op: op.name,
)
@pytest.mark.parametrize("local_on", [False, True])
async def test_every_classified_operation_refuses_undeclared_clients(
    monkeypatch, operation, local_on
):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", local_on)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    ensure = AsyncMock()
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(operation, None)
    assert ensure.await_count == int(local_on)


@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize(
    ("switch", "latched", "unavailable", "allowed"),
    [
        (False, False, False, True),
        (False, True, False, False),
        (False, False, True, False),
        (True, False, False, False),
        (True, True, False, False),
        (True, False, True, False),
    ],
)
async def test_durable_state_and_local_switch_have_one_constant_refusal(
    monkeypatch, declared, switch, latched, unavailable, allowed
):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    enabled = AsyncMock(return_value=latched)
    ensure = AsyncMock()
    if unavailable:
        enabled.side_effect = mirror_latch.LatchUnavailable()
        ensure.side_effect = mirror_latch.LatchUnavailable()
    monkeypatch.setattr(mirror_latch, "enabled", enabled)
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    with request_declaration({"headers": headers}):
        may_admit = (declared and not (switch and unavailable)) or allowed
        if may_admit:
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        else:
            with pytest.raises(SessionProtectionRequiredError) as caught:
                await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
            assert classified(caught.value.to_detail(), caught.value.status_code) == {
                "code": "SESSION_PROTECTION_REQUIRED",
                "message": "This operation requires a client that protects session content",
                "category": "configuration",
                "retryable": False,
            }
    assert ensure.await_count == int(switch)
    assert enabled.await_count == int(not switch and not declared)


@pytest.mark.parametrize("switch", [False, True])
async def test_an_unreadable_proof_is_a_retryable_503(monkeypatch, mirror_latch_world, switch):
    """Fails when a proof that was not read answers as a set latch, the 409 a client does
    not resend; or when it admits; or when a latch read as set stops answering that 409."""
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    world = mirror_latch_world
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    for error in (
        TimeoutError("private-backend detail"),
        OverloadedError("every ClickHouse connection of this process is busy; retry shortly"),
    ):
        with monkeypatch.context() as unread, request_declaration({"headers": []}):
            unread.setattr(world, "query_one", AsyncMock(side_effect=error))
            with pytest.raises(BackendUnavailableError) as caught:
                await gates.session_content(op, None)
        refusal = caught.value
        assert refusal.status_code == 503
        assert classified(refusal.to_detail(), refusal.status_code) == UNREADABLE
        assert refusal.headers() == {"Retry-After": "5"}
        assert not any(
            name in refusal.message.lower() for name in ("clickhouse", "keeper", "connection")
        )
        assert refusal.__cause__ is None and refusal.__suppress_context__
        assert not world.enabled and not world.leases

    world.enabled = True
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError) as constant:
            await gates.session_content(op, None)
    assert classified(constant.value.to_detail(), constant.value.status_code) == {
        "code": "SESSION_PROTECTION_REQUIRED",
        "message": "This operation requires a client that protects session content",
        "category": "configuration",
        "retryable": False,
    }


def _behind_a_pool(world, monkeypatch, slots):
    """Each statement of `world` takes one of `slots` first, or is refused as the client
    refuses a statement that found none within `ch_pool_wait_ms`."""

    async def pooled(statement, sql, params=None):
        await acquire_slot(slots, "ClickHouse connection")
        try:
            return await statement(sql, params)
        finally:
            slots.release()

    monkeypatch.setattr(world, "query_one", partial(pooled, world.query_one))
    monkeypatch.setattr(world, "execute", partial(pooled, world.execute))


async def test_a_saturated_pool_refuses_retryably_and_admits_after(monkeypatch, mirror_latch_world):
    """Fails when a first write that met a full pool is answered 409 or admitted, or when
    the same write is still refused once the pool has a slot."""
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_pool_wait_ms", 5)
    world = mirror_latch_world
    held = 4
    slots = asyncio.Semaphore(held)
    _behind_a_pool(world, monkeypatch, slots)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]

    async def first_writes():
        with request_declaration({"headers": []}):
            calls = [gates.session_content(op, None) for _ in range(20)]
            return await asyncio.gather(*calls, return_exceptions=True)

    for _ in range(held):
        await slots.acquire()
    refused = await first_writes()
    assert [type(answer) for answer in refused] == [BackendUnavailableError] * 20
    assert all(classified(answer.to_detail(), 503) == UNREADABLE for answer in refused)
    # No statement reached the store, so nothing was read, written or left behind.
    assert world.calls == [] and not world.leases

    for _ in range(held):
        slots.release()
    assert await first_writes() == [None] * 20
    # The twenty waited together: one proof answered them all.
    assert world.counts["barrier"] == 1 and not world.leases


async def test_a_store_short_of_shared_memory_refuses_retryably_and_admits_nothing(
    monkeypatch, mirror_latch_world
):
    """Fails when a proof one of whose statements ClickHouse had no shared memory for is
    answered 409 or admitted. Inside the proof's coordination session that refusal is the
    driver's error, not the client's `OverloadedError`."""
    world = mirror_latch_world
    query_one = world.query_one
    short = True

    async def read(sql, params=None):
        if short and sql == mirror_latch._HEAD:
            world.route("head")
            raise DatabaseError(
                "Code: 241. DB::Exception: (total) memory limit exceeded: private detail. "
                "(MEMORY_LIMIT_EXCEEDED)"
            )
        return await query_one(sql, params)

    monkeypatch.setattr(world, "query_one", read)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    with request_declaration({"headers": []}):
        with pytest.raises(BackendUnavailableError) as caught:
            await gates.session_content(op, None)
        refusal = caught.value
        assert refusal.status_code == 503 and refusal.headers() == {"Retry-After": "5"}
        assert classified(refusal.to_detail(), refusal.status_code) == UNREADABLE
        assert refusal.__cause__ is None and refusal.__suppress_context__
        # The proof stopped at its head, and so did the one more the request was due: no
        # barrier was written and nothing is kept.
        assert world.calls == ["head"] * 2
        assert not world.enabled and not world.leases

        short = False
        assert await gates.session_content(op, None) is None
    assert world.counts["barrier"] == 1 and not world.leases


async def test_a_connection_lost_mid_proof_keeps_the_constant_refusal(
    monkeypatch, mirror_latch_world
):
    """Fails when a connection failure turns retryable: the store may have answered, so the
    proof refuses as a set latch does."""
    world = mirror_latch_world
    execute = world.execute

    async def dropped(sql, params=None):
        if sql.startswith("INSERT INTO loom._migration_lock"):
            world.route("barrier")
            raise OperationalError("Network Error: private peer detail")
        return await execute(sql, params)

    monkeypatch.setattr(world, "execute", dropped)
    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    with request_declaration({"headers": []}):
        calls = [gates.session_content(op, None) for _ in range(20)]
        refused = await asyncio.gather(*calls, return_exceptions=True)
    assert [type(answer) for answer in refused] == [SessionProtectionRequiredError] * 20
    # One proof for the twenty, and the one more each was due, which they shared too.
    assert world.counts["barrier"] == 2 and not world.leases


async def test_an_ordinary_op_never_reads_or_repairs_privacy_state(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    enabled, ensure = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mirror_latch, "enabled", enabled)
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    await gates.session_content(OPERATIONS_BY_NAME["memory.get"], None)
    enabled.assert_not_awaited()
    ensure.assert_not_awaited()


async def test_admission_reads_the_latch_once_a_window(monkeypatch, kept_clock, mirror_latch_world):
    """Fails when each session-content request runs a proof of its own, or when a proof
    answers a request that arrived `KEPT_SECONDS` after the latest request it answered.
    The window counts from that request's arrival, not from the proof's end."""
    world = mirror_latch_world

    def entering(part):
        # Each proof takes one second from its slot to its statements.
        if part == "channel":
            kept_clock.advance(1)

    monkeypatch.setattr(world, "entering", entering)
    with request_declaration({"headers": []}):
        for _ in range(3):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.calls == ["head", "barrier", "ordered", "release", "tail"]
        # The proof took one second; its window counts from its request's arrival at 1000.
        assert kept_clock.monotonic() == 1001
        # Another process sets the latch: this one admits until 1005, and then reads it.
        world.enabled = True
        kept_clock.advance(3.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        kept_clock.advance(0.5)
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["head"] == 2
        # The set latch answers from that proof.
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["head"] == 2 and not world.leases


async def test_a_refused_proof_is_never_kept(kept_clock, mirror_latch_world):
    """Fails when a proof that refused answers a later request, or when a request with a
    kept state skips the refusal of a caller that may run no proof."""
    world = mirror_latch_world
    world.fault = "wrong_engine"
    with request_declaration({"headers": []}):
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        # The proof that distrusted the engines, and the one more the request was due.
        assert world.calls == ["head", "head"] and not world.kept_proofs
        world.fault = ""
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["barrier"] == 1
        # An analyst identity or an open coordination session is refused as before.
        world.coordination_refused = lambda: True
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["head"] == 3 and not world.leases


async def test_a_request_waiting_on_a_kept_proof_that_refuses_runs_one_proof_of_its_own(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request that took the refusal of the kept proof it waited for runs
    two proofs of its own: its refusal from that proof is its first."""
    world = mirror_latch_world
    heads = HeldHeads(monkeypatch, world, 1)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        waiting = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await asyncio.sleep(0)
        world.fault = "wrong_engine"
        heads.releases[0].set()
        for request in (first, waiting):
            with pytest.raises(SessionProtectionRequiredError):
                await request
        # The kept proof, then one more that both requests share.
        assert world.counts["head"] == 2
        # Neither refusal is kept: the next request runs two proofs of its own.
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["head"] == 4 and not world.leases


async def test_a_stalled_kept_proof_delays_a_later_request_by_the_kept_wait_only(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request that arrives while the kept proof stalls waits for it past
    `KEPT_WAIT_SECONDS`: one stalled channel would hold every request of its window to
    that proof's deadline. The request's own proof is kept from then."""
    world = mirror_latch_world
    monkeypatch.setattr(mirror_latch, "KEPT_WAIT_SECONDS", 0.01)
    heads = HeldHeads(monkeypatch, world, 1)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["head"] == 1 and not first.done()
        kept_clock.advance(0.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["head"] == 1
        heads.releases[0].set()
        await first
    assert world.counts["head"] == 2 and not world.leases


async def test_requests_that_stop_waiting_for_one_stalled_proof_share_one_proof(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request whose kept wait ends after another request's own proof took
    the kept slot starts a third proof instead of taking that proof's answer: one stalled
    proof would cost a proof per waiting request."""
    world = mirror_latch_world
    heads = HeldHeads(monkeypatch, world, 1)
    kept_answer = mirror_latch._kept_answer
    waiting = asyncio.Event()

    async def kept_wait(kept):
        waiting.set()
        return await kept_answer(kept)

    monkeypatch.setattr(mirror_latch, "_kept_answer", kept_wait)
    loop = asyncio.get_running_loop()
    with idle_time(loop, kept_clock), request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        # The later request's kept wait ends half a second after the earlier one's, which
        # by then has run its own proof.
        fast = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await waiting.wait()
        waiting.clear()
        kept_clock.advance(0.5)
        slow = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await waiting.wait()
        await fast
        # The held head is counted once it is released.
        assert world.counts["head"] == 1 and not slow.done()
        await slow
        assert world.counts["head"] == 1
        heads.releases[0].set()
        await first
    assert world.counts["head"] == 2 and not world.leases


async def test_a_kept_wait_is_counted_and_named_in_the_refusal_after_it(
    caplog, monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a kept wait that timed out is not counted, or when a request refused
    after it logs as one that only waited for its own proof."""
    world = mirror_latch_world

    class Counted:
        def __init__(self):
            self.added = []

        def add(self, amount, attributes):
            self.added.append((amount, attributes))

    counted = Counted()
    monkeypatch.setattr(mirror_latch, "_KEPT_ANSWERS", counted)
    monkeypatch.setattr(mirror_latch, "KEPT_WAIT_SECONDS", 0.01)
    heads = HeldHeads(monkeypatch, world, 2)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        waiting = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(2)
        assert counted.added == [(1, {"outcome": "timeout", "proof": "enabled"})]
        # A disconnect ends both proofs without a decision: both requests are refused.
        proofs = list(world.proof_tasks)
        with caplog.at_level("WARNING", logger=mirror_latch.__name__):
            for proof in proofs:
                proof.cancel()
            await asyncio.gather(*proofs, return_exceptions=True)
            for request in (first, waiting):
                with pytest.raises(BackendUnavailableError):
                    await request
    refusals = [
        record.args
        for record in caplog.records
        if record.name == mirror_latch.__name__ and "refused" in record.msg
    ]
    assert sorted((args[1], sorted(args[7])) for args in refusals) == [
        ("enabled.lost", ["enabled.kept", "enabled.wait"]),
        ("enabled.lost", ["enabled.wait"]),
    ]
    assert len(counted.added) == 1


async def test_after_the_kept_wait_only_the_requests_own_proof_answers(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request that stopped waiting for a slow kept proof takes that proof's
    absence: its own proof began later and reads a latch set in between."""
    world = mirror_latch_world
    monkeypatch.setattr(mirror_latch, "KEPT_WAIT_SECONDS", 0.01)
    heads = HeldHeads(monkeypatch, world, 2)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        waiting = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        # Its own proof began after the kept wait; the kept proof then reads an absence.
        await heads.began(2)
        heads.releases[0].set()
        await first
        assert not waiting.done()
        world.enabled = True
        heads.releases[1].set()
        with pytest.raises(SessionProtectionRequiredError):
            await waiting
    assert world.counts["head"] == 2 and not world.leases


async def test_a_kept_refusal_after_the_kept_wait_answers_nothing(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request whose own proof runs takes the refusal of the kept proof: it
    would run one more proof it does not need, or be refused while its own proof admits."""
    world = mirror_latch_world
    monkeypatch.setattr(mirror_latch, "KEPT_WAIT_SECONDS", 0.01)
    heads = HeldHeads(monkeypatch, world, 2)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        waiting = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(2)
        world.fault = "wrong_engine"
        heads.releases[0].set()
        # The first request is refused by the kept proof and by the one more it was due.
        with pytest.raises(SessionProtectionRequiredError):
            await first
        assert not waiting.done()
        world.fault = ""
        heads.releases[1].set()
        await waiting
    # The kept proof, the first request's one more, and the waiting request's own.
    assert world.counts["head"] == 3 and not world.leases


async def test_a_disconnect_refuses_a_request_waiting_on_the_kept_proof_retryably(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a request waiting on the kept proof that a disconnect cancelled starts
    a proof of its own, which the disconnecting client refuses with the 409 a client does
    not resend, where the proof's own requests answer the retryable 503."""
    world = mirror_latch_world
    heads = HeldHeads(monkeypatch, world, 1)
    with request_declaration({"headers": []}):
        first = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await heads.began(1)
        kept_clock.advance(0.5)
        waiting = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await asyncio.sleep(0)
        # What `CHClient.disconnect` does: refuse new sessions, cancel every proof.
        world.coordination_refused = lambda: True
        proofs = list(world.proof_tasks)
        for proof in proofs:
            proof.cancel()
        await asyncio.gather(*proofs, return_exceptions=True)
        for request in (first, waiting):
            with pytest.raises(BackendUnavailableError) as caught:
                await request
            assert classified(caught.value.to_detail(), 503) == UNREADABLE
    assert world.sessions == 1 and not world.proof_tasks and not world.kept_proofs


async def test_an_earlier_proof_never_replaces_the_state_a_later_one_read(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a slow proof that read the latch absent, finishing after a later proof
    read it set, leaves this process admitting on the older absence: the proof kept is
    the one that began last."""
    world = mirror_latch_world
    execute, holding, released = world.execute, asyncio.Event(), asyncio.Event()

    async def held_release(sql, params=None):
        # The first proof stops before its release, after its ordered read found the
        # latch absent.
        if sql.startswith("ALTER TABLE loom._migration_lock DELETE") and not holding.is_set():
            holding.set()
            await released.wait()
        await execute(sql, params)

    monkeypatch.setattr(world, "execute", held_release)
    first = asyncio.create_task(mirror_latch.enabled())
    await holding.wait()
    world.enabled = True
    # Too late to take the first proof's answer: this request starts a proof of its own.
    kept_clock.advance(mirror_latch.KEPT_SECONDS)
    assert await mirror_latch.enabled()
    released.set()
    assert not await first
    assert await mirror_latch.enabled()
    assert world.counts["head"] == 2 and not world.leases


async def test_a_switch_on_process_writes_the_latch_once_a_window_and_on_every_beat(
    monkeypatch, kept_clock, mirror_latch_world
):
    """Fails when a declared request on a process with the switch on writes the latch
    when this process confirmed it less than `KEPT_SECONDS` ago, or when the instance
    heartbeat skips its write because a request confirmed it, or when the beat's `set`
    is not kept as a request's is."""
    world = mirror_latch_world
    from server import boot
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    monkeypatch.setattr(leader, "read_holder", AsyncMock())
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        for _ in range(3):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["set"] == 1
        # The beat writes whatever is kept, and its `set` from 1003 is kept from there.
        kept_clock.advance(3)
        world.enabled = False
        await boot.refresh_instance_state(world)
        assert world.enabled and world.counts["set"] == 2
        kept_clock.advance(4.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["set"] == 2
        kept_clock.advance(0.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["set"] == 3
        kept_clock.advance(4.5)
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert world.counts["set"] == 3 and not world.leases


@pytest.mark.parametrize("switch", [False, True])
async def test_requests_across_an_expiry_share_one_refresh(
    monkeypatch, kept_clock, mirror_latch_world, switch
):
    """Fails when a request that arrives while the refreshing proof runs starts a proof
    of its own: each expiry would then cost up to `PROOF_SLOTS + 1` proofs."""
    world = mirror_latch_world
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", switch)
    query_one, reading, release = world.query_one, asyncio.Event(), asyncio.Event()

    async def held_head(sql, params=None):
        # The refreshing proof's first statement waits until the later requests arrived.
        if kept_clock.monotonic() >= 1000 + mirror_latch.KEPT_SECONDS:
            reading.set()
            await release.wait()
        return await query_one(sql, params)

    monkeypatch.setattr(world, "query_one", held_head)
    headers = [(b"x-loom-session-protection", b"v1")] if switch else []
    with request_declaration({"headers": headers}):
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        refresh = asyncio.create_task(
            gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        )
        await reading.wait()
        kept_clock.advance(4.5)
        later = [
            asyncio.create_task(
                gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
            )
            for _ in range(6)
        ]
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(refresh, *later)
    assert world.counts["set" if switch else "head"] == 2 and not world.leases


async def test_cancellation_during_durable_repair_is_not_an_admission(monkeypatch):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    ensure = AsyncMock(side_effect=asyncio.CancelledError())
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        with pytest.raises(asyncio.CancelledError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)


@pytest.mark.parametrize("declared", [False, True])
async def test_http_protection_runs_after_authentication_before_body_or_validation(
    monkeypatch, declared
):
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    class ReachedBody(Exception):
        pass

    phases = []

    async def authenticate(request):
        phases.append("authenticated")
        return None

    async def body(*args):
        phases.append("body")
        raise ReachedBody()

    monkeypatch.setattr(http, "_extract_auth", authenticate)
    monkeypatch.setattr(http, "_read_body", body)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    scope = {"type": "http", "headers": []}
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["conversation.create"])
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    with request_declaration({"headers": headers}):
        with pytest.raises(ReachedBody if declared else HTTPException) as refused:
            await endpoint(Request(scope), Response())
    if not declared:
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "SESSION_PROTECTION_REQUIRED"
    assert phases == (["authenticated", "body"] if declared else ["authenticated"])


async def test_http_authentication_refusal_precedes_the_deployment_read(monkeypatch):
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    async def authenticate(request):
        raise HTTPException(401, "credential refused")

    monkeypatch.setattr(http, "_extract_auth", authenticate)
    enabled = AsyncMock(return_value=True)
    monkeypatch.setattr(mirror_latch, "enabled", enabled)
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["conversation.create"])
    with pytest.raises(HTTPException) as caught:
        await endpoint(Request({"type": "http", "headers": []}), Response())
    assert caught.value.status_code == 401
    enabled.assert_not_awaited()


@pytest.mark.parametrize("declared", [False, True])
async def test_mcp_protection_precedes_identity_validation_replay_and_implicit_runs(
    monkeypatch, declared
):
    from server.transport import mcp_call

    class ReachedIdentity(Exception):
        pass

    op = OPERATIONS_BY_NAME["conversation.create"]
    monkeypatch.setattr(mcp_call, "_resolve_connection_tool", AsyncMock(return_value=op))
    identity = AsyncMock(side_effect=ReachedIdentity())
    monkeypatch.setattr(mcp_call, "_another_cells_org", identity)
    monkeypatch.setattr(mirror_latch, "enabled", AsyncMock(return_value=True))
    headers = [(b"x-loom-session-protection", b"v1")] if declared else []
    params = {"name": op.mcp_tool_name, "arguments": {"malformed": "private-canary"}}
    with request_declaration({"headers": headers}):
        if declared:
            with pytest.raises(ReachedIdentity):
                await mcp_call._call_tool(7, params)
        else:
            result = await mcp_call._call_tool(7, params)
            assert result["id"] == 7 and result["result"]["isError"]
            assert result["result"]["structuredContent"] == {
                "code": "SESSION_PROTECTION_REQUIRED",
                "message": "This operation requires a client that protects session content",
                "status": 409,
            }
            assert "private-canary" not in str(result)
    assert identity.await_count == int(declared)


async def test_mcp_answers_an_unreadable_proof_as_a_retryable_json_rpc_error(
    monkeypatch, mirror_latch_world
):
    """Fails when MCP answers a proof that was not read as the `isError` result of a set
    latch, marks it not retryable on an op that is not idempotent, or reads the arguments."""
    from server.transport import mcp_call
    from server.transport.mcp_config import TOOL_EXEC_FAILED
    from server.transport.mcp_refusals import classify_tool_errors

    op = OPERATIONS_BY_NAME["memory.set_from_messages"]
    assert not op.idempotent
    monkeypatch.setattr(mcp_call, "_resolve_connection_tool", AsyncMock(return_value=op))
    identity = AsyncMock(side_effect=AssertionError("identity must not be read"))
    monkeypatch.setattr(mcp_call, "_another_cells_org", identity)
    monkeypatch.setattr(
        mirror_latch_world,
        "query_one",
        AsyncMock(side_effect=TimeoutError("private-backend detail")),
    )
    params = {"name": op.mcp_tool_name, "arguments": {"malformed": "private-canary"}}
    with request_declaration({"headers": []}):
        # The transport classifies every tools/call answer (`server.transport.mcp`).
        answer = classify_tool_errors(await mcp_call._call_tool(7, params))
    assert answer["id"] == 7 and "result" not in answer
    assert answer["error"]["code"] == TOOL_EXEC_FAILED
    assert answer["error"]["data"] == {**UNREADABLE, "status": 503, "op": op.name}
    assert answer["error"]["message"] == (
        "memory.set_from_messages did not run. BACKEND_UNAVAILABLE: Session protection "
        "state could not be confirmed; retry shortly (retry after 5 s)"
    )
    assert "private" not in str(answer)
    identity.assert_not_awaited()


async def test_unit_store_seam_runs_real_absence_proofs_and_observes_later_enablement(
    kept_clock, mirror_latch_world
):
    world = mirror_latch_world
    with request_declaration({"headers": []}):
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        await gates.session_content(OPERATIONS_BY_NAME["run.begin"], None)
        assert world.counts["barrier"] == 2 and not world.leases
        world.enabled = True  # The existing backend view still reports absence.
        kept_clock.advance(mirror_latch.KEPT_SECONDS)
        with pytest.raises(SessionProtectionRequiredError):
            await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
        assert world.counts["barrier"] == 3 and not world.leases


async def test_unit_store_unreadability_refuses_before_http_body(monkeypatch, mirror_latch_world):
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    world = mirror_latch_world
    world.fault = "wrong_engine"
    monkeypatch.setattr(http, "_extract_auth", AsyncMock(return_value=None))
    body = AsyncMock(side_effect=AssertionError("private body must not be read"))
    monkeypatch.setattr(http, "_read_body", body)
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["conversation.create"])
    with request_declaration({"headers": []}):
        with pytest.raises(HTTPException) as refused:
            await endpoint(Request({"type": "http", "headers": []}), Response())
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "SESSION_PROTECTION_REQUIRED"
    body.assert_not_awaited()
    # The proof that distrusted the engines, and the one more the request was due.
    assert world.calls == ["head", "head"]


async def test_an_unreadable_proof_answers_503_before_the_http_body(
    monkeypatch, mirror_latch_world
):
    """Fails when the endpoint reads the body of a request whose proof was not read, or
    answers it with the 409 of a set latch."""
    from fastapi import HTTPException, Request, Response

    from server.transport import http

    world = mirror_latch_world
    monkeypatch.setattr(
        world, "query_one", AsyncMock(side_effect=TimeoutError("private-backend detail"))
    )
    monkeypatch.setattr(http, "_extract_auth", AsyncMock(return_value=None))
    body = AsyncMock(side_effect=AssertionError("private body must not be read"))
    monkeypatch.setattr(http, "_read_body", body)
    endpoint = http._make_endpoint(OPERATIONS_BY_NAME["memory.set_from_messages"])
    with request_declaration({"headers": []}):
        with pytest.raises(HTTPException) as refused:
            await endpoint(Request({"type": "http", "headers": []}), Response())
    assert refused.value.status_code == 503
    assert classified(refused.value.detail, 503) == UNREADABLE
    assert refused.value.headers["Retry-After"] == "5"
    body.assert_not_awaited()
    assert "private" not in str(refused.value.detail)


async def test_declared_switch_on_client_reasserts_the_real_latch_before_admission(
    monkeypatch, mirror_latch_world
):
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        await gates.session_content(OPERATIONS_BY_NAME["conversation.create"], None)
    assert mirror_latch_world.enabled and mirror_latch_world.counts["set"] == 1


async def test_first_on_startup_and_existing_beat_reassert_durable_state(
    monkeypatch, mirror_latch_world
):
    from server import boot
    from server.settings import settings
    from server.workers import leader

    world = mirror_latch_world
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)

    async def after_repair(ch):
        assert ch is world and world.enabled and world.counts["set"] == 2

    read_holder = AsyncMock(side_effect=after_repair)
    monkeypatch.setattr(leader, "read_holder", read_holder)
    await boot.require_session_protection(world)
    assert world.enabled and world.counts["set"] == 1
    # A lost row while the process is on must not look like a never-enabled boot.
    world.enabled = False
    await boot.refresh_instance_state(world)
    assert world.enabled and world.counts["set"] == 2
    read_holder.assert_awaited_once_with(world)


async def test_first_on_startup_failure_cannot_advance_to_the_instance_read(
    monkeypatch, mirror_latch_world
):
    from server import boot
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    mirror_latch_world.fault = "wrong_engine"
    read_holder = AsyncMock()
    monkeypatch.setattr(leader, "read_holder", read_holder)
    with pytest.raises(mirror_latch.LatchUnavailable):
        await boot.require_session_protection(mirror_latch_world)
    with pytest.raises(mirror_latch.LatchUnavailable):
        await boot.refresh_instance_state(mirror_latch_world)
    read_holder.assert_not_awaited()
