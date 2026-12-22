"""The one cut of a bot's per-namespace fields, as a reader is shown them: its registered
roles, its delegations' namespaces, its identity mappings and its use. Each keeps what
the reader's org-wide view reaches (`server.auth.org_view`), with no count or mark for
what it leaves out, so the page an org admin reads is the page of an org in which the bot
holds nothing outside that view. A platform admin's view of a bot's registered roles is
the one exception: the registry as it is saved."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, NamedTuple

from server.auth import authz
from server.auth.context import collections_where
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView, admits_org_wide, org_wide_view
from server.core.errors import BackendUnavailableError


async def view_for(info: AuthInfo | None, org: str) -> OrgWideView | None:
    """The caller's org-wide view of `org`; None with auth off, which cuts nothing. Raises
    BackendUnavailableError (503) when the view cannot be told, so no partial page is
    answered. The view's restricted namespaces are read for the bound caller: the route
    calls `set_current_auth(info)` first."""
    if info is None:
        return None
    view = await org_wide_view(info, org)
    if view is None:
        raise BackendUnavailableError("the restricted namespaces of an org cannot be read yet")
    return view


class Cut(NamedTuple):
    """A view as a statement keeps to it: the namespaces it hides by name, and the WHERE
    fragment on `namespace` that leaves out the collections it may not read, with its
    parameters (`collections_where`; "" for every collection)."""

    hidden: list[str]
    scope: str
    scope_params: dict[str, Any]


def cut_of(view: OrgWideView | None) -> Cut:
    """The statements' form of `view`, each list in order; with no view, nothing is cut."""
    if view is None:
        return Cut([], "", {})
    readable = None if view.readable is None else sorted(view.readable)
    return Cut(sorted(view.hidden), *collections_where(readable))


def in_view(ns: str, view: OrgWideView | None) -> bool:
    """Whether the reader's view reaches `ns`; every namespace with no view."""
    return view is None or admits_org_wide(ns, view)


def roles_in_view(
    info: AuthInfo | None, ns_roles: Iterable[tuple[str, str]], view: OrgWideView | None
) -> list[tuple[str, str]]:
    """A bot's registered roles as this reader is shown them. A platform admin reads every
    one, as the registry holds it: a role on a restricted namespace admits no bot without
    a live direct grant on its token's own subject, so listing it opens nothing. Anyone
    else reads the roles whose namespace its view reaches."""
    if authz.is_platform_admin(info):
        return list(ns_roles)
    return [(ns, role) for ns, role in ns_roles if in_view(ns, view)]
