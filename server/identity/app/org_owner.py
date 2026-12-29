"""Handlers of `org.owner.get` and `org.owner.set`: an org's owner address, which org.create
or a self-service sign-up stored and after that only the org's own admins change
(docs/architecture/cells.md, "Owner claims"). The org's own cell serves both and writes the
router's row; with no router under the ClickHouse authority every process serves them from
the deployment's own directory. A Postgres deployment with no router keeps no directory."""

from __future__ import annotations

from typing import Any

from server.auth import authz, local_orgs, org_claims
from server.auth.context import current_auth
from server.auth.self_signup import valid_signup_email
from server.core import org_admins
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OrgRegistryUnavailableError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.identity.api.models_org_owner import (
    OrgOwner,
    OrgOwnerGetInput,
    OrgOwnerSet,
    OrgOwnerSetInput,
)
from server.identity.app.org_admin import one_org
from server.identity.app.org_admin_changes import org_here
from server.memory.app.provenance import writer_actor
from server.settings import settings


def _directory_kept() -> None:
    if not org_admins.kept():
        raise OrgRegistryUnavailableError(
            "this deployment keeps no org directory: under LOOM_STORAGE_AUTHORITY=postgres it "
            "is kept by a router (LOOM_CELL set)"
        )


async def handle_get(input: OrgOwnerGetInput) -> OrgOwner:
    """The org's owner address, '' when it has none."""
    one_org(input.org)
    _directory_kept()
    try:
        row = await org_here(input.org, asked="the read")
    except NotFoundError:
        # With no router an org in use before it had a directory row has no address yet;
        # a router holds a row for every org in use.
        if org_admins.local() and await local_orgs.in_use(input.org):
            return OrgOwner(org=input.org, owner_email="")
        raise
    return OrgOwner(org=input.org, owner_email=row["owner_email"])


def _setter(org: str) -> str:
    """The caller's actor, where it may change the owner address of `org`: an org admin of
    `org` on a token its principal uses itself, with org_admin among its own roles
    (`authz.holds_org_admin`), never a platform admin's token of the org, a token of another
    org, of `*`, a scoped or delegated token, or a third-party client's session."""
    one_org(org)
    auth = current_auth()
    if not settings.auth_actually_required() or auth is None:
        raise AuthInsufficientError("an org's owner address needs a server with sign-in on")
    if not authz.holds_org_admin(auth, org):
        raise AuthInsufficientError(
            f"changing the owner address of org {quoted_name(org)} needs an org admin of it "
            "signed in itself"
        )
    _directory_kept()
    return writer_actor()


async def handle_set(input: OrgOwnerSetInput) -> OrgOwnerSet:
    """Set the org's owner address. A repeat with the address already set writes nothing.
    With no router an org in use with no directory row gets one first, as the host's `loom
    org admin add` gives it; a name in no use answers 404."""
    actor = _setter(input.org)
    email = input.owner_email.strip().lower()
    if not valid_signup_email(email):
        raise ValidationError("owner_email is one plain email address")
    if org_admins.local():
        await local_orgs.register(input.org, actor)
    await org_here(input.org)
    row = await org_claims.org_directory().set_owner(input.org, email, actor)
    return OrgOwnerSet(org=input.org, owner_email=row["owner_email"], changed=row["changed"])


def audit_subject(input: OrgOwnerSetInput, response: Any) -> dict[str, Any]:
    """The org and whether the address changed, never the address: `loom.audit_log` outlives
    the org's erasure, whose tombstone keeps no owner address."""
    return {"org": input.org, "changed": response.get("changed")}
