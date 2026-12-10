"""Handlers of the `org.*` operations: a platform admin's org administration, which the first
cell serves from the router's org directory with its own router credential
(docs/architecture/cells.md, "The org directory"). With no router (`LOOM_CELL` unset, as
under the ClickHouse authority) there is no directory: every org op answers 503
`ORG_REGISTRY_UNAVAILABLE`, and an org stays the claim its tokens carry. With the router
unreachable they answer 503 and the cell keeps serving from its loom.orgs."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.auth import authz, org_claims, tenancy
from server.auth.context import current_auth
from server.core import cell, org_admins, org_names
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    NotFoundError,
    OrgRegistryUnavailableError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.api.models_org import (
    Org,
    OrgClaimed,
    OrgCreateInput,
    OrgGetInput,
    OrgListInput,
    OrgListOutput,
    OrgUpdateInput,
)
from server.memory.app.provenance import writer_actor
from server.operations.base import Role
from server.settings import settings


def _admin() -> str:
    """The calling platform admin's actor: a token that wields `platform_admin`; refused for
    anyone else, with auth off, and where no first cell of a router serves the ops (503,
    retryable while this cell has not read its cell state)."""
    auth = current_auth()
    if (
        not settings.auth_actually_required()
        or auth is None
        or not auth.has_role(Role.PLATFORM_ADMIN)
    ):
        refused = "the org ops need a token that wields platform_admin, on a server with auth on"
        raise AuthInsufficientError(authz.unwielded_note(refused, authz.wielding_admits(auth)))
    if not settings.cell:
        raise OrgRegistryUnavailableError(
            "this deployment has no org directory: the org ops run on the first cell of a "
            "router (LOOM_CELL set, LOOM_STORAGE_AUTHORITY=postgres); a single-cell router "
            "is enough"
        )
    first = cell.is_first()
    if first is None:
        raise BackendUnavailableError(
            "this cell has not yet read whether it is the first cell, which serves the "
            "org ops: retry"
        )
    if not first:
        raise OrgRegistryUnavailableError(
            f"cell {settings.cell!r} is not the first cell, which serves the org ops"
        )
    return writer_actor()


async def _router(name: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
    return await tenancy.ask_router(
        name, what, method, f"/cells/v1/cells/{settings.cell}/orgs{path}", **kw
    )


def _org(row: dict[str, Any]) -> Org:
    return Org(name=row["org"], **{k: row[k] for k in Org.model_fields if k != "name"})


def _claimed(row: dict[str, Any], claim: str) -> OrgClaimed:
    # A cell has LOOM_PUBLIC_BASE_URL: it hands out no URL from a Host.
    url = f"{settings.public_base_url.strip().rstrip('/')}{org_claims.CLAIM_PATH}"
    return OrgClaimed(**_org(row).model_dump(), owner_claim=claim, claim_url=url)


async def handle_create(inp: OrgCreateInput) -> OrgClaimed:
    """Create an active org on the first cell, with a one-time owner claim. The same name
    and display name answer the org created before, at any age, with the same claim while
    it is unredeemed and unexpired; anything else that holds the name answers 409
    `ORG_EXISTS`."""
    actor = _admin()
    shown = inp.display_name or inp.name
    if reason := org_names.label_refusal(inp.name) or org_names.display_name_refusal(shown):
        raise ValidationError(reason)
    return _claimed(*await org_claims.create(inp.name, shown, "admin", actor))


async def handle_get(inp: OrgGetInput) -> Org:
    _admin()
    return _org(await _router(inp.name, "org read", "GET", "/get", params={"name": inp.name}))


async def handle_update(inp: OrgUpdateInput) -> OrgClaimed:
    """At its version: rename an org's display name, reissue its owner claim, or revoke an
    org admin a claim made. One change a call."""
    actor = _admin()
    changes = [inp.display_name is not None, inp.reissue_owner_claim, bool(inp.remove_org_admin)]
    if sum(changes) != 1:
        raise ValidationError(
            "an update makes one change: display_name, reissue_owner_claim or remove_org_admin"
        )
    if inp.remove_org_admin:
        return _claimed(await _remove_admin(inp.name, inp.version, inp.remove_org_admin), "")
    if inp.reissue_owner_claim:
        return _claimed(*await org_claims.reissue(inp.name, inp.version, actor))
    shown = inp.display_name or ""
    if reason := org_names.display_name_refusal(shown):
        raise ValidationError(reason)
    body = {"name": inp.name, "version": inp.version, "display_name": shown, "actor": actor}
    return _claimed(await _router(inp.name, "org update", "POST", "/update", json=body), "")


async def _remove_admin(name: str, version: int, subject: str) -> dict[str, Any]:
    """Revoke `subject`'s org admin row of org `name`, which this cell holds: every org a
    claim made is placed on the first cell in this release."""
    row = await _router(name, "org read", "GET", "/get", params={"name": name})
    if row["version"] != version:
        raise PreconditionFailedError(
            f"org {name!r} is at version {row['version']}, not {version}: read it again",
            reason="version",
        )
    if row["cell"] != settings.cell:
        raise PreconditionFailedError(
            f"org {name!r} is placed on cell {row['cell']!r}, which holds its org admins",
            reason="cell",
        )
    if not await org_admins.revoke(name, subject):
        raise NotFoundError(f"{subject!r} is not an org admin of org {name!r}")
    return row


async def handle_list(inp: OrgListInput) -> OrgListOutput:
    _admin()
    params = {"after": inp.cursor, "limit": str(inp.limit)}
    for key, value in (("state", inp.state), ("cell", inp.cell), ("origin", inp.origin)):
        if value is not None:
            params[key] = value
    if inp.unclaimed_before:
        try:
            at = datetime.fromisoformat(inp.unclaimed_before)
        except ValueError:
            at = None
        if at is None or at.tzinfo is None:
            raise ValidationError("unclaimed_before is an ISO 8601 time with a time zone")
        params["unclaimed_before"] = at.isoformat()
    answer = await _router("*", "org list", "GET", "", params=params)
    rows = [_org(r) for r in answer.get("orgs", [])]
    return OrgListOutput(orgs=rows, next_cursor=rows[-1].name if len(rows) == inp.limit else "")
