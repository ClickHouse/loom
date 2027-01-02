"""The two slow dashboard reads answer from a
process cache within their TTL."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import server.insights.app.agents as agents
from server.code.app import index_status
from server.core import ttl_cache
from server.core.tenant_pool import TenantPool
from server.insights.api.models_agents import AgentsConnectedInput
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time


@pytest.mark.asyncio
async def test_agents_connected_serves_the_same_scope_from_cache_for_a_minute(monkeypatch) -> None:
    agents.reset_connected_cache()
    calls: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None):
            calls.append(sql)
            now = datetime(2026, 9, 18, 12)
            return [
                {
                    "agent": "a",
                    "last_seen": now,
                    "first_seen": now,
                    "ops": 1,
                    "namespaces_touched": 1,
                    "primary_namespace": "ns",
                    "cost_usd": 0.0,
                }
            ]

    monkeypatch.setattr(agents, "get_client", lambda: _CH())
    inp = AgentsConnectedInput(org="acme", namespace="ns", window_hours=24)
    a = await agents.handle_agents_connected(inp)
    b = await agents.handle_agents_connected(inp)
    assert a is b and len(calls) == 1
    # a different namespace is a different question
    await agents.handle_agents_connected(
        AgentsConnectedInput(org="acme", namespace="other", window_hours=24)
    )
    assert len(calls) == 2
    # the TTL is the only thing that re-asks
    monkeypatch.setattr(agents.time, "monotonic", lambda: 1e12)
    await agents.handle_agents_connected(inp)
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_repo_status_is_computed_once_per_repository_within_the_ttl(monkeypatch) -> None:
    index_status.reset_repo_status_cache()
    n = {"calls": 0}

    async def _status(cfg: Any):
        n["calls"] += 1
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    a = await index_status._repo_status_cached(cfg)
    b = await index_status._repo_status_cached(cfg)
    assert a is b and n["calls"] == 1
    await index_status._repo_status_cached(SimpleNamespace(org="acme", namespace="code-y"))
    assert n["calls"] == 2
    index_status.reset_repo_status_cache()
    await index_status._repo_status_cached(cfg)
    assert n["calls"] == 3
    index_status.reset_repo_status_cache()  # leave nothing for the next test file


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock a kept status's age and the status cache's expiry are read from."""
    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    return clock


def _counted_statuses(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """`_repo_status` as a stub whose answers carry their number in `v`; the count."""
    n = {"calls": 0}

    async def _status(cfg: Any, *, state: Any = None):
        n["calls"] += 1
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=n["calls"])

    monkeypatch.setattr(index_status, "_repo_status", _status)
    return n


