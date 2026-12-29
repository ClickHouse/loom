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
    """The org's public grants switch, off when it was never set, and how many of its
    collections and repositories hold a stored grant to `public`. A collection counts with
    a stored live grant to `public`, a repository with stored audience grants that name
    it, whether or not either would serve."""
    one_org(input.org)
    return await _output(input.org, await public_grants.row(input.org))


async def _output(org: str, row: dict[str, Any] | None) -> OrgPublicGrantsOutput:
    collections, repositories = await _counts(org)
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


async def _counts(org: str) -> tuple[int | None, int | None]:
    """How many of the org's collections hold a stored live grant to `public`, and how many
    of its repositories' stored audience grants name `public`, the switch aside: each a
    count of stored grants, whether or not they would serve. None for a count that could
    not be read, which never fails the answer."""
    from server.auth import sharing
    from server.auth.namespace_labels import live_collections
    from server.code.app import repo_audience
    from server.core import grant_cache
    from server.core.principals import PUBLIC

    collections: int | None = None
    repositories: int | None = None
    try:
        tree = await sharing.tree(org)
        collections = len(live_collections(await grant_cache.stored_map(org, PUBLIC), tree.parent))
    except Exception as e:  # noqa: BLE001 — a count left out never fails the switch's answer
        log.warning("public grants of %s not counted: %s", log_value(org), type(e).__name__)
    try:
        stored = await repo_audience.stored_rows(org)
        repositories = sum(1 for row in stored.values() if PUBLIC in row.grants)
    except Exception as e:  # noqa: BLE001 — a count left out never fails the switch's answer
        log.warning("public repositories of %s not counted: %s", log_value(org), type(e).__name__)
    return collections, repositories
