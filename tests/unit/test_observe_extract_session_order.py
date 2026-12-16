"""The ready-session scan, run on clickhouse-local, interleaves the sessions with the
fewest pending observations and those waiting longest: sessions that write faster than a
pass distils never take every slot, and none of them waits forever either."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.llm import customer
from server.memory.workers import observe_extract
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _observations(session: str, n: int, first: str, last: str) -> str:
    """`n` ready observations of `session`, the first written at `first`, the rest at `last`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, memory_type, tags, created_at) SELECT 'o', 'ns', 'a', '-', "
        f"'{session}', generateUUIDv4(), concat('obs:{session}:', toString(number)), "
        f"'episodic', ['observation', 'crystallize:ready'], if(number = 0, {first}, {last}) "
        f"FROM numbers({n})"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("slots", "taken"), [(1, ["quiet"]), (2, ["quiet", "busy"])])
async def test_the_scan_takes_the_shortest_and_the_longest_waiting_sessions(
    monkeypatch, slots: int, taken: list[str]
) -> None:
    async def no_switched_off_orgs() -> set[str]:
        return set()

    monkeypatch.setattr(customer, "switched_off_orgs", no_switched_off_orgs)
    ch = LocalCH(
        ddl("memory"),
        # the largest and waiting longest: only the age rank reaches it
        _observations("busy", 50, "now() - INTERVAL 3 DAY", "now()"),
        _observations("mid", 20, "now() - INTERVAL 2 DAY", "now() - INTERVAL 2 DAY"),
        _observations("quiet", 3, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
    )
    cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=slots)
    got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
    assert [s["session_id"] for s in got] == taken


async def _no_switched_off_orgs() -> set[str]:
    return set()


@pytest.mark.asyncio
async def test_a_waiting_session_takes_no_rank_from_the_sessions_behind_it(monkeypatch) -> None:
    """Left out before the ranking, a session waiting out a failure hands its age slot to the
    next oldest session, not to the size list."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(customer, "switched_off_orgs", _no_switched_off_orgs)
    monkeypatch.setattr(observe_extract, "time", clock)
    monkeypatch.setattr(observe_extract, "_backoff", {})
    ch = LocalCH(
        ddl("memory"),
        _observations("waiting", 4, "now() - INTERVAL 4 DAY", "now() - INTERVAL 4 DAY"),
        _observations("busy", 50, "now() - INTERVAL 3 DAY", "now()"),
        _observations("s1", 2, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
        _observations("s2", 3, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
    )
    observe_extract._back_off(
        {"org": "o", "namespace": "ns", "agent": "a", "user_id": "-", "session_id": "waiting"}
    )
    cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=2)
    got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
    assert [s["session_id"] for s in got] == ["s1", "busy"]


@pytest.mark.asyncio
async def test_a_failed_session_waits_twice_as_long_each_time_until_it_is_distilled(
    monkeypatch,
) -> None:
    """Its rank does not move, so without a wait it would take its slot every pass."""
    fails = [True]

    async def observations(session: Any, cfg: Any, ch: Any) -> list[Any]:
        return [SimpleNamespace(memory_key="obs:1", actor="", version=1, sensitivity="", value="v")]

    async def distill(session: Any, observations: Any) -> Any:
        if fails[0]:
            raise RuntimeError("the model refused")
        return SimpleNamespace(written=0, observations=0, events=0, extra_failures=[])

    clock = ManualClock(t=1000.0)
    ch = LocalCH(
        ddl("memory"),
        _observations("bad", 3, "now() - INTERVAL 2 DAY", "now() - INTERVAL 2 DAY"),
        _observations("ok", 5, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
    )
    monkeypatch.setattr(customer, "switched_off_orgs", _no_switched_off_orgs)
    monkeypatch.setattr(observe_extract, "time", clock)
    monkeypatch.setattr(observe_extract, "_backoff", {})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(observe_extract, "_load_session_observations", observations)
    monkeypatch.setattr(observe_extract, "_distill_session", distill)
    cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=1)
    first = observe_extract._BACKOFF_FIRST_S

    async def taken() -> list[str]:
        got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
        return [s["session_id"] for s in got]

    assert await taken() == ["bad"]
    assert len((await observe_extract.run_pass(cfg)).failures) == 1
    assert await taken() == ["ok"]
    clock.advance(first)
    assert await taken() == ["bad"]
    await observe_extract.run_pass(cfg)  # fails again: twice the wait
    clock.advance(first)
    assert await taken() == ["ok"]
    clock.advance(first)
    assert await taken() == ["bad"]
    fails[0] = False
    await observe_extract.run_pass(cfg)
    assert observe_extract._backoff == {}