async def _settled() -> None:
    """Every task that can run before the clock moves again has run."""
    import asyncio

    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_status_past_its_ttl_is_computed_for_the_call_that_asks(
    monkeypatch, clock: ManualClock
) -> None:
    """A status answers for `code_status_ttl_s` and not after: the first call past it
    waits for a computation and is answered from it. A caller that asks once after a
    pause (a page load, a job that reads the head before it reads the index) would
    otherwise act on the index as it was when the process was last asked."""
    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    first = await index_status._repo_status_cached(cfg)
    clock.advance(settings.code_status_ttl_s - 1)
    assert await index_status._repo_status_cached(cfg) is first and n["calls"] == 1
    clock.advance(1)
    after = await index_status._repo_status_cached(cfg)
    assert after.v == 2 and n["calls"] == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_kept_status_ages_from_the_start_of_its_computation(
    monkeypatch, clock: ManualClock
) -> None:
    """The reads of a status begin when its computation does, so the TTL counts from
    there: a computation that takes 10 s leaves its answer 20 s of a 30 s TTL."""
    index_status.reset_repo_status_cache()
    n = {"calls": 0}

    async def _slow(cfg: Any):
        n["calls"] += 1
        clock.advance(10)
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=n["calls"])

    monkeypatch.setattr(index_status, "_repo_status", _slow)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    first = await index_status._repo_status_cached(cfg)
    clock.advance(19)
    assert await index_status._repo_status_cached(cfg) is first
    clock.advance(1)
    assert (await index_status._repo_status_cached(cfg)).v == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_lowered_ttl_ends_a_status_kept_under_a_longer_one(
    monkeypatch, clock: ManualClock
) -> None:
    """`code_status_ttl_s` is live: a status kept while it was 600 s is not served at
    60 s of age once the setting is 30 s."""
    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    monkeypatch.setattr(settings, "code_status_ttl_s", 600.0)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    first = await index_status._repo_status_cached(cfg)
    clock.advance(60)
    assert await index_status._repo_status_cached(cfg) is first
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    assert (await index_status._repo_status_cached(cfg)).v == 2 and n["calls"] == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_callers_that_ask_while_a_status_is_computed_share_the_computation(
    monkeypatch,
) -> None:
    """The first call past the TTL pays for a computation; the calls that arrive while it
    runs wait for the same one instead of each sending its reads, and each is told the
    notes of the reads the status fell back on."""
    import asyncio

    from server.observability import degradations

    index_status.reset_repo_status_cache()
    n = {"calls": 0}
    done = asyncio.Event()

    async def _status(cfg: Any):
        n["calls"] += 1
        degradations.partial("code_index", "worker_ledger_unread", ConnectionError("x"))
        await done.wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    cfg = SimpleNamespace(org="acme", namespace="code-x")

    async def _call() -> tuple[Any, list[str]]:
        degradations.begin()  # a request of its own
        return await index_status._repo_status_cached(cfg), degradations.current()

    calls = [asyncio.create_task(_call()) for _ in range(3)]
    for _ in range(3):  # every caller is waiting before the computation ends
        await asyncio.sleep(0)
    done.set()
    answers = await asyncio.gather(*calls)
    assert n["calls"] == 1
    assert all(st is answers[0][0] for st, _ in answers)
    note = "code_index: worker_ledger_unread (ConnectionError)"
    assert [notes for _, notes in answers] == [[note]] * 3
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_first_caller_that_stops_waiting_leaves_the_computation_to_the_next_caller(
    monkeypatch, clock: ManualClock
) -> None:
    """The call that starts a computation waits for it as the later ones do: cancelled
    while it runs (a request whose deadline passed), it ends alone. The computation runs
    on, and a call that arrives within a TTL of its start is answered from it."""
    import asyncio

    index_status.reset_repo_status_cache()
    n = {"calls": 0}
    done = asyncio.Event()

    async def _status(cfg: Any):
        n["calls"] += 1
        mine = n["calls"]
        await done.wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=mine)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    first = asyncio.create_task(index_status._repo_status_cached(cfg))
    await _settled()
    assert n["calls"] == 1  # the computation runs
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    clock.advance(settings.code_status_ttl_s - 1)
    second = asyncio.create_task(index_status._repo_status_cached(cfg))
    await _settled()
    done.set()
    assert (await second).v == 1 and n["calls"] == 1
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_caller_joins_a_computation_only_within_a_ttl_of_its_start(
    monkeypatch, clock: ManualClock
) -> None:
    """A caller shares a running computation that began less than `code_status_ttl_s`
    before it asked. One that arrives later is answered by a computation of its own, since
    the running one's reads are older than the status it may be answered. That one waits
    for the running one to end, the callers after it join it, and its answer is the one
    kept."""
    import asyncio

    index_status.reset_repo_status_cache()
    gates = [asyncio.Event(), asyncio.Event()]
    n = {"calls": 0}

    async def _status(cfg: Any):
        n["calls"] += 1
        mine = n["calls"]
        await gates[mine - 1].wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=mine)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    cfg = SimpleNamespace(org="acme", namespace="code-x")

    async def _asking() -> asyncio.Task[Any]:
        call = asyncio.create_task(index_status._repo_status_cached(cfg))
        for _ in range(3):  # it waits on a computation before the clock moves again
            await asyncio.sleep(0)
        return call

    first = await _asking()
    clock.advance(settings.code_status_ttl_s - 1)
    inside = await _asking()
    assert n["calls"] == 1
    clock.advance(1)
    late = await _asking()
    after = await _asking()
    assert n["calls"] == 1  # the later computation waits for the running one
    gates[0].set()
    assert [(await call).v for call in (first, inside)] == [1, 1]
    await _settled()
    assert n["calls"] == 2
    gates[1].set()
    assert [(await call).v for call in (late, after)] == [2, 2]
    # the older computation ended a TTL after it began: it was not kept
    assert (await index_status._repo_status_cached(cfg)).v == 2 and n["calls"] == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_shared_computation_draws_on_the_org_quota_not_its_first_caller_s(
    monkeypatch,
) -> None:
    """Every caller of the namespace reads the computed status, so its reads are charged
    to the org's quota bucket (`<org>:`), and the caller that started it keeps its own."""
    import asyncio

    from server.core import ch

    index_status.reset_repo_status_cache()
    charged: list[str] = []

    async def _status(cfg: Any):
        charged.append(ch.quota_key_var.get())
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)

    async def _call() -> str:
        ch.set_quota_key("acme:alice")  # a request of its own
        await index_status._repo_status_cached(SimpleNamespace(org="acme", namespace="code-x"))
        return ch.quota_key_var.get()

    assert await asyncio.create_task(_call()) == "acme:alice"
    assert charged == ["acme:"]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_published_status_is_dated_from_the_start_of_its_computation(
    monkeypatch, clock: ManualClock
) -> None:
    """The row another process's listing reads is dated when the computation began, not
    when it was published: a status computed in 10 s reaches that process 10 s old, and
    is refused there under a TTL shorter than that."""
    import asyncio

    from server.code.api.models_status import CodeIndexStatusOutput
    from server.core.datetimes import naive_utc_now

    index_status.reset_repo_status_cache()
    rows: list[dict[str, Any]] = []

    class _Repo:
        async def set_state(
            self,
            org: str,
            ns: str,
            key: str,
            value: str,
            detail: str = "",
            *,
            updated_at: Any = None,
        ) -> None:
            rows.append({"key": key, "value": value, "updated_at": updated_at})

    async def _slow(cfg: Any):
        clock.advance(10)
        return CodeIndexStatusOutput(
            org=cfg.org, namespace=cfg.namespace, repo="acme/x", branch="main"
        )

    monkeypatch.setattr(index_status, "CodeRepo", _Repo)
    monkeypatch.setattr(index_status, "_repo_status", _slow)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    took = timedelta(seconds=10)
    before = naive_utc_now()
    await index_status._repo_status_cached(SimpleNamespace(org="acme", namespace="code-x"))
    await asyncio.sleep(0)  # the publish is a task of its own
    after = naive_utc_now()
    assert [r["key"] for r in rows] == [index_status.STATUS_SNAPSHOT_KEY]
    at = rows[0]["updated_at"]
    assert at is not None and before - took <= at <= after - took
    state = {index_status.STATUS_SNAPSHOT_KEY: rows[0]}
    assert index_status.published_status_snapshot(state) is not None
    monkeypatch.setattr(settings, "code_status_ttl_s", 5.0)
    assert index_status.published_status_snapshot(state) is None
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_status_computed_for_longer_than_the_ttl_is_not_published(
    monkeypatch, clock: ManualClock
) -> None:
    """A computation that outlasts `code_status_ttl_s` answers the calls that waited for
    it and none after: it is neither kept nor published. The status reader would refuse
    its row by age, and the row would replace the one a later computation published. The
    lag reader does not read a row's date: it keeps the lags of the row published
    before, while the heads match."""
    import asyncio

    index_status.reset_repo_status_cache()
    n = {"calls": 0}
    published: list[int] = []

    async def _slow(cfg: Any):
        n["calls"] += 1
        clock.advance(settings.code_status_ttl_s if n["calls"] == 1 else 1)
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=n["calls"])

    async def _publish(cfg: Any, st: Any, began: float) -> None:
        published.append(st.v)

    monkeypatch.setattr(index_status, "_repo_status", _slow)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    assert (await index_status._repo_status_cached(cfg)).v == 1
    await asyncio.sleep(0)  # a publish would be a task of its own
    assert published == []
    assert (await index_status._repo_status_cached(cfg)).v == 2
    await asyncio.sleep(0)
    assert published == [2]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_computation_with_no_slot_within_the_ttl_fails_its_callers_and_sends_no_read(
    monkeypatch, clock: ManualClock
) -> None:
    """A computation waits for one of the status slots until its status would be
    `code_status_ttl_s` old: a status that waited that long could be neither kept nor
    published, so it fails its callers (503 OVERLOADED) before any read, in words that
    name no repository. The slot serves the next computation once it is free."""
    import asyncio

    from server.core.errors import OverloadedError

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    slots = TenantPool(lambda: 1)
    assert slots.take("held")  # every slot is held
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    with idle_time(asyncio.get_running_loop(), clock):
        call = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        clock.advance(settings.code_status_ttl_s - 1)
        await _settled()
        assert not call.done()
        clock.advance(1)
        await _settled()
        assert call.done() and isinstance(call.exception(), OverloadedError)
        refusal = str(call.exception())
        assert "acme" not in refusal and "code-x" not in refusal and n["calls"] == 0
        slots.give("held")
        assert (await index_status._repo_status_cached(cfg)).v == 1 and n["calls"] == 1
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_key_has_one_computation_waiting_for_a_slot_per_ttl(
    monkeypatch, clock: ManualClock
) -> None:
    """A caller that arrives a TTL after a computation's date starts another, and at that
    age the older one stops waiting for its slot and leaves the key's turn to it: with
    every slot held and a call per TTL, the key has one computation waiting per TTL, not
    one more for each call."""
    import asyncio

    from server.core.errors import OverloadedError

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    slots = TenantPool(lambda: 1)
    assert slots.take("held")  # no free slot
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    calls: list[asyncio.Task[Any]] = []
    with idle_time(asyncio.get_running_loop(), clock):
        for _ in range(4):
            calls.append(asyncio.create_task(index_status._repo_status_cached(cfg)))
            await _settled()
            assert slots.waiters == 1
            clock.advance(settings.code_status_ttl_s)
        await _settled()
    assert slots.waiters == 0 and n["calls"] == 0
    assert all(isinstance(call.exception(), OverloadedError) for call in calls)
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_slot_freed_as_a_wait_for_it_runs_out_is_taken_once(
    monkeypatch, clock: ManualClock
) -> None:
    """A slot handed to a waiting computation in the loop turn its wait runs out is taken
    once. The computation holds the one slot under its org while it computes and its
    caller is answered from its one read; the pool then counts no slot, and the next
    taker takes one, not two. That status is a TTL old, so it is neither kept nor
    published: the next call computes its own."""
    import asyncio

    index_status.reset_repo_status_cache()
    slots = TenantPool(lambda: 1)
    assert slots.take("held")  # the one slot is held
    held: list[dict[str, int]] = []  # what the pool counts as each computation reads
    published: list[int] = []

    async def _status(cfg: Any, *, state: Any = None):
        held.append(dict(slots.held))
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=len(held))

    async def _publish(cfg: Any, st: Any, began: float) -> None:
        published.append(st.v)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    loop = asyncio.get_running_loop()
    with idle_time(loop, clock):
        call = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        clock.advance(settings.code_status_ttl_s)  # the wait's timer is due
        loop.call_soon(slots.give, "held")  # runs first in the next turn, the timer after it
        await _settled()
        assert call.done() and call.result().v == 1 and held == [{"acme": 1}]
        assert published == []
        await asyncio.sleep(0)  # a publish would be a task of its own
        assert published == []
        assert slots.in_use == 0 and slots.held == {}
        assert slots.take("held") and not slots.has_room()  # one slot, not two
        slots.give("held")
        assert (await index_status._repo_status_cached(cfg)).v == 2
    assert slots.in_use == 0 and slots.held == {}
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("slot", ["freed", "held"])
async def test_a_first_caller_cancelled_during_the_slot_wait_leaves_it_to_the_callers_that_joined(
    monkeypatch, clock: ManualClock, slot: str
) -> None:
    """The wait for a slot is the shared computation's, not the first caller's: cancelled
    during it (a request whose deadline passed), that call ends alone. The callers that
    joined get the status once a slot is free, or the refusal when none is within the
    TTL."""
    import asyncio

    from server.core.errors import OverloadedError

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    slots = TenantPool(lambda: 1)
    assert slots.take("held")  # the one slot is held
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    with idle_time(asyncio.get_running_loop(), clock):
        first = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        joined = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        if slot == "freed":
            slots.give("held")
            assert (await joined).v == 1 and n["calls"] == 1
        else:
            with pytest.raises(OverloadedError):
                await joined
            assert n["calls"] == 0
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_key_whose_computation_hangs_holds_one_slot_and_refuses_its_later_callers(
    monkeypatch, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """A key computes one status at a time. While its computation hangs (a mirror git
    cannot read), a caller that asks a TTL after that one's date starts another, which
    waits for it: the key holds one status slot, not one more for each TTL it is asked
    in. The waiting computation is refused once its status would be a TTL old (503
    OVERLOADED, `status_busy`) and sends no read, and another key's status is computed
    meanwhile."""
    import asyncio

    index_status.reset_repo_status_cache()
    hung = asyncio.Event()
    asked: list[str] = []

    async def _status(cfg: Any, *, state: Any = None):
        asked.append(cfg.namespace)
        if cfg.namespace == "code-x":
            await hung.wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    slots = TenantPool(lambda: 2)
    monkeypatch.setattr(index_status, "_status_slots", slots)
    stuck = SimpleNamespace(org="acme", namespace="code-x")
    other = SimpleNamespace(org="acme", namespace="code-y")
    with idle_time(asyncio.get_running_loop(), clock):
        first = asyncio.create_task(index_status._repo_status_cached(stuck))
        await _settled()
        clock.advance(settings.code_status_ttl_s)
        later = asyncio.create_task(index_status._repo_status_cached(stuck))
        await _settled()
        assert asked == ["code-x"] and slots.in_use == 1
        assert (await index_status._repo_status_cached(other)).namespace == "code-y"
        clock.advance(settings.code_status_ttl_s - 1)
        await _settled()
        assert not later.done()
        clock.advance(1)
        await _settled()
        assert later.done() and index_status.slot_refused(later.exception())
        assert later.exception().extra["reason"] == "status_busy"
        # A slot is free: the refusal names the key's earlier computation, not the slots.
        assert later.exception().message == index_status._TURN_BUSY
        assert "slot" not in index_status._TURN_BUSY
        assert any("acme/code-x" in r.getMessage() for r in caplog.records)
        assert asked == ["code-x", "code-y"] and slots.in_use == 1
        hung.set()
        assert (await first).namespace == "code-x"
    assert slots.in_use == 0
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_an_externally_indexed_entry_asked_twice_at_once_is_computed_in_turn(
    monkeypatch,
) -> None:
    """An entry another Loom instance indexes computes a status for each call, one at a
    time: of two calls that ask at once both are answered, the second by a computation
    that starts once the first has ended, so the entry holds one status slot."""
    import asyncio

    index_status.reset_repo_status_cache()
    slots = TenantPool(lambda: 2)
    held: list[int] = []  # the slots held as each computation starts and as it ends
    n = {"calls": 0}

    async def _status(cfg: Any, *, state: Any = None):
        n["calls"] += 1
        mine = n["calls"]
        held.append(slots.in_use)
        await _settled()  # a computation that ran beside this one would start here
        held.append(slots.in_use)
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=mine)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x", indexer="external")
    answers = await asyncio.gather(*(index_status._repo_status_cached(cfg) for _ in range(2)))
    assert [st.v for st in answers] == [1, 2] and held == [1, 1, 1, 1]
    assert slots.in_use == 0
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("waits_for", ["turn", "slot"])
async def test_a_caller_of_an_externally_indexed_entry_cancelled_in_its_wait_holds_nothing(
    monkeypatch, clock: ManualClock, waits_for: str
) -> None:
    """A call for an entry another Loom instance indexes waits in its caller's task, so a
    caller that stops waiting (a request whose deadline passed) is cancelled inside the
    wait: for its key's turn, behind an earlier call, or for a status slot, with the turn
    held. Either way it holds nothing afterwards: every slot is free once the others are
    done, and the next call for the entry is computed without a wait."""
    import asyncio

    index_status.reset_repo_status_cache()
    done = asyncio.Event()
    n = {"calls": 0}

    async def _status(cfg: Any, *, state: Any = None):
        n["calls"] += 1
        mine = n["calls"]
        await done.wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=mine)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    slots = TenantPool(lambda: 2)
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x", indexer="external")
    with idle_time(asyncio.get_running_loop(), clock):
        if waits_for == "turn":  # an earlier call computes: it holds the turn and a slot
            earlier = asyncio.create_task(index_status._repo_status_cached(cfg))
            await _settled()
        else:  # every slot is held: the call takes its key's turn and waits for a slot
            assert slots.take("held", 2)
        before = (n["calls"], slots.in_use)
        call = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        assert not call.done() and (n["calls"], slots.in_use) == before  # it waits
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        done.set()
        if waits_for == "turn":
            assert (await earlier).v == 1
        else:
            slots.give("held", 2)
        assert slots.in_use == 0
        began = clock.t
        assert (await index_status._repo_status_cached(cfg)).v == n["calls"]
        assert clock.t == began and slots.in_use == 0
    index_status.reset_repo_status_cache()


