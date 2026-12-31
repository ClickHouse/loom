"""grants.{invite,list_invites,cancel_invite,accept_invite} handlers, the sign-up through
an invitation link (`LinkSignups`), and the email a namespace.join request sends its
admins (`tell_admins`).

`grants.invite` gives a person a role by what an admin knows of them. A handle that owns an
active namespace of the org (an account's own, or one registered for that owner) or holds a
live grant there, or an email verified for an account, is granted at once. An email no
account holds gets an invitation link, of which Loom keeps only the secret's hash. The link
gives its role once, to whoever opens it: under the account they sign in with, or under the
account they make through it (`POST /v1/auth/self-signup` with `invite`) where the link
admits a sign-up (`_signs_up`, the answer's `signs_up`): an org admin's does, in its org,
whatever self-signup's settings say. Where the server sends mail, it emails a link that
admits a sign-up to the invited address, and any link to an address a password account of
the org signs in with. A password account's email is never verified, so this is how a person
is reached by email on a server without single sign-on. Where sign-in is single sign-on only
(`oauth_login_provider = "oidc"`), every account's email is verified by the identity
provider, so the email is granted as typed and reaches that person at their first sign-in,
with no link to pass on. Any other handle is refused, so a typo is never kept as a grant for
whoever signs up under it later. A request with no token, which only auth off serves, grants
such a handle or email as typed.

An invitation stands on its maker as a delegated token stands on its creator
(`_maker_stands`): grants that make them admin there, read as the gate reads them, or a
live org admin row of the org on any namespace but a personal collection; an active
account and no revocation of their subject or of tokens as old as the link, checked when
the link is made and again when it is accepted. An admin only a token's claim makes
cannot make one.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

import idna

from server.auth import org_connections, self_signup
from server.auth.attempts import Attempts
from server.auth.authz import account_grant_role
from server.auth.delegation import creator_account_active
from server.auth.fail_closed import reset, unreadable
from server.auth.grant_claims import invite_change
from server.auth.revocation import is_revoked
from server.auth.sharing import is_collection, is_personal
from server.core import org_admins
from server.core.ch import own_write_reads, uncounted_in_request
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.errors import (
    BackendUnavailableError,
    GrantWouldDowngradeError,
    NotFoundError,
    SelfSignupDisabledError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.principals import (
    USER,
    actor_for,
    end_user_revocation_subject,
    has_aliases,
    in_org,
    is_platform,
    is_public,
    is_reserved_subject,
    principal_id,
)
from server.core.shielded import finish_cleanup
from server.identity.api.models_grants import (
    GrantRenewalPreview,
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
from server.identity.app import mail
from server.identity.app.grants import (
    PLATFORM_BY_CREATE,
    check_grant,
    enforce_principal_target,
    listed_subject,
    public_reserved,
    refuse_past,
    store_grant,
)
from server.identity.domain import invites as domain
from server.identity.domain.grants import GrantState
from server.identity.domain.join_policy import CODE_KIND, code_role_ceiling_violation, role_word
from server.identity.store import grants as grants_repo
from server.identity.store import invites as invites_repo
from server.identity.store import namespaces as namespaces_repo
from server.observability import audit
from server.observability.budget_shape import note_budget_shape
from server.operations.base import GRANT_ROLES, GrantRoleStr, Role, grant_rank
from server.settings import settings

log = logging.getLogger(__name__)

# Invitation, notice and join-request emails, so that the server's mail is no relay for a
# namespace admin or a requester (whom any sign-up can make): per org, which more sign-ups
# do not multiply, per sender, and per mailbox. Past any of them the invitation is still
# made, and its link is the inviter's to pass on; a grant is made without its notice, and
# a request waits in the dashboard. A request counts none of their reads (`counts_apart`):
# they count the attempts of every request that mailed the org or the mailbox, other orgs'
# included.
_mail_by_org = Attempts("invite.mail.org", 100, 3600, counts_apart=True)
# Each row stores its kind, so builds N-1 and N must name this one alike to count one
# sender together.
_mail_by_sender = Attempts("invite.mail.inviter", 20, 3600, counts_apart=True)
_mail_by_address = Attempts("invite.mail.address", 3, 86400, counts_apart=True)
# The most mailboxes one join request asks: one send per mail thread, so none queues
# behind another of the request, and a bounded share of the org's hourly mail.
_MAILBOXES_ASKED = mail.THREADS
_GONE = (
    "this invitation link admits nobody now: it is used, cancelled or expired, its "
    "namespace is deleted, or its maker no longer stands behind it; ask for a new one"
)


def _role(value: str) -> GrantRoleStr | None:
    """A role read back from a row; None for one this build does not know."""
    return next((r for r in GRANT_ROLES if r == value), None)


def mail_maker(org: str) -> str:
    """Whose admin an invitation in `org` stands on, and whom any email is counted against:
    a delegated token's creator, else the caller, as it is in `org` (`in_org`)."""
    from server.auth.context import current_auth

    auth = current_auth()
    return in_org(auth, org, str(auth.creator or auth.subject)) if auth is not None else ""


