"""org.platform_grants: the live platform grants of the caller's own org, for its admins to
see which operator reads or writes which namespace, and until when."""

from __future__ import annotations

from clickhouse_connect.driver.exceptions import ClickHouseError

from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.listed_names import quoted_name
from server.identity.api.models_platform_grants import (
    OrgPlatformGrantsInput,
    OrgPlatformGrantsOutput,
    PlatformGrantEntry,
)
from server.identity.app.org_admin import one_org
from server.identity.store import grants as repo


async def handle_org_platform_grants(input: OrgPlatformGrantsInput) -> OrgPlatformGrantsOutput:
    """List the org's live platform grants. Only an org admin's own token of the org reads
    them (`authz.holds_org_admin`): a platform admin, of another org or holding the org's
    token on its host, is the operator the list is about, not one of its readers."""
    from server.auth.authz import holds_org_admin
    from server.auth.context import current_auth

    one_org(input.org)
    auth = current_auth()
    if auth is not None and not holds_org_admin(auth, input.org):
        raise AuthInsufficientError(
            f"the platform grants of org {quoted_name(input.org)} are listed by its own org "
            "admins, on their own tokens"
        )
    try:
        rows = await repo.live_platform_grants(input.org, input.limit + 1)
    except (ClickHouseError, OSError) as e:
        raise BackendUnavailableError("the org's platform grants could not be read") from e
    return OrgPlatformGrantsOutput(
        org=input.org,
        grants=[PlatformGrantEntry.model_validate(row) for row in rows[: input.limit]],
        truncated=len(rows) > input.limit,
    )
