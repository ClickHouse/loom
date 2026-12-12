"""Each replica's copy of a bucket when a load balancer deals requests at random."""

from __future__ import annotations

import random

import pytest

from server.core.ratelimit import DEFAULT_LIMITS, Limit, Limiter, TokenBucket
from tests.unit.clock_fake import ManualClock


def test_each_replica_keeps_the_capacity_and_divides_the_rate(settings_override) -> None:
    settings_override(replica_count=50, web_workers=1, ratelimit_shared="off")
    lim = Limiter(clock=ManualClock())
    for op_class in ("memory", "memory.read"):
        base = DEFAULT_LIMITS[op_class]
        limit = lim._ns_limit_for("ns", op_class)
        assert limit.capacity == base.capacity
        assert limit.rate == base.rate / 50


def test_a_namespace_at_its_limit_is_admitted_across_randomly_dealt_replicas(
    settings_override,
) -> None:
    """One namespace sends `memory` ops at exactly its limit, each to a random one of
    50 replicas. Each copy starts at a random fill, as after a while of such traffic."""
    settings_override(replica_count=50, web_workers=1, ratelimit_shared="off")
    clock = ManualClock()
    limit = Limiter(clock=clock)._ns_limit_for("ns", "memory")
    rng = random.Random(1)
    replicas = [TokenBucket(limit, clock=clock) for _ in range(50)]
    for bucket in replicas:
        bucket.tokens = rng.uniform(0, bucket.capacity)
    sent = admitted = 0
    while clock.t < 5000:
        clock.advance(rng.expovariate(DEFAULT_LIMITS["memory"].rate))
        sent += 1
        admitted += rng.choice(replicas).try_acquire()
    assert admitted / sent >= 0.99


@pytest.mark.parametrize(("replicas", "burst"), [(5, 2), (50, 1)])
def test_a_skill_delete_divides_its_capacity_too(
    settings_override, replicas: int, burst: int
) -> None:
    """Each delete queues a rewrite of the one skills table: a replica's copy holds its
    share of the 10-delete burst, never under one."""
    settings_override(replica_count=replicas, web_workers=1, ratelimit_shared="off")
    lim = Limiter(clock=ManualClock())
    allowed = [lim.check("ns", "skill.delete", org="o").allowed for _ in range(burst + 1)]
    assert allowed == [True] * burst + [False]
    assert lim._org_limit_for("o", "skill.delete").capacity == max(1, 30 / replicas)
    lim.set_namespace_limit("ns", "skill.delete", Limit(capacity=20, rate=1))
    assert lim._ns_buckets[("o", "ns", "skill.delete")].capacity == max(1, 20 / replicas)
