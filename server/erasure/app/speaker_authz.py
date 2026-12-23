"""Who may reach a speaker erasure's namespaces through the org-wide view
(`server/auth/org_view.py`).

An org admin admitted by the org-wide view alone (`authz.org_wide_admin`) never reaches a
restricted namespace hidden from it, nor a collection it may not read, and its reads never
reach a repository its reach does not cover: a speaker preview answers titles, addresses,
turns and decisions, so it is refused such a namespace by name and never searches one
under `["*"]`, as `handle_erasure_export` does. A speaker erasure's own check keeps the
repositories: it deletes what the person wrote there, and reads none of it.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from server.auth import authz
from server.auth.fail_closed import note_answered_unverified
from server.auth.jwt import AuthInfo
from server.auth.org_view import admits_org_wide, org_wide_view_read
from server.core.listed_names import quoted_name
from server.operations.base import Role


def across_namespaces(org: str) -> str:
    """The refusal of a speaker erasure or preview across namespaces of `org` without the
    org-wide view."""
    return (
        f"Erasing across namespaces needs an org admin of org {quoted_name(org)} signed in "
        "itself, or a platform admin."
    )


async def saga_visible(auth: AuthInfo, org: str, namespaces: Sequence[str] | None) -> bool:
    """Whether the caller may read a speaker saga whose stored scope names `namespaces`
    (None: unparsable), in `erasure.status` and `erasure.list` alike: an org-wide admin, or
    an admin of one of its namespaces, whose view reaches every one of them. An org-wide
    admin is decided by its view alone: its org role passes `row_in_scope` on every
    ordinary namespace, which would serve a scope that also names a hidden one."""
    if namespaces is None:
        return authz.org_wide_admin(auth, org)
    scope = tuple(namespaces)
    return scope in await visible_scopes(auth, org, [scope])


async def visible_scopes(
    auth: AuthInfo, org: str, scopes: Collection[tuple[str, ...]]
) -> set[tuple[str, ...]]:
    """The scopes of `scopes` whose sagas the caller may read by `saga_visible`'s rule,
    decided together for a page of sagas: at most one `row_in_scope` per namespace, each
    scope stopping at the first namespace it administers, and one view read, none when no
    scope passed the admin test. A view a failed read cut (`org_view.org_wide_view_read`)
    shows no scope, as a view that cannot be told does, and marks the answer the server's:
    what it leaves out may be a namespace the caller reads, and `erasure.list` lists a
    speaker saga exactly where this serves it."""
    org_wide = authz.org_wide_admin(auth, org)
    admin_of: dict[str, bool] = {}

    async def administers(scope: tuple[str, ...]) -> bool:
        for ns in scope:
            if ns not in admin_of:
                admin_of[ns] = await authz.row_in_scope(org, ns, Role.ADMIN)
            if admin_of[ns]:
                return True
        return False

    admitted = [s for s in scopes if org_wide or await administers(s)]
    if not admitted:
        return set()
    view, cut = await org_wide_view_read(auth, org)
    if cut:
        note_answered_unverified()
    if view is None or cut:
        return set()
    return {s for s in admitted if all(admits_org_wide(ns, view) for ns in s)}


__all__ = [
    "across_namespaces",
    "saga_visible",
    "visible_scopes",
]
