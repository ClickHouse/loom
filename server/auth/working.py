"""A bot's working namespace in the runs it makes for a person and in its own reads for an
audience (docs/architecture/labels.md).

A namespace whose `working_for` names a bot, and which carries a default label, is that
bot's working namespace. In a delegated run of the bot (a person's delegation token) or a
strict acting-for run (the bot acting for a person as that person's delegation would), the
gate admits the working namespace at the bot's own role, at most writer, whatever the
person or the audience holds there (`working_admits`, the head of
`authz._check_authorized_claims`). A delegation token carries that role in a claim of its
own (`ns_working`), which no other check reads, so it admits nothing where the rule does
not apply; a strict run takes it from its bot's own token's claim. Its rows stay
label-checked: the gate's label step still runs after it, so the namespace's default label
must be read by the person within the consent and the bot's roles, and by the audience,
and its labelled rows need every label namespace.

The bot's own token, or one of its agents', reading for an audience that narrows it (a
headless run that answers a group, say) keeps its own check there: the audience step
alone leaves the working namespace to the label step (`audience_spares`), at most writer,
so the audience reads the namespace's rows exactly where it reads its default label and
every label namespace of a row. What the bot's own check refuses stays refused: an
audience only narrows.

A person's own token, another bot, an attribution run and a check by `authz.claims_reach`
never take the rule. A restricted namespace, a repository, a shadow, a reserved name and a
personal collection are never working namespaces: their gates need a grant or a join the
bot's role does not stand in for. A collection is admitted only through the bot's own live
grant there, capped by the token's claim.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final

from server.auth import namespace_labels, reach, sharing
from server.auth.directory import ClassificationUnavailable, directory
from server.auth.fail_closed import note_unreadable
from server.core import naming
from server.core.logging_config import log_value
from server.core.principals import bot_of
from server.operations.base import Role, grant_rank, rank_role

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo, AuthorizationClaims

log = logging.getLogger(__name__)

# A delegated run never administers its working namespace: an admin there could change
# its default label and lift the label check.
WORKING_ROLE_CAP: Final = Role.WRITER

# Whether each (org, namespace) the rule asked about is a repository, read once per request:
# a run's request checks its working namespace at several steps. Bound for each request's
# token (`context.set_current_auth`); None elsewhere, where each check reads.
repository_memo: ContextVar[dict[tuple[str, str], bool] | None] = ContextVar(
    "loom_working_repositories", default=None
)


def _run_bot(auth: AuthorizationClaims) -> str:
    """The registered name of the bot whose delegated or strict run the bound request is,
    when `auth` is that run's principal (its acting party is the bot or one of its
    agents); '' otherwise."""
    bound = reach.current()
    if bound is None or bound.mode not in ("delegated", "strict") or not bound.bot:
        return ""
    return bound.bot if bot_of(auth.act or auth.impersonated_by) == bound.bot else ""


def _own_bot(auth: AuthorizationClaims) -> str:
    """The registered name of the bot whose own read for an audience that narrows it the
    bound request is, when `auth` is that request's token (the bot's own or one of its
    agents'); '' otherwise."""
    bound = reach.current()
    if bound is None or bound.mode != "own" or not bound.bot or not bound.narrowed:
        return ""
    return bound.bot if bot_of(auth.subject) == bound.bot else ""


def _may_work(namespace: str) -> bool:
    """Whether `namespace` may be a working namespace by its name alone (no I/O): no
    reserved name, shadow or personal collection."""
    return not (
        naming.is_reserved_name(namespace)
        or naming.is_shadow(namespace)
        or sharing.is_personal(namespace)
    )


async def _repository(org: str, namespace: str) -> bool:
    """Whether `namespace` is a repository, configured or registered, a registered one
    counting even while code self-service is off, read once per request
    (`repository_memo`); True when the registry cannot be read, noted for the check and not
    kept, so the rule then admits nothing there."""
    memo, key = repository_memo.get(), (org, namespace)
    if memo is not None and key in memo:
        return memo[key]
    try:
        found = await directory().is_repository(org, namespace, self_service_off_too=True)
    except ClassificationUnavailable:
        note_unreadable()
        return True
    if memo is not None:
        memo[key] = found
    return found


