"""org.set_public_grants / org.public_grants handlers."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from server.core import public_grants
from server.core.errors import AuthInsufficientError
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.identity.api.models_public_grants import (
    OrgPublicGrantsInput,
    OrgPublicGrantsOutput,
    OrgSetPublicGrantsInput,
)
from server.identity.app.org_admin import caller, one_org
from server.identity.store import org_public_grants as repo

log = logging.getLogger(__name__)


async def handle_org_set_public_grants(input: OrgSetPublicGrantsInput) -> OrgPublicGrantsOutput:
    """Turn the org's public grants on or off. Turning them on serves every public grant
    the org holds, so it takes the authority a public grant does: an org admin signed in
    themselves, or a platform admin (`authz.org_wide_admin`). Any org admin turns them
    off. Every process applies a change within `LOOM_ACL_WATERMARK_POLL_SECONDS`; the
    grants stay stored either way."""
    from server.auth import authz
    from server.auth.context import current_auth

    one_org(input.org)
    auth = current_auth()
    if input.enabled and auth is not None and not authz.org_wide_admin(auth, input.org):
        raise AuthInsufficientError(
            f"turning public grants on for org {quoted_name(input.org)} needs an org admin "
            "signed in themselves, or a platform admin"
        )
    by, _ = caller(input.org)
    row: dict[str, Any] = {
        "org": input.org,
        "enabled": int(input.enabled),
        "reason": input.reason,
        "updated_by": by,
        "updated_at": datetime.now(UTC).replace(tzinfo=None),
        "version": time.time_ns(),
    }
    async with public_grants.change(input.org):
        await repo.insert_row(row)
    return await _output(input.org, row)


async def handle_org_public_grants(input: OrgPublicGrantsInput) -> OrgPublicGrantsOutput:
    """The org's current setting, off when it was never set, with the collections and
    repositories its public grants open while it is on."""
    from server.core.ch import own_write_reads

    one_org(input.org)
    with own_write_reads():  # an admin reads right after setting it, on any replica
        row = await repo.get(input.org)
    return await _output(input.org, row)


async def _output(org: str, row: dict[str, Any] | None) -> OrgPublicGrantsOutput:
    collections, repositories = await _held(org)
    if row is None:
        return OrgPublicGrantsOutput(
            org=org, enabled=False, collections=collections, repositories=repositories
        )
    return OrgPublicGrantsOutput(
        org=org,
        enabled=bool(row["enabled"]),
        reason=str(row["reason"] or ""),
        updated_by=str(row["updated_by"] or ""),
        updated_at=row["updated_at"],
        collections=collections,
        repositories=repositories,
    )


async def _held(org: str) -> tuple[int | None, int | None]:
    """How many of the org's collections hold a live grant to `public`, and how many of its
    repositories name `public` in their audience grants, as each process keeps them, the
    switch aside; None for a count that could not be read, which never fails the answer."""
    from server.auth import sharing
    from server.code.app import repo_audience
    from server.core import grant_cache
    from server.core.principals import PUBLIC

    collections: int | None = None
    repositories: int | None = None
    try:
        tree = await sharing.tree(org)
        held = await grant_cache.held_map(org, PUBLIC)
        collections = sum(1 for ns, rank in held.ranks.items() if rank and ns in tree.parent)
    except Exception as e:  # noqa: BLE001 — a count left out never fails the switch's answer
        log.warning("public grants of %s not counted: %s", log_value(org), type(e).__name__)
    try:
        repositories = len(await repo_audience.public_namespaces(org))
    except Exception as e:  # noqa: BLE001 — a count left out never fails the switch's answer
        log.warning("public repositories of %s not counted: %s", log_value(org), type(e).__name__)
    return collections, repositories
