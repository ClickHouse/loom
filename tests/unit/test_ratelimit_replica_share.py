"""Each replica's copy of a bucket under a load balancer that deals requests at random.

Every replica holds its own copy of a namespace's bucket. The copy refills at the
configured rate divided by the replica count and keeps the configured capacity: a
divided capacity leaves each copy a few tokens at fifty replicas, and the random gaps
between one replica's requests then refuse a namespace that stays inside its limit.
"""

from __future__ import annotations

import random

from server.core.ratelimit import DEFAULT_LIMITS, Limiter, TokenBucket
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
