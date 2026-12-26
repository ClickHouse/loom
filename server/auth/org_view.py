"""The org-wide view: what a caller may not reach of an org, whatever its role.

An org admin admitted by the org-wide view alone (`authz.org_wide_admin`) never reaches a
restricted namespace hidden from it, a namespace whose default label it does not hold, nor
a collection it may not read, and its reads never reach a repository its reach does not
cover. A read that names namespaces by the view (a speaker preview, the consents a person
or an org admin lists and revokes) keeps each one the view admits (`admits_org_wide`), and
a view that cannot be told admits nothing.
"""

from __future__ import annotations

from dataclasses import dataclass

from server.auth import authz, fail_closed, namespace_labels, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo


@dataclass(frozen=True, slots=True)
class OrgWideView:
    """What the current caller may not reach of the org, whatever its role."""

    hidden: frozenset[str]  # namespaces hidden from it by name; never "*"
    readable: frozenset[str] | None  # collections it may read; None: every one


async def org_wide_view(auth: AuthInfo, org: str, *, erasing: bool = False) -> OrgWideView | None:
    """The caller's view of the org, for a read: less the restricted namespaces hidden
    from it, the namespaces whose default label it does not hold
    (`namespace_labels.hidden_names`) and the repositories its reach does not cover
    (`repositories_hidden`); `erasing`, for a speaker erasure's own check, keeps the
    repositories. None when they cannot be told, which admits nothing by the view. Raises
    `LabelStateUnavailable` when the label state cannot be read."""
    hidden = await auth_context.restricted_namespaces_hidden_from(org)
    if "*" in hidden:
        return None
    hidden = [*hidden, *await namespace_labels.hidden_names(auth, org)]
    if not erasing:
        repositories = await auth_context.repositories_hidden(auth, org)
        if "*" in repositories:
            return None
        hidden = [*hidden, *repositories]
    readable = None if authz.is_platform_admin(auth) else await sharing.readable(auth, org)
    return OrgWideView(frozenset(hidden), None if readable is None else frozenset(readable))


async def org_wide_view_read(
    auth: AuthInfo, org: str, *, erasing: bool = False
) -> tuple[OrgWideView | None, bool]:
    """`org_wide_view`, and whether a read it needs failed without an outage, which leaves
    the view cut rather than None: `sharing.readable` keeps only the caller's own
    collection, and a restricted namespace or a repository whose check could not be read
    is hidden. What a cut view leaves out was not read as out of reach, so a caller answers
    it as a view that cannot be told, though a namespace it admits is still admitted. A
    failure noted earlier in the request stays noted, whether the view is read or raises
    (`fail_closed.noting_failures`)."""
    return await fail_closed.noting_failures(org_wide_view(auth, org, erasing=erasing))


def admits_org_wide(ns: str, view: OrgWideView) -> bool:
    """Whether the view reaches `ns`: not hidden, and not a collection it may not read."""
    if ns in view.hidden:
        return False
    return not (sharing.is_collection(ns) and view.readable is not None and ns not in view.readable)