def _shown_name(subject: str) -> str:
    """`subject` as an email names them: a person's handle, else "" for a service account
    acting as itself or an end user's `user:<id>`, who name nobody the reader knows. An
    invitation or notice passes `mail_maker`, so a delegated token's creator, or the
    subject an on-behalf request acts for, is named; a join request passes its requester,
    the token's own subject, so a request through a service account's delegated token
    names nobody."""
    from server.auth.context import current_auth

    auth = current_auth()
    as_itself = (
        auth is not None and auth.is_service_account and not (auth.creator or auth.impersonated_by)
    )
    return subject if has_aliases(subject) and not as_itself else ""


def _person(to: str) -> str:
    """`to` as a person's spelling, or a refusal that names the op for the others."""
    person = to.strip()
    if is_public(person):
        raise public_reserved()
    if not has_aliases(person.lower()) or is_reserved_subject(person):
        raise ValidationError(
            "invite a person by login handle or email; grants.create grants a service account "
            "or an end user's user:<id>, and on a collection a group, an agent or everyone"
        )
    return person


async def _held(org: str, person: str) -> str | None:
    """The subject an account signs in as for `person`, as stored; None when there is
    none. An email counts only through the account it is verified for: a row's
    `owner_email` and a grant's subject are whatever their writer typed. A handle counts
    when an active row is owned under it or a live grant in the org is stored under it
    (a person whose tokens Loom did not mint at sign-in has no account row): sign-up
    refuses such a name (`self_signup.refuse_empowered`), so no later account takes
    a grant meant for it."""
    from server.auth.aliases import verified_owner

    if "@" in person:
        return await verified_owner(org, person)
    return await listed_subject(org, person)


async def handle_grants_invite(input: GrantsInviteInput) -> GrantsInviteOutput:
    if is_platform(input.to.strip()):  # before `_person`, which names no platform grant
        raise ValidationError(PLATFORM_BY_CREATE)
    person = _person(input.to)
    enforce_principal_target(input.namespace, person)
    refuse_past(input.expires_at)
    subject = await _held(input.org, person)
    if subject is not None:
        # An email verified for an account is someone in the org, told where the role is.
        return await _granted(input, subject, notify=person if "@" in person else "")
    maker = mail_maker(input.org)
    if not maker:
        # A request with no token, which only auth off serves: no one signs in to accept.
        return await _granted(input, person)
    if "@" not in person:
        raise NotFoundError(
            f"no account in {quoted_name(input.org)} signs in as {person!r}: check the login "
            "handle, or invite them by email"
        )
    if not self_signup.valid_signup_email(person.lower()):
        # One plain address, so it names one recipient and keys its own mail limit.
        raise ValidationError(f"{person!r} is not an email address")
    # Where people sign in through an identity provider (the deployment's or the org's
    # own), the grant waits for their first sign-in: no password invite is sent.
    if await org_connections.sso_only(input.org):
        return await _granted(input, person)
    if input.expires_at is not None or input.reason:
        # A link carries neither, and the grant it makes would last with no reason.
        raise ValidationError(
            f"no account in {quoted_name(input.org)} holds {person!r}, so it would get an "
            "invitation link, which carries no expiry or reason: invite them without either, "
            "and set them with grants.create once they accept"
        )
    kind = await namespaces_repo.active_kind(input.org, input.namespace)
    if kind is None:
        raise NotFoundError(
            f"{input.org}/{input.namespace} is not an active namespace: register or restore it "
            "before inviting anyone"
        )
    ceiling = code_role_ceiling_violation(kind, input.role)
    if ceiling:
        raise ValidationError(ceiling, code="ROLE_CEILING")
    if input.dry_run:
        # An invitation grants nothing until it is accepted, which stamps what it widens.
        return GrantsInviteOutput(outcome="invited", role=input.role, renewal=GrantRenewalPreview())
    return await _invite(input, person.lower(), maker, kind)


