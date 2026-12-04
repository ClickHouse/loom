"""grants.{invite,list_invites,cancel_invite,accept_invite} handlers.

`grants.invite` gives a person a role by what an admin knows of them. An account
that signs in under the handle or verified email is granted at once. An email no
account holds gets an invitation: a link whose secret only its hash is kept of,
emailed when the server has mail settings, which gives whoever opens it, once, the
role, under the account they sign in with. A password account's email is never
verified, so this is how a person is reached by email on a server without single
sign-on. Where sign-in is single sign-on only (`oauth_login_provider = "oidc"`), every
account's email is verified by the identity provider, so the email is granted as typed
and reaches that person at their first sign-in, with no link to pass on. A handle no
account holds is refused, so a typo is never kept as a grant for whoever signs up
under it later.

An invitation never outlasts its maker's admin: when that came from their own grant on
the namespace, accepting reads the grant again.
"""

from __future__ import annotations

import contextlib
import re
import time
from datetime import UTC, datetime
from typing import Any

from server.auth.attempts import Attempts
from server.auth.authz import grant_role_for
from server.auth.fail_closed import unreadable
from server.auth.grant_claims import invite_change
from server.core.errors import GrantWouldDowngradeError, NotFoundError, ValidationError
from server.core.principals import has_aliases, is_reserved_subject
from server.identity.api.models_grants import (
    GrantsAcceptInviteInput,
    GrantsAcceptInviteOutput,
    GrantsCancelInviteInput,
    GrantsCancelInviteOutput,
    GrantsCreateInput,
    GrantsInviteInput,
    GrantsInviteOutput,
    GrantsListInvitesInput,
    GrantsListInvitesOutput,
    _InviteEntry,
)
from server.identity.app import invite_mail
from server.identity.app.grants import (
    _enforce_code_ceiling,
    _enforce_principal_target,
    create_grant,
)
from server.identity.domain import invites as domain
from server.identity.store import grants as grants_repo
from server.identity.store import invites as invites_repo
from server.identity.store import namespaces as namespaces_repo
from server.operations.base import GRANT_ROLES, GrantRoleStr, Role, grant_rank
from server.settings import settings

# The open invitations a namespace lists.
_LISTED = 200
# Invitation emails, so that the server's mail is no relay for a namespace admin (whom any
# sign-up can make): per inviter, and per address invited. Past either the invitation is
# still made, and its link is the inviter's to pass on.
_mail_by_inviter = Attempts("invite.mail.inviter", 20, 3600)
_mail_by_address = Attempts("invite.mail.address", 3, 86400)
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_GONE = (
    "this invitation link is used, cancelled or expired, or whoever made it no longer "
    "administers the namespace: ask for a new one"
)


def _role(value: str) -> GrantRoleStr:
    """A role read back from a row written from a GrantRoleStr."""
    return next(r for r in GRANT_ROLES if r == value)


def _caller() -> str:
    from server.auth.context import current_auth

    auth = current_auth()
    return str(auth.subject) if auth is not None and auth.subject else "admin"


def _person(to: str) -> str:
    """`to` as a person's spelling, or a refusal that names the op for the others."""
    person = to.strip()
    if not has_aliases(person) or is_reserved_subject(person):
        raise ValidationError(
            "invite a person by login handle or email; grants.create grants a service account, "
            "a group or everyone"
        )
    return person


async def _held(org: str, person: str) -> str | None:
    """The subject an account signs in as for `person`: its handle, or the handle a
    verified email ties to; None when no account does."""
    from server.auth.aliases import canonical_subject

    subject = await canonical_subject(org, person)
    if subject != person or await namespaces_repo.has_account(org, person):
        return subject
    return None


