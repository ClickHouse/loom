"""Whether an org's grants to `public` serve: the org switch an org admin sets
(`org.set_public_grants`, loom.org_public_grants), off for an org with no row.

While the switch is off the public principal's grants stay stored and open nothing: its
grant map holds none of them (`grant_cache.grant_map`), and no repository is served to it
by its audience grants (`server.code.app.repo_audience.granted_namespaces`). Every read
for the audience `public`, every caller's grants (which count the public principal's) and
the label rules read them there, so the switch decides each of them at once. Turning it
on serves the stored grants again; nothing is deleted.

Each process keeps an org's switch as a grant-cache value of its own (`PUBLIC_GRANTS`),
dropped at once in the process that changes it and within `acl_watermark_poll_seconds`
everywhere else, as a grant change is. A switch that cannot be read counts as off for the
grants a caller reads through (`serves`), and is read again by the next call: the read is
never kept. The failure is noted as a failed read of the access check running
(`request_work.note_unreadable`), as a grant that cannot be read is, so a refusal it causes
is the server's, and logged once per org until a read of it succeeds. A grant to `public`
(`require_on`) and a count of who reads a place (`enabled`) read the stored row instead,
and refuse with 503 when it cannot be read.
"""

from __future__ import annotations

import logging
from contextlib import AbstractAsyncContextManager
from typing import Any, Final

from server.core import grant_cache, request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value

log = logging.getLogger(__name__)

TABLE: Final = "loom.org_public_grants"
_ROW: Final = (
    "SELECT enabled, reason, updated_by, updated_at FROM loom.org_public_grants FINAL "
    "WHERE org = {org:String} LIMIT 1"
)
# The orgs whose last read failed and was logged: the next failure of one is not, until a
# read of it succeeds.
_unread_logged: set[str] = set()


async def row(org: str) -> dict[str, Any] | None:
    """The org's switch as stored (`enabled`, `reason`, `updated_by`, `updated_at`), None
    for an org that never set it. Read sequentially as a decision, and after this
    process's own write: a lagging replica would serve a switch turned off, or withhold
    one turned on."""
    from server.core.ch import decision_reads, get_client, own_write_reads

    with own_write_reads(), decision_reads():
        found: dict[str, Any] | None = await get_client().query_one(_ROW, params={"org": org})
    _unread_logged.discard(org)
    return found


async def _enabled(org: str) -> bool:
    found = await row(org)
    return bool(found and found["enabled"])


async def serves(org: str) -> bool:
    """Whether the public principal's grants on `org` open anything. False while the
    org's switch is off, and when it cannot be read, which is noted as a failed read of
    the check running (`request_work.note_unreadable`): a refusal it causes is the
    server's, not a verified one."""
    try:
        return await grant_cache.org_value(grant_cache.PUBLIC_GRANTS, org, _enabled)
    except Exception as e:  # noqa: BLE001 — an unread switch is off: public grants open nothing
        request_work.note_unreadable()
        if org not in _unread_logged:
            _unread_logged.add(org)
            log.warning(
                "public-grant switch of %s unread, counted as off: %s",
                log_value(org),
                type(e).__name__,
            )
        return False


async def enabled(org: str) -> bool:
    """Whether the org's switch is on, read as stored past this process's copy, so a
    switch turned on or off on another replica a moment before decides it. Raises
    `BackendUnavailableError` (503, retryable) when it cannot be read: for a caller that
    must not take an unread switch as off."""
    try:
        return await _enabled(org)
    except Exception as e:  # an unread switch decides nothing: the caller refuses
        raise BackendUnavailableError(
            "the org's public-grant switch could not be read; retry shortly",
            operation="public_grants",
            retryable=True,
        ) from e


async def require_on(org: str) -> None:
    """Refuse a grant to `public` in `org` while its switch is off: 403 `public_grants_off`,
    read as `enabled` reads it. A switch that cannot be read refuses too (503)."""
    if not await enabled(org):
        raise AuthInsufficientError(
            f"public grants are off for org {quoted_name(org)}: an org admin turns them on "
            "(org.set_public_grants)",
            reason="public_grants_off",
        )


def change(org: str) -> AbstractAsyncContextManager[None]:
    """Run a write of the org's switch, then drop it here and tell every process, even
    when the write raises: one whose reply was lost may have landed."""
    return grant_cache.announced(org, kind=grant_cache.PUBLIC_GRANTS)
