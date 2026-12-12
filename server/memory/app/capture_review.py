"""Capture review: whether a namespace is the caller's own, whose captures (session
memories waiting for review, `server.memory.domain.capture_review`) the `mine` listing
holds there and who else sees them, and which texts a writer dropped in review before.

A capture sent with `proposed` in a namespace that is the caller's own waits for its
writer's review (`extract.handler`), and there a writer keeps, drops and reopens the
captures it wrote (`proposals.decider_for`, rule (c)). Every path of capture review asks
`own`, never `namespace_is_own` directly, so they agree for the life of one cache entry."""

from __future__ import annotations

from typing import Any

from server.core.ttl_cache import TtlCache
from server.settings import settings

# (org, namespace, credential id, subject) -> True. A False is never kept.
_OWN: TtlCache[tuple[str, str, str, str], bool] = TtlCache(
    lambda: settings.grant_cache_ttl_seconds, name="memory.own_namespace", maxsize=10_000
)


def credential() -> tuple[str, str]:
    """The bound caller's credential, which `own` is decided for: its token id and
    subject, or '' and the single user with no token. Not the subject alone: a default
    `loom mint-token --subject ana` token and a `--user-token` share a subject, and only
    the second acts as ana."""
    from server.auth import context
    from server.auth.single_user import single_user_person

    auth = context.current_auth()
    if auth is None:
        return "", single_user_person()
    return auth.token_id, auth.subject or ""


async def own(org: str, namespace: str) -> bool:
    """Whether `namespace` is the bound caller's own (`namespace_is_own`), per
    `credential()`. A True is kept for grant_cache_ttl_seconds, the staleness a grant
    already has; a False, a failed read included, is read again on the next call, so a
    passing failure never sticks."""
    from server.auth import context
    from server.identity.app.namespace import namespace_is_own

    key = (org, namespace, *credential())
    if _OWN.get(key):
        return True
    if not await namespace_is_own(org, namespace, context.current_auth()):
        return False
    _OWN.put(key, True)
    return True


async def visible_to(org: str, namespace: str) -> str | None:
    """Whose captures a listing or a count of the namespace's proposals shows the bound
    caller besides every other proposal: None (all of them) where the namespace is the
    caller's own; else the caller's actor, so a capture waits unseen for its own writer
    ('' for a caller that writes as no one, who sees none)."""
    from server.memory.app.provenance import deciding_actor

    return None if await own(org, namespace) else deciding_actor()


async def rejected_before(ch: Any, input: Any, shas: list[str]) -> set[str]:
    """The hashes of `shas` the writing actor dropped in review before in the batch's
    namespace (`proposals.rejected_by`): such a text is not proposed again. Fail-open: an
    unread history proposes the text again, which its writer can drop again."""
    from server.memory.app.provenance import writer_actor
    from server.memory.store import proposals as proposals_repo
    from server.observability import degradations

    try:
        return await proposals_repo.rejected_by(
            ch, input.org, input.namespace, writer_actor(), shas
        )
    except Exception as e:  # noqa: BLE001 — a history read never blocks a capture
        degradations.partial("memory", "rejected_before_unchecked", e)
        return set()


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