async def _granted(
    input: GrantsInviteInput, subject: str, *, notify: str = ""
) -> GrantsInviteOutput:
    """Grant `subject`, and email `notify`, an address of someone in the org, where the
    role is, as the server sends mail and the mail limits allow; a request with no token
    has no inviter to count them against, and emails nobody. A grant that adds readers to
    a source read by every reader of its collection renews its acknowledgement first,
    after the grant's checks that hold no claim (`collection_wide_ack.renew_for_grant`,
    `grants.check_grant`); a dry run grants and emails nothing."""
    from server.auth.aliases import canonical_subject
    from server.knowledge.app import collection_wide_ack  # it reads the source registry

    ask = GrantsCreateInput(
        org=input.org,
        namespace=input.namespace,
        subject=subject,
        role=input.role,
        expires_at=input.expires_at,
        reason=input.reason,
    )
    await check_grant(ask)
    renewal = await collection_wide_ack.renew_for_grant(
        input.org,
        input.namespace,
        subject,
        input.role,
        op="grants.invite",
        dry_run=input.dry_run,
        preview_sha256=input.preview_sha256,
    )
    if input.dry_run:
        return GrantsInviteOutput(
            outcome="granted",
            role=input.role,
            subject=await canonical_subject(input.org, subject),
            expires_at=input.expires_at,
            **renewal.answer(),
        )
    # The answer names the subject the row is stored under: an email-shaped handle another
    # account verified moves onto that account's handle.
    granted = await store_grant(ask, checked=True)
    maker = mail_maker(input.org)
    emailed = bool(notify and maker) and await _notify(input, maker, notify.lower())
    return GrantsInviteOutput(
        outcome="granted",
        role=input.role,
        subject=granted.subject,
        expires_at=granted.expires_at,
        emailed=emailed,
        **renewal.answer(),
    )


async def _notify(input: GrantsInviteInput, maker: str, to: str) -> bool:
    if not mail.can_send():
        return False
    try:
        # Read before a mail limit counts this email, so a failed read spends none.
        kind = await namespaces_repo.active_kind(input.org, input.namespace)
        if not await _may_mail(input.org, maker, to):
            return False
        return await mail.send_notice(
            to,
            inviter=_shown_name(maker),
            namespace=input.namespace,
            role=role_word(kind, input.role),
            url=mail.link_base() + _opens(input.namespace, kind),
        )
    except Exception as e:  # noqa: BLE001 — the grant is written; its notice must not fail it
        log.warning("invite notice: not sent: %s", type(e).__name__)
        return False


async def tell_admins(
    org: str,
    namespace: str,
    *,
    kind: str,
    requester: str,
    role: str,
    admins: list[str],
    restricted: bool,
) -> None:
    """Tell up to `_MAILBOXES_ASKED` mailboxes of `admins`, the first in address order,
    that `requester` asks for `role` on `namespace`, as the server sends mail and the mail
    limits allow; on a `restricted` namespace, also that only a token whose own role there
    is admin (a repository's maintainer) decides it. The limits count the person behind
    the request (`mail_maker`), so tokens they delegate do not multiply theirs, and a
    request with no token has nobody to count them against, so it emails nobody. The
    request is on file, so nothing here fails the join.

    The admins' addresses and the limits' state are theirs and other requests': the join
    counts none of what finding whom to mail reads or writes (`ch.uncounted_in_request`),
    the attempts it records under the limits included, so its figures are the same
    whatever the other admins hold."""
    maker = mail_maker(org)
    if not admins or not maker or not mail.can_send():
        return
    url = mail.link_base() + _opens(namespace, kind)
    name, word = _shown_name(requester), role_word(kind, role)
    restricted_admin = role_word(kind, "admin") if restricted else None
    with uncounted_in_request():
        admitted = await admins_to_mail(org, maker, admins, what="join request mail")
    # Side by side, a thread each: the join waits for the slowest send, not for each in turn.
    # A failed send is logged in `_deliver`.
    await asyncio.gather(
        *(
            mail.send_request(
                to,
                requester=name,
                namespace=namespace,
                role=word,
                url=url,
                restricted_admin=restricted_admin,
            )
            for to in admitted
        )
    )


