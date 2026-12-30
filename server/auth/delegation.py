"""One delegation policy for every token minted from another token.

A child gets requested ∩ the parent token's ceiling ∩ the creator's live
grants, never more; for a per-namespace child of a primary flat parent the
ceiling on a standard namespace is the grant itself (`is_primary`). On a
collection the creator's grants are read as the gate's creator cap reads them
(`creator_role`). The rules and the recheck on every request are in
docs/guides/tokens-and-grants.md (Delegated tokens). `loom mint-token` holds
the signing secret and is not a delegation.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException

from server.auth import authz, sharing
from server.auth import jwt as jwt_mod
from server.auth.bearer import refused_token
from server.auth.bot_flags import NO_FLAGS, BotFlags, to_claim
from server.auth.fail_closed import gather_noted, note_unreadable, unreadable
from server.auth.jwt import REVOKED_PRINCIPAL_NEXT, AuthInfo, AuthorizationClaims, TokenError
from server.core import pg, pg_grants, pg_mirrors
from server.core.errors import cut_text
from server.core.grant_sql import GRANT_RANK_SQL, LIVE_GRANT
from server.core.listed_names import quoted_name, quoted_scope
from server.core.logging_config import log_value
from server.core.pg_registry import each_spelling, equals, folded
from server.core.ttl_cache import TtlCache
from server.observability.metrics import record_auth_refusal
from server.operations.base import Role, grant_rank, rank_role
from server.settings import settings

log = logging.getLogger(__name__)

# A delegated token without an explicit TTL lives this long.
DEFAULT_TTL_DAYS = 90
# The longest parent chain a token may carry.
MAX_CHAIN_DEPTH = 8
# The most characters of an unknown role's entry its refusal repeats.
_ROLE_SHOWN_CHARS = 64  # not a setting: a wire bound of the refusal
# The creator's grants one mint reads at once, each holding a connection: an assistant
# answer's token names up to 100 namespaces.
# not a setting: one mint's fan-out; the ClickHouse and Postgres pools bound the total
_GRANT_READS_AT_ONCE = 8


@dataclass(frozen=True)
class Delegated:
    """What `delegate` allows: the claims to mint the child with."""

    org: str
    namespaces: list[str]
    roles: list[str]
    ns_roles: dict[str, str] | None
    write_namespaces: list[str] | None
    read_scope: str
    read_user_id: str
    ttl_seconds: int | None  # None: never expires
    parents: list[str]
    parent_subjects: list[str]
    parent_iats: list[int]
    creator: str
    is_service_account: bool
    # Where a list token's unaddressed calls save (the `saves_to` claim); '' = none
    # recorded. `delegate` carries the parent's; the mint routes settle it
    # (`token_saves_to.saves_to_target`).
    saves_to: str = ""
    # The parent's bot flags: a child narrows as its bot does.
    bot_flags: BotFlags = NO_FLAGS
    # The parent's `ceiling_bound`: a child of a strict bot's call reads within its roles.
    ceiling_bound: bool = False
    # A delegation token's bot and consent (`AuthorizationClaims.act`): its child reads for
    # the same bot under the same consent, and ends with it.
    act: str = ""
    delegation_id: str = ""
    # A group consent's group: a child keeps the per-request check of the person's
    # membership.
    delegation_group: str = ""
    # The parent's bound audience (`aud_principal`): a child never reads for a wider one.
    aud_principal: str = ""
    # The kind of credential the child is (the `ck` claim, `principals.CREDENTIAL_KINDS`),
    # which decides the label rules its writes follow.
    credential_kind: str = ""

    @property
    def ttl_days(self) -> int:
        """The TTL in whole days, rounded up; 0 for a token that never expires."""
        return math.ceil(self.ttl_seconds / 86400) if self.ttl_seconds else NEVER

    def expires_at(self, now: datetime) -> datetime | None:
        """When a token minted at `now` expires; None if never."""
        return None if self.ttl_seconds is None else now + timedelta(seconds=self.ttl_seconds)

    def mint(
        self,
        subject: str,
        *,
        jti: str | None = None,
        consumer: str | None = None,
        capture_origin: str | None = None,
        reads_as_creator: bool = False,
        live_accounts: bool = False,
        reads_as_bot: bool = False,
        session_protection: bool = False,
        answer_mirrors: bool = False,
        traffic_class: str | None = None,
        impersonated_by: str = "",
    ) -> str:
        """The child token for `subject`. `impersonated_by` is an assistant answer's alone:
        the bot whose call for `subject` the answer serves (`jwt._impersonated_by_claim`),
        which no other child carries."""
        return jwt_mod.mint_token(
            subject=subject,
            org=self.org,
            namespaces=self.namespaces,
            roles=self.roles,
            write_namespaces=self.write_namespaces,
            ns_roles=self.ns_roles,
            ttl_seconds=self.ttl_seconds,
            is_service_account=self.is_service_account,
            read_scope=self.read_scope or None,
            read_user_id=self.read_user_id or None,
            consumer=consumer,
            capture_origin=capture_origin,
            jti=jti,
            parents=self.parents,
            parent_subjects=self.parent_subjects,
            parent_iats=self.parent_iats,
            creator=self.creator,
            reads_as_creator=reads_as_creator,
            live_accounts=live_accounts,
            reads_as_bot=reads_as_bot,
            session_protection=session_protection,
            answer_mirrors=answer_mirrors,
            saves_to=self.saves_to or None,
            traffic_class=traffic_class,
            bot_flags=to_claim(self.bot_flags),
            ceiling_bound=self.ceiling_bound,
            act=self.act or None,
            delegation_id=self.delegation_id or None,
            delegation_group=self.delegation_group,
            aud_principal=self.aud_principal,
            credential_kind=self.credential_kind,
            impersonated_by=impersonated_by,
        )

    def as_auth(self, subject: str) -> AuthInfo:
        """The identity a token minted for `subject` verifies as, without
        verifying it (no revocation list needed)."""
        return AuthInfo(
            subject=subject,
            org=self.org,
            namespaces=tuple(self.namespaces),
            write_namespaces=tuple(self.write_namespaces or ()),
            ns_roles=tuple((self.ns_roles or {}).items()),
            roles=tuple(Role[name.upper()] for name in self.roles),
            is_service_account=self.is_service_account,
            read_scope=self.read_scope,
            read_user_id=self.read_user_id,
            parents=tuple(self.parents),
            parent_subjects=tuple(self.parent_subjects),
            parent_iats=tuple(self.parent_iats),
            creator=self.creator,
            saves_to=self.saves_to,
            bot_flags=self.bot_flags,
            ceiling_bound=self.ceiling_bound,
            act=self.act,
            delegation_id=self.delegation_id,
            delegation_group=self.delegation_group,
            aud_principal=self.aud_principal,
            credential_kind=self.credential_kind,
        )

    def writes(self, namespace: str) -> bool:
        """Whether a token minted from this may write new rows in `namespace`."""
        role = ceiling_role(self.as_auth(""), self.org, namespace, write=True)
        return namespace in self.namespaces and role is not None and role >= Role.WRITER

    def writable_namespaces(self) -> frozenset[str]:
        """The listed namespaces `writes` answers for, read in one pass: one identity,
        and each name asked once of a set or of the `ns_roles` map. The rule is
        `ceiling_role` at write for an identity of this claim's own org."""
        auth = self.as_auth("")
        listed = frozenset(self.namespaces)
        write_claim = auth.write_namespaces
        inside = (
            listed if not write_claim or "*" in write_claim else listed.intersection(write_claim)
        )
        if auth.has_ns_roles():
            ns_roles = self.ns_roles or {}
            return frozenset(
                ns
                for ns in inside
                if (role := authz.grant_role(ns_roles.get(ns))) is not None and role >= Role.WRITER
            )
        flat = max(auth.wielded_roles, default=None)
        if flat is None or flat < Role.WRITER:
            return frozenset()
        # `ceiling_role` reads no claim of a primary flat token, which writes by its
        # subject's grants.
        return inside if auth.creator else listed


