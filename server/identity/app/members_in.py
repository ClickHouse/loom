"""identity.members_in handler: a bot registered with audience groups asks whether every
person in a list is a member of `group`, one of the groups it is registered for, before it
answers under that group's audience.

The answer names no person and no group. Every call draws the caller's budget first, so a
probe for groups costs budget too. The registration check then reads the token and the
caller's own bot row, never anything keyed by the group asked, so every caller or group
outside the registration gets one refusal, timed alike, whether or not the group exists.
A check costs at most four reads, whatever the list's length: up to three directory
statements for all the persons not named as `user:<id>` (their accounts and the verified
aliases at their addresses, the admission of an alias found, then the other verified emails
of those accounts), and the group's members among their spellings (`sharing.listed_in`, from
the org's cached memberships under ClickHouse).
"""

from __future__ import annotations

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


def _own_org(auth: AuthInfo | None) -> str:
    """The one org the token acts in; '' for none, and for a token that spans orgs."""
    if auth is None or auth.org in ("", "*") or authz.acts_in_other_orgs(auth):
        return ""
    return auth.org


def _draw(org: str, auth: AuthInfo | None) -> None:
    """One check from the bearer's budget: a trusted caller acting for someone, or a bot
    holding a person's delegation, draws its own, not the person's."""
    per_min = settings.identity_members_in_per_minute
    bearer = (auth.impersonated_by or auth.act or auth.subject) if auth is not None else ""
    key = f"members-in:{bearer}"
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


async def _spellings(org: str, persons: list[str]) -> list[list[str] | None]:
    """The spellings group membership may hold each of `persons` under; None for one that
    names no Loom identity, or two. A provisioned `user:<id>` is its own; the others are
    every verified spelling of their account, a verified alias's person's included, read
    for the whole list at once, past a link or release another process just made. An
    address two accounts verified names neither: the person may be either, so neither's
    membership answers for them. An alias's own address is none of them: a grant through
    a group that lists it gives the person nothing."""
    users = {p for p in persons if principals.principal_id(p, principals.USER)}
    ties = await aliases.verified_ties(org, [p for p in persons if p not in users])
    return [[p] if p in users else ties.get(p) for p in persons]


async def _answer(org: str, group: str, persons: list[str]) -> IdentityMembersInOutput:
    spelled = await _spellings(org, persons)
    # Counted as the directory matches: spellings that differ in case alone are one.
    unresolved = len(
        {aliases.tie_key(p) for p, keys in zip(persons, spelled, strict=True) if keys is None}
    )
    known = [keys for keys in spelled if keys is not None]
    # One unresolved person already makes the answer false: no group read is needed.
    all_members = not unresolved and await _all_listed(org, group, known)
    return IdentityMembersInOutput(all_members=all_members, unresolved=unresolved)


async def _all_listed(org: str, group: str, known: list[list[str]]) -> bool:
    """Whether `group` lists each person under one of its spellings."""
    listed = await sharing.listed_in(org, group, {k for keys in known for k in keys})
    return all(not listed.isdisjoint(keys) for keys in known)


async def handle_members_in(input: IdentityMembersInInput) -> IdentityMembersInOutput:
    auth = current_auth()
    org = _own_org(auth)
    _draw(org, auth)
    try:
        groups = await _registered(auth, org) if input.org in ("", org) else ()
    except BACKEND_NOT_NOW:
        metrics.record_members_in("unavailable")
        raise
    if input.group not in groups:
        metrics.record_members_in("not_registered")
        raise AuthInsufficientError(NOT_REGISTERED, reason="group_not_registered")
    set_query_tag("identity.members_in")
    try:
        answer = await _answer(org, input.group, list(dict.fromkeys(input.persons)))
    except BACKEND_NOT_NOW:
        metrics.record_members_in("unavailable")
        raise
    except Exception as e:  # an unread membership answers nothing
        metrics.record_members_in("unavailable")
        raise BackendUnavailableError(
            "membership could not be read; retry", reason="membership_unreadable", retry_after_s=5
        ) from e
    metrics.record_members_in("all" if answer.all_members else "not_all")
    return answer
