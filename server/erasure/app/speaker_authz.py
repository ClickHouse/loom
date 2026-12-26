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
    (`scopes.held_speaker_namespaces`), none when they cannot be read; and the namespaces
    past them where it erased or scrubbed a decision or derived row (`reached`, its
    receipt's), whose admins are admitted as its scope's are."""

    namespaces: tuple[str, ...]
    refused: bool = False
    reached: tuple[str, ...] = ()


async def saga_visible(
    auth: AuthInfo,
    org: str,
    namespaces: Sequence[str],
    *,
    refused: bool = False,
    reached: Sequence[str] = (),
) -> bool:
    """Whether the caller may read a speaker saga whose stored scope names `namespaces`,
    in `erasure.status` and `erasure.list` alike: an org-wide admin, or an admin of one of
    its namespaces or of one past them where it erased or scrubbed a decision or derived
    row (`reached`), whose view reaches every namespace of its scope. An org-wide admin is
    decided by its view alone: its org role passes `row_in_scope` on every ordinary
    namespace, which would serve a scope that also names a hidden one. A scope the parser
    refuses (`refused`, `namespaces` those it holds) goes to an org-wide admin alone
    (`visible_scopes`)."""
    scope = SagaScope(tuple(namespaces), refused, tuple(reached))
    return await saga_view(auth, org, scope) is not None


async def saga_view(auth: AuthInfo, org: str, scope: SagaScope) -> OrgWideView | None:
    """The caller's view of the org when it may read a speaker saga of `scope` by
    `saga_visible`'s rule, else None: read once, and only once the admin test passed, so
    `erasure.status` decides who reads the saga and which namespaces past its scope its
    receipt names on the same view."""
    admitted = await _admitted(auth, org, [scope])
    view = await _whole_view(auth, org) if admitted else None
    return view if view is not None and _shown(scope, view) else None


async def visible_scopes(auth: AuthInfo, org: str, scopes: Collection[SagaScope]) -> set[SagaScope]:
    """The scopes of `scopes` whose sagas the caller may read by `saga_visible`'s rule,
    decided together for a page of sagas: at most one `row_in_scope` per namespace, each
    scope stopping at the first namespace it administers, and one view read, none when no
    scope passed the admin test. A scope the parser refuses goes to an org-wide admin
    alone, whose view reaches every namespace the scope holds; when those cannot be read,
    there is nothing to check against the view, so only a view that hides nothing shows
    it. `erasure.list` lists a speaker saga exactly where this serves it."""
    admitted = await _admitted(auth, org, scopes)
    view = await _whole_view(auth, org) if admitted else None
    return set() if view is None else {s for s in admitted if _shown(s, view)}


async def _admitted(auth: AuthInfo, org: str, scopes: Collection[SagaScope]) -> list[SagaScope]:
    """The scopes the caller passes the admin test for: all of them for an org-wide admin,
    else those the parser reads with a namespace, of the scope or reached, it
    administers."""
    if authz.org_wide_admin(auth, org):
        return list(scopes)
    admin_of: dict[str, bool] = {}

    async def administers(scope: SagaScope) -> bool:
        for ns in (*scope.namespaces, *scope.reached):
            if ns not in admin_of:
                admin_of[ns] = await authz.row_in_scope(org, ns, Role.ADMIN)
            if admin_of[ns]:
                return True
        return False

    return [s for s in scopes if not s.refused and await administers(s)]


async def _whole_view(auth: AuthInfo, org: str) -> OrgWideView | None:
    """The caller's view of the org, None when it cannot be told. A view a failed read cut
    (`org_view.org_wide_view_read`) is None too, as it shows no scope, and marks the answer
    the server's: what it leaves out may be a namespace the caller reads."""
    view, cut = await org_wide_view_read(auth, org)
    if cut:
        note_answered_unverified()
    return None if cut else view


def _shown(scope: SagaScope, view: OrgWideView) -> bool:
    """Whether a whole view shows an admitted scope: it reaches each of its namespaces, or,
    for a refused scope whose namespaces cannot be read, it hides nothing."""
    if scope.refused and not scope.namespaces:
        return not view.hidden and view.readable is None
    return all(admits_org_wide(ns, view) for ns in scope.namespaces)


__all__ = [
    "SagaScope",
    "across_namespaces",
    "saga_view",
    "saga_visible",
    "visible_scopes",
]