def test_the_slot_refusal_reaches_the_caller_as_a_capacity_refusal_to_retry(
    monkeypatch, clock: ManualClock
) -> None:
    """A caller refused for a status slot is told the server is busy, not that a store
    failed: over HTTP a 503 `OVERLOADED` of category `capacity`, retryable, with `reason`
    `status_busy` and `retry_after_s` 1 in the body and in `Retry-After`, in words that
    name no org, namespace or repository."""
    import asyncio

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.core.errors import OverloadedError, register_exception_handler

    async def _refused() -> OverloadedError:
        index_status.reset_repo_status_cache()
        slots = TenantPool(lambda: 1)
        assert slots.take("held")  # no free slot
        monkeypatch.setattr(index_status, "_status_slots", slots)
        cfg = SimpleNamespace(org="acme", namespace="code-x")
        with idle_time(asyncio.get_running_loop(), clock):
            with pytest.raises(OverloadedError) as refused:
                await index_status._repo_status_cached(cfg)
        return refused.value

    refusal = asyncio.run(_refused())
    app = FastAPI()
    register_exception_handler(app)

    @app.get("/status")
    def status() -> None:
        raise refusal

    answer = TestClient(app).get("/status")
    detail = answer.json()["detail"]
    assert (answer.status_code, answer.headers["Retry-After"]) == (503, "1")
    assert {k: v for k, v in detail.items() if k != "message"} == {
        "code": "OVERLOADED",
        "category": "capacity",
        "retryable": True,
        "retry_after_s": 1,
        "reason": "status_busy",
    }
    assert "acme" not in detail["message"] and "code-x" not in detail["message"]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_listing_builds_an_externally_indexed_entry_on_its_state_read_or_is_refused(
    monkeypatch, clock: ManualClock
) -> None:
    """An entry another Loom instance indexes is never kept, so it is in the listing's one
    state read on every call, and that read is sequentially consistent. Its status is
    built on the state the listing read, once it holds a status slot, with no read of its
    own. With no slot within a TTL of the listing's date the listing is refused (503
    OVERLOADED)."""
    import asyncio

    from server.code.app import repos as listing
    from server.core.ch import sequential_reads_var
    from server.core.errors import OverloadedError
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    local = repo_config(org="acme", namespace="local", repo="acme/local")
    shipped = repo_config(org="acme", namespace="shipped", repo="acme/shipped", indexer="external")
    reads: list[tuple[list[str], bool]] = []  # (the namespaces asked, sequentially consistent)
    built: list[tuple[str, str, bool]] = []  # (namespace, the head handed, in a slot)
    slots = TenantPool(lambda: 1)

    class _Repo:
        async def all_state_many(self, asked: list[tuple[str, str]]) -> dict[Any, Any]:
            reads.append(([ns for _, ns in asked], sequential_reads_var.get()))
            return {pair: {"git_head": {"value": f"head-{len(reads)}"}} for pair in asked}

    async def _status(cfg: Any, *, state: Any = None):
        head = state["git_head"]["value"] if state is not None else "its own state read"
        built.append((cfg.namespace, head, not slots.has_room()))
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_status_slots", slots)
    monkeypatch.setattr(listing, "CodeRepo", _Repo)
    monkeypatch.setattr(listing, "_default_branches", _no_branches)
    with idle_time(asyncio.get_running_loop(), clock):
        await listing._warm_statuses([local, shipped])
        await listing._warm_statuses([local, shipped])  # inside the TTL: `local` is kept
        assert reads == [(["local", "shipped"], True), (["shipped"], True)]
        assert sorted(built) == [
            ("local", "head-1", True),
            ("shipped", "head-1", True),
            ("shipped", "head-2", True),
        ]
        assert slots.take("held")  # the one slot is held
        refused = asyncio.create_task(listing._warm_statuses([local, shipped]))
        await _settled()
        clock.advance(settings.code_status_ttl_s - 1)
        await _settled()
        assert not refused.done()
        clock.advance(1)
        await _settled()
        assert refused.done() and isinstance(refused.exception(), OverloadedError)
        assert len(reads) == 3 and len(built) == 3  # the listing's read, none of its own
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_an_externally_indexed_entry_asked_without_a_state_reads_its_own_in_its_slot(
    monkeypatch, clock: ManualClock
) -> None:
    """Asked with no state (a listing row whose warm-up failed, a caller outside the
    listing), an entry another Loom instance indexes reads its state once it holds a
    status slot, not before the wait: another process's apply moves that state. With no
    slot within the TTL it is refused as a computation is (503 OVERLOADED), and no read is
    sent."""
    import asyncio

    from server.core.errors import OverloadedError

    index_status.reset_repo_status_cache()
    order: list[str] = []

    async def _status(cfg: Any, *, state: Any = None):
        order.append("its own state read" if state is None else "a handed state")
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    slots = TenantPool(lambda: 1)
    assert slots.take("held")  # the one slot is held
    monkeypatch.setattr(index_status, "_status_slots", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x", indexer="external")
    with idle_time(asyncio.get_running_loop(), clock):
        call = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        order.append("slot freed")
        slots.give("held")
        await call
        assert order == ["slot freed", "its own state read"]
        assert slots.take("held")
        refused = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        clock.advance(settings.code_status_ttl_s - 1)
        await _settled()
        assert not refused.done()
        clock.advance(1)
        await _settled()
        assert refused.done() and isinstance(refused.exception(), OverloadedError)
        assert len(order) == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_the_producers_scan_is_remembered_while_the_indexed_head_stands(
    monkeypatch, clock: ManualClock
) -> None:
    """A status computed for the call that asks waits for its reads, and the producers
    scan is two of them, one over every file row of a tree with no root `go.mod`. Its
    answer moves when the index does: at the same head it is read once per counts
    ceiling, which bounds a repair that leaves the head in place, at a moved head again,
    and an index with no head yet is never remembered. The ceiling is a live setting,
    checked at each read: an answer read under 600 s is not served at 60 s of age once
    the setting is 30 s."""
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    scans: list[str] = []

    class _Tree:
        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            scans.append("manifests")
            return {"package.json"}

        async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
            scans.append(name)
            return []

    cfg = repo_config(org="acme", namespace="code-x", repo="acme/x")

    async def _candidates(head: str) -> list[str]:
        state = {"git_head": {"value": head}}
        found, _ = await index_status._index_quality(
            _Tree(), cfg, state, git_head=head, fetch_overdue=False
        )
        return found

    one_scan = ["manifests", "go.mod"]
    assert await _candidates("a" * 40) == ["typescript"] and scans == one_scan
    clock.advance(settings.code_status_steady_counts_ttl_s - 1)
    assert await _candidates("a" * 40) == ["typescript"] and scans == one_scan
    clock.advance(1)
    assert await _candidates("a" * 40) == ["typescript"] and scans == one_scan * 2
    assert await _candidates("b" * 40) == ["typescript"] and scans == one_scan * 3
    for _ in range(2):
        assert await _candidates("") == ["typescript"]
    assert scans == one_scan * 5
    clock.advance(60)
    assert await _candidates("b" * 40) == ["typescript"] and scans == one_scan * 5
    monkeypatch.setattr(settings, "code_status_steady_counts_ttl_s", 30.0)
    assert await _candidates("b" * 40) == ["typescript"] and scans == one_scan * 6
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_the_producers_of_an_index_being_built_are_read_again_at_the_building_ceiling(
    monkeypatch, clock: ManualClock
) -> None:
    """While an entry's index is built its tree moves under one head, so the producers
    kept for that head are read again after `code_status_building_counts_ttl_s`, as its
    counts are, and not held for the steady ceiling."""
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    scans: list[str] = []

    class _Tree:
        async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
            scans.append("manifests")
            return {"package.json", "go.mod"}

    cfg = repo_config(org="acme", namespace="code-x", repo="acme/x")
    head = "a" * 40
    state = {"git_head": {"value": head}, "bootstrap_stage": {"value": "indexing"}}

    async def _candidates() -> list[str]:
        found, _ = await index_status._index_quality(
            _Tree(), cfg, state, git_head=head, fetch_overdue=False
        )
        return sorted(found)

    monkeypatch.setattr(settings, "code_status_building_counts_ttl_s", 60.0)
    monkeypatch.setattr(settings, "code_status_steady_counts_ttl_s", 600.0)
    assert await _candidates() == ["go", "typescript"] and len(scans) == 1
    clock.advance(59)
    assert await _candidates() == ["go", "typescript"] and len(scans) == 1
    clock.advance(1)
    assert await _candidates() == ["go", "typescript"] and len(scans) == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_computation_that_fails_past_the_ttl_fails_the_call_and_keeps_nothing(
    monkeypatch, clock: ManualClock
) -> None:
    """Past the TTL there is no answer to fall back on: a computation that fails raises
    to the call, as it does in a process that was never asked, and the next call computes."""
    index_status.reset_repo_status_cache()
    _counted_statuses(monkeypatch)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    await index_status._repo_status_cached(cfg)
    clock.advance(settings.code_status_ttl_s)

    async def _down(cfg: Any):
        raise ConnectionError("state read failed")

    monkeypatch.setattr(index_status, "_repo_status", _down)
    with pytest.raises(ConnectionError):
        await index_status._repo_status_cached(cfg)
    n = _counted_statuses(monkeypatch)
    assert (await index_status._repo_status_cached(cfg)).v == 1 and n["calls"] == 1
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_listing_past_the_ttl_reads_every_state_in_one_statement_and_computes(
    monkeypatch, clock: ManualClock
) -> None:
    """A listing inside the TTL reads no state and computes nothing. Past it every entry
    is cold again: their states are read in one statement, and each row shows a status
    computed from the state this call read."""
    from server.code.app import repos as listing
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    entries = [repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in ("a", "b")]
    pairs = [(c.org, c.namespace) for c in entries]
    read: list[list[tuple[str, str]]] = []

    class _Repo:
        async def all_state_many(self, asked: list[tuple[str, str]]) -> dict[Any, Any]:
            read.append(list(asked))
            return {p: {"git_head": {"value": f"head-{len(read)}"}} for p in asked}

    async def _status(cfg: Any, *, state: dict[str, Any]):
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, **state["git_head"])

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(listing, "CodeRepo", _Repo)
    monkeypatch.setattr(listing, "_default_branches", _no_branches)

    async def _heads() -> list[str]:
        status_of, _ = await listing._warm_statuses(entries)
        return [(await status_of(c)).value for c in entries]

    assert await _heads() == ["head-1", "head-1"] and read == [pairs]
    clock.advance(settings.code_status_ttl_s - 1)
    assert await _heads() == ["head-1", "head-1"] and read == [pairs]
    clock.advance(1)
    assert await _heads() == ["head-2", "head-2"] and read == [pairs, pairs]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_listing_whose_warm_up_finds_no_slot_is_refused_whole_after_one_ttl(
    monkeypatch, clock: ManualClock
) -> None:
    """With every status slot held, the warm-up of each row of a listing is refused one
    TTL after the listing began, and that refusal is the listing's answer (503
    OVERLOADED), raised by the warm-up itself. A row does not ask again, which would
    wait up to a TTL more for each refused row, and no status sends a read."""
    import asyncio

    from server.code.app import repos as listing
    from server.core.errors import OverloadedError
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    entries = [repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in ("a", "b", "c")]

    class _Repo:
        async def all_state_many(self, asked: list[tuple[str, str]]) -> dict[Any, Any]:
            clock.advance(5)  # the wait counts from the listing's date, before this read
            return {p: {} for p in asked}

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(listing, "CodeRepo", _Repo)
    monkeypatch.setattr(listing, "_default_branches", _no_branches)
    slots = TenantPool(lambda: 1)
    assert slots.take("held")  # no free slot
    monkeypatch.setattr(index_status, "_status_slots", slots)
    began = clock.t
    with idle_time(asyncio.get_running_loop(), clock):
        with pytest.raises(OverloadedError) as refused:
            await listing._warm_statuses(entries)
    assert clock.t - began == settings.code_status_ttl_s  # one TTL, not one for each row
    assert refused.value.extra == {"retry_after_s": 1, "reason": "status_busy"}
    assert n["calls"] == 0
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_listing_row_whose_warm_up_failed_another_way_asks_once_more(
    monkeypatch, clock: ManualClock
) -> None:
    """Only the refusal for a status slot is the listing's answer. A warm-up that failed
    any other way (a read of its status failed) leaves its row to ask once more, and the
    row shows the status that second computation built."""
    from server.code.app import repos as listing
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    asked: list[str] = []

    async def _status(cfg: Any, *, state: Any = None):
        asked.append(cfg.namespace)
        if asked.count(cfg.namespace) == 1 and cfg.namespace == "b":
            raise ConnectionError("a read failed")
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    class _Repo:
        async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[Any, Any]:
            return {p: {} for p in pairs}

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(listing, "CodeRepo", _Repo)
    monkeypatch.setattr(listing, "_default_branches", _no_branches)
    entries = [repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in ("a", "b")]
    status_of, _ = await listing._warm_statuses(entries)
    assert [(await status_of(c)).namespace for c in entries] == ["a", "b"]
    assert sorted(asked) == ["a", "b", "b"]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_status_is_dated_before_the_state_read_its_caller_hands_it(
    monkeypatch, clock: ManualClock
) -> None:
    """A caller that read the state hands it over with the clock reading it took before
    that read, and the status is dated there, since its head is as old as that read.
    After a read that took 10 s of a 30 s TTL the status is kept and published for the
    20 s left, not for 30 s from the start of its computation."""
    import asyncio

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    dates: list[float] = []

    async def _publish(cfg: Any, st: Any, began: float) -> None:
        dates.append(began)

    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    began = clock.t
    clock.advance(10)  # the caller's state read
    first = await index_status._repo_status_cached(cfg, state={}, began=began)
    await asyncio.sleep(0)  # the publish is a task of its own
    assert dates == [began]
    clock.advance(19)
    assert await index_status._repo_status_cached(cfg) is first and n["calls"] == 1
    clock.advance(1)
    assert (await index_status._repo_status_cached(cfg)).v == 2
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_caller_joins_a_computation_within_a_ttl_of_its_date_not_of_its_start(
    monkeypatch, clock: ManualClock
) -> None:
    """A running computation is shared while the status it builds is younger than a TTL,
    counted from its date. One built on a state read that took 10 s of a 30 s TTL is
    joined for the 20 s left; a caller after that starts its own, since the first one's
    head is then a TTL old, and it runs once the first one has ended."""
    import asyncio

    index_status.reset_repo_status_cache()
    done = asyncio.Event()
    n = {"calls": 0}

    async def _status(cfg: Any, *, state: Any = None):
        n["calls"] += 1
        mine = n["calls"]
        await done.wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, v=mine)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    cfg = SimpleNamespace(org="acme", namespace="code-x")

    async def _asking(**read: Any) -> asyncio.Task[Any]:
        call = asyncio.create_task(index_status._repo_status_cached(cfg, **read))
        await _settled()
        return call

    began = clock.t
    clock.advance(10)  # the first caller's state read
    first = await _asking(state={}, began=began)
    clock.advance(19)
    inside = await _asking()
    assert n["calls"] == 1
    clock.advance(1)
    late = await _asking()
    assert n["calls"] == 1  # its own computation, which waits for the first one
    done.set()
    assert [(await call).v for call in (first, inside, late)] == [1, 1, 2]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_listing_dates_its_statuses_before_its_state_read(
    monkeypatch, clock: ManualClock
) -> None:
    """The listing takes its statuses' date before the one state read they are built on:
    after a read that took 10 s of a 30 s TTL they answer for the 20 s left, and the
    listing after that reads the states again."""
    from server.code.app import repos as listing
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    _counted_statuses(monkeypatch)
    entries = [repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in ("a", "b")]
    reads: list[int] = []

    class _Repo:
        async def all_state_many(self, asked: list[tuple[str, str]]) -> dict[Any, Any]:
            reads.append(len(asked))
            clock.advance(10 if len(reads) == 1 else 0)
            return {p: {} for p in asked}

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(listing, "CodeRepo", _Repo)
    monkeypatch.setattr(listing, "_default_branches", _no_branches)
    monkeypatch.setattr(settings, "code_status_ttl_s", 30.0)
    await listing._warm_statuses(entries)
    clock.advance(19)
    await listing._warm_statuses(entries)
    assert reads == [2]
    clock.advance(1)
    await listing._warm_statuses(entries)
    assert reads == [2, 2]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_listing_whose_state_read_failed_dates_each_status_when_it_starts(
    monkeypatch, clock: ManualClock
) -> None:
    """A listing whose one state read failed hands its statuses no state, so each reads
    its own and is dated when it starts, not before the read that failed. After a read
    that failed a TTL after the listing began, a status that finds every slot held waits
    for one and is computed, the listing answers, and its statuses are kept."""
    import asyncio

    from server.code.app import repos as listing
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    release = asyncio.Event()
    asked: list[str] = []

    async def _status(cfg: Any, *, state: Any = None):
        asked.append(cfg.namespace)
        await release.wait()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    class _Repo:
        async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[Any, Any]:
            clock.advance(settings.code_status_ttl_s)
            raise ConnectionError("the state read failed")

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(listing, "CodeRepo", _Repo)
    monkeypatch.setattr(listing, "_default_branches", _no_branches)
    monkeypatch.setattr(index_status, "_status_slots", TenantPool(lambda: 1))
    entries = [repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in ("a", "b")]
    with idle_time(asyncio.get_running_loop(), clock):
        warming = asyncio.create_task(listing._warm_statuses(entries))
        await _settled()
        assert asked == ["a"] and not warming.done()
        release.set()
        status_of, _ = await warming
        assert [(await status_of(c)).namespace for c in entries] == ["a", "b"]
    assert asked == ["a", "b"]
    assert index_status._kept_status(("acme", "a")) is not None
    assert index_status._kept_status(("acme", "b")) is not None
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_a_status_a_read_left_smaller_names_it_on_every_answer_and_is_not_published(
    monkeypatch,
) -> None:
    import asyncio

    from server.observability import degradations

    index_status.reset_repo_status_cache()
    published: list[str] = []

    async def _status(cfg: Any):
        if cfg.namespace == "code-x":
            degradations.partial("code_index", "worker_ledger_unread", ConnectionError("x"))
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    async def _publish(cfg: Any, st: Any, began: float) -> None:
        published.append(cfg.namespace)

    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    noted = SimpleNamespace(org="acme", namespace="code-x")
    whole = SimpleNamespace(org="acme", namespace="code-y")
    for _ in range(2):  # computed, then served from the cache
        degradations.begin()
        await index_status._repo_status_cached(noted)
        assert degradations.current() == ["code_index: worker_ledger_unread (ConnectionError)"]
        degradations.begin()
        await index_status._repo_status_cached(whole)
        assert degradations.current() == []
    await asyncio.sleep(0)
    assert published == ["code-y"]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_statuses_that_share_a_failed_ledger_read_each_name_it_and_none_is_published(
    monkeypatch,
) -> None:
    """A cold listing computes every repository's status together, and they share the one
    worker-ledger read in flight: when it fails, each status names it, so none is kept
    as whole or published."""
    import asyncio

    from server.observability import degradations
    from server.workers import status_store

    index_status.reset_repo_status_cache()
    reads: list[int] = []
    published: list[str] = []

    async def _down(*a: Any, **k: Any) -> list[dict[str, Any]]:
        reads.append(1)
        await asyncio.sleep(0.01)
        raise ConnectionError("x")

    async def _status(cfg: Any):
        await index_status._worker_passes_from_ledger()
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace)

    async def _publish(cfg: Any, st: Any, began: float) -> None:
        published.append(cfg.namespace)

    monkeypatch.setattr(status_store, "pass_summaries", _down)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    degradations.begin()
    names = ("code-x", "code-y")
    await asyncio.gather(
        *(
            index_status._repo_status_cached(SimpleNamespace(org="acme", namespace=ns))
            for ns in names
        )
    )
    await asyncio.sleep(0)
    note = "code_index: worker_ledger_unread (ConnectionError)"
    assert len(reads) == 1 and published == []
    assert [index_status._status_cache.get(("acme", ns))[2] for ns in names] == [[note], [note]]
    assert degradations.current() == [note]
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror", ["lacks_the_watermark", "unreadable", "tip_unread"])
async def test_a_lag_the_clone_cannot_count_is_noted_only_when_git_cannot_read_it(
    tmp_path, monkeypatch, mirror: str
) -> None:
    """A watermark the clone does not hold is an unknown lag (-1), a miss: no `degraded`,
    and the status is published. A mirror git cannot read is a failed read: noted, and
    the status is not published, whether the clone's tip was published or had to be read
    from it."""
    import asyncio
    import subprocess

    from server.observability import degradations

    repo = tmp_path / "r"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    (repo / "f").write_text("x")
    git("add", "f")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
    head = git("rev-parse", "HEAD")
    git_dir = repo / ".git"
    if mirror != "lacks_the_watermark":
        git_dir = tmp_path / "not-a-repo"
        git_dir.mkdir()
    absent = "0123456789abcdef0123456789abcdef01234567"
    cfg = SimpleNamespace(org="acme", namespace="code-x", git_dir=str(git_dir), git_branch="main")
    published: list[str] = []

    async def _status(c: Any) -> Any:
        _, lags = await index_status._clone_lags(c, {}, {"git_head": -1}, lambda k: absent)
        return SimpleNamespace(org=c.org, namespace=c.namespace, lags=lags)

    async def _publish(c: Any, st: Any, began: float) -> None:
        published.append(c.namespace)

    tip = "" if mirror == "tip_unread" else head  # no clone_head row: git reads the tip
    monkeypatch.setattr(index_status, "published_clone_head", lambda state, branch: tip)
    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(index_status, "_publish_status_snapshot", _publish)
    index_status.reset_repo_status_cache()
    index_status._lag_cache.clear()
    degradations.begin()
    st = await index_status._repo_status_cached(cfg)
    await asyncio.sleep(0)
    assert st.lags == {"git_head": -1}
    if mirror != "lacks_the_watermark":
        assert [n.split(" (")[0] for n in degradations.current()] == ["git_mirror: lag_unknown"]
        assert published == []
    else:
        assert degradations.current() == [] and published == ["code-x"]
    index_status.reset_repo_status_cache()