async def admins_to_mail(org: str, maker: str, admins: list[str], *, what: str) -> list[str]:
    """The login emails of `admins` that may be mailed, the first `_MAILBOXES_ASKED`
    mailboxes in address order, each admitted by the mail limits counted against `maker`.
    A failed read or limit admits nobody more and is logged under `what`: what the email
    tells is on file, so nothing here raises. The request is noted as mail work before
    the addresses are read, so its budget does not tell whether any admin holds one."""
    note_budget_shape("mail")  # the addresses' and the limits' reads, and any send
    try:
        emails = await namespaces_repo.login_emails(org, admins)
    except Exception as e:  # noqa: BLE001 — what the email tells is on file; it must not fail
        log.warning("%s: not sent: %s", what, type(e).__name__)
        return []
    admitted: list[str] = []
    seen: set[str] = set()
    # One email per mailbox, as the limits spell it, and one address at a time, so the room
    # left under a limit goes to the first addresses: attempts made side by side near a limit
    # can all be refused at its recount, and still count.
    for to in emails:
        if len(seen) == _MAILBOXES_ASKED:
            break
        try:
            box = _mailbox(to)  # raises on a domain IDNA refuses
            if box in seen:
                continue
            seen.add(box)
            if await _may_mail(org, maker, to):
                admitted.append(to)
        except Exception as e:  # noqa: BLE001 — what the email tells is on file; it must not fail
            log.warning("%s: not sent: %s", what, type(e).__name__)
    return admitted


def _opens(namespace: str, kind: str | None) -> str:
    """The dashboard path that opens `namespace`: a collection in Documents, a repository
    in Repositories, a tracker namespace on its bug board, any other in Memories."""
    name = quote(namespace, safe="")
    if is_collection(namespace):
        # every build serves /library; the page moves it to /documents
        return f"/library?collection={name}"
    if kind == CODE_KIND:
        return f"/repositories?repo={name}"
    if kind in ("tracker", "qa"):  # a tracker row can carry either, as the dashboard reads
        return f"/graph?mode=patterns&namespace={name}"
    return f"/memories?namespace={name}"


# What a maker stands on behind their link: an admin grant there, or a live org admin row.
Standing = Literal["grant", "org_admin"]


async def _maker_stands(org: str, namespace: str, maker: str, made_at: int) -> Standing | None:
    """What `maker` stands on behind a link made at `made_at` (Unix seconds), as a
    delegated token's creator stands behind it: `_maker_admin`, while neither they nor
    tokens of theirs that old are revoked. None when they do not stand behind it."""
    standing = await _maker_admin(org, namespace, maker)
    if standing is None or _revoked(org, maker, made_at):
        return None
    return standing


def _revoked(org: str, maker: str, made_at: int) -> bool:
    """Whether `maker`'s tokens as old as `made_at` are revoked, under the subject the
    token check reads (an end user's is `<org>/user:<id>`), by `org`'s own SCIM too."""
    key = end_user_revocation_subject(org, maker) if principal_id(maker, USER) else maker
    return is_revoked(key, issued_at=made_at, org=org)


async def _maker_admin(org: str, namespace: str, maker: str) -> Standing | None:
    """What makes `maker` admin there with an active account: their grants (`grant`,
    `authz.account_grant_role`: the maker is an account, whatever handle a link stores it
    under), or else a live org admin row of the org (`org_admin`, `org_admins.is_admin`) on
    any namespace but a personal collection, as an org admin administers access; None when
    neither does. Read as the gate's grant cache reads, past the admin grant of a namespace
    just registered on another replica, so a lagging read neither refuses the admin the
    gate let in nor lists their new link as stopped. A read that fails answers 503, so a
    link is not given up for an outage."""
    reset()  # this decision's own reads, not an earlier one's in the request
    standing: Standing | None = None
    with own_write_reads():
        role = await account_grant_role(org, namespace, maker)
        if role is not None and role.value >= Role.ADMIN.value:
            standing = "grant"
        elif not is_personal(namespace) and await org_admins.is_admin(org, maker):
            standing = "org_admin"
        active = await creator_account_active(org, maker)
    if unreadable():
        raise BackendUnavailableError("the inviter's grants could not be read: try again")
    return standing if active else None


