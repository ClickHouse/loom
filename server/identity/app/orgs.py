"""Handlers of the `org.*` operations: a platform admin's org administration, which the first
cell serves from the router's org directory with its own router credential
(docs/architecture/cells.md, "The org directory"). With no router (`LOOM_CELL` unset, as
under the ClickHouse authority) there is no directory: every org op answers 503
`ORG_REGISTRY_UNAVAILABLE`, and an org stays the claim its tokens carry. With the router
unreachable they answer 503 and the cell keeps serving from its loom.orgs."""

from __future__ import annotations

from typing import Any

from server.auth import authz, tenancy
from server.auth.context import current_auth
from server.core import cell, org_names
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OrgRegistryUnavailableError,
    ValidationError,
)
from server.identity.api.models_org import (
    Org,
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


async def handle_create(inp: OrgCreateInput) -> Org:
    """Create an active org on the first cell. The same name and display name answer the
    org created before, at any age; anything else that holds the name answers 409
    `ORG_EXISTS`."""
    actor = _admin()
    shown = inp.display_name or inp.name
    if reason := org_names.label_refusal(inp.name) or org_names.display_name_refusal(shown):
        raise ValidationError(reason)
    body = {"name": inp.name, "display_name": shown, "origin": "admin", "actor": actor}
    return _org(await _router(inp.name, "org create", "POST", "/create", json=body))


async def handle_get(inp: OrgGetInput) -> Org:
    _admin()
    return _org(await _router(inp.name, "org read", "GET", "/get", params={"name": inp.name}))


async def handle_update(inp: OrgUpdateInput) -> Org:
    """Rename an org's display name, at its version."""
    actor = _admin()
    if reason := org_names.display_name_refusal(inp.display_name):
        raise ValidationError(reason)
    body = {
        "name": inp.name,
        "version": inp.version,
        "display_name": inp.display_name,
        "actor": actor,
    }
    return _org(await _router(inp.name, "org update", "POST", "/update", json=body))


async def handle_list(inp: OrgListInput) -> OrgListOutput:
    _admin()
    params = {"after": inp.cursor, "limit": str(inp.limit)}
    for key, value in (("state", inp.state), ("cell", inp.cell), ("origin", inp.origin)):
        if value is not None:
            params[key] = value
    answer = await _router("*", "org list", "GET", "", params=params)
    rows = [_org(r) for r in answer.get("orgs", [])]
    return OrgListOutput(orgs=rows, next_cursor=rows[-1].name if len(rows) == inp.limit else "")
