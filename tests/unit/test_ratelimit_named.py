"""`Limiter.check_named`: a handler's own limit on one caller, in a bucket the handler
names. It holds across a host's workers in the shared table, divides its burst as well as
its rate among the copies of the bucket, never under one token, follows a live setting,
and raises when the limiter cannot be read, so the handler refuses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.ratelimit import Limit, Limiter

PER_MINUTE = Limit(capacity=60, rate=1)


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture(params=["off", "on"])
def limiter(request: pytest.FixtureRequest, settings_override: Any, tmp_path: Path) -> Limiter:
    """A limiter on per-process buckets, and one on a fresh shared table."""
    settings_override(
        ratelimit_shared=request.param,
        ratelimit_shared_path=str(tmp_path / "rl.buckets"),
        ratelimit_shared_slots=256,
        web_workers=1,
        replica_count=1,
    )
    return Limiter(clock=FakeClock())


def test_it_admits_the_limit_and_refuses_the_next_within_a_minute(limiter: Limiter) -> None:
    for _ in range(60):
        assert limiter.check_named("acme", "members-in:sa:bot", PER_MINUTE).allowed
    refused = limiter.check_named("acme", "members-in:sa:bot", PER_MINUTE)
    assert not refused.allowed and refused.tier == "subject"
    assert refused.retry_after_s > 0


@pytest.mark.parametrize(
    ("shared", "replicas", "workers", "copies"),
    [("off", 4, 1, 4), ("off", 2, 3, 6), ("on", 4, 2, 4)],
)
def test_each_copy_of_the_bucket_holds_its_share_of_the_burst(
    settings_override: Any, tmp_path: Path, shared: str, replicas: int, workers: int, copies: int
) -> None:
    """A copy a process, or a replica's in the shared table: a caller whose checks reach
    every copy gets the limit in all, never the whole limit from each."""
    settings_override(
        ratelimit_shared=shared,
        ratelimit_shared_path=str(tmp_path / "rl.buckets"),
        ratelimit_shared_slots=256,
        web_workers=workers,
        replica_count=replicas,
    )
    limiter = Limiter(clock=FakeClock())
    share = 60 // copies
    allowed = [limiter.check_named("acme", "k", PER_MINUTE).allowed for _ in range(share + 1)]
    assert allowed == [True] * share + [False]


@pytest.mark.parametrize("shared", ["off", "on"])
def test_a_limit_below_the_copies_leaves_each_copy_one_token(
    settings_override: Any, tmp_path: Path, shared: str
) -> None:
    settings_override(
        ratelimit_shared=shared,
        ratelimit_shared_path=str(tmp_path / "rl.buckets"),
        ratelimit_shared_slots=256,
        web_workers=1,
        replica_count=4,
    )
    limiter = Limiter(clock=FakeClock())
    two = Limit(capacity=2, rate=0)
    assert [limiter.check_named("acme", "k", two).allowed for _ in range(2)] == [True, False]


def test_two_callers_and_two_orgs_have_separate_buckets(limiter: Limiter) -> None:
    one = Limit(capacity=1, rate=0)
    assert limiter.check_named("acme", "members-in:sa:a", one).allowed
    assert not limiter.check_named("acme", "members-in:sa:a", one).allowed
    assert limiter.check_named("acme", "members-in:sa:b", one).allowed
    assert limiter.check_named("other", "members-in:sa:a", one).allowed


def test_a_process_bucket_follows_a_changed_limit_keeping_its_fill(
    settings_override: Any,
) -> None:
    settings_override(ratelimit_shared="off", web_workers=1, replica_count=1)
    limiter = Limiter(clock=FakeClock())
    for _ in range(3):
        assert limiter.check_named("acme", "k", Limit(capacity=3, rate=0)).allowed
    # Raised, the bucket holds what it had: nothing more until it refills.
    assert not limiter.check_named("acme", "k", Limit(capacity=10, rate=0)).allowed
    # Lowered, a fuller bucket is cut to the new size.
    assert limiter.check_named("acme", "j", Limit(capacity=10, rate=0)).allowed
    assert limiter.check_named("acme", "j", Limit(capacity=1, rate=0)).allowed
    assert not limiter.check_named("acme", "j", Limit(capacity=1, rate=0)).allowed


def test_reset_clears_the_named_buckets(limiter: Limiter) -> None:
    one = Limit(capacity=1, rate=0)
    assert limiter.check_named("acme", "k", one).allowed
    limiter.reset()
    assert limiter.check_named("acme", "k", one).allowed


def test_a_store_that_fails_raises(limiter: Limiter, monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken:
        def check(self, entries: Any) -> Any:
            raise OSError("the shared table cannot be read")

    monkeypatch.setattr(limiter, "_store", lambda: Broken())
    with pytest.raises(OSError):
        limiter.check_named("acme", "k", PER_MINUTE)
