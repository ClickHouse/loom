"""A bot's own quota (server/core/bot_quota.py): a rate bucket and a rolling daily request
bucket per (org, bot), drawn with the early charge in the per-process buckets and the
host-shared table alike, by every call the bot is behind; a refusal names the bot and its
bound, and a stored value a process cannot use leaves the bot to the defaults."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from server.auth import agents
from server.core import bot_quota, ratelimit
from server.core import runtime_overrides as ro
from server.core.bot_quota import DAY_S, BotQuota
from server.core.errors import RateLimitedError
from server.core.ratelimit import CallerCharge, CheckResult, Limit, Limiter
from server.transport import gates
from tests.unit.bot_auth_shapes import ORG, auth_shapes, person
from tests.unit.clock_fake import ManualClock

OP = "memory.get"  # class memory.read: org and subject buckets far above these quotas


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(t=1_000.0)


@pytest.fixture(params=["per-process", "shared"])
def limiter(
    request: pytest.FixtureRequest,
    settings_override: Any,
    tmp_path: Path,
    clock: ManualClock,
    monkeypatch: pytest.MonkeyPatch,
) -> Limiter:
    shared = request.param == "shared"
    table = {"ratelimit_shared_path": str(tmp_path / "rl.buckets"), "ratelimit_shared_slots": 256}
    settings_override(
        ratelimit_shared="on" if shared else "off",
        ratelimit_subject_fraction=1.0,
        replica_count=1,
        web_workers=1,
        **(table if shared else {}),
    )
    lim = Limiter(clock=clock)
    assert lim.shared_active is shared
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: lim)
    monkeypatch.setattr(
        "server.identity.app.traffic_class_registry.classify_cached",
        lambda auth, org, ns, body: ("", "default"),
    )
    return lim


def _adopt(limiter: Limiter, quotas: dict[tuple[str, ...], Any]) -> None:
    limiter.adopt({ro.RATELIMIT_SUBJECT: quotas})


def _check(limiter: Limiter, bot: str, credential: str = "sa:b1") -> CheckResult:
    result = limiter.check_caller(ORG, credential, OP, bot=bot)
    assert result is not None
    return result


def _charge(auth: Any) -> CallerCharge:
    return gates.charge_call(OP, auth, {"org": ORG, "namespace": "team"})


def test_a_bot_over_its_rate_is_refused_naming_the_bot_and_its_bound(limiter: Limiter) -> None:
    # The shared table refills on the real clock: a rate it cannot refill within the test.
    rate = 0.001 if limiter.shared_active else 2
    _adopt(limiter, {(ORG, "b1"): {"rate_per_s": rate, "burst": 2}})
    own = auth_shapes("b1")["own"]
    assert [_charge(own).refused for _ in range(2)] == [False, False]
    for _ in range(4):
        charge = _charge(own)
        assert charge.refused and charge.tier == "bot_rate"
        err = charge.refusal("rate limit exceeded; retry later")
        detail = err.to_detail()
        assert (detail["reason"], detail["tier"], detail["bot"]) == ("bot_rate", "bot_rate", "b1")
        assert detail["limit"] == {"rate_per_s": float(rate), "burst": 2.0}
        assert detail["retry_after_s"] >= 1
        assert "'b1'" in err.message and f"{rate:g} calls a second" in err.message
    # Another bot of the org and a person in it draw none of b1's buckets.
    assert not _charge(auth_shapes("b2")["own"]).refused
    assert not _charge(person()).refused


def test_the_daily_requests_bound_refills_over_the_rolling_day(
    limiter: Limiter, clock: ManualClock
) -> None:
    _adopt(limiter, {(ORG, "b1"): {"daily_requests": 3}})
    own = auth_shapes("b1")["own"]
    assert [_charge(own).refused for _ in range(3)] == [False, False, False]
    refused = _charge(own)
    assert refused.tier == "bot_daily_requests"
    err = refused.refusal("rate limit exceeded; retry later")
    assert err.to_detail()["reason"] == "bot_daily_requests"
    assert err.to_detail()["limit"] == {"daily_requests": 3}
    assert "'b1'" in err.message and "3 requests" in err.message
    if not limiter.shared_active:  # the shared table keeps its own clock
        clock.advance(DAY_S / 3 + 1)
        assert not _charge(own).refused
        assert _charge(own).refused


@pytest.mark.parametrize("shape", ["own", "delegation", "acting_for"])
def test_the_daily_cap_refuses_each_token_shape_of_the_bot_alone(
    limiter: Limiter, shape: str
) -> None:
    """The bot's own token, a delegation token that reads as a person for it and a
    trusted caller acting strictly for a person on its behalf each spend the one daily
    cap: the fourth call is a 429 that says when to retry, and another bot of the org is
    admitted."""
    _adopt(limiter, {(ORG, "b1"): {"daily_requests": 3}})
    auth = auth_shapes("b1")[shape]
    assert agents.bot_of(auth) == "b1"
    assert [_charge(auth).refused for _ in range(3)] == [False, False, False]
    refused = _charge(auth)
    assert refused.tier == "bot_daily_requests"
    err = refused.refusal("rate limit exceeded; retry later")
    assert err.status_code == 429 and err.to_detail()["retry_after_s"] >= 1
    assert not _charge(auth_shapes("b2")[shape]).refused


def test_another_tiers_refusal_keeps_its_words_for_a_bot_with_a_quota(limiter: Limiter) -> None:
    _adopt(limiter, {(ORG, "b1"): {"daily_requests": 100}})
    limiter.set_org_limit(ORG, "memory.read", Limit(capacity=1, rate=1e-9))
    assert not _charge(auth_shapes("b1")["own"]).refused
    charge = _charge(auth_shapes("b1")["own"])
    assert charge.tier == "org"
    detail = charge.refusal("rate limit exceeded; retry later").to_detail()
    assert detail["message"] == "rate limit exceeded; retry later"
    assert detail["tier"] == "org" and "reason" not in detail and "bot" not in detail


@pytest.mark.parametrize(
    "key_value",
    [
        ((ORG, "b1"), {"rate_per_s": "x"}),
        ((ORG, "b1"), {"burst": 0}),
        ((ORG, "b1"), {"daily_requests": -1}),
        ((ORG, "b1"), {"burst": 5}),  # a burst sizes the rate bucket only a rate makes
        ((ORG, "b1"), {}),
        ((ORG, "b1", "extra"), {"daily_requests": 1}),
    ],
)
def test_an_unusable_stored_quota_leaves_the_defaults_and_is_logged_once(
    limiter: Limiter, caplog: pytest.LogCaptureFixture, key_value: tuple[tuple[str, ...], Any]
) -> None:
    key, value = key_value
    with caplog.at_level(logging.WARNING, logger="server.core.ratelimit"):
        for _ in range(2):
            _adopt(limiter, {key: value})
    assert limiter.bot_quota(ORG, "b1") == bot_quota.DEFAULT
    assert sum("ratelimit.subject" in r.getMessage() for r in caplog.records) == 1
    assert all(_check(limiter, "b1").allowed for _ in range(5))


def test_every_shape_of_a_bot_call_draws_the_one_bucket(limiter: Limiter) -> None:
    _adopt(limiter, {(ORG, "b1"): {"rate_per_s": 0.001, "burst": 3}})
    shapes = auth_shapes("b1")
    assert not _charge(shapes["own"]).refused
    assert not _charge(shapes["delegation"]).refused
    assert not _charge(shapes["acting_for"]).refused
    assert _charge(shapes["agent"]).tier == "bot_rate"


def test_a_call_refused_before_its_handler_gets_its_org_token_back_not_its_bot_tokens(
    limiter: Limiter,
) -> None:
    _adopt(limiter, {(ORG, "b1"): {"rate_per_s": 0.001, "burst": 3}})
    limiter.set_org_limit(ORG, "memory.read", Limit(capacity=2, rate=1e-9))
    for i in range(3):
        # A fresh credential each time, so no subject bucket runs dry first.
        charge = ratelimit.charge_caller(OP, org=ORG, credential=f"sa:b1:c{i}", bot="b1")
        assert not charge.refused
        charge.settle()
    last = ratelimit.charge_caller(OP, org=ORG, credential="sa:b1:c9", bot="b1")
    assert last.tier == "bot_rate"


def test_set_bot_quota_installs_and_removes_in_this_process(limiter: Limiter) -> None:
    quota = BotQuota(rate_per_s=1.0, burst=1.0)
    limiter.set_bot_quota(ORG, "b1", quota)
    assert limiter.bot_quota(ORG, "b1") == quota
    assert _check(limiter, "b1").allowed and not _check(limiter, "b1").allowed
    limiter.set_bot_quota(ORG, "b1", None)
    assert limiter.bot_quota(ORG, "b1") == bot_quota.DEFAULT
    assert _check(limiter, "b1").allowed


def test_a_quota_is_parsed_from_its_stored_value_alone() -> None:
    # A rate's unset burst is the bucket's size, however the quota is made, and is stored.
    assert BotQuota(rate_per_s=2.0) == BotQuota(rate_per_s=2.0, burst=2.0)
    assert BotQuota(rate_per_s=0.25).burst == 1.0 and BotQuota(daily_requests=5).burst is None
    parsed = bot_quota.parse_quota({"rate_per_s": 2, "daily_cost_usd": 20})
    assert parsed == BotQuota(rate_per_s=2.0, burst=2.0, daily_cost_usd=20.0)
    assert parsed is not None
    assert parsed.stored() == {"rate_per_s": 2.0, "burst": 2.0, "daily_cost_usd": 20.0}
    assert BotQuota(rate_per_s=0.25).stored() == {"rate_per_s": 0.25, "burst": 1.0}
    assert bot_quota.parse_quota({"daily_requests": 5}) == BotQuota(daily_requests=5)
    for bad in (
        {"rate_per_s": 0},
        {"rate_per_s": 10_001},
        {"rate_per_s": True},
        {"daily_requests": 1.5},
        {"daily_cost_usd": float("nan")},
        {"unknown": 1},
        {"daily_requests": 0},
        [1],
    ):
        assert bot_quota.parse_quota(bad) is None, bad


def test_a_cost_refusal_names_the_spend_and_the_bound() -> None:
    err = bot_quota.cost_refusal("b1", 20.5, 20.0)
    assert isinstance(err, RateLimitedError)
    detail = err.to_detail()
    assert (detail["reason"], detail["bot"], detail["limit_usd"], detail["spent_usd"]) == (
        "bot_daily_cost",
        "b1",
        20.0,
        20.5,
    )
    assert detail["retry_after_s"] == 3600 and "'b1'" in err.message
