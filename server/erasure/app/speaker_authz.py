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
from server.auth.jwt import AuthInfo
from server.auth.org_view import admits_org_wide, org_wide_view
from server.core.listed_names import quoted_name
from server.operations.base import Role


def across_namespaces(org: str) -> str:
    """The refusal of a speaker erasure or preview across namespaces of `org` without the
    org-wide view."""
    return (
        f"Erasing across namespaces needs an org admin of org {quoted_name(org)} signed in "
        "itself, or a platform admin."
    )


Scope = tuple[str, ...]


async def saga_visible(
    auth: AuthInfo, org: str, namespaces: Sequence[str] | None, reached: Sequence[str] = ()
) -> bool:
    """Whether the caller may read a speaker saga whose stored scope names `namespaces`
    (None: unparsable), in `erasure.status` and `erasure.list` alike: an org-wide admin, or
    an admin of one of its namespaces or of one past them where it erased or scrubbed a
    decision or derived row (`reached`, its receipt's), whose view reaches every namespace
    of its scope. An org-wide admin is decided by its view alone: its org role passes
    `row_in_scope` on every ordinary namespace, which would serve a scope that also names
    a hidden one."""
    if namespaces is None:
        return authz.org_wide_admin(auth, org)
    saga = (tuple(namespaces), tuple(reached))
    return saga in await visible_scopes(auth, org, [saga])


async def visible_scopes(
    auth: AuthInfo, org: str, sagas: Collection[tuple[Scope, Scope]]
) -> set[tuple[Scope, Scope]]:
    """The sagas of `sagas`, each (the namespaces its scope names, those past them it
    reached), the caller may read by `saga_visible`'s rule, decided together for a page:
    at most one `row_in_scope` per namespace, each saga stopping at the first namespace it
    administers, and one view read, none when no saga passed the admin test."""
    org_wide = authz.org_wide_admin(auth, org)
    admin_of: dict[str, bool] = {}

    async def administers(saga: tuple[Scope, Scope]) -> bool:
        for ns in (*saga[0], *saga[1]):
            if ns not in admin_of:
                admin_of[ns] = await authz.row_in_scope(org, ns, Role.ADMIN)
            if admin_of[ns]:
                return True
        return False

    admitted = [s for s in sagas if org_wide or await administers(s)]
    view = await org_wide_view(auth, org) if admitted else None
    if view is None:
        return set()
    return {s for s in admitted if all(admits_org_wide(ns, view) for ns in s[0])}


__all__ = [
    "Scope",
    "across_namespaces",
    "saga_visible",
    "visible_scopes",
]
