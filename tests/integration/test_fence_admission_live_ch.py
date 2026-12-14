"""Memory deletions and publishers on the live refusal fences (server/core/leases.py
`take_ordered`, server/core/lease_writes.py `fenced_many`).

A deletion takes its scopes' gates, then every stripe in one sorted order, holding what
it has while it waits; a publisher takes the stripes its rows hash to. These cases run
against a ClickHouse with Keeper: deletions under publisher load, the two builds of
a rolling upgrade against each other, and a deletion that meets a stripe left to expire.
Each case uses an organization of its own and deletes its lease names at the end.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio

from server.core import lease_writes, leases
from server.core.ch import CHClient, write_limit_s
from server.memory.store import refusals, write_fence
from server.memory.store.rows import identity_key

pytestmark = pytest.mark.usefixtures("ch_target_required")

_NAMESPACES = [f"ns{n}" for n in range(8)]
_DELETE = f"ALTER TABLE {leases.LOCK_TABLE} DELETE WHERE name IN {{names:Array(String)}}"
_HELD = f"SELECT name FROM {leases.LOCK_TABLE} WHERE name IN {{names:Array(String)}}"

Interval = tuple[float, float]


@pytest_asyncio.fixture
async def ch() -> AsyncIterator[CHClient]:
    client = CHClient()
    await client.connect()
    try:
        yield client
    finally:
        await client.disconnect()


def _org() -> str:
    return f"fence-live-{uuid.uuid4().hex[:10]}"


def _rows(org: str, ns: str, prefix: str, n: int) -> list[dict[str, Any]]:
    return [
        {
            "org": org,
            "namespace": ns,
            "agent": "fence-agent",
            "user_id": "-",
            "session_id": "-",
            "memory_key": f"{prefix}-{r}",
            "value": f"value {prefix}-{r}",
        }
        for r in range(n)
    ]


def _scope_names(org: str) -> list[str]:
    """Every gate and stripe of the organization's scopes these cases write in."""
    scopes = [refusals._scope("org", org, ""), refusals._scope("user_id", org, "-")]
    scopes += [refusals._scope("namespace", org, ns) for ns in _NAMESPACES]
    return [name for s in scopes for name in (refusals._gate(s), *refusals._stripes(s))]


async def _held_names(ch: CHClient, names: list[str]) -> list[str]:
    return [str(r["name"]) for r in await ch.query_all(_HELD, {"names": names})]


async def _delete(ch: CHClient, names: list[str]) -> None:
    await ch.execute(_DELETE, params={"names": names})


async def _hold(fence: AbstractAsyncContextManager[Any], hold_s: float) -> Interval:
    """When the block under `fence` ran: from its admission to its end."""
    async with fence:
        admitted = time.monotonic()
        await asyncio.sleep(hold_s)
        return admitted, time.monotonic()


def _drain(ch: CHClient, org: str, ns: str, wait_s: float) -> AbstractAsyncContextManager[Any]:
    """A namespace erasure's drain, as `erasure.store.refusals._drain` takes it."""
    fence = refusals.erasure_fence(org, "namespace", ns)
    return lease_writes.fenced_many(list(fence.names), gates=fence.gates, ch=ch, wait_s=wait_s)


def _forget(ch: CHClient, rows: list[dict[str, Any]]) -> AbstractAsyncContextManager[Any]:
    """A forget's fence, as `write_fence.checked_write` takes it."""
    fence = refusals.forget_fence(rows)
    keys = {write_fence.lease_name(identity_key(row)) for row in rows}
    return lease_writes.fenced_many(
        sorted({*keys, *fence.names}),
        gates=fence.gates,
        slots=fence.slots,
        ch=ch,
        wait_s=write_limit_s(),
    )


