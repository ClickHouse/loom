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
    before it asked. One that arrives later computes for itself, since the running one's
    reads are older than the status it may be answered; the callers after it join that
    later computation, whose answer is the one kept."""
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
    assert n["calls"] == 2
    after = await _asking()
    assert n["calls"] == 2
    gates[1].set()
    assert [(await call).v for call in (late, after)] == [2, 2]
    gates[0].set()
    assert [(await call).v for call in (first, inside)] == [1, 1]
    # the older computation ended a TTL after it began: it replaced nothing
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
            self, org: str, ns: str, key: str, value: str, detail: str = "", at: Any = None
        ) -> None:
            rows.append({"key": key, "value": value, "updated_at": at})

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
    """A computation waits for one of the status slots for `code_status_ttl_s` at most,
    counted from its start: a status that waited that long could be neither kept nor
    published, so it fails its callers (503) before any read, in words that name no
    repository. The slot serves the next computation once it is free."""
    import asyncio

    from server.core.errors import BackendUnavailableError

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    slots = asyncio.Semaphore(1)
    await slots.acquire()  # every slot is held
    monkeypatch.setattr(index_status, "_status_sem", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    with idle_time(asyncio.get_running_loop(), clock):
        call = asyncio.create_task(index_status._repo_status_cached(cfg))
        await _settled()
        clock.advance(settings.code_status_ttl_s - 1)
        await _settled()
        assert not call.done()
        clock.advance(1)
        await _settled()
        assert call.done() and isinstance(call.exception(), BackendUnavailableError)
        refusal = str(call.exception())
        assert "acme" not in refusal and "code-x" not in refusal and n["calls"] == 0
        slots.release()
        assert (await index_status._repo_status_cached(cfg)).v == 1 and n["calls"] == 1
    index_status.reset_repo_status_cache()


@pytest.mark.asyncio
async def test_one_computation_of_a_key_waits_for_a_slot_however_many_ttls_pass(
    monkeypatch, clock: ManualClock
) -> None:
    """A caller that arrives a TTL after a computation began starts another, and at that
    age the older one stops waiting for its slot: with every slot held and a call per
    TTL, one computation of the key waits, not one more per TTL."""
    import asyncio

    from server.core.errors import BackendUnavailableError

    class _Held(asyncio.Semaphore):
        """No free slot, and the count of the computations that wait for one."""

        waiting = 0

        async def acquire(self) -> bool:
            self.waiting += 1
            try:
                return await super().acquire()
            finally:
                self.waiting -= 1

    index_status.reset_repo_status_cache()
    n = _counted_statuses(monkeypatch)
    slots = _Held(0)
    monkeypatch.setattr(index_status, "_status_sem", slots)
    cfg = SimpleNamespace(org="acme", namespace="code-x")
    calls: list[asyncio.Task[Any]] = []
    with idle_time(asyncio.get_running_loop(), clock):
        for _ in range(4):
            calls.append(asyncio.create_task(index_status._repo_status_cached(cfg)))
            await _settled()
            assert slots.waiting == 1
            clock.advance(settings.code_status_ttl_s)
        await _settled()
    assert slots.waiting == 0 and n["calls"] == 0
    assert all(isinstance(call.exception(), BackendUnavailableError) for call in calls)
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
    from server.code.app import watches
    from tests.unit.code_fixtures import repo_config

    index_status.reset_repo_status_cache()
    entries = [repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in ("a", "b")]
    pairs = [(c.org, c.namespace) for c in entries]
    read: list[list[tuple[str, str]]] = []

    async def _states(_repo: Any, asked: list[tuple[str, str]], _cfgs: Any) -> dict[Any, Any]:
        read.append(list(asked))
        return {p: {"git_head": {"value": f"head-{len(read)}"}} for p in asked}

    async def _status(cfg: Any, *, state: dict[str, Any]):
        return SimpleNamespace(org=cfg.org, namespace=cfg.namespace, **state["git_head"])

    async def _no_branches(_entries: Any) -> dict[Any, str]:
        return {}

    monkeypatch.setattr(watches, "read_states", _states)
    monkeypatch.setattr(index_status, "_repo_status", _status)
    monkeypatch.setattr(listing, "CodeRepo", lambda: None)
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
