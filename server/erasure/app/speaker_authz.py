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
from typing import NamedTuple

from server.auth import authz
from server.auth.fail_closed import note_answered_unverified
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView, admits_org_wide, org_wide_view_read
from server.core.listed_names import quoted_name
from server.operations.base import Role


def across_namespaces(org: str) -> str:
    """The refusal of a speaker erasure or preview across namespaces of `org` without the
    org-wide view."""
    return (
        f"Erasing across namespaces needs an org admin of org {quoted_name(org)} signed in "
        "itself, or a platform admin."
    )


class SagaScope(NamedTuple):
    """A speaker saga's stored scope as `saga_visible` decides it: the namespaces the
    parser reads, or for a scope it refuses (`refused`) those its `namespaces` key holds
    (`scopes.held_speaker_namespaces`), none when they cannot be read."""

    namespaces: tuple[str, ...]
    refused: bool = False


async def saga_visible(
    auth: AuthInfo, org: str, namespaces: Sequence[str], *, refused: bool = False
) -> bool:
    """Whether the caller may read a speaker saga whose stored scope names `namespaces`,
    in `erasure.status` and `erasure.list` alike: an org-wide admin, or an admin of one of
    its namespaces, whose view reaches every one of them. An org-wide admin is decided by
    its view alone: its org role passes `row_in_scope` on every ordinary namespace, which
    would serve a scope that also names a hidden one. A scope the parser refuses
    (`refused`, `namespaces` those it holds) goes to an org-wide admin alone
    (`visible_scopes`)."""
    scope = SagaScope(tuple(namespaces), refused)
    return scope in await visible_scopes(auth, org, [scope])


async def visible_scopes(auth: AuthInfo, org: str, scopes: Collection[SagaScope]) -> set[SagaScope]:
    """The scopes of `scopes` whose sagas the caller may read by `saga_visible`'s rule,
    decided together for a page of sagas: at most one `row_in_scope` per namespace, each
    scope stopping at the first namespace it administers, and one view read, none when no
    scope passed the admin test. A view a failed read cut (`org_view.org_wide_view_read`)
    shows no scope, as a view that cannot be told does, and marks the answer the server's:
    what it leaves out may be a namespace the caller reads. A scope the parser refuses goes
    to an org-wide admin alone, whose view reaches every namespace the scope holds; when
    those cannot be read, there is nothing to check against the view, so only a view that
    hides nothing shows it. `erasure.list` lists a speaker saga exactly where this serves
    it."""
    org_wide = authz.org_wide_admin(auth, org)
    admin_of: dict[str, bool] = {}

    async def administers(scope: tuple[str, ...]) -> bool:
        for ns in scope:
            if ns not in admin_of:
                admin_of[ns] = await authz.row_in_scope(org, ns, Role.ADMIN)
            if admin_of[ns]:
                return True
        return False

    admitted = [
        s for s in scopes if org_wide or (not s.refused and await administers(s.namespaces))
    ]
    if not admitted:
        return set()
    view, cut = await org_wide_view_read(auth, org)
    if cut:
        note_answered_unverified()
    if view is None or cut:
        return set()
    return {s for s in admitted if _shown(s, view)}


def _shown(scope: SagaScope, view: OrgWideView) -> bool:
    """Whether a whole view shows an admitted scope: it reaches each of its namespaces, or,
    for a refused scope whose namespaces cannot be read, it hides nothing."""
    if scope.refused and not scope.namespaces:
        return not view.hidden and view.readable is None
    return all(admits_org_wide(ns, view) for ns in scope.namespaces)


__all__ = [
    "SagaScope",
    "across_namespaces",
    "saga_visible",
    "visible_scopes",
]