async def _working(org: str, names: Iterable[str], bot: str) -> list[str]:
    """Those of `names`, in order, that are working namespaces of `bot` now: by name
    (`_may_work`), their `working_for` names the bot, they carry a default label, and they
    are neither restricted nor a repository. The label settings come from the org's cached
    value (`namespace_labels.settings_of`), so a check sends no statement for them; the
    restricted set and the repository registry are read only for a name that passes them.
    Raises `LabelStateUnavailable` when the label settings cannot be read."""
    from server.auth import authz  # authz imports this module

    candidates = [ns for ns in names if _may_work(ns)]
    if not candidates:
        return []
    settings = await namespace_labels.settings_of(org, candidates)
    return [
        ns
        for ns in candidates
        if bot in settings[ns].working_for
        and settings[ns].default_label
        and not await authz.may_be_restricted(org, ns)
        and not await _repository(org, ns)
    ]


def _claimed_role(
    auth: AuthorizationClaims, org: str, namespace: str, *, write: bool
) -> Role | None:
    """The most the run's token lets the working rule admit on `namespace`: a delegation
    token's `ns_working` entry, and a strict run's own token's claim (`write`: its write
    claim, `delegation.ceiling_role`)."""
    if auth.act:
        entry = next((role for ns, role in auth.working_roles if ns == namespace), None)
        return rank_role(grant_rank(entry))
    from server.auth.delegation import ceiling_role  # delegation imports authz

    return ceiling_role(auth, org, namespace, write=write)


async def _working_bot(auth: AuthorizationClaims, org: str, namespace: str) -> str:
    """The bot of the bound run (`_run_bot`) when `namespace` is one of its working
    namespaces now; '' otherwise. Raises `LabelStateUnavailable` when the label settings
    cannot be read."""
    bot = _run_bot(auth)
    if not bot or auth.org != org or not await _working(org, [namespace], bot):
        return ""
    return bot


async def _capped(org: str, namespace: str, bot: str, claimed: Role | None) -> Role | None:
    """`claimed` at most `WORKING_ROLE_CAP`, and on a collection at most `bot`'s own live
    grant there, through the tree; None for no claim. Raises the grant read's error on a
    collection."""
    if claimed is not None and sharing.is_collection(namespace):
        from server.auth import machines  # machines imports authz

        # A collection is reached only through grants: the bot's own, through the tree.
        granted = await sharing.granted_role(org, machines.subject(bot), namespace)
        claimed = None if granted is None else min(claimed, granted)
    return None if claimed is None else min(claimed, WORKING_ROLE_CAP)


async def working_role(
    auth: AuthorizationClaims, org: str, namespace: str, *, write: bool
) -> Role | None:
    """The bot's own role on `namespace`, at most `WORKING_ROLE_CAP`, when the bound
    request is a delegated or strict run of a bot that the namespace works for; None
    otherwise. The role is the token's claim (`_claimed_role`), and on a collection also
    the bot's own live grant there, through the tree. Raises `LabelStateUnavailable` when
    the label state cannot be read, and the grant read's error on a collection."""
    bot = await _working_bot(auth, org, namespace)
    if not bot:
        return None
    return await _capped(org, namespace, bot, _claimed_role(auth, org, namespace, write=write))


async def working_admits(
    auth: AuthorizationClaims | None, required_role: Role, org: str | None, namespace: str | None
) -> bool:
    """Whether the working rule admits `auth` on (org, namespace) at `required_role`.
    Before it admits, it runs the checks that precede every role decision
    (`authz.check_preamble`), so it widens nothing they refuse. A person's own token, auth
    off, a check with no target and one above `WORKING_ROLE_CAP` never take it."""
    if auth is None or not auth.creator or org is None or namespace is None:
        return False
    if required_role > WORKING_ROLE_CAP:
        return False
    role = await working_role(auth, org, namespace, write=required_role > Role.VIEWER)
    if role is None or role < required_role:
        return False
    from server.auth import authz  # authz imports this module

    await authz.check_preamble(auth, required_role, org, namespace)
    if log.isEnabledFor(logging.DEBUG):
        log.debug(
            "working namespace %s/%s admitted to a run of %s",
            log_value(org),
            log_value(namespace),
            log_value(auth.act or auth.impersonated_by),
        )
    return True