def _refuse(message: str) -> HTTPException:
    return HTTPException(status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": message})


class NothingToDelegate(HTTPException):
    """403 AUTH_INSUFFICIENT: no requested namespace is left to delegate. A type of its
    own, so a caller that leaves refused names out (`skip_refused`) can tell it from a
    refusal of the parent."""

    def __init__(self) -> None:
        refusal = _refuse("cannot delegate access to any of the requested namespaces")
        super().__init__(refusal.status_code, refusal.detail)


async def _refuse_a_revoked_parent(parent: AuthInfo, issued_at: int, tokens: list[str]) -> None:
    """401 when ClickHouse says `parent` is revoked, judged as the gate judges it
    (`jwt._check_revoked`): this replica's snapshot may not have the revocation
    yet, and a child minted meanwhile would be dead at the gate but listed live,
    holding its name. `tokens`: its ancestor tokens and itself. A revocation
    landing between this read and the child's save leaves the child dead at the
    gate but listed live, a window of a few round trips."""
    from server.auth import revocation

    chain = zip(parent.parent_subjects, parent.parent_iats, strict=True)
    judged = [(parent.subject, issued_at), *chain]
    judged.append((parent.creator or parent.subject, min(iat for _, iat in judged)))
    subjects = sorted({s for s, _ in judged} | set(tokens))
    cut = await revocation.cutoffs(subjects, org=revocation.token_scope(parent.org))
    by_subject = any(s in cut and revocation.kills(cut[s], iat) for s, iat in judged)
    # The sign-in session, first-party too (a logout ends it), owed revocations included.
    ended = bool(parent.session_id) and await revocation.revoked_outright(parent.session_id)
    if by_subject or any(t in cut for t in tokens) or ended:
        refused = TokenError(
            f"this token or one it was made from is revoked{REVOKED_PRINCIPAL_NEXT}",
            reason="revoked",
        )
        record_auth_refusal(refused, transport="http")
        raise refused_token(refused)


# Asks for a token that never expires: 0, in seconds and in days alike.
NEVER = 0


async def delegate(
    parent: AuthInfo,
    *,
    org: str,
    requested: dict[str, str | None],
    scoped: bool,
    ttl_seconds: int | None,
    is_service_account: bool,
    credential_kind: str = "",
    ends_with_session: bool = False,
    skip_refused: bool = False,
) -> Delegated:
    """The child `parent` may mint in `org`. `requested` maps each namespace,
    in read-priority order, to the role asked for there; None asks for the
    highest the parent and the creator allow. `"*"` (flat only) asks for
    whatever the creator holds live. `scoped` mints an `ns_roles` token;
    otherwise a flat token whose one role is the lowest role allowed on any
    requested namespace, a role-less name beside `*` counting at the parent's
    ceiling (`_flat_role`). The caller lists the child where its owner can revoke
    it (`loom.service_accounts`). `ends_with_session` also names a first-party
    sign-in session among the child's `parents`, so the child ends at sign-out as
    a third-party client's always does (the assistant's per-answer token). A list
    child that may write its parent's `saves_to` namespace saves there too.
    `credential_kind`: the kind of credential the child is (the `ck` claim).
    `skip_refused` leaves out a requested namespace the parent or the creator may not
    delegate instead of refusing it (the assistant's answer set, which counts what is
    left out). Raises 403 AUTH_INSUFFICIENT naming what was refused, and
    `NothingToDelegate` when nothing is left to delegate."""
    child_org = _child_org(parent, org)
    if parent.is_service_account and not is_service_account:
        raise _refuse("a service-account token can only mint service-account tokens")
    if parent.act and is_service_account:
        # A child keeps the bot and the consent, which name the person as its subject.
        raise _refuse("a token a bot holds for a person mints no service-account token")
    parents = [*parent.parents, parent.token_id] if parent.token_id else list(parent.parents)
    if parent.session_id and (ends_with_session or not parent.first_party):
        # A third-party client's session, or a first-party one asked for: what it
        # mints ends when the session is revoked, not when the access token runs out.
        parents.append(parent.session_id)
    if len(parents) > MAX_CHAIN_DEPTH:
        # Counts the ancestor tokens and the session when one is named.
        raise _refuse(f"a delegation chain is limited to {MAX_CHAIN_DEPTH} ancestors")
    if scoped and "*" in requested:
        raise _refuse("a per-namespace token cannot name '*'")
    if parent.issued_at is None:
        # The child's revocation check needs the parent's age (jwt.parent_iats).
        raise _refuse("the parent token carries no issue time")
    await _refuse_a_revoked_parent(parent, parent.issued_at, parents)
    creator = parent.creator or parent.subject
    roles = await _allowed_roles(parent, child_org, creator, requested, scoped, skip_refused)
    if scoped:
        ns_roles: dict[str, str] | None = {ns: r.name.lower() for ns, r in roles.items()}
        flat: list[str] = []
    else:
        ns_roles = None
        flat = [_flat_role(parent, child_org, requested, roles).name.lower()]
    child = Delegated(
        org=child_org,
        namespaces=list(roles),
        roles=flat,
        ns_roles=ns_roles,
        write_namespaces=list(parent.write_namespaces) if parent.write_namespaces else None,
        read_scope=parent.read_scope,
        read_user_id=parent.read_user_id,
        ttl_seconds=_child_ttl(parent, ttl_seconds),
        parents=parents,
        parent_subjects=[*parent.parent_subjects, parent.subject],
        parent_iats=[*parent.parent_iats, parent.issued_at],
        creator=creator,
        is_service_account=is_service_account,
        bot_flags=parent.bot_flags,
        ceiling_bound=parent.ceiling_bound,
        act=parent.act,
        delegation_id=parent.delegation_id,
        delegation_group=parent.delegation_group,
        aud_principal=parent.aud_principal,
        credential_kind=credential_kind,
    )
    # A `*` token records no target (`token_saves_to`); a child that keeps `*` (a parent
    # `_expand_wildcard` does not narrow) takes none from its parent either.
    if parent.saves_to and "*" not in child.namespaces and child.writes(parent.saves_to):
        return replace(child, saves_to=parent.saves_to)
    return child


def _flat_role(
    parent: AuthInfo, org: str, requested: dict[str, str | None], roles: dict[str, Role]
) -> Role:
    """The lowest role allowed on any named namespace; beside `*`, a role-less name
    counts at the parent's ceiling, since the creator's live grants cap each call
    (docs/guides/tokens-and-grants.md, Delegated tokens)."""
    if "*" not in requested:
        return min(roles.values())

    def counted(ns: str) -> Role:
        # A namespace `*` expanded into carries the role asked for on `*`.
        if requested.get(ns, requested["*"]) is not None:
            return roles[ns]
        ceiling = ceiling_role(parent, org, ns)
        assert ceiling is not None  # `_allowed_roles` dropped every namespace without one
        return ceiling

    flat = min(counted(ns) for ns in roles)
    # A role asked for on `*` also caps the names beside it that asked for none.
    star = delegable_role(requested["*"])
    return flat if star is None else min(flat, star)


def _child_org(parent: AuthInfo, org: str) -> str:
    """A child lives in its parent's own org: a `*` parent claims no org's namespaces
    (`claims_org`), so it mints no child."""
    if not parent.claims_org(org):
        raise _refuse(
            f"cannot mint a token for org {quoted_name(org)} from org {quoted_name(parent.org)}"
        )
    return org


def _child_ttl(parent: AuthInfo, ttl_seconds: int | None) -> int | None:
    """The child's TTL in seconds (None: never expires): the one asked for, else the
    default. A child never outlives its parent. A session of Loom's own sign-in
    (`first_party`: `loom login`, the dashboard) has an access token that lives an hour
    and the next refresh replaces it, so its children take what was asked: they are what
    the person made for agents and CI, outlive the session (a logout, a lost refresh
    answer), and are revoked one by one or with the person; one asked to end with the
    session (`ends_with_session`) still takes what was asked, and a sign-out ends it. A
    third-party MCP client's session gets no such reach: its children end with its
    access token, or sooner with the session (`delegate` names it in their `parents`)."""
    ttl = DEFAULT_TTL_DAYS * 86400 if ttl_seconds is None else ttl_seconds
    never = ttl == NEVER
    if (parent.session_id and parent.first_party) or parent.expires_at is None:
        return None if never else ttl
    left = parent.expires_at - int(time.time())
    if left <= 0:
        raise _refuse("the parent token has expired")
    if never:
        raise _refuse(
            "a token that expires cannot make one that never does; only a `loom login` "
            "or dashboard sign-in session can"
        )
    return min(ttl, left)


async def _allowed_roles(
    parent: AuthInfo,
    org: str,
    creator: str,
    requested: dict[str, str | None],
    scoped: bool,
    skip_refused: bool = False,
) -> dict[str, Role]:
    """The role the child gets on each namespace. A namespace the caller named
    and may not have is refused, or with `skip_refused` left out; one that came from
    expanding `*` over a narrow parent's list is left out. A scoped child asking to write
    a namespace needs the parent to be able to write it; one naming no role
    there gets at most viewer."""
    expanded = _expand_wildcard(parent, requested)
    grants = await _creator_grants(org, expanded, creator)
    out: dict[str, Role] = {}
    for ns, asked in expanded.items():
        want = delegable_role(asked)
        writes = scoped and want is not None and want >= Role.WRITER
        allowed = ceiling_role(parent, org, ns, write=writes)
        if ns != "*":
            grant = grants[ns]
            if scoped and is_primary(parent) and not await authz.may_be_restricted(org, ns):
                allowed = grant
            else:
                # A flat child keeps the parent's cap: its one role also
                # answers ops that name no namespace.
                allowed = _lower(allowed, grant)
        if allowed is None or (want is not None and want > allowed):
            if ns not in requested or skip_refused:
                continue
            asked_for = want.name.lower() if want else "access"
            raise _refuse(f"cannot delegate {asked_for} on {quoted_name(ns)}")
        if scoped and want is None and ceiling_role(parent, org, ns, write=True) is None:
            # The parent can't write here, so neither can the child: say viewer.
            allowed = min(allowed, Role.VIEWER)
        out[ns] = want or allowed
    if not out:
        raise NothingToDelegate()
    return out


async def creator_role(org: str, namespace: str, creator: str) -> Role | None:
    """The role `creator` holds on `namespace` through grants alone, no token counted. On a
    collection, the rule the gate's creator cap reads (`authz.subject_grant_role`): its own,
    its groups' and everyone's grants there or on a collection above, and a public grant
    there at viewer. Elsewhere its direct grant (`authz.grant_role_for`, through the
    request's memo of it that the gate fills for a delegated token), so a service
    account's inheritance from its own creator does not count. A read that fails answers
    None, noted: the namespace is refused, never admitted."""
    if not sharing.is_collection(namespace):
        return await authz.creator_grant(org, namespace, creator)
    try:
        return await authz.subject_grant_role(org, namespace, creator)
    except Exception as e:  # noqa: BLE001 — an unreadable grant refuses, never admits
        log.warning(
            "collection grants of %s on %s not read: %s",
            log_value(creator),
            quoted_scope(org, namespace),
            log_value(e),
        )
        note_unreadable()
        return None


async def _creator_grants(
    org: str, namespaces: Iterable[str], creator: str
) -> dict[str, Role | None]:
    """The creator's role on each of `namespaces` but `*`, None where it holds none or the
    read failed (`creator_role`). The reads run side by side, at most
    `_GRANT_READS_AT_ONCE` at once, so a child over many namespaces waits for a few reads,
    not one after another."""
    names = [ns for ns in namespaces if ns != "*"]
    roles = await gather_noted(
        _GRANT_READS_AT_ONCE, (creator_role(org, ns, creator) for ns in names)
    )
    return dict(zip(names, roles, strict=True))


def _expand_wildcard(parent: AuthInfo, requested: dict[str, str | None]) -> dict[str, str | None]:
    """`*` stays dynamic only under a parent whose own reach is dynamic: a
    primary flat token (login, OAuth) or a delegated token whose claim is
    `*`. Under a narrower parent it becomes that parent's namespace list."""
    if "*" not in requested:
        return requested
    narrow = parent.has_ns_roles() or (bool(parent.creator) and "*" not in parent.namespaces)
    if not narrow:
        return requested
    out = {ns: role for ns, role in requested.items() if ns != "*"}
    for ns in parent.namespaces:
        if ns != "*" and ns not in out:
            out[ns] = requested["*"]
    return out


def delegable_role(name: str | None) -> Role | None:
    """The grant role `name` names as written (None for None), read through
    `grant_rank` as the grant ranks are. 403 for an org-wide role in any
    spelling, which is never delegated; 422 for any other name, a grant role
    in another case or with white space around it included."""
    if name is None:
        return None
    role = rank_role(grant_rank(name))
    if role is not None:
        return role
    named = Role.__members__.get(name.strip().upper())
    if named is not None and named > Role.ADMIN:
        raise _refuse(f"{named.name.lower()} is never delegated")
    # The entry is the caller's text: cut, so the refusal stays one short line.
    shown = cut_text(name, _ROLE_SHOWN_CHARS)
    raise HTTPException(
        status_code=422,
        detail={
            "code": "VALIDATION_FAILED",
            "message": f"unknown role {shown!r}: a role must be viewer | writer | admin",
        },
    )


def is_primary(token: AuthInfo) -> bool:
    """A flat token minted from no other: Loom's own sign-in, or
    `loom mint-token` with `--roles`. Its flat role is a platform role, not
    its role on a namespace: the gate admits it to a standard namespace on
    the subject's grant alone (`authz.check_authorized`), so a scoped child
    takes that grant there; a platform admin's own authority over every
    standard namespace (`authz._platform_covers`) is never delegated either. A
    restricted namespace needs the role from the token too (`_check_restricted`),
    so the token role stays a cap there."""
    return not token.has_ns_roles() and not token.creator


def _lower(a: Role | None, b: Role | None) -> Role | None:
    if a is None or b is None:
        return None
    return min(a, b)


def ceiling_role(
    token: AuthorizationClaims, org: str, namespace: str, *, write: bool = False
) -> Role | None:
    """The most `token` itself allows on `namespace`, at most admin. A scoped
    token's `ns_roles` entry; a delegated flat token's role where its claim
    covers the namespace (`write`: and its write claim, which a child inherits
    whole from its parent); a primary flat token's role anywhere, since it reads
    through its subject's grants by design. A write also stays inside a scoped
    token's `ns_write` claim when it has one."""
    if token.has_ns_roles():
        if write and token.write_namespaces and not token.can_write(org, namespace):
            return None
        return token.effective_role(org, namespace)
    flat = max(token.wielded_roles, default=None)
    if flat is None:
        return None
    if token.creator:
        if not token.can_access(org, namespace):
            return None
        if write and not token.can_write(org, namespace):
            return None
    return min(flat, Role.ADMIN)


def write_ceiling(token: AuthorizationClaims, org: str, namespace: str) -> Role | None:
    """The most `token` itself allows for a write on `namespace`: `ceiling_role` at write,
    and the token's write claim (`ns_write`) holds the namespace when it has one, a
    primary token's included."""
    if token.write_namespaces and not token.can_write(org, namespace):
        return None
    return ceiling_role(token, org, namespace, write=True)


@dataclass(frozen=True)
class _Account:
    """What the creator's rows in one org say about its delegated tokens."""

    active: bool
    best_grant: Role | None


# (org, creator) -> the account, kept jwt_revocation_cache_ttl_seconds from its read's
# start. Only the token's own org reaches it (authz checks the org first).
_account_active: TtlCache[tuple[str, str], _Account] = TtlCache(
    lambda: settings.jwt_revocation_cache_ttl_seconds,
    name="auth.account_active",
    maxsize=10_000,
)


async def creator_account_active(org: str, creator: str) -> bool:
    """False when the creator's account in `org` is disabled, so every token
    it delegated stops: it owns namespaces and none is active any more
    (deactivated), or it held grants and none is live (a claim release
    tombstones them and blanks the owner). A creator with neither (an
    operator subject) is not disabled. A failed read counts as disabled."""
    return (await _creator_account(org, creator)).active


async def creator_best_grant(org: str, creator: str) -> Role | None:
    """The highest live grant the creator holds on any namespace of `org`."""
    return (await _creator_account(org, creator)).best_grant


async def _creator_account(org: str, creator: str) -> _Account:
    """Cached for the revocation refresh interval; a failed read is not cached. The
    creator's accounts are those any of its spellings owns (`aliases.account_spellings`),
    and its grants the rows under the spellings that hold an account's
    (`aliases.account_grant_spellings`). A creator with no spelling but `public` holds no
    grant, and no token carries its name: it is not active, whatever namespaces it owns,
    and no statement is sent."""
    from server.auth.aliases import account_grant_spellings, account_spellings, lowered

    key = (org, creator)
    hit = _account_active.get(key)
    if hit is not None:
        return hit
    started = time.monotonic()
    try:
        subjects = await account_spellings(org, creator)
        owners, holders = lowered(subjects), lowered(account_grant_spellings(subjects))
        if not holders:
            return _Account(active=False, best_grant=None)
        if pg.enabled():
            found = await pg.fetch_rows(_PG_ACCOUNT, org, owners, holders)
            row = found[0] if found else None
        else:
            row = await _clickhouse_account(org, owners, holders)
    except Exception as e:  # noqa: BLE001 — an unreadable account counts as disabled (closed)
        log.warning(
            "account lookup failed for %s/%s: %s", log_value(org), log_value(creator), log_value(e)
        )
        note_unreadable()
        return _Account(active=False, best_grant=None)
    account = _account_from_row(row or {})
    if unreadable():  # read with only some of the creator's spellings: not kept
        return account
    _account_active.put(key, account, started=started)
    return account


async def _clickhouse_account(
    org: str, owners: list[str], holders: list[str]
) -> dict[str, Any] | None:
    """The creator's registry rows, owned under any of `owners`, and its grants, held
    under any of `holders`, counted in ClickHouse; both lists lower-cased."""
    from server.core.ch import get_client

    with pg_mirrors.reading(pg_mirrors.orgs([org])):
        row: dict[str, Any] | None = await get_client().query_one(
            f"""
                SELECT o.owned AS owned, o.owned_live AS owned_live,
                       g.granted AS granted, g.best_rank AS best_rank
                FROM (
                    SELECT count() AS owned, countIf(active = 1) AS owned_live
                    FROM loom.namespaces FINAL
                    WHERE org = {{org:String}} AND lower(owner_email) IN {{owners:Array(String)}}
                ) AS o
                CROSS JOIN (
                    SELECT countIf(status = 'active') AS granted,
                           maxIf({GRANT_RANK_SQL}, {LIVE_GRANT}) AS best_rank
                    FROM loom.namespace_grants FINAL
                    WHERE org = {{org:String}} AND lower(subject) IN {{holders:Array(String)}}
                ) AS g
                """,
            params={"org": org, "owners": owners, "holders": holders},
        )
    return row


# `_clickhouse_account` on the Postgres heads: `$2` the owners, `$3` the holders, each
# list summed over one probe of its person index per spelling (`each_spelling`).
_PG_ACCOUNT = f"""
SELECT o.owned, o.owned_live, g.granted, g.best_rank
FROM (
    SELECT coalesce(sum(p.owned), 0)::bigint AS owned,
           coalesce(sum(p.owned_live), 0)::bigint AS owned_live
    FROM {each_spelling("$2::text[]")} AS s
    CROSS JOIN LATERAL (
        SELECT count(*) AS owned, count(*) FILTER (WHERE active) AS owned_live
        FROM loom.namespaces
        WHERE org = $1 AND {equals(folded("owner_email"), "s.spelling")}
    ) AS p
) AS o
CROSS JOIN (
    SELECT coalesce(sum(p.granted), 0)::bigint AS granted,
           coalesce(max(p.best_rank), 0) AS best_rank
    FROM {each_spelling("$3::text[]")} AS s
    CROSS JOIN LATERAL (
        SELECT count(*) FILTER (WHERE status = 'active') AS granted,
               coalesce(max({pg_grants.RANK}) FILTER (WHERE {LIVE_GRANT}), 0) AS best_rank
        FROM loom.namespace_grants
        WHERE org = $1 AND lower(subject) = s.spelling
    ) AS p
) AS g
"""


def _account_from_row(row: dict[str, Any]) -> _Account:
    counts = {k: int(row.get(k) or 0) for k in ("owned", "owned_live", "granted", "best_rank")}
    best = rank_role(counts["best_rank"])
    owns_ok = counts["owned"] == 0 or counts["owned_live"] > 0
    grants_ok = counts["granted"] == 0 or best is not None
    return _Account(active=owns_ok and grants_ok, best_grant=best)


__all__ = [
    "DEFAULT_TTL_DAYS",
    "Delegated",
    "NothingToDelegate",
    "ceiling_role",
    "creator_account_active",
    "creator_best_grant",
    "creator_role",
    "delegable_role",
    "delegate",
    "is_primary",
    "write_ceiling",
]
