"""Who may reach a speaker erasure's namespaces through the org-wide view.

An org admin admitted by the org-wide view alone (`authz.org_wide_admin`) never reaches a
restricted namespace hidden from it, nor a collection it may not read: a speaker preview
answers titles, addresses, turns and decisions, so it is refused such a namespace by
name and never searches one under `["*"]`, as `handle_erasure_export` does.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from server.auth import authz, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.operations.base import Role


@dataclass(frozen=True, slots=True)
class OrgWideView:
    """What the current caller may not reach of the org, whatever its role."""

    hidden: frozenset[str]  # restricted namespaces hidden from it; never "*"
    readable: frozenset[str] | None  # collections it may read; None: every one


async def org_wide_view(auth: AuthInfo, org: str) -> OrgWideView | None:
    """The caller's view of the org; None when the restricted namespaces cannot be told,
    which admits nothing by the view."""
    hidden = await auth_context.restricted_namespaces_hidden_from(org)
    if "*" in hidden:
        return None
    readable = None if authz.is_platform_admin(auth) else await sharing.readable(auth, org)
    return OrgWideView(frozenset(hidden), None if readable is None else frozenset(readable))


def admits_org_wide(ns: str, view: OrgWideView) -> bool:
    """Whether the view reaches `ns`: not hidden, and not a collection it may not read."""
    if ns in view.hidden:
        return False
    return not (sharing.is_collection(ns) and view.readable is not None and ns not in view.readable)


async def saga_visible(auth: AuthInfo, org: str, namespaces: Sequence[str] | None) -> bool:
    """Whether the caller may read a speaker saga whose stored scope names `namespaces`
    (None: unparsable), in `erasure.status` and `erasure.list` alike: an org-wide admin, or
    an admin of one of its namespaces, whose view reaches every one of them. An org-wide
    admin is decided by its view alone: its org role passes `row_in_scope` on every
    ordinary namespace, which would serve a scope that also names a hidden one."""
    if namespaces is None:
        return authz.org_wide_admin(auth, org)
    if not authz.org_wide_admin(auth, org):
        for ns in namespaces:
            if await authz.row_in_scope(org, ns, Role.ADMIN):
                break
        else:
            return False
    view = await org_wide_view(auth, org)
    return view is not None and all(admits_org_wide(ns, view) for ns in namespaces)


__all__ = ["OrgWideView", "admits_org_wide", "org_wide_view", "saga_visible"]
