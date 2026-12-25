"""A live source's environment tier against the deployment's (the `environment_tier`
setting; `server.core.environment_tier`): the add's admission and the hold.

An add of a source whose tier differs from the deployment's needs a namespace admin's
override reason, which binds to that pair of tiers. A source whose tier and the
deployment's differ with no override for the pair is held: the broker answers each of
its legs `unavailable` with reason `tier_mismatch` before any budget, credential or
upstream request, a search leaves it out of its source cap and row budget, the check
worker neither checks nor probes it and counts it in its held gauge alone
(`server.live.store.sources.TIER_SERVES`), its catalogue card reads `not_syncing`, a cards
run reads no value from it, and an admin's check, a rotate or an approval is refused
before it reaches the upstream. Nothing is rewritten when the deployment's tier changes:
every leg checks again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.auth import machines
from server.core import environment_tier
from server.core.ch import get_client
from server.core.environment_tier import TierCheck, TierCheckView, TierOverride
from server.core.errors import ValidationError
from server.live.api.models_sources import LiveSourceAddInput
from server.live.domain.model import Registration, SourceRow
from server.settings import settings

# schemas/migrations/429_live_source_tier.sql: no tier or override is stored until every
# live replica runs it, since an older build's rewrite of the row drops both.
LIVE_TIER_MIGRATION: Final = 429


@dataclass(frozen=True, slots=True)
class Admitted:
    """What an add stores of its tier: the tier ('' takes the deployment's), its
    override's stored form ('' none), the check the answer shows, and, for its audit row,
    the override this add granted, the stored tier it replaces and whether it changes the
    tier or its override."""

    tier: str
    tier_override: str
    check: TierCheck
    granted: TierOverride | None
    before: str
    changed: bool


def check_of(reg: Registration | SourceRow) -> TierCheck:
    """`reg`'s check against this deployment's tier, with its stored override."""
    return environment_tier.check_stored(settings.environment_tier, reg.tier, reg.tier_override)


def held(reg: Registration | SourceRow) -> bool:
    """Whether `reg` serves nothing: its tier differs with no override for the pair. A
    stored override this build cannot read is none, so a mismatch holds."""
    return environment_tier.held(check_of(reg))


def refuse_held(row: SourceRow) -> None:
    """Refuse a call that would reach the upstream of a source held for its tier (a
    rotate's checklist, an approval's golden check, an admin's check) with 422
    `tier_mismatch` naming both tiers: a re-add that sets the tier, or records an override
    reason, comes first."""
    c = check_of(row)
    if environment_tier.held(c):
        raise ValidationError(
            f"live source {row.source_name!r} has tier {c.tier!r} and this deployment's tier "
            f"is {c.deployment_tier!r}, so Loom does not contact it. A namespace admin "
            "adds it again with tier "
            f"{c.deployment_tier!r}, or with an override reason, first.",
            reason="tier_mismatch",
            tier=c.tier,
            deployment_tier=c.deployment_tier,
        )


def view(row: SourceRow, *, admin: bool) -> tuple[str | None, TierCheckView | None]:
    """A row's `tier` (None when empty) and `tier_check` (None for a row with no tier on a
    deployment with none: nothing is checked), the override's reason for a namespace
    admin only."""
    return environment_tier.listed(check_of(row), row.tier, admin=admin)


async def admit(
    input: LiveSourceAddInput, current: SourceRow | None, *, actor: str, at: datetime
) -> Admitted:
    """The tier an add of `input` stores over the live head `current` (None for a first
    add, or one after a remove, which keeps nothing). An unsent tier keeps the stored one.
    A tier that differs from the deployment's needs `tier_override_reason` (422
    `tier_mismatch` naming both tiers); a reason sent while the tiers agree stores nothing.
    A stored override stays while it still binds the pair, or while the deployment sets no
    tier and the source's is the one it was granted for. A tier or override that differs
    from the stored one waits for every process to run LIVE_TIER_MIGRATION (503
    `rollout_incomplete`)."""
    stored_tier = current.tier if current is not None else ""
    stored_json = current.tier_override if current is not None else ""
    tier = stored_tier if input.tier is None else input.tier
    stored = environment_tier.override_from_json(stored_json)
    c = environment_tier.check(settings.environment_tier, tier, stored)
    override, granted = environment_tier.kept_override(c, stored), None
    if c.state == "mismatch":
        reason = (input.tier_override_reason or "").strip()
        if not reason:
            raise environment_tier.refusal(c, what=f"live source {input.name!r}")
        override = granted = environment_tier.grant(c, reason=reason, by=actor, at=at)
        c = environment_tier.check(settings.environment_tier, tier, override)
    stored_form = environment_tier.override_json(override)
    changed = (tier, stored_form) != (stored_tier, stored_json)
    if changed:
        await machines.require_fleet(get_client(), LIVE_TIER_MIGRATION)
    return Admitted(tier, stored_form, c, granted, stored_tier, changed)


def audit(a: Admitted) -> dict[str, Any]:
    """What an add's audit row records of its tier: the stored tier before and after it
    and its check, and the override it granted, its reason as a digest
    (`environment_tier.override_audit`); {} for an add that changes neither the tier nor
    its override on a deployment with no tier."""
    if not a.changed and a.check.state == "unchecked":
        return {}
    out: dict[str, Any] = {
        "tier": {"before": a.before, "after": a.tier},
        "tier_check": a.check.state,
    }
    if a.granted is not None:
        out["tier_override"] = environment_tier.override_audit(a.granted)
    return out
