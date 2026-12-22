"""identity.members_in handler: a bot registered with audience groups asks whether every
person in a list is a member of one of them, before it answers under the group's audience.

The answer names no person and no group. Every call draws the caller's budget first, so a
probe for groups costs budget too. The registration check then reads the token and the
caller's own bot row, never anything keyed by the group asked, so every caller or group
outside the registration gets one refusal, timed alike, whether or not the group exists.
"""

from __future__ import annotations

import asyncio

from server.auth import agents, aliases, authz, bot_flags, sharing
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.core import principals
from server.core.ch import set_query_tag
from server.core.errors import (
    BACKEND_NOT_NOW,
    AuthInsufficientError,
    BackendUnavailableError,
    RateLimitedError,
)
from server.core.ratelimit import Limit, get_limiter
from server.identity.api.models_members_in import (
    IdentityMembersInInput,
    IdentityMembersInOutput,
)
from server.observability import metrics
from server.settings import settings

# The one text of every refusal: an unregistered group, a group that does not exist, a
# bot with no groups and a caller that is not a bot's own token read alike.
NOT_REGISTERED = "this caller may not check membership of that group"

# Directory reads one call runs at once: each holds a ClickHouse connection.
# not a setting: one request's fan-out; the ClickHouse pool bounds the total
_READS_AT_ONCE = 8


def _own_org(auth: AuthInfo | None) -> str:
    """The one org the token acts in; '' for none, and for a token that spans orgs."""
    if auth is None or auth.org in ("", "*") or authz.acts_in_other_orgs(auth):
        return ""
    return auth.org


def _draw(org: str, auth: AuthInfo | None) -> None:
    per_min = settings.identity_members_in_per_minute
    key = f"members-in:{auth.subject if auth is not None else ''}"
    try:
        rl = get_limiter().check_named(org, key, Limit(capacity=per_min, rate=per_min / 60))
    except Exception as e:  # a protective limit that cannot be read refuses
        metrics.record_members_in("unavailable")
        raise BackendUnavailableError(
            "rate limiter unavailable; retry later",
            reason="rate_limiter_unavailable",
            retry_after_s=30,
        ) from e
    if not rl.allowed:
        metrics.record_members_in("rate_limited")
        raise RateLimitedError(
            "membership checks are rate limited; retry later",
            retry_after_s=max(1, int(rl.retry_after_s + 0.99)),
            tier=rl.tier,
        )


async def _registered(auth: AuthInfo | None, org: str) -> tuple[str, ...]:
    """The groups the calling bot is registered for: () with no row read unless the token
    is the bot's own, in its one org, acting for nobody. Raises BackendUnavailableError
    when the bot's row cannot be read."""
    if (
        auth is None
        or not org
        or not auth.is_service_account
        or not auth.subject.startswith(principals.SERVICE_ACCOUNT)
        or auth.impersonated_by
        or auth.act
        or auth.creator
        or auth.parents
        or agents.parse(auth.subject) is not None
    ):
        return ()
    name = auth.subject.removeprefix(principals.SERVICE_ACCOUNT)
    return (await bot_flags.for_subject(org, name)).audience_groups


async def _keys(org: str, person: str) -> list[str] | None:
    """The spellings group membership may hold `person` under; None when it names no
    Loom identity. A provisioned `user:<id>` is its own; any other is read past a link or
    release another process just made."""
    if principals.principal_id(person, principals.USER):
        return [person]
    spellings, known = await aliases.verified_tie(org, person, with_aliases=False)
    return spellings if known else None


async def _in_group(org: str, group: str, person: str) -> bool | None:
    """Whether `person` is in `group`; None when it names no Loom identity."""
    keys = await _keys(org, person)
    if keys is None:
        return None
    for key in keys:
        if group in await sharing.groups_of(org, key):
            return True
    return False


async def handle_members_in(input: IdentityMembersInInput) -> IdentityMembersInOutput:
    auth = current_auth()
    org = _own_org(auth)
    _draw(org, auth)
    try:
        groups = await _registered(auth, org) if (input.org or org) == org else ()
    except BACKEND_NOT_NOW:
        metrics.record_members_in("unavailable")
        raise
    if input.group not in groups:
        metrics.record_members_in("not_registered")
        raise AuthInsufficientError(NOT_REGISTERED, reason="group_not_registered")
    set_query_tag("identity.members_in")
    persons = list(dict.fromkeys(input.persons))
    found: list[bool | None] = []
    try:
        for i in range(0, len(persons), _READS_AT_ONCE):
            batch = persons[i : i + _READS_AT_ONCE]
            found.extend(await asyncio.gather(*(_in_group(org, input.group, p) for p in batch)))
    except BACKEND_NOT_NOW:
        metrics.record_members_in("unavailable")
        raise
    except Exception as e:  # an unread membership answers nothing
        metrics.record_members_in("unavailable")
        raise BackendUnavailableError(
            "membership could not be read; retry", reason="membership_unreadable", retry_after_s=5
        ) from e
    unresolved = sum(1 for f in found if f is None)
    all_members = all(found)
    metrics.record_members_in("all" if all_members else "not_all")
    return IdentityMembersInOutput(all_members=all_members, unresolved=unresolved)