async def _invite(
    input: GrantsInviteInput, email: str, maker: str, kind: str
) -> GrantsInviteOutput:
    standing = await _maker_stands(input.org, input.namespace, maker, int(time.time()))
    if standing is None:
        raise ValidationError(
            f"an invitation link stands on its maker's grants on {input.org}/{input.namespace} "
            f"or org admin row, and neither makes {maker!r} admin there with an active account: "
            "an admin there through a grant or an org admin row invites them, and an org admin "
            "with no row grants themselves admin there first"
        )
    secret = domain.new_secret()
    now = datetime.now(UTC)
    invite = domain.Invite(
        org=input.org,
        namespace=input.namespace,
        invite_id=domain.invite_id(secret),
        email=email,
        role=input.role,
        created_by=maker,
        created_at=now,
        expires_at=int(now.timestamp()) + settings.invite_ttl_seconds,
    )
    # Mailed under the mail limits where the link admits a sign-up, or to an address a
    # password account of the org signs in with, which accepts it. Anyone else gets the link
    # from the inviter, so a namespace admin cannot have mail sent to people Loom knows
    # nothing of. Asked before the row: a read or a limit that fails fails the invitation,
    # not a link left listed that nobody was given.
    signs_up = await _signs_up(input.org, maker, standing)
    may_mail = (
        mail.can_send()
        and (signs_up or await namespaces_repo.holds_login_email(input.org, email))
        and await _may_mail(input.org, maker, email)
    )
    await invites_repo.put(invite)
    path = domain.link_path(input.org, input.namespace, secret)
    base = mail.link_base()
    url = f"{base}{path}" if base else ""
    emailed = may_mail and await mail.send_invite(
        email,
        inviter=_shown_name(invite.created_by),
        namespace=input.namespace,
        role=role_word(kind, input.role),
        url=url,
        expires_at=invite.expires_at,
        signs_up=signs_up,
    )
    return GrantsInviteOutput(
        outcome="invited",
        role=input.role,
        invite_id=invite.invite_id,
        link_path=path,
        url=url,
        expires_at=datetime.fromtimestamp(invite.expires_at, UTC),
        emailed=emailed,
        signs_up=signs_up,
    )


def _mailbox(email: str) -> str:
    """The key of an address's mail limit: its local part without a `+tag` or dots, which
    a provider may ignore, and its domain in IDNA's ASCII form, as the email is sent. Two
    people folded together share a limit, past which the link is still made."""
    local, _, host = email.lower().rpartition("@")
    box = local.split("+", 1)[0].replace(".", "")
    return f"{box}@{idna.encode(host).decode('ascii')}"


async def _may_mail(org: str, maker: str, email: str) -> bool:
    """Whether an invitation, notice or join request may be emailed on a server that sends
    mail: neither the org, the sender (keyed by subject, not by the name the mail shows)
    nor the mailbox is past its limit. The limits' reads are private work inside a request
    (`counts_apart`); the attempts recorded stay counted, unless the caller runs this as
    private work too."""
    mailbox = _mailbox(email)
    # A mailbox or org at its limit is refused before the sender's attempt is counted,
    # and each limit before the next one's is.
    if await _mail_by_address.blocked(mailbox) or await _mail_by_org.blocked(org):
        return False
    return (
        await _mail_by_sender.allow(f"{org}/{maker}")
        and await _mail_by_org.allow(org)
        and await _mail_by_address.allow(mailbox)
    )


async def handle_grants_list_invites(input: GrantsListInvitesInput) -> GrantsListInvitesOutput:
    scope = ("grants.list_invites", input.org, input.namespace)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    read = await invites_repo.open_on(
        input.org, input.namespace, int(time.time()), input.limit + 1, after=after
    )
    rows = read[: input.limit]
    # A link whose maker does not stand now admits nobody, and admits again once they
    # stand again (unless a cutoff of their tokens after it was made ended it), so it is
    # listed, marked, for an admin to cancel.
    admin = {
        m: await _maker_admin(input.org, input.namespace, m) for m in {r.created_by for r in rows}
    }
    next_cursor = None
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(scope, rows[-1].created_at, rows[-1].invite_id)
    return GrantsListInvitesOutput(
        rows=[
            _InviteEntry(
                invite_id=r.invite_id,
                email=r.email,
                role=role,
                created_by=r.created_by,
                created_at=r.created_at,
                expires_at=datetime.fromtimestamp(r.expires_at, UTC),
                stopped=admin[r.created_by] is None
                or _revoked(input.org, r.created_by, int(r.created_at.timestamp())),
            )
            for r in rows
            if (role := _role(r.role)) is not None
        ],
        next_cursor=next_cursor,
        truncated=next_cursor is not None,
    )


