"""A namespace's consent to its org's embedding route
(docs/architecture/embedding-routes.md#opting-in): `embedding_route_host`, the host of the
org's route the namespace's own admin lets carry the namespace's text, which
`namespace.register` and `collection.settings_set` set in its registry row and
`namespace.get` and `collection.list` serve.

A route carries the text of a collection, a restricted namespace, a repository or a
namespace with a default label only while its host is the one stored here
(`embedding_route.in_scope`), so a route moved to another host stops carrying it until its
admin consents again. Only that admin consents: the namespace's gate at admin without an
org admin's org-wide reach. A namespace the route carries anyway takes no consent, and a
reserved name never does.

An older build's `namespace.register` builds the registry row field by field and writes it
without the column, which resets it (a consent lost, never one given), so a write that sets
it waits for every live replica to run its migration (`admit`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

import httpx
from pydantic import BaseModel

from server.auth import machines
from server.core import naming
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.core.governance_fields import EMBEDDING_ROUTE_HOST_MIGRATION
from server.core.listed_names import quoted_name
from server.llm import embedding_route
from server.operations.base import Role
from server.settings import settings
from server.settings.catalog import url_host

FIELD: Final = "embedding_route_host"


def patch_of(request: BaseModel) -> dict[str, Any]:
    """The registry column `request` sets: its host, as httpx sends to it, or '' to
    withdraw the consent; null keeps the stored one, so it is no change."""
    sent = getattr(request, FIELD, None)
    if sent is None:
        return {}
    return {FIELD: _host(sent.strip()) if sent.strip() else ""}


def _host(sent: str) -> str:
    """`sent` as a route's host reads (`Route.host`): a bare host name or address, with no
    scheme, port, path or credentials."""
    try:
        url = httpx.URL(f"https://{sent}")
    except httpx.InvalidURL:
        url = None
    bare = (
        url is not None
        and not (url.port or url.userinfo or url.query or url.fragment)
        and url.raw_path in (b"", b"/")
    )
    host = url_host(url) if url is not None and bare else ""
    # httpx escapes a character no host name holds (a space) rather than refusing it.
    if not host or "%" in host:
        raise ValidationError(f"{FIELD} {sent!r} is not a host name: send the host alone.")
    return host


async def admit(
    org: str, namespace: str, patch: Mapping[str, Any], ch: Any, *, kept_apart: bool = False
) -> None:
    """Refuse a write of the consent until every live replica runs its migration (503
    `rollout_incomplete`); and a consent given to a reserved name, to a namespace an
    org's route carries without one, to one whose kind cannot be read now (503), or by a
    caller who is not the namespace's admin without an org admin's reach (403, or 503 when
    that cannot be read). `kept_apart`: the same write restricts the namespace or gives it
    a default label, so it takes a consent whatever it is now. Nothing is read for a write
    that sets none; a withdrawal takes the op's own check."""
    if FIELD not in patch:
        return
    await machines.require_fleet(ch, EMBEDDING_ROUTE_HOST_MIGRATION)
    if not patch[FIELD]:
        return
    if naming.is_reserved_name(namespace):
        raise ValidationError(
            f"{quoted_name(namespace)} is a reserved name, which no embedding route carries."
        )
    if not kept_apart:
        scoped = await embedding_route.in_scope(org, namespace)
        if scoped is None:
            raise BackendUnavailableError(
                f"The kind of {quoted_name(namespace)} could not be read; try again."
            )
        if scoped:
            raise ValidationError(
                f"{quoted_name(namespace)} is a standard namespace, which an org's embedding "
                "route carries without consent: only a collection, a restricted namespace, a "
                "repository or a namespace with a default label takes one. Restrict it or "
                "give it a default label, in this call or before."
            )
    from server.auth.authz import CachedGate
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None:
        # No token is read only where none is required (single-user, no auth).
        if settings.auth_actually_required():
            raise AuthInsufficientError("A consent to the org's embedding route needs a token.")
        return
    verdict = await CachedGate(auth, org).verdict_without_reach(namespace, Role.ADMIN)
    if verdict is None:
        raise BackendUnavailableError(
            f"Your role on {quoted_name(namespace)} could not be read; try again."
        )
    if not verdict:
        raise AuthInsufficientError(
            f"Only an admin of {quoted_name(namespace)} consents to the org's embedding route "
            "there; an org admin's org-wide reach does not."
        )


def written(org: str, patch: Mapping[str, Any]) -> None:
    """After a write of `patch`: this process reads the org's scope again at its next
    embedding call. The others read it within `embedding_route_scope_refresh_s`."""
    if FIELD in patch:
        embedding_route.drop_scope(org)


def stored(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """A registry row's consent as a write carries it forward: '' when absent."""
    return {FIELD: str((row or {}).get(FIELD) or "")}
