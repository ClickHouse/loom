"""A bot's own quota: an optional rate and a rolling daily request bound, drawn with the
request's early charge (`Limiter.check_caller`), and a rolling 24-hour cost bound, checked
once the op's role gate admitted the call (`server.observability.budget.admit_bot`).

A platform admin sets one with `/v1/admin/ratelimit.set` `subject`. It is stored as a runtime
override of kind `ratelimit.subject`, keyed (org, bot), and every process adopts it with the
other rate-limit overrides (`Limiter.adopt`). The bot is the principal behind the call,
whoever the call reads as (`server.auth.agents.bot_of`): its own `sa:` token, a delegation
token that reads as a person, and a trusted caller's acting-for on the bot's behalf all draw
the one quota. The org and subject tiers still apply to every call.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Final, Literal, cast

from server.core.errors import RateLimitedError

DAY_S: Final = 86_400  # not a setting: the rolling day of the daily bounds
# The tiers of a bot's own buckets, as a refusal names them in `tier` and `reason`.
type BotTier = Literal["bot_rate", "bot_daily_requests"]
BOT_TIERS: Final[tuple[BotTier, ...]] = ("bot_rate", "bot_daily_requests")
# Each field's bounds (low, high), the low end excluded for the rate: a stored value past
# one is no quota.
_BOUNDS: Final[dict[str, tuple[float, float]]] = {
    "rate_per_s": (0.0, 10_000.0),
    "burst": (1.0, 100_000.0),
    "daily_requests": (0, 10**9),
    "daily_cost_usd": (0.0, 10**6),
}
_RAISE = "or ask a platform admin to raise it (/v1/admin/ratelimit.set)"


@dataclass(frozen=True, slots=True)
class BotQuota:
    """A bot's bounds as set; a field left unset adds no bound of its own."""

    rate_per_s: float | None = None  # None: the subject tier's share (ratelimit_subject_fraction)
    burst: float | None = None  # with a rate, never None: one second's calls unless set
    daily_requests: int = 0  # 0: none
    daily_cost_usd: float = 0.0  # 0: none

    def __post_init__(self) -> None:
        # One shape for an unset burst: a rate's bucket is one second's calls, at least one.
        if self.rate_per_s is not None and self.burst is None:
            object.__setattr__(self, "burst", max(1.0, self.rate_per_s))

    @property
    def capacity(self) -> float:
        """The rate bucket's size: the burst, which `__post_init__` sets whenever a rate is.
        Read only where a rate is set."""
        return cast(float, self.burst)

    def stored(self) -> dict[str, Any]:
        """The override row's value: the fields that bound something, the burst as the rate
        bucket's size whenever a rate is set, so that a record of the change compares sizes."""
        out: dict[str, Any] = {}
        if self.rate_per_s is not None:
            out["rate_per_s"] = self.rate_per_s
            out["burst"] = self.capacity
        if self.daily_requests:
            out["daily_requests"] = self.daily_requests
        if self.daily_cost_usd:
            out["daily_cost_usd"] = self.daily_cost_usd
        return out


DEFAULT: Final = BotQuota()


def parse_quota(value: object) -> BotQuota | None:
    """A stored `ratelimit.subject` value, or None when it is not one: a dict whose keys are
    a subset of the four fields, each a finite number in its bounds (rate 0 < r <= 10,000,
    burst 1 to 100,000 and only with a rate, daily requests a whole number 0 to 10**9, daily
    cost 0 to 10**6 USD), that bounds something. A rate's unset burst reads as its size."""
    if not isinstance(value, dict) or not value or not value.keys() <= _BOUNDS.keys():
        return None
    fields: dict[str, Any] = {}
    for name, v in value.items():
        if v is None:
            continue
        integral = name == "daily_requests"
        if isinstance(v, bool) or not isinstance(v, int if integral else (int, float)):
            return None
        low, high = _BOUNDS[name]
        if not math.isfinite(v) or not low <= v <= high or (name == "rate_per_s" and v <= low):
            return None
        fields[name] = v if integral else float(v)
    quota = BotQuota(**fields)
    if quota.rate_per_s is None and quota.burst is not None:
        return None  # a burst sizes the rate bucket, which only a rate makes
    return None if quota == DEFAULT else quota


def quota_for(org: str, bot: str) -> BotQuota:
    """The bot's quota as this process adopted it (`Limiter.adopt`); DEFAULT for none and for
    a stored value `parse_quota` refused, which leaves the org and subject tiers, never no
    limit."""
    from server.core.ratelimit import get_limiter

    return get_limiter().bot_quota(org, bot)


def bot_refusal(tier: str, bot: str, quota: BotQuota, wait: int) -> RateLimitedError | None:
    """429 RATE_LIMITED for a refusal by a bot's own bucket, None for any other tier (or a
    quota that no longer sets the bound): reason `bot_rate` or `bot_daily_requests`, with the
    bot, its bound (`limit`, the quota's fields that make it) and `retry_after_s` in the
    detail."""
    limit: dict[str, float]
    if tier == "bot_rate" and quota.rate_per_s is not None:
        limit = {"rate_per_s": quota.rate_per_s, "burst": quota.capacity}
        text = (
            f"bot {bot!r} is over its rate quota of {quota.rate_per_s:g} calls a second "
            f"(burst {quota.capacity:g}); retry after {wait} s, {_RAISE}"
        )
    elif tier == "bot_daily_requests" and quota.daily_requests > 0:
        limit = {"daily_requests": quota.daily_requests}
        text = (
            f"bot {bot!r} used its daily request quota of {quota.daily_requests:,} requests a "
            f"rolling 24 hours; retry after {wait} s, {_RAISE}"
        )
    else:
        return None
    return RateLimitedError(text, retry_after_s=wait, tier=tier, reason=tier, bot=bot, limit=limit)


def cost_refusal(bot: str, spent: float, limit: float) -> RateLimitedError:
    """429 RATE_LIMITED, reason `bot_daily_cost`: the bot spent its daily cost bound. The
    oldest hour of the window leaves it within the hour."""
    return RateLimitedError(
        f"bot {bot!r} spent {spent:.2f} USD of its {limit:.2f} USD daily cost quota in the "
        f"last 24 hours; retry after the oldest hour leaves the window, {_RAISE}",
        retry_after_s=3600,
        reason="bot_daily_cost",
        bot=bot,
        limit_usd=limit,
        spent_usd=round(spent, 6),
    )
