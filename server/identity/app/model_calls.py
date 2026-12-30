"""org.set_model_calls / org.model_calls handlers."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from server.core.errors import AuthInsufficientError
from server.core.listed_names import quoted_name
from server.identity.api.models_model_calls import (
    ModelCallsLockInput,
    OrgModelCallsInput,
    OrgModelCallsOutput,
    OrgSetModelCallsInput,
)
from server.identity.app.org_admin import caller, one_org
from server.identity.store import model_calls as repo


async def handle_org_set_model_calls(input: OrgSetModelCallsInput) -> OrgModelCallsOutput:
    """An org admin switches the org's model calls off or on; while a platform admin's lock
    holds, off but not back on. With auth off there is no caller: "admin", and nothing to
    lock against. Every process sees a change within
    `LOOM_MODEL_CALLS_POLICY_REFRESH_SECONDS`."""
    from server.auth.context import current_auth

    one_org(input.org)
    unlocked = current_auth() is None
    return await _set(
        input.org, input.enabled, input.reason, caller(input.org), None, platform=unlocked
    )


async def set_locked(input: ModelCallsLockInput, by: str) -> OrgModelCallsOutput:
    """`/v1/admin/model_calls.set`, for the platform admin `by` its route admitted: it may
    also switch a locked org back on, and its change keeps the lock unless it sends
    `locked`."""
    one_org(input.org)
    return await _set(input.org, input.enabled, input.reason, by, input.locked, platform=True)


async def _set(
    org: str, enabled: bool, reason: str, by: str, locked: bool | None, platform: bool
) -> OrgModelCallsOutput:
    from server.auth.grant_claims import model_calls_change
    from server.llm import customer

    async with model_calls_change(org):
        current = await repo.get(org) or {"locked": 0, "locked_by": ""}
        held = bool(current["locked"])
        # The lock keeps an org's own admins from switching back on, never from
        # switching off.
        if held and enabled and not platform:
            raise AuthInsufficientError(
                f"model calls of {quoted_name(org)} are locked off by {current['locked_by']!r}: "
                "only a platform admin switches them back on"
            )
        lock = held if locked is None else locked
        locked_by = str(current["locked_by"]) if locked is None else by
        now = datetime.now(UTC).replace(tzinfo=None)
        if not enabled and "enabled" in current and not current["enabled"]:
            # Still off: the time it was switched off stays, since queued work
            # waits from it (`extraction_queue.drop_waiting`).
            now = current["updated_at"]
        row: dict[str, Any] = {
            "org": org,
            "enabled": int(enabled),
            "reason": reason,
            "updated_by": by,
            "updated_at": now,
            "locked": int(lock),
            "locked_by": locked_by if lock else "",
            "version": time.time_ns(),
        }
        await repo.insert_row(row)
    customer.note_switch_change()
    return _output(org, row)


async def handle_org_model_calls(input: OrgModelCallsInput) -> OrgModelCallsOutput:
    """The org's current setting; enabled and unlocked when it was never set."""
    from server.core.ch import own_write_reads

    one_org(input.org)
    with own_write_reads():  # an admin reads right after setting it, on any replica
        row = await repo.get(input.org)
    if row is None:
        return OrgModelCallsOutput(org=input.org, enabled=True)
    return _output(input.org, row)


def _output(org: str, row: dict[str, Any]) -> OrgModelCallsOutput:
    return OrgModelCallsOutput(
        org=org,
        enabled=bool(row["enabled"]),
        reason=str(row["reason"] or ""),
        updated_by=str(row["updated_by"] or ""),
        updated_at=row["updated_at"],
        locked=bool(row["locked"]),
        locked_by=str(row["locked_by"] or ""),
    )