async def own_working(auth: AuthorizationClaims, org: str, names: Iterable[str]) -> list[str]:
    """Those of `names`, in order, that are working namespaces of the bot whose own read
    for a narrowing audience the bound request is (`_own_bot`): the audience leaves them to
    the label step. Empty for any other request. Raises `LabelStateUnavailable` when the
    label settings cannot be read."""
    bot = _own_bot(auth)
    if not bot or auth.org != org:
        return []
    return await _working(org, names, bot)


async def audience_spares(
    auth: AuthorizationClaims | None, required_role: Role, org: str, namespace: str
) -> bool:
    """Whether the gate's audience step leaves `namespace`, which the caller's own check
    admitted, to the label step: a check at most `WORKING_ROLE_CAP` of a working namespace
    of the bot whose own read the bound request is (`own_working`). Raises as `own_working`
    does."""
    if auth is None or required_role > WORKING_ROLE_CAP:
        return False
    return bool(await own_working(auth, org, [namespace]))


async def working_namespaces(auth: AuthInfo, org: str) -> list[str]:
    """The working namespaces of the bot whose delegated or strict run is bound, in order:
    among a delegation token's `ns_working` entries, or the names a strict run's own token
    claims (`context.named_claims`), and for a claim that holds `*` every namespace that
    works for the bot (`namespace_labels.working_for_bot`). The caller's gate decides the
    run's role on each (`working_role`)."""
    from server.auth.context import named_claims  # context imports this module

    bot = _run_bot(auth)
    if not bot or auth.org != org:
        return []
    if auth.act:
        return await _working(org, [ns for ns, _ in auth.working_roles], bot)
    names = named_claims(auth, org)
    if "*" in auth.namespaces:
        names += [ns for ns in await namespace_labels.working_for_bot(org, bot) if ns not in names]
    return await _working(org, names, bot)


async def listing_role(auth: AuthorizationClaims, org: str, namespace: str) -> Role | None:
    """The highest role the working rule admits the bound run at on `namespace`, for a
    listing that shows it: its write role, else viewer where the rule admits a read; None
    where the rule does not apply. The rule's reads run once. Raises as `working_role`
    does."""
    bot = await _working_bot(auth, org, namespace)
    if not bot:
        return None
    claimed = _claimed_role(auth, org, namespace, write=True)
    if claimed is None and _claimed_role(auth, org, namespace, write=False) is not None:
        claimed = Role.VIEWER  # a strict run whose write claim leaves the namespace out
    return await _capped(org, namespace, bot, claimed)


async def exchange_roles(org: str, bot: str, roles: Mapping[str, str]) -> dict[str, str]:
    """A delegation token's `ns_working` entries for `bot`: each of the bot's live `roles`
    (namespace to role) on a namespace that works for it, at most `WORKING_ROLE_CAP`,
    whatever the consent records there. Only the working rule reads them, so where it does
    not apply (a build a release behind, a namespace that left the rule) they admit
    nothing. Raises `LabelStateUnavailable` when the label state cannot be read; a
    restricted set or repository registry that cannot be read is noted
    (`fail_closed.unreadable`) and leaves the namespace out."""
    held = {
        ns: role for ns, name in roles.items() if (role := rank_role(grant_rank(name))) is not None
    }
    return {
        ns: min(held[ns], WORKING_ROLE_CAP).name.lower()
        for ns in await _working(org, list(held), bot)
    }


__all__ = [
    "WORKING_ROLE_CAP",
    "audience_spares",
    "exchange_roles",
    "listing_role",
    "own_working",
    "repository_memo",
    "working_admits",
    "working_namespaces",
    "working_role",
]