def _overlap(a: Interval, b: Interval) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _previous_fence_names(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """A publisher of the previous build: the stripe each row's identity hashes to, in
    each of its scopes (refusals.fence_names as that build has it)."""
    names: set[str] = set()
    for row in rows:
        org, ns, uid = str(row["org"]), str(row["namespace"]), str(row.get("user_id") or "-")
        encoded = json.dumps(
            [org, ns, row.get("agent"), uid, row.get("session_id"), row.get("memory_key")],
            separators=(",", ":"),
            default=str,
        )
        stripe = int.from_bytes(hashlib.sha256(encoded.encode()).digest()[:4]) % 32
        for kind, value in (("org", ""), ("namespace", ns), ("user_id", uid)):
            names.add(refusals._name(refusals._scope(kind, org, value), stripe))
    return sorted(names)


@pytest.mark.asyncio
async def test_deletions_under_publisher_load_hold_their_scopes_alone(ch: CHClient) -> None:
    """12 publishers of 36 rows each at user '-' over 8 namespaces; at 0.5 s a drain of
    ns0 and a forget in ns1. Each deletion finishes within 2 s, and no publication of its
    namespace runs while it holds its fences."""
    org = _org()
    published: list[tuple[str, Interval]] = []

    async def publisher(task: int) -> None:
        await asyncio.sleep(task * 0.02)
        for call in range(5):
            ns = _NAMESPACES[(task + call) % len(_NAMESPACES)]
            rows = _rows(org, ns, f"t{task}c{call}", 36)
            published.append((ns, await _hold(refusals.publication(ch, rows), 0.2)))

    async def timed(fence: AbstractAsyncContextManager[Any]) -> tuple[float, Interval]:
        await asyncio.sleep(0.5)
        started = time.monotonic()
        return started, await _hold(fence, 0.05)

    forget_rows = _rows(org, "ns1", "forget", 1)
    try:
        *_, drained, forgot = await asyncio.gather(
            *(publisher(task) for task in range(12)),
            timed(_drain(ch, org, "ns0", write_limit_s())),
            timed(_forget(ch, forget_rows)),
        )
        for (started, held), ns in ((drained, "ns0"), (forgot, "ns1")):
            assert held[1] - started < 2.0, f"the {ns} deletion took {held[1] - started:.2f} s"
            assert not [p for n, p in published if n == ns and _overlap(p, held)]
        assert len(published) == 60
        assert await _held_names(ch, _scope_names(org)) == []
    finally:
        await _delete(ch, _scope_names(org))


@pytest.mark.asyncio
async def test_each_build_s_deletion_excludes_the_other_build_s_publication(
    ch: CHClient,
) -> None:
    """A rolling upgrade's mixed pairs: a publication of the previous build, which takes
    its hashed stripes, holds a drain of this build back, and a drain of the previous
    build, which takes all 32 stripes at once and no gate, holds a publication of this
    build back."""
    org = _org()
    rows = _rows(org, "ns0", "mixed", 3)
    previous_drain = refusals.erasure_fence(org, "namespace", "ns0").names
    try:
        older = lease_writes.fenced_many(_previous_fence_names(rows), ch=ch, wait_s=write_limit_s())
        first = asyncio.create_task(_hold(older, 0.5))
        await asyncio.sleep(0.1)
        drained = await _hold(_drain(ch, org, "ns0", write_limit_s()), 0.05)
        assert drained[0] >= (await first)[1]

        older = lease_writes.fenced_many(list(previous_drain), ch=ch, wait_s=write_limit_s())
        first = asyncio.create_task(_hold(older, 0.5))
        await asyncio.sleep(0.1)
        published = await _hold(refusals.publication(ch, rows), 0.05)
        assert published[0] >= (await first)[1]
        assert await _held_names(ch, _scope_names(org)) == []
    finally:
        await _delete(ch, _scope_names(org))


@pytest.fixture
def short_leases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leases of 5 s, so a name idle past 2.5 s (0.4 * 5 + 0.5) reads as left to expire
    and one past 5 s as stale; `fenced_many` reads its TTL at each call."""
    monkeypatch.setattr(leases, "_EXPIRING_MARGIN_S", 0.5)
    monkeypatch.setattr(lease_writes, "lease_ttl_s", lambda *_: 5.0)


async def _sleep_until(at: float) -> None:
    await asyncio.sleep(max(0.0, at - time.monotonic()))


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_leases")
async def test_names_read_live_then_left_to_expire_then_stale(ch: CHClient) -> None:
    """The states as ClickHouse stores them, for names of the single-key insert and of a
    wave insert alike: judged on when each was renewed."""
    prefix = f"fence_live_test/{uuid.uuid4().hex[:12]}"
    names = [f"{prefix}/{i}" for i in range(21)]
    started = time.monotonic()
    try:
        for name in names[:20]:
            assert await leases.take(name, ttl_s=5, ch=ch) is not None
        assert await leases._insert_wave(names[20:], 5, ch, leases.default_holder())
        last = time.monotonic()  # every name was renewed by now, the first at `started`
        assert last - started < 1.0
        await _sleep_until(started + 1.0)
        assert {n: s.live for n, s in (await leases._held(ch, names)).items()} == dict.fromkeys(
            names, True
        )
        await _sleep_until(last + 2.6)
        held = await leases._held(ch, names)
        assert sorted(held) == sorted(names)
        assert all(s.expiring and not s.stale and 0.5 < s.left_s < 2.5 for s in held.values())
        await _sleep_until(started + 6.0)
        held = await leases._held(ch, names)
        assert sorted(held) == sorted(names)
        assert all(s.stale and not s.expiring for s in held.values())
    finally:
        await _delete(ch, names)


async def _left_to_expire(ch: CHClient, org: str, prefix: str) -> float:
    """A publication in ns0 whose send turned uncertain: its stripes stay held, unrenewed,
    until they expire. Returns when it left them."""
    with pytest.raises(RuntimeError):
        async with refusals.publication(ch, _rows(org, "ns0", prefix, 1)):
            raise RuntimeError("the send's answer was lost")
    return time.monotonic()


@pytest.mark.asyncio
@pytest.mark.usefixtures("short_leases")
async def test_a_drain_waits_out_a_stripe_left_to_expire_or_answers_when_it_frees(
    ch: CHClient, caplog: pytest.LogCaptureFixture
) -> None:
    """At 3 s a drain meets the publication's stripe left to expire: with a 1 s wait it
    answers `left_to_expire` at once, and with the write limit it releases everything,
    sleeps until the stripe expires and takes it over. One started after the stripe
    expired takes it over in its first pass."""
    org = _org()
    caplog.set_level(logging.WARNING, logger=lease_writes.__name__)
    try:
        left_at = await _left_to_expire(ch, org, "first")
        await _sleep_until(left_at + 3.0)
        started = time.monotonic()
        with pytest.raises(lease_writes.FenceUnavailableError) as refused:
            await _hold(_drain(ch, org, "ns0", 1.0), 0.0)
        assert time.monotonic() - started < 1.0
        assert refused.value.kind == "left_to_expire"
        assert refused.value.to_detail()["retry_after_s"] in (1, 2, 3)

        caplog.clear()
        admitted, _ = await _hold(_drain(ch, org, "ns0", write_limit_s()), 0.05)
        assert admitted >= left_at + 4.5  # after the stripe expired, give or take a clock
        assert "deletion waited again: passes=2" in caplog.text
        assert "restarts=left_to_expire:" in caplog.text

        left_at = await _left_to_expire(ch, org, "second")
        await _sleep_until(left_at + 6.0)
        caplog.clear()
        started = time.monotonic()
        await _hold(_drain(ch, org, "ns0", write_limit_s()), 0.0)
        assert time.monotonic() - started < 1.0
        assert "deletion waited again" not in caplog.text
    finally:
        await _delete(ch, _scope_names(org))