async def handle_grants_cancel_invite(input: GrantsCancelInviteInput) -> GrantsCancelInviteOutput:
    async with invite_change(input.org, input.namespace, input.invite_id):
        invite = await invites_repo.get(input.org, input.namespace, input.invite_id)
        if invite is None:
            return GrantsCancelInviteOutput(cancelled=False)
        was_open = invite.is_open(int(time.time()))
        # An accepted one is closed too, so an accept whose grant then fails leaves it
        # closed rather than open again after the cancel.
        if was_open or invite.state == "accepted":
            await invites_repo.put(invite.cancelled())
    return GrantsCancelInviteOutput(cancelled=was_open)


def _accepter(org: str) -> str:
    """The signed-in person accepting: a service account, a bot reading as a person, a
    principal, a trusted caller acting for someone or a token of another org is refused."""
    from server.auth.context import current_auth
    from server.core.principals import process_caller

    auth = current_auth()
    if auth is None or not auth.subject:
        raise ValidationError("sign in to accept an invitation")
    subject = str(auth.subject)
    if (
        process_caller(auth)
        # An on-behalf request carries its bearer's flag, not the person's: refused either way.
        or auth.impersonated_by
        or not has_aliases(subject)
        or is_reserved_subject(subject)
    ):
        raise ValidationError("an invitation is accepted by a person, signed in as themselves")
    if auth.org != org:
        raise ValidationError(
            f"this invitation is to {quoted_name(org)}: sign in to {quoted_name(org)} to accept it"
        )
    return subject


async def handle_grants_accept_invite(input: GrantsAcceptInviteInput) -> GrantsAcceptInviteOutput:
    subject = _accepter(input.org)
    invite_id = domain.invite_id(input.secret)
    # Read before the claim, so a secret no invitation holds costs no lease: a row is keyed
    # by its secret's hash, so none can appear for it meanwhile.
    if await invites_repo.get(input.org, input.namespace, invite_id) is None:
        raise NotFoundError(_GONE)
    spent: domain.Invite | None = None
    try:
        async with invite_change(input.org, input.namespace, invite_id):
            invite, role, kind = await _live(input.org, input.namespace, invite_id)
            if invite.accepted_by == subject:
                # The accepter again, after a reply that was lost (and maybe a cancel since):
                # the role they hold now, writing nothing, while it is at least the link's.
                # A lower one is not the invitation done: its grant failed with the link not
                # reopened, or was lowered or revoked since; either way the link is used.
                current = await _grant_now(invite, subject)
                if current is None or grant_rank(current.role) < grant_rank(role):
                    raise NotFoundError(_GONE)
                return GrantsAcceptInviteOutput(
                    namespace=input.namespace, role=current.role, kind=kind
                )
            await _refuse_unless_open(invite)
            # Spent under the claim, before the grant: a link never lets two people in. The
            # grant takes its own claims after this one, as `grant_claims` orders them.
            spent = invite
            await invites_repo.put(invite.accepted(subject))
        held = await _grant(invite, role, subject)
    except BaseException:
        if spent is not None:
            await _reopen_after_failure(spent, subject, grant_sent=True)
        raise
    return GrantsAcceptInviteOutput(namespace=input.namespace, role=held, kind=kind)


async def _live(
    org: str, namespace: str, invite_id: str
) -> tuple[domain.Invite, GrantRoleStr, str]:
    """The invitation under its claim, with its role and its namespace's kind: gone when
    there is none, its role is one this build does not know or its namespace is not
    active."""
    invite = await invites_repo.get(org, namespace, invite_id)
    role = None if invite is None else _role(invite.role)
    if invite is None or role is None:
        raise NotFoundError(_GONE)
    kind = await namespaces_repo.active_kind(org, namespace)
    if kind is None:
        raise NotFoundError(_GONE)
    return invite, role, kind


async def _signs_up(org: str, maker: str, standing: Standing) -> bool:
    """Whether a link `maker` makes in `org`, standing behind it as `standing` says
    (`_maker_stands`), admits a sign-up: where self-signup admits one there anyway, or when
    the maker holds a live org admin row of the org, as an org admin adds people to it (a
    Postgres deployment with no router keeps no such rows). Any other link gives its role
    only to an account that exists. A maker who stands on the row holds it; for one who
    stands on a grant the row is read as `_maker_admin` reads it, so an admin row just
    written on another replica counts."""
    if standing == "org_admin" or self_signup.admits(org):
        return True
    with own_write_reads():
        return await org_admins.is_admin(org, maker)


