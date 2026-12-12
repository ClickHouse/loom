"""Capture review: whether a namespace is the caller's own, and whose captures (session
memories waiting for review, `server.memory.domain.capture_review`) the `mine` listing
holds there.

In a namespace that is the caller's own a writer keeps, drops and reopens the captures
it wrote (`proposals.decider_for`, rule (c)). Every path of capture review asks `own`,
never `namespace_is_own` directly, so they agree for the life of one cache entry."""

from __future__ import annotations

from server.core.ttl_cache import TtlCache
from server.settings import settings

# (org, namespace, credential id, subject) -> True. A False is never kept.
_OWN: TtlCache[tuple[str, str, str, str], bool] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="memory.own_namespace", maxsize=10_000
)


async def own(org: str, namespace: str) -> bool:
    """Whether `namespace` is the bound caller's own (`namespace_is_own`). A True is kept
    for grant_cache_ttl_seconds, the staleness a grant already has; a False, a failed read
    included, is read again on the next call, so a passing failure never sticks.

    The entry is the credential's (its id and subject), not the subject's: a default
    `loom mint-token --subject ana` token and a `--user-token` share a subject, and only
    the second acts as ana."""
    from server.auth import context
    from server.auth.single_user import single_user_person
    from server.identity.app.namespace import namespace_is_own

    auth = context.current_auth()
    if auth is None:
        key = (org, namespace, "", single_user_person())
    else:
        key = (org, namespace, auth.token_id, auth.subject or "")
    if _OWN.get(key):
        return True
    if not await namespace_is_own(org, namespace, auth):
        return False
    _OWN.put(key, True)
    return True


async def captures_of(org: str, namespace: str, me: str) -> str:
    """Whose captures `mine` holds: '' (every capture in the namespace) where the
    namespace is the caller's own and the caller may keep any capture there, as the
    single user (rule (b)) or a person with ADMIN on it (rule (a), or (c) for its own);
    else `me`, the captures rule (c) lets it decide, so a service account's or a writer's
    count and list hold only rows its token can decide. A failed grant read raises."""
    from server.auth.authz import CachedGate
    from server.auth.single_user import single_user_person
    from server.identity.app.reviewers import person
    from server.operations.base import Role

    if not await own(org, namespace):
        return me
    if single_user_person():
        return ""
    auth = person()
    if auth is not None and await CachedGate(auth, org).admits(namespace, Role.ADMIN):
        return ""
    return me