async def handle_grants_invite(input: GrantsInviteInput) -> GrantsInviteOutput:
    person = _person(input.to)
    _enforce_principal_target(input.namespace, person)
    subject = await _held(input.org, person)
    if subject is not None:
        return await _granted(input, person, subject)
    if "@" not in person:
        raise NotFoundError(
            f"no account in {input.org} signs in as {person!r}: check the login handle, "
            "or invite them by email"
        )
    if not _EMAIL.fullmatch(person):
        raise ValidationError(f"{person!r} is not an email address")
    if settings.oauth_login_provider == "oidc":
        return await _granted(input, person, person)
    await _enforce_code_ceiling(input.org, input.namespace, input.role)
    if not await namespaces_repo.is_active(input.org, input.namespace):
        raise NotFoundError(
            f"{input.org}/{input.namespace} is not an active namespace: register or restore it "
            "before inviting anyone"
        )
    return await _invite(input, person.lower())


async def _granted(input: GrantsInviteInput, person: str, subject: str) -> GrantsInviteOutput:
    await create_grant(
        GrantsCreateInput(org=input.org, namespace=input.namespace, subject=person, role=input.role)
    )
    return GrantsInviteOutput(outcome="granted", role=input.role, subject=subject)


async def _recheck_maker(org: str, namespace: str, maker: str) -> bool:
    """Whether accepting reads the maker's grant again: their admin here came from it, or
    the read failed and cannot say. A maker their token made admin (a platform admin, an
    operator's token) holds no such grant, which a later read could not tell from one
    revoked."""
    role = await grant_role_for(org, namespace, maker)
    return unreadable() or (role is not None and role.value >= Role.ADMIN.value)


async def _invite(input: GrantsInviteInput, email: str) -> GrantsInviteOutput:
    secret = domain.new_secret()
    now = datetime.now(UTC)
    maker = _caller()
    invite = domain.Invite(
        org=input.org,
        namespace=input.namespace,
        invite_id=domain.invite_id(secret),
        email=email,
        role=input.role,
        created_by=maker,
        recheck_maker=await _recheck_maker(input.org, input.namespace, maker),
        created_at=now,
        expires_at=int(now.timestamp()) + settings.invite_ttl_seconds,
    )
    await invites_repo.put(invite)
    path = domain.link_path(input.org, input.namespace, secret)
    base = settings.public_base_url.strip().rstrip("/")
    url = f"{base}{path}" if base else ""
    emailed = await _may_mail(
        input.org, invite.created_by, email
    ) and await invite_mail.send_invite(
        email,
        inviter=invite.created_by,
        namespace=input.namespace,
        role=input.role,
        url=url,
        expires_at=invite.expires_at,
    )
    return GrantsInviteOutput(
        outcome="invited",
        role=input.role,
        invite_id=invite.invite_id,
        link_path=path,
        url=url,
        expires_at=datetime.fromtimestamp(invite.expires_at, UTC),
        emailed=emailed,
    )


async def _may_mail(org: str, inviter: str, email: str) -> bool:
    """Whether this invitation may be emailed: the server sends mail, and neither the
    inviter nor the address is past its limit."""
    if not invite_mail.can_send():
        return False
    return await _mail_by_inviter.allow(f"{org}/{inviter}") and await _mail_by_address.allow(email)


async def handle_grants_list_invites(input: GrantsListInvitesInput) -> GrantsListInvitesOutput:
    rows = await invites_repo.open_on(input.org, input.namespace, int(time.time()), _LISTED)
    return GrantsListInvitesOutput(
        rows=[
            _InviteEntry(
                invite_id=r.invite_id,
                email=r.email,
                role=_role(r.role),
                created_by=r.created_by,
                created_at=r.created_at,
                expires_at=datetime.fromtimestamp(r.expires_at, UTC),
            )
            for r in rows
        ]
    )


async def handle_grants_cancel_invite(input: GrantsCancelInviteInput) -> GrantsCancelInviteOutput:
    async with invite_change(input.org, input.namespace, input.invite_id):
        invite = await invites_repo.get(input.org, input.namespace, input.invite_id)
        if invite is None or not invite.is_open(int(time.time())):
            return GrantsCancelInviteOutput(cancelled=False)
        await invites_repo.put(invite.cancelled(datetime.now(UTC)))
    return GrantsCancelInviteOutput(cancelled=True)