def _no_new_account() -> str:
    """Why a link admits no sign-up, and who can add the person: an org admin's link where
    org admin rows are kept, else only self-signup (`_signs_up`)."""
    if org_admins.kept():
        why = "This invitation's maker is no org admin of this org"
        ask = "ask an org admin to invite you"
    else:
        why = "Self-signup makes no account in this org"
        ask = "ask the operator to open self-signup to this org"
    return (
        f"{why}, so the link adds no new account. Sign in with an existing account to "
        f"accept it, or {ask}."
    )


async def _refuse_unless_open(invite: domain.Invite) -> Standing:
    """How the link's maker stands behind it: gone unless the link is open and they still
    do."""
    if not invite.is_open(int(time.time())):
        raise NotFoundError(_GONE)
    made_at = int(invite.created_at.timestamp())
    standing = await _maker_stands(invite.org, invite.namespace, invite.created_by, made_at)
    if standing is None:
        raise NotFoundError(_GONE)
    return standing


class LinkSignups:
    """What a sign-up through an invitation link reads and spends
    (`self_signup.SignupInvites`): `POST /v1/auth/self-signup` with `invite`."""

    async def email(self, org: str, namespace: str, secret: str) -> str:
        # Read before any claim, as `grants.accept_invite` reads it, so a secret no
        # invitation holds costs no lease.
        invite = await invites_repo.get(org, namespace, domain.invite_id(secret))
        if invite is None:
            raise NotFoundError(_GONE)
        return invite.email

    async def sign_up(
        self, input: self_signup.SelfSignupInput, org: str, handle: str
    ) -> tuple[int, bool]:
        """The account `handle` made in `org` through the link `input.invite`: the link is
        spent for it, the account is made with the invitation's email, then it takes the
        invitation's role, before its sign-in session starts, so a session that is refused
        leaves the account its role. A refused account opens the link again."""
        invite, role = await _spend_for_signup(org, input.invite_namespace, input.invite, handle)
        try:
            since = await self_signup.make_account(
                input.model_copy(update={"email": invite.email}), org, handle
            )
        except BaseException:
            await _reopen_after_failure(invite, handle, grant_sent=False)
            raise
        return since, await _grant_signed_up(invite, role, handle)


async def _spend_for_signup(
    org: str, namespace: str, secret: str, subject: str
) -> tuple[domain.Invite, GrantRoleStr]:
    """The invitation link `secret` to `namespace`, spent for `subject`, the account a
    sign-up is about to make, with its role. Only a link that admits a sign-up
    (`_signs_up`) is spent, under its claim, so it admits one sign-up."""
    invite_id = domain.invite_id(secret)
    spent: domain.Invite | None = None
    try:
        async with invite_change(org, namespace, invite_id):
            invite, role, _ = await _live(org, namespace, invite_id)
            standing = await _refuse_unless_open(invite)
            if not await _signs_up(org, invite.created_by, standing):
                raise SelfSignupDisabledError(_no_new_account())
            spent = invite
            await invites_repo.put(invite.accepted(subject))
    except BaseException:
        if spent is not None:
            await _reopen_after_failure(spent, subject, grant_sent=False)
        raise
    return invite, role


async def _grant_signed_up(invite: domain.Invite, role: GrantRoleStr, subject: str) -> bool:
    """Give `subject`, the account a sign-up through `invite`'s link made, the invitation's
    role, stamped as granted by its maker, with the audit row `grants.accept_invite` leaves,
    which this request, sent with no token, does not. True when the account is seen to hold
    at least that role, a lost reply whose role the reopen reads back included. False when
    it is not: the grant failed, and the link opens again as after a failed accept, for the
    account to accept signed in, unless it was closed meanwhile (a cancel, or an erasure
    that took its maker off). A reopen that fails leaves the link used
    (`_reopen_after_failure` answers None either way), and the account's accept then answers
    the role only if the grant had landed."""
    try:
        held = await _grant(invite, role, subject)
    except Exception as e:  # noqa: BLE001 — the account stands; its sign-in session is the answer
        landed = await _reopen_after_failure(invite, subject, grant_sent=True)
        if landed is None:
            log.warning(
                "invitation %s on %s/%s: the grant after its sign-up failed: %s",
                log_value(invite.invite_id[:12]),
                log_value(invite.org),
                log_value(invite.namespace),
                type(e).__name__,
            )
            return False
        held = landed
    except BaseException:
        await _reopen_after_failure(invite, subject, grant_sent=True)
        raise
    await audit.emit(
        "grants.accept_invite",
        org=invite.org,
        namespace=invite.namespace,
        actor=actor_for(subject, is_service_account=False),
        subject={
            "org": invite.org,
            "namespace": invite.namespace,
            "invite_id": invite.invite_id,
            "role": held,
        },
    )
    return True


