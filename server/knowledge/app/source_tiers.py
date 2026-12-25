"""A document source's environment tier against the deployment's (the `environment_tier`
setting; `server.core.environment_tier`): the add's admission, the update of a source's
tier, and the holds that stop a mismatched source's sync turns, media jobs, worker claims
and uploads.

An add of a source whose tier differs from the deployment's needs a namespace admin's
override reason, which binds to that pair of tiers. An update stores the tier it is sent,
a mismatch included: the source is then held (`blocked`, `tier_mismatch`) until its tier
matches, an admin records an override for the pair, or the deployment's tier changes.
Nothing is rewritten when the deployment's tier changes: every turn and claim checks
again.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

from server.auth import machines
from server.core import ch, environment_tier, request_work
from server.core.datetimes import utc_now
from server.core.environment_tier import TierCheck, TierCheckView
from server.core.errors import AuthInsufficientError, ClaimLostError, OverloadedError
from server.knowledge.api.models_sources import (
    KnowledgeSourceSync,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
)
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_controls import TIER_MISMATCH
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.memory.app.provenance import writer_actor
from server.settings import settings

# The fields of an update that changes a source's tier, sent with no other change.
TIER_FIELDS = frozenset({"tier", "tier_override_reason"})


@dataclass(frozen=True, slots=True)
class Admitted:
    """What an add stores of the tier it was sent: the tier ('' inherits), its override's
    stored form ('' none), and the check the answer shows."""

    tier: str
    override_json: str
    check: TierCheck


def check_of(src: KnowledgeSource) -> TierCheck:
    """`src`'s check against this deployment's tier, with its stored override."""
    return environment_tier.check(
        settings.environment_tier,
        src.tier,
        environment_tier.override_from_json(src.tier_override),
    )


def held(src: KnowledgeSource) -> bool:
    """Whether `src` does not sync: its tier differs with no override for the pair."""
    return environment_tier.held(check_of(src))


def hold(src: KnowledgeSource) -> None:
    """Raise the sync gate's Blocked for a held source, before its turn reads anything."""
    if held(src):
        from server.knowledge.app import source_gate  # it imports the sync's turn types

        raise source_gate.Blocked((TIER_MISMATCH,), (TIER_MISMATCH,))


def claim_lost() -> ClaimLostError:
    """The 409 of a worker's turn on a source that became held since its claim."""
    return ClaimLostError(
        "sync stopped: the source's tier does not match this deployment's; a namespace "
        "admin resolves it in the source's settings",
        reason=TIER_MISMATCH,
    )


async def _require_tier_fleet() -> None:
    """A tier is stored once every live replica runs TIER_MIGRATION: an older build's
    rewrite of the row would drop it, and a held source would sync."""
    if not await machines.fleet_at(ch.get_client(), domain.TIER_MIGRATION):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )


async def _is_admin(org: str, namespace: str) -> bool:
    from server.knowledge.app import source_controls  # it imports the sources module

    return await source_controls.is_admin(org, namespace)


def _granted(c: TierCheck, reason: str, *, stored: bool = True) -> environment_tier.TierOverride:
    """The caller's override of a mismatched check, noted for the call's audit row when
    it is `stored`."""
    o = environment_tier.grant(c, reason=reason, by=writer_actor(), at=utc_now())
    if stored:
        request_work.note_audit(tier_override=environment_tier.override_audit(o))
    return o


async def admit(
    org: str, namespace: str, tier: str | None, reason: str | None, *, what: str, dry_run: bool
) -> Admitted:
    """The tier an add stores. A tier that differs from the deployment's needs `reason`
    (422 `tier_mismatch` without), from a namespace admin (403 `admin_required`); a reason
    sent while the tiers agree stores nothing. A tier or an override is stored once the
    fleet runs TIER_MIGRATION (503 `rollout_incomplete`), which a dry run does not wait
    for: it stores nothing."""
    tier, text = tier or "", (reason or "").strip()
    c = environment_tier.check(settings.environment_tier, tier, None)
    if c.state == "mismatch":
        if not text:
            raise environment_tier.refusal(c, what=what)
        if not await _is_admin(org, namespace):
            raise AuthInsufficientError(
                "tier_override_reason: a namespace administrator records a tier override",
                reason="admin_required",
            )
        o = _granted(c, text, stored=not dry_run)
        c = environment_tier.check(settings.environment_tier, tier, o)
    if tier and not dry_run:
        await _require_tier_fleet()
    return Admitted(tier, environment_tier.override_json(c.override), c)


async def update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """Store the tier an update sends ('' inherits; None keeps the stored one), sent with
    no other change (422 `tier_alone`), for a namespace administrator, once the fleet
    runs TIER_MIGRATION. A mismatch sent with a reason records the admin's override for
    the pair; one without is stored as sent, and the source is held until resolved. A
    stored override that still binds the pair stays, as does one for the same source tier
    while the deployment sets none; any other goes."""
    from server.knowledge.app import sources  # it imports this module

    domain.changed_alone(input, TIER_FIELDS, reason="tier_alone")
    await sources.require_source_admin(src.org, src.namespace)
    await _require_tier_fleet()
    text = (input.tier_override_reason or "").strip()
    async with sources.sources_lease(src.org, src.namespace):
        fresh = await sources.fresh_under_lease(src, "knowledge.source.update")
        before = fresh.tier
        tier = before if input.tier is None else input.tier
        stored = environment_tier.override_from_json(fresh.tier_override)
        c = environment_tier.check(settings.environment_tier, tier, stored)
        # A match or an inherited tier keeps no override; on a deployment that checks
        # nothing, a stored one for the same source tier waits for the next check.
        o = None
        if c.state == "mismatch" and text:
            o = _granted(c, text)
        elif c.state == "override" or (
            c.state == "unchecked" and stored is not None and stored.tier == tier
        ):
            o = stored
        c = environment_tier.check(settings.environment_tier, tier, o)
        request_work.note_audit(tier_before=before, tier_after=tier)
        row = dataclasses.replace(fresh, tier=tier, tier_override=environment_tier.override_json(o))
        if (row.tier, row.tier_override) != (fresh.tier, fresh.tier_override):
            await _write(row)
    return KnowledgeSourceUpdateOutput(
        name=fresh.name,
        tier_check=environment_tier.view(c, admin=True),
        **await sources.card_update_registration(fresh),
    )


async def _write(row: KnowledgeSource) -> None:
    """`row` through the writer its kind of row takes."""
    if domain.is_assigned(row):
        await store.insert_assigned_source(row)
    elif domain.is_worker_source(row):
        await store.insert_worker_registration(row)
    else:
        await store.insert_source(row)


def tier_view(
    src: KnowledgeSource, c: TierCheck, sync: KnowledgeSourceSync | None, *, admin: bool
) -> tuple[str | None, TierCheckView | None]:
    """A list entry's or an inspect answer's `tier` (None when empty) and `tier_check`
    (None for a source with no tier on a deployment with none: nothing is checked) from
    `src`'s check `c` (`check_of`), the override's reason for a namespace admin only. A
    held source's `sync` reads `blocked` with `tier_mismatch`, whatever its stored state
    says: a worker source's state is written by no turn of this server."""
    if c.state == "unchecked" and not src.tier:
        return None, None
    if environment_tier.held(c) and sync is not None:
        sync.status, sync.reason = "blocked", TIER_MISMATCH
    return src.tier or None, environment_tier.view(c, admin=admin)