def _accepter(org: str) -> str:
    """The signed-in person accepting: a service account, a principal or a token of
    another org is refused."""
    from server.auth.context import current_auth

    auth = current_auth()
    if auth is None or not auth.subject:
        raise ValidationError("sign in to accept an invitation")
    subject = str(auth.subject)
    if auth.is_service_account or not has_aliases(subject) or is_reserved_subject(subject):
        raise ValidationError("an invitation is accepted by a person, signed in as themselves")
    if auth.org != org:
        raise ValidationError(f"this invitation is to {org}: sign in to {org} to accept it")
    return subject


async def handle_grants_accept_invite(input: GrantsAcceptInviteInput) -> GrantsAcceptInviteOutput:
    subject = _accepter(input.org)
    invite_id = domain.invite_id(input.secret)
    async with invite_change(input.org, input.namespace, invite_id):
        invite = await invites_repo.get(input.org, input.namespace, invite_id)
        if invite is None or not invite.is_open(int(time.time())):
            raise NotFoundError(_GONE)
        if not await namespaces_repo.is_active(input.org, input.namespace):
            raise NotFoundError(_GONE)
        if not await _maker_still_admin(invite):
            raise NotFoundError(_GONE)
        # Spent under the claim, before the grant: a link never lets two people in. The
        # grant takes its own claims after this one, as `grant_claims` orders them.
        await invites_repo.put(invite.accepted(subject, datetime.now(UTC)))
    try:
        role = await _grant(invite, subject)
    except BaseException:
        # A failed put-back leaves the link used, never open twice.
        with contextlib.suppress(Exception):
            await _reopen_unless_granted(invite, subject)
        raise
    return GrantsAcceptInviteOutput(namespace=input.namespace, role=role)


async def _maker_still_admin(invite: domain.Invite) -> bool:
    """The maker still holds admin through a grant, when their admin came from one; a
    failed read refuses."""
    if not invite.recheck_maker:
        return True
    role = await grant_role_for(invite.org, invite.namespace, invite.created_by)
    return role is not None and role.value >= Role.ADMIN.value


async def _reopen_unless_granted(invite: domain.Invite, subject: str) -> None:
    """Open the link again after a failed grant, unless the grant landed before the
    failure (a lost reply, a step after the write): then it stays used. A read that
    fails raises, and the link stays used."""
    async with invite_change(invite.org, invite.namespace, invite.invite_id):
        held = await grants_repo.find_active_grant(invite.org, invite.namespace, subject)
        if held is not None and grant_rank(held.role) >= grant_rank(invite.role):
            return
        current = await invites_repo.get(invite.org, invite.namespace, invite.invite_id)
        if current is not None and (current.state, current.accepted_by) == ("accepted", subject):
            await invites_repo.put(invite)


def invite_audit_subject(input: GrantsInviteInput, response: dict[str, Any]) -> dict[str, Any]:
    """What an invitation's audit row records: who got the role, or the invitation by the
    hash it is stored under, never the address it was made for."""
    out = {
        "org": input.org,
        "namespace": input.namespace,
        "role": response["role"],
        "outcome": response["outcome"],
    }
    if response["outcome"] == "granted":
        out["subject"] = response["subject"]
    else:
        out["invite_id"] = response["invite_id"]
    return out


def accept_audit_subject(
    input: GrantsAcceptInviteInput, response: dict[str, Any]
) -> dict[str, Any]:
    """What an acceptance's audit row records, never the link's secret: the invitation
    spent, by the hash it is stored under, and the role the caller holds now."""
    return {
        "org": input.org,
        "namespace": input.namespace,
        "invite_id": domain.invite_id(input.secret),
        "role": response["role"],
    }


async def _grant(invite: domain.Invite, subject: str) -> GrantRoleStr:
    """The invitation's role for `subject`, stamped as granted by its maker; a higher
    role they hold already stands."""
    role = _role(invite.role)
    try:
        await create_grant(
            GrantsCreateInput(
                org=invite.org, namespace=invite.namespace, subject=subject, role=role
            ),
            issuer=invite.created_by,
        )
    except GrantWouldDowngradeError as e:
        return _role(e.extra["current_role"])
    return role
