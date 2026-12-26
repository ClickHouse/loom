"""Environment tiers: a deployment's (the `environment_tier` setting) and a source's own,
a document source's or a live source's.

A source of another tier than its deployment's is added only with a namespace admin's
override reason, which binds to that pair of tiers. A source whose tier and the
deployment's differ with no override for the pair is held: it does not sync, or serve,
until the tiers match or an admin records an override. An unset deployment tier checks
nothing. Pure: no I/O.

`TierCheckView` is the one wire view of a check, and `override_audit` the one audit
block of an override: an override's reason reaches only a namespace admin's read, and
the audit log holds its digest.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from pydantic import BaseModel

from server.core.errors import ValidationError
from server.core.hashing import sha256_value

Tier = Literal["production", "staging", "development"]
TIERS: Final[tuple[Tier, ...]] = ("production", "staging", "development")
TierState = Literal["unchecked", "inherited", "match", "override", "mismatch"]
REASON_CHARS: Final = 500  # not a setting: the wire bound of an override reason


@dataclass(frozen=True, slots=True)
class TierOverride:
    """A namespace admin's recorded reason to run a source of `tier` on a deployment of
    `deployment_tier`: valid for exactly that pair."""

    reason: str
    by: str
    at: datetime
    tier: str
    deployment_tier: str


@dataclass(frozen=True, slots=True)
class TierCheck:
    state: TierState
    # The source's tier as checked: the deployment's when the source inherits it.
    tier: str
    deployment_tier: str
    # Set only in state `override`.
    override: TierOverride | None


class TierOverrideView(BaseModel):
    """An override as a read shows it."""

    tier: str
    deployment_tier: str
    by: str
    at: datetime
    # The admin's reason: shown to a namespace admin only.
    reason: str | None = None


class TierCheckView(BaseModel):
    """A source's tier check. `unchecked`: this deployment sets no tier; `inherited`: the
    source takes the deployment's tier; `match`; `override`: an admin recorded an
    override for this pair of tiers; `mismatch`: the source does not sync."""

    state: TierState
    tier: str
    deployment_tier: str
    override: TierOverrideView | None = None


def check(deployment_tier: str, tier: str, override: TierOverride | None) -> TierCheck:
    """The check of a source of `tier` ('' inherits) on a deployment of `deployment_tier`
    ('' checks nothing), with its stored override."""
    if not deployment_tier:
        return TierCheck("unchecked", tier, deployment_tier, None)
    if not tier:
        return TierCheck("inherited", deployment_tier, deployment_tier, None)
    if tier == deployment_tier:
        return TierCheck("match", tier, deployment_tier, None)
    if override is not None and (override.tier, override.deployment_tier) == (
        tier,
        deployment_tier,
    ):
        return TierCheck("override", tier, deployment_tier, override)
    return TierCheck("mismatch", tier, deployment_tier, None)


def check_stored(deployment_tier: str, tier: str, override_json: str) -> TierCheck:
    """The check of a source stored with `tier` and an override in its stored form
    (`override_json`), on a deployment of `deployment_tier`. A stored override this build
    cannot read is none, so a mismatch holds."""
    return check(deployment_tier, tier, override_from_json(override_json))


def held(c: TierCheck) -> bool:
    """Whether the source does not sync, or serve."""
    return c.state == "mismatch"


def kept_override(c: TierCheck, stored: TierOverride | None) -> TierOverride | None:
    """The stored override a write of a source's tier keeps, `c` being the new tier's check
    with it: one that still binds the pair, or, while the deployment sets no tier, one
    granted for the source's tier, which the next check of a tiered deployment reads
    again. None otherwise: a match or an inherited tier needs none."""
    if c.state == "override" or (
        c.state == "unchecked" and stored is not None and stored.tier == c.tier
    ):
        return stored
    return None


def grant(c: TierCheck, *, reason: str, by: str, at: datetime) -> TierOverride:
    """The override of a mismatched check's pair of tiers, with `reason` stripped; a
    ValueError for a check that is no mismatch or a reason empty or past REASON_CHARS."""
    text = reason.strip()
    if c.state != "mismatch":
        raise ValueError(f"no override for a check in state {c.state}")
    if not 0 < len(text) <= REASON_CHARS:
        raise ValueError(f"an override reason is 1 to {REASON_CHARS} characters")
    return TierOverride(text, by, at, c.tier, c.deployment_tier)


def refusal(c: TierCheck, *, what: str) -> ValidationError:
    """The 422 of an add whose tier differs from the deployment's with no reason. Its text
    names no wire field: each surface says how it sends the reason."""
    return ValidationError(
        f"{what} has tier {c.tier!r} and this deployment's tier is {c.deployment_tier!r}. "
        "A namespace admin can record an override reason to add it anyway, or choose tier "
        f"{c.deployment_tier!r}.",
        reason="tier_mismatch",
        tier=c.tier,
        deployment_tier=c.deployment_tier,
    )


def _iso(at: datetime) -> str:
    """ISO-8601 UTC with milliseconds and `Z`."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def override_json(o: TierOverride | None) -> str:
    """The stored form of an override; '' for none."""
    if o is None:
        return ""
    return json.dumps(
        {
            "at": _iso(o.at),
            "by": o.by,
            "deployment_tier": o.deployment_tier,
            "reason": o.reason,
            "tier": o.tier,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def override_from_json(raw: str) -> TierOverride | None:
    """The stored override, or None for none and for one this build cannot read, which
    leaves a mismatch held."""
    if not raw:
        return None
    try:
        d = json.loads(raw)
        o = TierOverride(
            reason=str(d["reason"]),
            by=str(d["by"]),
            at=datetime.fromisoformat(str(d["at"])),
            tier=str(d["tier"]),
            deployment_tier=str(d["deployment_tier"]),
        )
    except (ValueError, TypeError, KeyError):
        return None
    if o.tier not in TIERS or o.deployment_tier not in TIERS:
        return None
    return o


def view(c: TierCheck, *, admin: bool) -> TierCheckView:
    """The wire view of `c`; the override's reason only for a namespace admin."""
    o = c.override if c.state == "override" else None
    return TierCheckView(
        state=c.state,
        tier=c.tier,
        deployment_tier=c.deployment_tier,
        override=None
        if o is None
        else TierOverrideView(
            tier=o.tier,
            deployment_tier=o.deployment_tier,
            by=o.by,
            at=o.at,
            reason=o.reason if admin else None,
        ),
    )


def listed(c: TierCheck, tier: str, *, admin: bool) -> tuple[str | None, TierCheckView | None]:
    """A read's `tier` (None when empty) and `tier_check` of a source stored with `tier`
    and checked as `c`: neither for a source with no tier on a deployment with none, where
    nothing is checked; the override's reason for a namespace admin only."""
    if c.state == "unchecked" and not tier:
        return None, None
    return tier or None, view(c, admin=admin)


def override_audit(o: TierOverride) -> dict[str, Any]:
    """The audit block of a granted override: its reason as a sha256 and a length (the
    audit log's digest of a string), never its text."""
    return {
        "tier": o.tier,
        "deployment_tier": o.deployment_tier,
        "by": o.by,
        "at": _iso(o.at),
        "reason": {"sha256": sha256_value(o.reason), "chars": len(o.reason)},
    }