async def _reopen_after_failure(
    invite: domain.Invite, subject: str, *, grant_sent: bool
) -> GrantRoleStr | None:
    """`_reopen_unless_granted`, run to its end through a cancellation (anyio repeats one
    at every await); a reopen that fails leaves the link used, and answers None."""
    try:
        return await finish_cleanup(
            _reopen_unless_granted(invite, subject, grant_sent=grant_sent), name="invite.reopen"
        )
    except Exception as e:  # noqa: BLE001 — the failure's error is the answer; link stays used
        log.warning(
            "invitation %s on %s/%s stays used after a failed accept: %s",
            log_value(invite.invite_id[:12]),
            log_value(invite.org),
            log_value(invite.namespace),
            type(e).__name__,
        )
        return None


async def _grant_now(invite: domain.Invite, subject: str) -> GrantState | None:
    """The accepter's active grant on the invitation's namespace, read under the subject
    `store_grant` writes it under. Called under the claim, so it reads with sequential
    consistency: right after the grant's own write, another replica may not have it yet."""
    from server.auth.aliases import canonical_subject

    granted_to = await canonical_subject(invite.org, subject)
    return await grants_repo.find_active_grant(invite.org, invite.namespace, granted_to)


async def _reopen_unless_granted(
    invite: domain.Invite, subject: str, *, grant_sent: bool
) -> GrantRoleStr | None:
    """Open the link again after a failure, unless its grant was sent (`grant_sent`) and
    landed before the failure (a lost reply, a step after the write): then it stays used,
    and the answer is the role that stands, at least the link's. A read that fails raises,
    and the link stays used."""
    async with invite_change(invite.org, invite.namespace, invite.invite_id):
        if grant_sent:
            held = await _grant_now(invite, subject)
            if held is not None and grant_rank(held.role) >= grant_rank(invite.role):
                return held.role
        current = await invites_repo.get(invite.org, invite.namespace, invite.invite_id)
        if current is None or current.accepted_by != subject:
            return None
        if (current.state, current.created_by) == ("accepted", invite.created_by):
            await invites_repo.put(invite)  # unchanged since the accept, but for it
        else:
            # Closed meanwhile (a cancel, or an erasure that took the maker off): it stays
            # closed, and names no accepter, since no grant landed.
            await invites_repo.put(current.unclaimed())
        return None


def invite_audit_subject(input: GrantsInviteInput, response: dict[str, Any]) -> dict[str, Any]:
    """What an invitation's audit row records: who got the role, or the invitation by the
    hash it is stored under, never the address it was made for. A dry run's row says it
    is one: it granted and invited nothing, so it names no invitation."""
    out: dict[str, Any] = {
        "org": input.org,
        "namespace": input.namespace,
        "role": response["role"],
        "outcome": response["outcome"],
    }
    if input.dry_run:
        out["dry_run"] = True
    if response["outcome"] == "granted":
        out["subject"] = response["subject"]
    elif not input.dry_run:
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


async def _grant(invite: domain.Invite, role: GrantRoleStr, subject: str) -> GrantRoleStr:
    """The invitation's role for `subject`, stamped as granted by its maker; a higher
    role they hold already stands."""
    try:
        await store_grant(
            GrantsCreateInput(
                org=invite.org, namespace=invite.namespace, subject=subject, role=role
            ),
            issuer=invite.created_by,
        )
    except GrantWouldDowngradeError as e:
        return _role(e.extra["current_role"]) or role
    return role


async def forget_maker(org: str, maker: str) -> int:
    """`maker` taken off every invitation they made in `org`, and each open one closed,
    for an erasure: no link stands on an erased admin. Returns the invitations changed."""
    changed = 0
    for found in await invites_repo.made_by(org, maker):
        async with invite_change(org, found.namespace, found.invite_id):
            invite = await invites_repo.get(org, found.namespace, found.invite_id)
            if invite is not None and invite.created_by == maker:
                await invites_repo.put(invite.forgotten())
                changed += 1
    return changed
