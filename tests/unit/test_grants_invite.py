"""grants.invite gives a person a role by their handle or email: a grant for a handle that
owns an active namespace or holds a live grant, or for a verified email, an invitation link
for any other email, and a refusal for any other handle; with no token, as auth off serves,
those are granted as typed. A link stands on its maker's admin grant or live org admin row.
grants.accept_invite spends a link once, for the signed-in person, stamped as granted by the
invitation's maker; a grant that fails opens it again, unless a grant at or above its role
landed first. A sign-up through an org admin's link spends it for the account it makes, in
the link's org with the invitation's email, whatever self-signup's settings say; such a
link is mailed to any address, and any other only to an account's."""

from __future__ import annotations

import asyncio
import contextlib
import smtplib
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import anyio
import idna
import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import aliases, fail_closed, revocation
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.ch import own_write_reads, sequential_reads_active
from server.core.errors import (
    BackendUnavailableError,
    GrantWouldDowngradeError,
    IdentityIncompleteError,
    LoomServerError,
    NotFoundError,
    ValidationError,
)
from server.identity.api.models_grants import (
    GrantsAcceptInviteInput,
    GrantsCancelInviteInput,
    GrantsCreateInput,
    GrantsInviteInput,
    GrantsListInvitesInput,
)
from server.identity.app import invites as mod
from server.identity.app import mail
from server.identity.app.grants import Granted
from server.identity.domain import invites as domain
from server.identity.domain.grants import GrantState
from server.identity.store import invites as invites_repo
from server.observability.budget_shape import current_budget_shape
from server.operations.base import Role
from server.settings import settings
from tests.unit import org_connection_fake
from tests.unit.schema_ddl import column_names


class World:
    """The rows the handlers read and write, in memory."""

    def __init__(self) -> None:
        self.invites: dict[str, domain.Invite] = {}
        self.writes: list[domain.Invite] = []
        # Rows' owners: an account's handle, or whatever `namespace.register` was given.
        self.accounts = {"robin", "platform@acme.example", "Robin@Corp.Example"}
        # Handles a live grant in the org is stored under, as stored.
        self.granted = {"Carol", "bob@example.com"}
        self.verified = {"sso@example.com": "sso-handle"}
        # Verified emails, in lower case, that are themselves an account's login handle.
        self.email_handles = {"robin@corp.example"}
        self.grants: list[tuple[GrantsCreateInput, str | None]] = []
        self.grant_error: BaseException | None = None
        # The grant row lands before `grant_error` is raised (a lost reply).
        self.grant_lands = False
        # What each maker's grants make them on the namespace.
        self.maker_roles: dict[str, Role | None] = {"admin-ann": Role.ADMIN}
        # The subjects holding a live org admin row, and each subject whose row is read.
        self.org_admins: set[str] = set()
        self.admin_reads: list[str] = []
        # Makers whose account is disabled, and subjects revoked outright.
        self.disabled: set[str] = set()
        self.revoked: set[str] = set()
        self.active = True
        # Each namespace's kind; any other is a memory namespace.
        self.kinds: dict[str, str] = {}
        self.mail: list[dict[str, Any]] = []
        self.notices: list[dict[str, Any]] = []
        # Addresses a password account of the org signs in with: a namespace admin's link is
        # mailed only to one of these.
        self.login_emails = {"robin@example.com"}
        # The addresses and subjects whose accounts an invitation or a join request read.
        self.login_reads: list[str] = []
        self.can_send = True
        self.may_mail = True
        self.mail_asked: list[tuple[Any, ...]] = []
        self.mail_error: BaseException | None = None
        # Raised by the read of a namespace's kind.
        self.kind_error: BaseException | None = None
        # Raised by the write that spends a link, after it lands (a lost reply).
        self.put_error: BaseException | None = None
        # Cancelled from inside the grant, as a client gone mid-request cancels it.
        self.cancel: anyio.CancelScope | None = None
        # Run while the grant is in flight, before it lands or fails.
        self.during_grant: Callable[[], Awaitable[Any]] | None = None
        # The audit rows a sign-up through a link writes.
        self.audits: list[dict[str, Any]] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()

    async def put(invite: domain.Invite, **_: Any) -> None:
        w.invites[invite.invite_id] = invite
        w.writes.append(invite)
        if w.put_error is not None and invite.state == "accepted":
            raise w.put_error

    async def get(org: str, namespace: str, invite_id: str, **_: Any) -> domain.Invite | None:
        found = w.invites.get(invite_id)
        await anyio.lowlevel.checkpoint()  # answered as of the read, before another write
        return found if found and (found.org, found.namespace) == (org, namespace) else None

    async def open_on(
        org: str, namespace: str, now: int, limit: int, **_: Any
    ) -> list[domain.Invite]:
        return [i for i in w.invites.values() if i.is_open(now)][:limit]

    async def account_handle(org: str, subject: str, **_: Any) -> str | None:
        return next((a for a in w.accounts if a.lower() == subject.lower()), None)

    async def granted_spelling(org: str, subject: str, **_: Any) -> str | None:
        return next((g for g in w.granted if g.lower() == subject.lower()), None)

    async def made_by(org: str, maker: str, **_: Any) -> list[domain.Invite]:
        return [i for i in w.invites.values() if (i.org, i.created_by) == (org, maker)]

    async def active_kind(org: str, namespace: str, **_: Any) -> str | None:
        if w.kind_error is not None:
            raise w.kind_error
        return w.kinds.get(namespace, "memory") if w.active else None

    def canonical_of(subject: str) -> str:
        # As canonical_subject: an email moves only onto a handle that is no email.
        alias = w.verified.get(subject.lower())
        return alias if alias and "@" in subject and "@" not in alias else subject

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return canonical_of(subject)

    async def verified_owner(org: str, subject: str, **_: Any) -> str | None:
        if alias := w.verified.get(subject.lower()):
            return alias
        if subject.lower() not in w.email_handles:
            return None
        return next(a for a in w.accounts if a.lower() == subject.lower())

    async def store_grant(
        input: GrantsCreateInput, *_a: Any, issuer: str | None = None, checked: bool = False
    ) -> Granted:
        # Written under the handle a verified email ties to, as the real one writes it.
        input = input.model_copy(update={"subject": canonical_of(input.subject)})
        if w.cancel is not None:
            w.cancel.cancel()
            await anyio.lowlevel.checkpoint()
        if w.during_grant is not None:
            await w.during_grant()
        if w.grant_lands:
            w.grants.append((input, issuer))
        if w.grant_error is not None:
            raise w.grant_error
        if not w.grant_lands:
            w.grants.append((input, issuer))
        return Granted(datetime.now(UTC), input.subject, [], input.expires_at)

    async def unchecked(*_a: Any, **_k: Any) -> None:
        return None

    async def account_grant_role(org: str, namespace: str, account: str) -> Role | None:
        return w.maker_roles.get(account)

    async def account_active(org: str, creator: str) -> bool:
        return creator not in w.disabled

    async def find_active_grant(org: str, namespace: str, subject: str, **_: Any) -> Any:
        if not sequential_reads_active():
            return None  # a replica that has not seen the grant just written
        held = [
            g for g, _ in w.grants if (g.org, g.namespace, g.subject) == (org, namespace, subject)
        ]
        if not held:
            return None
        return GrantState(
            role=held[-1].role,
            granted_by="",
            status="active",
            pending_role=None,
            pending_since=None,
        )

    @contextlib.asynccontextmanager
    async def claimed(*_a: Any) -> AsyncIterator[None]:
        await anyio.lowlevel.checkpoint()  # the lease's own round trip, where a cancel lands
        with own_write_reads():  # as the real claim reads under it
            yield

    async def send(to: str, **kw: Any) -> bool:
        w.mail.append({"to": to, **kw})
        return True

    async def notice(to: str, **kw: Any) -> bool:
        w.notices.append({"to": to, **kw})
        return True

    async def is_admin(org: str, subject: str) -> bool:
        w.admin_reads.append(subject)
        return subject in w.org_admins

    async def holds_login_email(org: str, email: str, **_: Any) -> bool:
        w.login_reads.append(email)
        return email.lower() in w.login_emails

    monkeypatch.setattr(mod.invites_repo, "put", put)
    monkeypatch.setattr(mod.invites_repo, "get", get)
    monkeypatch.setattr(mod.invites_repo, "open_on", open_on)
    monkeypatch.setattr(mod.invites_repo, "made_by", made_by)
    monkeypatch.setattr(mod.namespaces_repo, "account_handle", account_handle)
    monkeypatch.setattr(mod.grants_repo, "granted_spelling", granted_spelling)
    monkeypatch.setattr(mod.namespaces_repo, "active_kind", active_kind)
    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical)
    monkeypatch.setattr("server.auth.aliases.verified_owner", verified_owner)
    monkeypatch.setattr(mod, "store_grant", store_grant)
    # The grant's checks that hold no claim, which the immediate grant runs before
    # `store_grant`, belong to the faked write too.
    monkeypatch.setattr(mod, "check_grant", unchecked)
    monkeypatch.setattr(mod, "account_grant_role", account_grant_role)
    monkeypatch.setattr(mod, "creator_account_active", account_active)
    monkeypatch.setattr(mod, "is_revoked", lambda subject, **_: subject in w.revoked)
    monkeypatch.setattr(mod.grants_repo, "find_active_grant", find_active_grant)
    monkeypatch.setattr(mod, "invite_change", claimed)
    monkeypatch.setattr(mod.mail, "send_invite", send)
    monkeypatch.setattr(mod.mail, "send_notice", notice)
    monkeypatch.setattr("server.core.org_admins.is_admin", is_admin)
    monkeypatch.setattr(mod.namespaces_repo, "holds_login_email", holds_login_email)
    monkeypatch.setattr(mod.mail, "can_send", lambda: w.can_send)
    monkeypatch.setattr(settings, "self_signup", "off")

    async def may_mail(*a: Any) -> bool:
        if w.mail_error is not None:
            raise w.mail_error
        w.mail_asked.append(a)
        return w.may_mail

    monkeypatch.setattr(mod, "_may_mail", may_mail)
    signed_in("admin-ann")
    yield w
    set_current_auth(None)
    fail_closed.reset()


def signed_in(
    subject: str,
    *,
    org: str = "o",
    service: bool = False,
    creator: str = "",
    impersonated_by: str = "",
) -> None:
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=("ns",),
            roles=(Role.WRITER,),
            is_service_account=service,
            creator=creator,
            impersonated_by=impersonated_by,
        )
    )


async def invite(to: str, role: str = "writer") -> Any:
    return await mod.handle_grants_invite(
        GrantsInviteInput(org="o", namespace="ns", to=to, role=role)  # type: ignore[arg-type]
    )


def secret_of(link_path: str) -> str:
    parts = urlsplit(link_path)
    assert (parts.path, parts.query) == ("/spaces", "")
    fragment = parse_qs(parts.fragment)
    assert (fragment["org"], fragment["namespace"]) == (["o"], ["ns"])
    return fragment["invite"][0]


async def accept(secret: str) -> Any:
    return await mod.handle_grants_accept_invite(
        GrantsAcceptInviteInput(org="o", namespace="ns", secret=secret)
    )


@pytest.mark.asyncio
async def test_a_handle_an_account_signs_in_as_is_granted_at_once(world: World) -> None:
    out = await invite("Robin")
    assert (out.outcome, out.subject, out.link_path) == ("granted", "robin", "")
    assert [(g.subject, g.role) for g, _ in world.grants] == [("robin", "writer")]
    assert world.invites == {}


@pytest.mark.asyncio
async def test_a_grant_made_at_once_takes_the_expiry_and_reason_sent(world: World) -> None:
    ends = datetime(2031, 1, 2, 3, 4, 5, tzinfo=UTC)
    out = await mod.handle_grants_invite(
        GrantsInviteInput(
            org="o", namespace="ns", to="Robin", role="writer", expires_at=ends, reason="audit"
        )
    )
    assert (out.outcome, out.subject, out.expires_at) == ("granted", "robin", ends)
    assert [(g.subject, g.expires_at, g.reason) for g, _ in world.grants] == [
        ("robin", ends, "audit")
    ]


@pytest.mark.parametrize(
    "sent", [{"expires_at": datetime(2031, 1, 2, tzinfo=UTC)}, {"reason": "audit"}]
)
@pytest.mark.asyncio
async def test_an_email_that_would_get_a_link_is_refused_an_expiry_or_a_reason(
    world: World, sent: dict[str, Any]
) -> None:
    """A link carries neither: the grant it makes would last for good, with no reason."""
    with pytest.raises(ValidationError, match="carries no expiry or reason"):
        await mod.handle_grants_invite(
            GrantsInviteInput(org="o", namespace="ns", to="pat@example.com", role="writer", **sent)
        )
    assert world.grants == [] and world.invites == {}


@pytest.mark.asyncio
async def test_an_invitation_refuses_an_expiry_already_past(world: World) -> None:
    with pytest.raises(ValidationError, match="expires_at must be in the future"):
        await mod.handle_grants_invite(
            GrantsInviteInput(
                org="o", namespace="ns", to="Robin", role="writer", expires_at=datetime.now(UTC)
            )
        )
    assert world.grants == []


@pytest.mark.asyncio
async def test_a_handle_a_live_grant_is_stored_under_is_granted_under_that_spelling(
    world: World,
) -> None:
    """A person whose tokens Loom did not mint at sign-in has no account row."""
    out = await invite("carol")
    assert (out.outcome, out.subject) == ("granted", "Carol")
    assert [g.subject for g, _ in world.grants] == ["Carol"]


@pytest.mark.parametrize("to", ["bob@example.com", "platform@acme.example"])
@pytest.mark.asyncio
async def test_an_email_only_a_grant_or_a_rows_owner_names_still_gets_a_link(
    world: World, to: str
) -> None:
    """`grants.create` stores an email as typed and `namespace.register` takes any owner,
    so neither is an account that signs in."""
    out = await invite(to)
    assert out.outcome == "invited" and world.grants == []


@pytest.mark.asyncio
async def test_a_verified_email_is_granted_under_its_handle(world: World) -> None:
    out = await invite("sso@example.com", "viewer")
    assert (out.outcome, out.subject) == ("granted", "sso-handle")
    assert world.invites == {}


@pytest.mark.asyncio
async def test_a_handle_no_account_holds_is_refused_and_writes_nothing(world: World) -> None:
    with pytest.raises(NotFoundError, match="no account in 'o' signs in as 'robinn'"):
        await invite("robinn")
    assert world.grants == [] and world.invites == {}


@pytest.mark.parametrize("to", ["sa:bot", "SA:bot", "group:eng", "everyone", "user:42", "agent:x"])
@pytest.mark.asyncio
async def test_a_principal_is_left_to_grants_create(world: World, to: str) -> None:
    with pytest.raises(ValidationError, match="grants.create"):
        await invite(to)


@pytest.mark.parametrize(
    "to",
    [
        "victim@example.com,x1",
        "victim@example.com;x1",
        "Victim <victim@example.com>",
        "victim@example.com (x)",
        '"v x"@example.com',
        "victim@localhost",
        ".a..b.@example.com",
    ],
)
@pytest.mark.asyncio
async def test_only_one_plain_address_gets_a_link(world: World, to: str) -> None:
    """A list, a display name or a comment would name other recipients, or key the
    address's mail limit by a string that is not the address."""
    with pytest.raises(ValidationError):
        await invite(to)
    assert world.invites == {} and world.grants == [] and world.mail == []


@pytest.mark.asyncio
async def test_an_address_sign_up_takes_gets_a_link(world: World) -> None:
    out = await invite("jörg@bücher.example")
    assert out.outcome == "invited"
    assert world.invites[out.invite_id].email == "jörg@bücher.example"


@pytest.mark.asyncio
async def test_a_request_with_no_token_grants_a_person_nothing_holds_as_typed(world: World) -> None:
    """Only auth off serves one, and no one signs in there to accept a link."""
    set_current_auth(None)
    out = await invite("new@example.com")
    assert (out.outcome, out.subject) == ("granted", "new@example.com")
    # Answered under the subject the grant is written under.
    assert (await invite("sso@example.com")).subject == "sso-handle"
    # A handle that owns no namespace and holds no grant is granted, not refused; a held
    # one keeps its stored spelling.
    assert (await invite("robinn")).subject == "robinn"
    assert (await invite("carol")).subject == "Carol"
    assert world.invites == {}


@pytest.mark.asyncio
async def test_a_mail_limit_that_cannot_be_read_leaves_no_link_listed(world: World) -> None:
    world.mail_error = BackendUnavailableError("down")
    with pytest.raises(BackendUnavailableError):
        await invite("robin@example.com")
    assert world.writes == []


@pytest.mark.asyncio
async def test_a_verified_contact_email_is_granted_under_the_email_its_account_signs_in_as(
    world: World,
) -> None:
    world.verified["robin.home@x.example"] = "Robin@Corp.Example"
    # A namespace someone registered naming that contact address as its owner.
    world.accounts.add("Robin.Home@X.Example")
    out = await invite("Robin.Home@X.Example")
    assert (out.outcome, out.subject, out.link_path) == ("granted", "Robin@Corp.Example", "")
    assert [g.subject for g, _ in world.grants] == ["Robin@Corp.Example"]


@pytest.mark.asyncio
async def test_the_answer_names_the_subject_the_grant_is_written_under(world: World) -> None:
    """An account's email-shaped handle that another account verified is written under that
    account's handle, as `grants.create` writes it: the answer names the same one."""
    world.verified["hana.home@x.example"] = "hana@corp.example"
    world.verified["hana@corp.example"] = "hana-work"
    out = await invite("hana.home@x.example")
    assert (out.outcome, out.subject) == ("granted", "hana-work")
    assert [g.subject for g, _ in world.grants] == ["hana-work"]


@pytest.mark.asyncio
async def test_a_verified_email_an_account_signs_in_as_is_granted_at_once(world: World) -> None:
    """Under the handle as stored, whatever the case typed: grants are read by subject."""
    out = await invite("robin@corp.example")
    assert (out.outcome, out.subject, out.link_path) == ("granted", "Robin@Corp.Example", "")
    assert [g.subject for g, _ in world.grants] == ["Robin@Corp.Example"]


@pytest.mark.asyncio
async def test_an_email_no_account_holds_gets_a_link_kept_only_as_its_hash(world: World) -> None:
    out = await invite("Robin@Example.com")
    assert out.outcome == "invited" and out.emailed is True
    secret = secret_of(out.link_path)
    stored = world.invites[out.invite_id]
    assert out.invite_id == domain.invite_id(secret) != secret
    assert secret not in repr(stored)
    assert (stored.email, stored.role, stored.created_by, stored.state) == (
        "robin@example.com",
        "writer",
        "admin-ann",
        "open",
    )
    assert stored.expires_at - time.time() == pytest.approx(settings.invite_ttl_seconds, abs=5)
    assert world.mail[0]["to"] == "robin@example.com"
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert [r.email for r in listed.rows] == ["robin@example.com"]


@pytest.mark.asyncio
async def test_an_org_admins_link_is_mailed_to_an_address_no_account_holds(world: World) -> None:
    """The person signs up through it, as the answer says: the mail is how the link reaches
    them, under the mail limits; past one the link is still made, and the inviter passes it
    on."""
    world.org_admins = {"admin-ann"}
    out = await invite("Stranger@Example.net")
    assert (out.outcome, out.emailed, out.signs_up) == ("invited", True, True)
    assert [m["to"] for m in world.mail] == ["stranger@example.net"]
    assert world.mail_asked == [("o", "admin-ann", "stranger@example.net")]
    world.may_mail = False
    out = await invite("stranger@example.net")
    assert (out.outcome, out.emailed, out.invite_id in world.invites) == ("invited", False, True)
    assert len(world.mail) == 1


@pytest.mark.asyncio
async def test_the_mail_tells_a_person_with_no_account_to_sign_up_where_the_link_does(
    world: World,
) -> None:
    """Such a link mostly reaches someone with no account to sign in with; any other link
    is mailed only to an account's address."""
    world.org_admins = {"admin-ann"}
    world.login_emails = {"robin@example.com", "stranger@example.net"}
    await invite("stranger@example.net")
    world.org_admins.clear()
    await invite("robin@example.com")
    assert [(m["to"], m["signs_up"]) for m in world.mail] == [
        ("stranger@example.net", True),
        ("robin@example.com", False),
    ]
    args = {"inviter": "ann", "namespace": "ns", "role": "writer", "url": "u", "expires_at": 0}
    words = mail._message("m@example.com", **args, signs_up=True).get_content()
    assert (
        "Open this link and sign up, or sign in and accept if you already have an account:" in words
    )
    words = mail._message("m@example.com", **args, signs_up=False).get_content()
    assert "Open this link, sign in, and accept:" in words


@pytest.mark.asyncio
async def test_a_namespace_admins_link_is_mailed_only_to_an_address_an_account_signs_in_with(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever its domain: the link admits no sign-up, so it goes by mail only to an address
    a password account of the org signs in with, which accepts it; any other gets it from
    the inviter, spending no mail limit. Where self-signup makes accounts in the org, the
    link signs its person up, and is mailed to any address."""
    world.login_emails = {"contractor@gmail.example"}
    out = await invite("Contractor@Gmail.example")
    assert (out.outcome, out.emailed, out.signs_up) == ("invited", True, False)
    assert [m["to"] for m in world.mail] == ["contractor@gmail.example"]
    out = await invite("stranger@example.net")
    assert (out.outcome, out.emailed, out.signs_up) == ("invited", False, False)
    assert out.invite_id in world.invites
    assert len(world.mail) == 1 and len(world.mail_asked) == 1
    monkeypatch.setattr(settings, "self_signup", "open")
    monkeypatch.setattr(settings, "self_signup_org", "o")
    out = await invite("stranger@example.net")
    assert (out.outcome, out.emailed, out.signs_up) == ("invited", True, True)


@pytest.mark.asyncio
async def test_an_email_verified_for_someone_in_the_org_is_granted_and_told(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example/")
    out = await invite("SSO@example.com", "viewer")
    assert (out.outcome, out.subject, out.emailed) == ("granted", "sso-handle", True)
    assert world.notices == [
        {
            "to": "sso@example.com",
            "inviter": "admin-ann",
            "namespace": "ns",
            "role": "viewer",
            "url": "https://loom.example/memories?namespace=ns",
        }
    ]
    assert world.mail == [] and world.invites == {}
    # Past the mail limits the grant stands, and nobody is told.
    world.may_mail = False
    assert (await invite("sso@example.com")).emailed is False
    # A handle names no address to tell.
    world.may_mail = True
    assert (await invite("robin")).emailed is False
    assert len(world.notices) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [BackendUnavailableError("down"), idna.IDNAError("bad label")])
async def test_a_grant_stands_when_its_notice_cannot_be_sent(
    world: World, error: Exception
) -> None:
    """A mail limit that cannot be read, or an address whose domain IDNA refuses, after the
    grant is written: the answer is the grant, untold."""
    world.mail_error = error
    out = await invite("sso@example.com")
    assert (out.outcome, out.subject, out.emailed) == ("granted", "sso-handle", False)
    assert [g.subject for g, _ in world.grants] == ["sso-handle"] and world.notices == []


@pytest.mark.asyncio
async def test_a_notice_whose_namespace_cannot_be_read_counts_no_mail_limit(world: World) -> None:
    world.kind_error = BackendUnavailableError("down")
    out = await invite("sso@example.com")
    assert (out.outcome, out.emailed) == ("granted", False)
    assert world.mail_asked == [] and world.notices == []


@pytest.mark.asyncio
async def test_a_server_that_sends_no_mail_reads_no_login_email(world: World) -> None:
    """Nor counts a mail limit, for a link or for a grant's notice; the answer still says
    whether the link signs someone up."""
    world.can_send = False
    world.org_admins = {"admin-ann"}
    out = await invite("robin@example.com")
    assert (out.outcome, out.emailed, out.invite_id in world.invites) == ("invited", False, True)
    assert out.signs_up
    out = await invite("sso@example.com")
    assert (out.outcome, out.emailed) == ("granted", False)
    assert world.login_reads == [] and world.mail_asked == []
    assert world.mail == [] and world.notices == []


@pytest.mark.asyncio
async def test_an_email_granted_as_typed_or_with_no_token_is_not_told(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under single sign-on only, an address no account holds is granted as typed, no one
    Loom knows yet; a request with no token, even for a verified email, has no inviter to
    count the mail limits against."""
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    assert (await invite("new@example.com")).emailed is False
    set_current_auth(None)
    assert (await invite("sso@example.com")).emailed is False
    assert world.notices == [] and world.mail_asked == []


@pytest.mark.asyncio
async def test_a_notice_for_a_repository_opens_it_in_repositories(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    world.kinds["ns"] = "code"
    assert (await invite("sso@example.com", "viewer")).emailed is True
    assert world.notices[0]["url"] == "https://loom.example/repositories?repo=ns"


@pytest.mark.asyncio
async def test_a_repositorys_emails_name_its_roles_as_it_does(world: World) -> None:
    """A repository's viewer is a reader and its admin a maintainer, in the link's email and
    in a notice, as the dashboard names them."""
    world.kinds["ns"] = "code"
    assert (await invite("robin@example.com", "admin")).emailed is True
    assert (await invite("sso@example.com", "viewer")).emailed is True
    assert (world.mail[0]["role"], world.notices[0]["role"]) == ("maintainer", "reader")
    world.kinds["ns"] = "memory"
    await invite("sso@example.com", "admin")
    assert world.notices[1]["role"] == "admin"


def test_a_notice_opens_each_kind_of_namespace_where_the_dashboard_shows_it() -> None:
    assert mod._opens("col-q3", "memory") == "/library?collection=col-q3"
    assert mod._opens("code-acme-api", "code") == "/repositories?repo=code-acme-api"
    assert mod._opens("bugs", "tracker") == "/graph?mode=patterns&namespace=bugs"
    assert mod._opens("bugs", "qa") == "/graph?mode=patterns&namespace=bugs"
    assert mod._opens("team", "memory") == "/memories?namespace=team"
    assert mod._opens("team", None) == "/memories?namespace=team"
    assert mod._opens("a b/c", "memory") == "/memories?namespace=a%20b%2Fc"


@pytest.mark.asyncio
async def test_past_the_mail_limits_the_link_is_still_made_and_not_emailed(world: World) -> None:
    world.may_mail = False
    out = await invite("robin@example.com")
    assert (out.outcome, out.emailed, world.mail) == ("invited", False, [])
    assert out.invite_id in world.invites


@pytest.mark.parametrize(
    ("base", "sends"), [("/", False), (" ", False), ("https://loom.example/", True)]
)
def test_mail_is_sent_only_with_a_link_to_put_in_it(
    base: str, sends: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "smtp_url", "smtp://relay.example:25")
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    monkeypatch.setattr(settings, "public_base_url", base)
    assert mail.can_send() is sends


@pytest.mark.asyncio
async def test_mail_stops_at_twenty_an_hour_per_inviter_and_three_a_day_per_address(
    auth_attempts: Any,
) -> None:
    to_one = [await mod._may_mail("o", f"ann-{i}", "m@example.com") for i in range(4)]
    assert to_one == [True, True, True, False]
    by_one = [await mod._may_mail("o", "bea", f"p{i}@example.com") for i in range(21)]
    assert by_one == [True] * 20 + [False]
    # Each limit is counted only once the one before it admits: the refused attempts
    # spent no org or mailbox room.
    kinds = Counter(r["kind"] for r in auth_attempts.rows)
    assert kinds == {"invite.mail.inviter": 23, "invite.mail.org": 23, "invite.mail.address": 23}
    # An address at its limit spends none of an inviter's, whatever `+tag` it carries.
    tagged = [await mod._may_mail("o", "cid", f"m+{i}@example.com") for i in range(20)]
    assert tagged == [False] * 20
    assert await mod._may_mail("o", "cid", "fresh@example.com") is True
    # Dots in the local part and a domain's Unicode and ASCII spellings are one mailbox.
    spelled = ["jo@bücher.example", "j.o@xn--bcher-kva.example", "jo@BÜCHER.example"] * 2
    assert [await mod._may_mail("o", f"dan-{i}", a) for i, a in enumerate(spelled)] == [
        True,
        True,
        True,
        False,
        False,
        False,
    ]


@pytest.mark.asyncio
async def test_mail_stops_at_a_hundred_an_hour_per_org_however_many_inviters_sign_up(
    auth_attempts: Any,
) -> None:
    sent = [await mod._may_mail("o", f"new-{i}", f"p{i}@example.com") for i in range(101)]
    assert sent == [True] * 100 + [False]
    # An org at its limit spends none of an inviter's.
    assert sum(r["kind"] == "invite.mail.inviter" for r in auth_attempts.rows) == 100
    # Another org's room is its own.
    assert await mod._may_mail("p", "new-0", "q@example.com") is True


@pytest.mark.asyncio
async def test_the_accepter_again_is_not_answered_a_lower_role_as_done(world: World) -> None:
    """Spent by robin, who holds only the viewer grant from before: the writer grant
    failed and the link could not be reopened. Answering viewer would read as the
    invitation done; the link is used, and a new one is asked for."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    invite_id = domain.invite_id(secret)
    world.invites[invite_id] = world.invites[invite_id].accepted("robin")
    world.grants.append(
        (GrantsCreateInput(org="o", namespace="ns", subject="robin", role="viewer"), None)
    )
    signed_in("robin")
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(secret)
    world.grants.append(
        (GrantsCreateInput(org="o", namespace="ns", subject="robin", role="writer"), None)
    )
    assert (await accept(secret)).role == "writer"


@pytest.mark.asyncio
async def test_the_makers_grant_is_read_as_the_gate_reads_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the admin grant of a namespace just registered: a lagging read would refuse
    the admin the gate let in."""
    seen: list[bool] = []

    async def role(*_a: Any) -> Role:
        seen.append(sequential_reads_active())
        return Role.ADMIN

    monkeypatch.setattr(mod, "account_grant_role", role)
    await invite("robin@example.com")
    assert seen == [True]
    # Listed right after, the new link stands: a lagging read would mark it stopped.
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert seen == [True, True] and [r.stopped for r in listed.rows] == [False]


@pytest.mark.asyncio
async def test_the_makers_org_admin_row_is_read_as_the_gate_reads_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An owner whose org admin row was just written on another replica invites someone
    with no account: a lagging read would say the link signs nobody up, and mail no one."""
    seen: list[bool] = []

    async def is_admin(org: str, subject: str) -> bool:
        seen.append(sequential_reads_active())
        return sequential_reads_active()  # a replica that has not seen the row says no

    monkeypatch.setattr("server.core.org_admins.is_admin", is_admin)
    out = await invite("stranger@example.net")
    assert (out.outcome, out.emailed, out.signs_up) == ("invited", True, True)
    assert seen == [True]


@pytest.mark.asyncio
async def test_a_secret_no_invitation_holds_takes_no_claim(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any signed-in person can send one: it must not cost a lease's write and release."""

    def no_claim(*_a: Any) -> Any:
        raise AssertionError("claimed an invitation that does not exist")

    monkeypatch.setattr(mod, "invite_change", no_claim)
    signed_in("robin")
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(domain.new_secret())


@pytest.mark.asyncio
async def test_an_accept_answers_the_kind_so_a_repository_opens_among_repositories(
    world: World,
) -> None:
    world.kinds["ns"] = "code"
    secret = secret_of((await invite("robin@example.com", "viewer")).link_path)
    signed_in("robin")
    assert (await accept(secret)).kind == "code"
    # The accepter again, after a lost reply.
    assert (await accept(secret)).kind == "code"


@pytest.mark.asyncio
async def test_an_accepter_opening_the_link_again_is_refused_once_the_namespace_is_deleted(
    world: World,
) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    signed_in("robin")
    await accept(secret)
    world.active = False
    with pytest.raises(NotFoundError, match="its namespace is deleted"):
        await accept(secret)


@pytest.mark.asyncio
async def test_the_link_lets_one_person_in_once_as_granted_by_its_maker(world: World) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    signed_in("robin")
    out = await accept(secret)
    assert (out.namespace, out.role, out.kind) == ("ns", "writer", "memory")
    assert [(g.subject, g.role, issuer) for g, issuer in world.grants] == [
        ("robin", "writer", "admin-ann")
    ]
    assert world.invites[domain.invite_id(secret)].accepted_by == "robin"
    signed_in("someone-else")
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(secret)
    assert len(world.grants) == 1


@pytest.mark.asyncio
async def test_its_accepter_opening_a_used_link_again_is_answered_their_role(
    world: World,
) -> None:
    """A retry after a lost reply writes nothing; once the grant is gone, the link is."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    signed_in("robin")
    await accept(secret)
    writes = len(world.writes)
    assert (await accept(secret)).role == "writer"
    assert (len(world.grants), len(world.writes)) == (1, writes)
    world.grants.clear()
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(secret)


@pytest.mark.asyncio
async def test_its_accepter_is_answered_their_role_after_a_cancel_of_the_used_link(
    world: World,
) -> None:
    out = await invite("robin@example.com")
    signed_in("robin")
    await accept(secret_of(out.link_path))
    scope = GrantsCancelInviteInput(org="o", namespace="ns", invite_id=out.invite_id)
    assert (await mod.handle_grants_cancel_invite(scope)).cancelled is False
    writes = len(world.writes)
    assert (await accept(secret_of(out.link_path))).role == "writer"
    assert len(world.writes) == writes


@pytest.mark.asyncio
async def test_a_higher_role_held_already_stands(world: World) -> None:
    secret = secret_of((await invite("robin@example.com", "viewer")).link_path)
    world.grant_error = GrantWouldDowngradeError(current_role="admin", requested_role="viewer")
    signed_in("robin")
    assert (await accept(secret)).role == "admin"
    assert world.invites[domain.invite_id(secret)].state == "accepted"


@pytest.mark.asyncio
async def test_a_failed_grant_leaves_the_link_open(world: World) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.grant_error = BackendUnavailableError("down")
    signed_in("robin")
    with pytest.raises(BackendUnavailableError):
        await accept(secret)
    iid = domain.invite_id(secret)
    assert [w.state for w in world.writes if w.invite_id == iid] == ["open", "accepted", "open"]
    world.grant_error = None
    assert (await accept(secret)).role == "writer"


@pytest.mark.asyncio
async def test_a_lost_reply_to_the_spend_leaves_the_link_open(world: World) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.put_error = BackendUnavailableError("lost reply")
    signed_in("robin")
    with pytest.raises(BackendUnavailableError):
        await accept(secret)
    iid = domain.invite_id(secret)
    assert [w.state for w in world.writes if w.invite_id == iid] == ["open", "accepted", "open"]
    assert world.grants == []


@pytest.mark.asyncio
async def test_a_cancelled_accept_leaves_the_link_open(world: World) -> None:
    """anyio raises a cancellation again at every await of its scope: the reopen still
    runs to its end."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    signed_in("robin")
    with anyio.CancelScope() as scope:
        world.cancel = scope
        await accept(secret)
    assert scope.cancelled_caught
    iid = domain.invite_id(secret)
    assert [w.state for w in world.writes if w.invite_id == iid] == ["open", "accepted", "open"]
    assert world.grants == []


@pytest.mark.asyncio
async def test_two_people_opening_one_link_at_once_let_in_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import grant_claims
    from tests.unit.claims_fake import memory_claims

    claims = memory_claims(monkeypatch)
    monkeypatch.setattr(grant_claims, "take", claims.take)
    monkeypatch.setattr(mod, "invite_change", grant_claims.invite_change)
    secret = secret_of((await invite("robin@example.com")).link_path)

    async def as_(subject: str) -> Any:
        signed_in(subject)
        return await accept(secret)

    got = await asyncio.gather(as_("robin"), as_("carol"), return_exceptions=True)
    assert sorted(type(g).__name__ for g in got) == ["GrantsAcceptInviteOutput", "NotFoundError"]
    assert len(world.grants) == 1


@pytest.mark.asyncio
async def test_a_namespace_retired_since_the_invitation_admits_nobody(world: World) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.active = False
    signed_in("robin")
    with pytest.raises(NotFoundError, match="its namespace is deleted"):
        await accept(secret)
    assert world.grants == [] and world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_a_cancel_while_a_failing_accept_is_in_flight_keeps_the_link_closed(
    world: World,
) -> None:
    out = await invite("robin@example.com")
    # A lower role robin holds already, which the link's retry must not answer.
    world.grants.append(
        (GrantsCreateInput(org="o", namespace="ns", subject="robin", role="viewer"), None)
    )
    answers: list[bool] = []

    async def cancel() -> None:
        signed_in("admin-ann")
        scope = GrantsCancelInviteInput(org="o", namespace="ns", invite_id=out.invite_id)
        answers.append((await mod.handle_grants_cancel_invite(scope)).cancelled)
        signed_in("robin")

    world.during_grant, world.grant_error = cancel, BackendUnavailableError("down")
    signed_in("robin")
    with pytest.raises(BackendUnavailableError):
        await accept(secret_of(out.link_path))
    # Not open when the cancel came, so not cancelled by it; and not reopened after it.
    assert answers == [False] and world.invites[out.invite_id].state == "cancelled"
    # Its grant never landed, so robin's retry finds the link closed.
    world.during_grant, world.grant_error = None, None
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(secret_of(out.link_path))


@pytest.mark.asyncio
async def test_a_failure_after_the_grant_landed_leaves_the_link_used(world: World) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.grant_error, world.grant_lands = BackendUnavailableError("lost reply"), True
    signed_in("robin")
    with pytest.raises(BackendUnavailableError):
        await accept(secret)
    iid = domain.invite_id(secret)
    assert [w.state for w in world.writes if w.invite_id == iid] == ["open", "accepted"]
    world.grant_error, world.grant_lands = None, False
    signed_in("someone-else")
    with pytest.raises(NotFoundError):
        await accept(secret)
    assert [g.subject for g, _ in world.grants] == ["robin"]


@pytest.mark.asyncio
async def test_an_invitation_never_outlasts_its_makers_admin(world: World) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.maker_roles["admin-ann"] = Role.WRITER  # lowered, or None when revoked
    signed_in("robin")
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await accept(secret)
    assert world.invites[domain.invite_id(secret)].state == "open"
    assert world.grants == []


@pytest.mark.asyncio
async def test_a_stopped_link_admits_again_once_its_maker_is_admin_again(world: World) -> None:
    """It stands on its maker's grants, as a delegated token does."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.maker_roles["admin-ann"] = Role.WRITER
    signed_in("robin")
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await accept(secret)
    world.maker_roles["admin-ann"] = Role.ADMIN
    assert (await accept(secret)).role == "writer"
    assert [(g.subject, issuer) for g, issuer in world.grants] == [("robin", "admin-ann")]


@pytest.mark.asyncio
async def test_an_admin_only_a_token_makes_makes_no_link(world: World) -> None:
    """A platform admin or an operator's token holds no grant a later read could tell
    from a revoked one."""
    world.maker_roles = {}
    with pytest.raises(ValidationError, match="neither makes 'admin-ann' admin there"):
        await invite("robin@example.com")
    assert world.invites == {} and world.mail_asked == []


@pytest.mark.asyncio
async def test_a_delegated_tokens_link_stands_on_its_creators_admin(world: World) -> None:
    signed_in("sa:helper-1a2b", service=True, creator="admin-ann")
    out = await invite("robin@example.com")
    assert world.invites[out.invite_id].created_by == "admin-ann"
    assert world.mail_asked == [("o", "admin-ann", "robin@example.com")]
    world.maker_roles["admin-ann"] = None  # the creator's admin revoked
    signed_in("robin")
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await accept(secret_of(out.link_path))
    assert world.grants == []


@pytest.mark.asyncio
async def test_an_org_admins_link_stands_on_their_live_org_admin_row(world: World) -> None:
    """An org admin with no grant there invites through their row, read when the link is
    made and again when it is accepted: once the row is revoked the link admits nobody,
    and is listed stopped."""
    world.org_admins = {"boss"}
    signed_in("boss")
    out = await invite("robin@example.com")
    assert world.invites[out.invite_id].created_by == "boss"
    world.org_admins.clear()
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert [r.stopped for r in listed.rows] == [True]
    signed_in("robin")
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await accept(secret_of(out.link_path))
    world.org_admins.add("boss")
    assert (await accept(secret_of(out.link_path))).role == "writer"
    assert [(g.subject, issuer) for g, issuer in world.grants] == [("robin", "boss")]


@pytest.mark.asyncio
async def test_an_org_admin_row_is_no_standing_on_a_personal_collection(world: World) -> None:
    """A personal collection is its owner's alone: no org admin administers it."""
    world.org_admins = {"boss"}
    assert await mod._maker_admin("o", "col-q3", "boss") == "org_admin"
    assert await mod._maker_admin("o", "col-me-ann", "boss") is None
    world.maker_roles["boss"] = Role.ADMIN
    assert await mod._maker_admin("o", "col-me-ann", "boss") == "grant"


@pytest.mark.asyncio
async def test_an_org_admins_link_stops_with_their_account(world: World) -> None:
    world.org_admins = {"boss"}
    world.disabled.add("boss")
    signed_in("boss")
    with pytest.raises(ValidationError, match="neither makes 'boss' admin there"):
        await invite("robin@example.com")
    assert world.invites == {}


@pytest.mark.asyncio
async def test_a_failed_read_of_the_makers_grants_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)

    async def unreadable(*_a: Any) -> Role | None:
        fail_closed.note_unreadable()
        return None

    monkeypatch.setattr(mod, "account_grant_role", unreadable)
    signed_in("robin")
    with pytest.raises(BackendUnavailableError, match="could not be read"):
        await accept(secret)  # a 503: the dashboard keeps the link
    assert world.invites[domain.invite_id(secret)].state == "open"
    signed_in("admin-ann")
    with pytest.raises(BackendUnavailableError, match="could not be read"):
        await invite("other@example.com")
    assert world.grants == [] and len(world.invites) == 1


@pytest.mark.parametrize("ended", ["disabled", "revoked"])
@pytest.mark.asyncio
async def test_a_link_stops_with_its_makers_account(world: World, ended: str) -> None:
    """As a token delegated by the maker stops: a disabled account, or a revoked subject."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    getattr(world, ended).add("admin-ann")
    signed_in("robin")
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await accept(secret)
    assert world.grants == [] and world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.parametrize("role", ["writer", "viewer"])
@pytest.mark.asyncio
async def test_a_repository_takes_only_its_own_roles_by_invitation(world: World, role: str) -> None:
    """A repository's roles are viewer and admin: a writer invitation is refused before
    any link is made, and a viewer one is accepted as viewer."""
    world.kinds["ns"] = "code"
    if role == "writer":
        with pytest.raises(ValidationError) as refused:
            await invite("robin@example.com", role)
        assert refused.value.extra["code"] == "ROLE_CEILING" and world.invites == {}
        return
    secret = secret_of((await invite("robin@example.com", role)).link_path)
    signed_in("robin")
    assert (await accept(secret)).role == "viewer"


@pytest.mark.asyncio
async def test_a_collection_is_invited_to_and_accepted_on_as_a_namespace_is(
    world: World,
) -> None:
    """A shared collection takes a writer invitation under the real ceiling, and its link
    grants on the collection; a personal one is refused before any link is made."""
    world.kinds.update({"col-me-ann": "collection", "col-team": "collection"})
    with pytest.raises(ValidationError, match="personal collection"):
        await mod.handle_grants_invite(
            GrantsInviteInput(
                org="o", namespace="col-me-ann", to="robin@example.com", role="writer"
            )
        )
    out = await mod.handle_grants_invite(
        GrantsInviteInput(org="o", namespace="col-team", to="robin@example.com", role="writer")
    )
    fragment = parse_qs(urlsplit(out.link_path).fragment)
    assert fragment["namespace"] == ["col-team"]
    signed_in("robin")
    got = await mod.handle_grants_accept_invite(
        GrantsAcceptInviteInput(org="o", namespace="col-team", secret=fragment["invite"][0])
    )
    assert (got.namespace, got.role) == ("col-team", "writer")
    assert [(g.namespace, g.subject, g.role) for g, _ in world.grants] == [
        ("col-team", "robin", "writer")
    ]


@pytest.mark.asyncio
async def test_the_held_handle_reads_see_another_replicas_write() -> None:
    """`grants.invite` reads a handle or an email's account right after a grant, a sign-up
    or a link another replica took, and a namespace right after its registration: each
    read runs with sequential consistency."""
    seen: list[bool] = []

    class _CH:
        async def query_one(self, *_a: object, **_k: object) -> None:
            seen.append(sequential_reads_active())

        async def query_all(self, *_a: object, **_k: object) -> list[Any]:
            seen.append(sequential_reads_active())
            return []

    await mod.namespaces_repo.account_handle("acme", "robin", ch=_CH())  # type: ignore[arg-type]
    await mod.grants_repo.granted_spelling("acme", "robin", ch=_CH())  # type: ignore[arg-type]
    await mod.namespaces_repo.active_kind("acme", "team", ch=_CH())  # type: ignore[arg-type]
    await aliases.verified_owner("acme", "robin@corp.example", ch=_CH())
    assert seen == [True, True, True, True]


@pytest.mark.asyncio
async def test_a_namespace_scoped_token_is_refused_at_the_gate() -> None:
    """The gate checks no namespace role for an accept, and a namespace-scoped token's
    authority is per namespace: it answers 400, as for every such op."""
    from server.auth.authz import check_authorized
    from server.operations.registry import ALL_OPERATIONS

    op = next(o for o in ALL_OPERATIONS if o.name == "grants.accept_invite")
    assert op.skip_namespace_authz and not (op.row_scoped or op.deployment_scoped)
    scoped = AuthInfo(
        subject="robin",
        org="o",
        namespaces=("home",),
        roles=(),
        is_service_account=False,
        ns_roles=(("home", "admin"),),
    )
    with pytest.raises(IdentityIncompleteError):
        await check_authorized(scoped, op.required_role, org="o")


@pytest.mark.asyncio
async def test_a_list_past_its_page_says_more_follow(world: World) -> None:
    made = datetime.now(UTC)
    for n in range(3):
        world.invites[f"i{n}"] = domain.Invite(
            org="o", namespace="ns", invite_id=f"i{n}", email=f"p{n}@example.com",
            role="writer", created_by="admin-ann", created_at=made,
            expires_at=int(time.time()) + 3600,
        )  # fmt: skip
    scope = GrantsListInvitesInput(org="o", namespace="ns", limit=2)
    listed = await mod.handle_grants_list_invites(scope)
    assert (len(listed.rows), listed.truncated) == (2, True)
    assert listed.next_cursor is not None
    del world.invites["i0"]
    listed = await mod.handle_grants_list_invites(scope)
    assert (len(listed.rows), listed.truncated, listed.next_cursor) == (2, False, None)


@pytest.mark.parametrize("ended", ["lowered", "disabled", "revoked"])
@pytest.mark.asyncio
async def test_a_link_whose_maker_no_longer_stands_is_listed_stopped(
    world: World, ended: str
) -> None:
    """It admits nobody until its maker stands again, so it is listed, marked, to cancel."""
    made = await invite("robin@example.com")
    scope = GrantsListInvitesInput(org="o", namespace="ns")
    assert [r.stopped for r in (await mod.handle_grants_list_invites(scope)).rows] == [False]
    if ended == "lowered":
        world.maker_roles["admin-ann"] = Role.WRITER
    else:
        getattr(world, ended).add("admin-ann")
    listed = (await mod.handle_grants_list_invites(scope)).rows
    assert [(r.invite_id, r.stopped) for r in listed] == [(made.invite_id, True)]


@pytest.mark.parametrize(("cut", "stands"), [(60, False), (-60, True)])
@pytest.mark.asyncio
async def test_a_makers_cutoff_ends_only_the_links_made_before_it(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: int, stands: bool
) -> None:
    """A cutoff ends the maker's tokens issued before it, and so the links made before it,
    judged by when the link was made, not by now."""
    monkeypatch.setattr(mod, "is_revoked", revocation.is_revoked)
    secret = secret_of((await invite("robin@example.com")).link_path)
    key = domain.invite_id(secret)
    made = datetime.fromtimestamp(int(time.time()) - 3600, UTC)
    world.invites[key] = replace(world.invites[key], created_at=made)
    monkeypatch.setattr(revocation, "_cut_off", {"admin-ann": int(made.timestamp()) + cut})
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert [r.stopped for r in listed.rows] == [not stands]
    signed_in("robin")
    if stands:
        assert (await accept(secret)).role == "writer"
    else:
        with pytest.raises(NotFoundError, match="no longer stands behind it"):
            await accept(secret)


@pytest.mark.asyncio
async def test_an_end_users_links_stop_with_their_revocation(world: World) -> None:
    """An end user's tokens are revoked under `<org>/user:<id>`, and so are their links."""
    world.maker_roles["user:42"] = Role.ADMIN
    signed_in("user:42")
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.revoked.add("o/user:42")
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert [r.stopped for r in listed.rows] == [True]
    signed_in("robin")
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await accept(secret)
    assert world.grants == []


@pytest.mark.asyncio
async def test_a_failed_read_earlier_in_the_request_does_not_refuse_the_maker(
    world: World,
) -> None:
    fail_closed.note_unreadable()  # a read the gate made and survived
    assert (await invite("robin@example.com")).outcome == "invited"


@pytest.mark.asyncio
async def test_a_role_this_build_does_not_know_is_unlisted_and_admits_nobody(
    world: World,
) -> None:
    out = await invite("robin@example.com")
    world.invites[out.invite_id] = replace(world.invites[out.invite_id], role="owner")
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert listed.rows == []
    signed_in("robin")
    with pytest.raises(NotFoundError):
        await accept(secret_of(out.link_path))
    assert world.grants == []


@pytest.mark.asyncio
async def test_an_erased_makers_links_close_and_lose_their_name(world: World) -> None:
    opened = await invite("a@example.com")
    used = await invite("b@example.com")
    signed_in("robin")
    await accept(secret_of(used.link_path))
    assert await mod.forget_maker("o", "admin-ann") == 2
    assert [(i.state, i.created_by) for i in world.invites.values()] == [
        ("cancelled", ""),
        ("accepted", ""),
    ]
    with pytest.raises(NotFoundError):
        await accept(secret_of(opened.link_path))


@pytest.mark.asyncio
async def test_an_inactive_namespace_gets_no_invitation(world: World) -> None:
    world.active = False
    with pytest.raises(NotFoundError, match="not an active namespace"):
        await invite("robin@example.com")
    assert world.invites == {}


@pytest.mark.asyncio
async def test_where_sign_in_is_single_sign_on_only_an_email_is_granted_as_typed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    out = await invite("New@Example.com")
    assert (out.outcome, out.subject, out.link_path) == ("granted", "New@Example.com", "")
    assert [(g.subject, g.role) for g, _ in world.grants] == [("New@Example.com", "writer")]
    assert world.invites == {} and world.mail == []
    # The address is checked as for a link: one no identity provider signs in as is refused.
    with pytest.raises(ValidationError, match="not an email address"):
        await invite("alice@corp")
    assert len(world.grants) == 1


@pytest.mark.asyncio
async def test_in_an_org_with_its_own_connection_an_email_is_granted_as_typed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_connection_fake.serve(monkeypatch, org_connection_fake.connection("o"))
    out = await invite("New@Example.com")
    assert (out.outcome, out.subject, out.link_path) == ("granted", "New@Example.com", "")
    assert world.invites == {} and world.mail == []
    # Another org's connection leaves this org's invitations as they were.
    org_connection_fake.serve(monkeypatch, org_connection_fake.connection("beta"))
    assert (await invite("robin@example.com")).link_path


def test_a_state_this_build_does_not_know_is_closed() -> None:
    made = datetime(2026, 1, 1, tzinfo=UTC)
    open_row = domain.Invite(
        org="o",
        namespace="ns",
        invite_id="h",
        email="m@example.com",
        role="writer",
        created_by="ann",
        created_at=made,
        expires_at=2**31,
    ).row()
    assert domain.Invite.from_row(open_row).is_open(0)
    assert not domain.Invite.from_row({**open_row, "state": "revoked"}).is_open(0)


@pytest.mark.asyncio
async def test_an_expired_or_cancelled_link_admits_nobody(world: World) -> None:
    expired = secret_of((await invite("a@example.com")).link_path)
    iid = domain.invite_id(expired)
    world.invites[iid] = replace(world.invites[iid], expires_at=int(time.time()) - 1)
    cancelled = (await invite("b@example.com")).invite_id
    out = await mod.handle_grants_cancel_invite(
        GrantsCancelInviteInput(org="o", namespace="ns", invite_id=cancelled)
    )
    assert out.cancelled is True
    assert (world.invites[cancelled].state, world.invites[cancelled].accepted_by) == (
        "cancelled",
        "",
    )
    again = await mod.handle_grants_cancel_invite(
        GrantsCancelInviteInput(org="o", namespace="ns", invite_id=cancelled)
    )
    assert again.cancelled is False
    signed_in("robin")
    with pytest.raises(NotFoundError):
        await accept(expired)
    with pytest.raises(NotFoundError):
        await accept("not-a-link")
    assert world.grants == []


@pytest.mark.parametrize(
    ("subject", "org", "service", "via", "words"),
    [
        ("sa:bot", "o", True, "", "a person"),
        ("bot", "o", True, "", "a person"),  # a service account's token, its subject unprefixed
        ("group:eng", "o", False, "", "a person"),
        ("robin", "other", False, "", "sign in to 'o'"),
        # A trusted caller acting for robin, whatever its own token: robin signs in himself.
        ("robin", "o", False, "gateway", "a person"),
        ("robin", "o", True, "gateway", "a person"),
    ],
)
@pytest.mark.asyncio
async def test_only_a_person_of_the_org_accepts(
    world: World, subject: str, org: str, service: bool, via: str, words: str
) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    signed_in(subject, org=org, service=service, impersonated_by=via)
    with pytest.raises(ValidationError, match=words):
        await accept(secret)
    assert world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.parametrize(("org", "role"), [("*", Role.WRITER), ("other", Role.PLATFORM_ADMIN)])
@pytest.mark.asyncio
async def test_an_org_wildcard_or_other_org_token_is_refused_at_accept(
    world: World, org: str, role: Role
) -> None:
    """An org-wildcard token and a platform admin's pass the transport's org check: the
    invitation still asks for a sign-in to its own org."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    set_current_auth(
        AuthInfo(
            subject="robin", org=org, namespaces=("*",), roles=(role,), is_service_account=False
        )
    )
    with pytest.raises(ValidationError, match="sign in to 'o'"):
        await accept(secret)
    assert world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_the_mail_carries_the_link(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(mail, "_send", sent.append)
    args = {"inviter": "ann", "namespace": "ns", "role": "writer", "url": "u", "expires_at": 0}
    args["signs_up"] = False
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    assert await mail.send_invite("m@example.com", **{**args, "url": "https://x/l#s"})
    assert "https://x/l#s" in sent[0].get_content()
    assert sent[0]["Date"] and sent[0]["Message-ID"].endswith("@example.com>")
    # An internationalised domain goes out in IDNA's ASCII form, for a relay without SMTPUTF8.
    assert await mail.send_invite("info@bücher.example", **args)
    assert sent[1]["To"] == "info@xn--bcher-kva.example"
    # A header with a line break is refused by the email library: reported as not sent.
    assert await mail.send_invite("m@example.com\nBcc: x@y.z", **args) is False


@pytest.mark.asyncio
async def test_the_notice_says_where_the_role_is(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(mail, "_send", sent.append)
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    url = "https://x/library?collection=col-q3"
    args = {"namespace": "col-q3", "role": "viewer", "url": url}
    assert await mail.send_notice("m@bücher.example", inviter="ann", **args)
    msg = sent[0]
    assert (msg["To"], msg["Subject"]) == (
        "m@xn--bcher-kva.example",
        "ann added you to col-q3 on Loom",
    )
    assert msg.get_content() == (
        f"ann added you to the Loom namespace col-q3, with the role viewer.\n\nOpen it:\n{url}\n"
    )
    assert msg["Date"] and msg["Message-ID"].endswith("@example.com>")
    # No person to name, and a namespace registered under a sentence, which it does not print.
    assert await mail.send_notice(
        "m@example.com", **{**args, "inviter": "", "namespace": "Q3 plan"}
    )
    assert sent[1]["Subject"] == "You were added to a namespace on Loom"
    assert "You were added to a Loom namespace, with the role viewer." in sent[1].get_content()


@pytest.mark.asyncio
async def test_a_join_request_says_who_asks_and_where(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(mail, "_send", sent.append)
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    url = "https://x/memories?namespace=team"
    args = {
        "namespace": "team",
        "role": "writer",
        "url": url,
        "restricted_admin": None,
    }
    assert await mail.send_request("ann@example.com", requester="pat", **args)
    assert (sent[0]["To"], sent[0]["Subject"]) == (
        "ann@example.com",
        "pat asks for access to team on Loom",
    )
    assert sent[0].get_content() == (
        "pat asks for access to the Loom namespace team, with the role writer.\n\n"
        f"You can approve or decline it in Loom:\n{url}\n"
    )
    assert await mail.send_request("ann@example.com", requester="", **args)
    assert sent[1]["Subject"] == "Someone asks for access to team on Loom"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "page", "words"),
    [
        ("memory", "memories?namespace=vault", ("viewer", "admin")),
        # A repository names its viewer a reader and its admin a maintainer.
        ("code", "repositories?repo=vault", ("reader", "maintainer")),
    ],
)
async def test_a_join_request_on_a_restricted_namespace_says_which_token_decides(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    page: str,
    words: tuple[str, str],
) -> None:
    """An admin of a restricted namespace who is no org admin cannot decide the request
    from their own sign-in, so the email does not offer the link as enough: it names the
    token that decides it, and the admin role as the namespace names it."""
    sent: list[Any] = []

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        return [f"{s}@example.com" for s in subjects]

    monkeypatch.setattr(mail, "_send", sent.append)
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    signed_in("pat")
    await mod.tell_admins(
        "o", "vault", kind=kind, requester="pat", role="viewer", admins=["ann"], restricted=True
    )
    role, admin = words
    [msg] = sent
    assert (msg["To"], msg["Subject"]) == (
        "ann@example.com",
        "pat asks for access to vault on Loom",
    )
    assert msg.get_content() == (
        f"pat asks for access to the Loom namespace vault, with the role {role}.\n\n"
        "The namespace is restricted, so the request is approved or declined only from a "
        f"token whose own role there is {admin}: the sign-in of an org admin or platform "
        "admin, or a token an operator mints in your name. Open it in Loom:\n"
        f"https://loom.example/{page}\n"
    )


@pytest.fixture
def admins(world: World, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The requests `tell_admins` sends; each admin but `ci-bot` has an account email."""
    sent: list[dict[str, Any]] = []

    async def request(to: str, **kw: Any) -> bool:
        sent.append({"to": to, **kw})
        return True

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        world.login_reads.extend(subjects)
        return [f"{s}@example.com" for s in subjects if s != "ci-bot"]

    monkeypatch.setattr(mod.mail, "send_request", request)
    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    signed_in("pat")
    return sent


@pytest.mark.asyncio
async def test_a_join_request_emails_each_admin_with_an_account_email(
    world: World, admins: list[dict[str, Any]]
) -> None:
    """Counted against the requester, and linked to the page that shows the namespace."""
    await mod.tell_admins(
        "o",
        "api",
        kind="code",
        requester="pat",
        role="viewer",
        admins=["ann", "ci-bot", "bea"],
        restricted=False,
    )
    assert sorted(admins, key=lambda m: m["to"]) == [
        {
            "to": f"{a}@example.com",
            "requester": "pat",
            "namespace": "api",
            "role": "reader",  # as a repository names its viewer
            "url": "https://loom.example/repositories?repo=api",
            "restricted_admin": None,  # a standard namespace's email names no token
        }
        for a in ("ann", "bea")
    ]
    assert sorted(world.mail_asked) == [
        ("o", "pat", "ann@example.com"),
        ("o", "pat", "bea@example.com"),
    ]
    # The join waited on the mail limits and the mail server, so it is held to that budget.
    assert current_budget_shape() == "mail"


@pytest.mark.asyncio
async def test_a_join_request_on_a_restricted_namespace_tells_each_email_so(
    world: World, admins: list[dict[str, Any]]
) -> None:
    """The join's `restricted` reaches every email, which then names the token that
    decides the request by the admin role's word."""
    await mod.tell_admins(
        "o",
        "vault",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "bea"],
        restricted=True,
    )
    assert sorted((m["to"], m["restricted_admin"]) for m in admins) == [
        ("ann@example.com", "admin"),
        ("bea@example.com", "admin"),
    ]


@pytest.mark.asyncio
async def test_the_mail_limits_are_asked_one_address_at_a_time(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each limit counts one address's attempt before the next is asked, so the room left
    under a limit goes to the first addresses: attempts made side by side near a limit
    can all be refused at its recount, and still count."""
    asking: list[str] = []
    most = 0

    async def may_mail(org: str, maker: str, to: str) -> bool:
        nonlocal most
        asking.append(to)
        most = max(most, len(asking))
        await asyncio.sleep(0)
        asking.remove(to)
        return True

    monkeypatch.setattr(mod, "_may_mail", may_mail)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "bea", "cy"],
        restricted=False,
    )
    assert most == 1 and len(admins) == 3


@pytest.mark.asyncio
async def test_the_admitted_emails_are_sent_side_by_side(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The join waits for the slowest send, not for each in turn: every admitted email is
    in flight before the first one ends."""
    sending: list[str] = []
    most = 0

    async def may_mail(org: str, maker: str, to: str) -> bool:
        return True

    async def request(to: str, **_: Any) -> bool:
        nonlocal most
        sending.append(to)
        most = max(most, len(sending))
        await asyncio.sleep(0)
        sending.remove(to)
        return True

    monkeypatch.setattr(mod, "_may_mail", may_mail)
    monkeypatch.setattr(mod.mail, "send_request", request)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "bea", "cy", "dee"],
        restricted=False,
    )
    assert most == 4


@pytest.mark.asyncio
async def test_a_removal_for_good_says_which_source_lost_how_many_and_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source, the counts and the reason; never a title, an address or who asked. A
    copy a legal hold keeps, or one still being deleted, is not said to be gone, and a
    mirrored source's counts are withheld."""
    sent: list[Any] = []
    monkeypatch.setattr(mail, "_send", sent.append)
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    args = {"source": "decks", "namespace": "team", "reason": "privacy", "url": "https://x/library"}
    assert await mail.send_privacy_removal("ann@example.com", counts=mail.RemovalCounts(3), **args)
    assert sent[0]["Subject"] == "Documents removed for good in team on Loom"
    assert sent[0].get_content() == (
        "3 documents of the source decks in the Loom namespace team are removed for good "
        "(privacy) and cannot be restored.\n\n"
        "The source's documents in Loom:\nhttps://x/library\n"
    )
    counts = mail.RemovalCounts(5, held=1, pending=2)
    assert await mail.send_privacy_removal("ann@example.com", counts=counts, **args)
    assert (
        sent[1]
        .get_content()
        .startswith(
            "5 documents of the source decks in the Loom namespace team are removed for good "
            "(privacy) and cannot be restored. 1 is under a legal hold and deleted when the hold "
            "is released. 2 are still being deleted.\n"
        )
    )
    assert await mail.send_privacy_removal("ann@example.com", counts=None, **args)
    shown = sent[2].get_content()
    assert shown.startswith("The documents of the source decks in the Loom namespace team are")
    assert "legal hold" in shown and not any(c.isdigit() for c in shown.split("\n")[0])


@pytest.mark.asyncio
async def test_a_removal_for_good_emails_each_admin_with_an_account_email(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted against the person who removed them, under the same limits as a join
    request, and linked to the Documents page. The removal's own budget shape still
    prices its request: `mail` is a join request's."""
    from server.identity.app import admin_mail
    from server.observability.budget_shape import current_budget_shape, note_budget_shape

    told: list[dict[str, Any]] = []

    async def listed(ch: Any, org: str, namespace: str) -> list[str]:
        return ["ann", "ci-bot", "bea"]

    async def removal(to: str, **kw: Any) -> bool:
        told.append({"to": to, **kw})
        return True

    monkeypatch.setattr(admin_mail, "list_namespace_admins", listed)
    monkeypatch.setattr(mail, "send_privacy_removal", removal)
    note_budget_shape("for_good")
    await admin_mail.tell_source_admins(
        "o", "team", source="decks", documents=2, held=1, reason="legal"
    )
    assert current_budget_shape() == "for_good"
    assert sorted(m["to"] for m in told) == ["ann@example.com", "bea@example.com"]
    assert told[0]["url"] == "https://loom.example/library?namespace=team&sources=open"
    assert told[0]["counts"] == mail.RemovalCounts(2, held=1)
    assert sorted(world.mail_asked) == [
        ("o", "pat", "ann@example.com"),
        ("o", "pat", "bea@example.com"),
    ]
    # A mirror's counts are withheld; a removal that found no copy tells nobody.
    told.clear()
    await admin_mail.tell_source_admins(
        "o", "team", source="decks", documents=2, withheld=True, reason="legal"
    )
    assert [m["counts"] for m in told] == [None, None]
    told.clear()
    await admin_mail.tell_source_admins("o", "team", source="decks", documents=0, reason="legal")
    assert told == []
    # A read that fails tells nobody and fails nothing.

    async def unread(ch: Any, org: str, namespace: str) -> list[str]:
        raise RuntimeError("down")

    monkeypatch.setattr(admin_mail, "list_namespace_admins", unread)
    told.clear()
    await admin_mail.tell_source_admins("o", "team", source="decks", documents=2, reason="legal")
    assert told == []


@pytest.mark.asyncio
async def test_a_limit_that_cannot_be_read_refuses_only_its_address(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def may_mail(org: str, maker: str, to: str) -> bool:
        if to.startswith("bea@"):
            raise BackendUnavailableError("down")
        return True

    monkeypatch.setattr(mod, "_may_mail", may_mail)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "bea", "cy"],
        restricted=False,
    )
    assert [m["to"] for m in admins] == ["ann@example.com", "cy@example.com"]


@pytest.mark.asyncio
async def test_a_mailbox_two_admins_share_gets_one_email(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two spellings the mail limits fold together reach one inbox."""

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        return ["ann.lee@corp.example", "annlee+loom@corp.example", "bea@corp.example"]

    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "ann-2", "bea"],
        restricted=False,
    )
    assert len(admins) == 2 and admins[-1]["to"] == "bea@corp.example"


@pytest.mark.asyncio
async def test_an_address_idna_refuses_leaves_the_others_told(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SSO account's stored email is checked for an `@` only, so its domain may be one
    the mail limits cannot fold: that admin is skipped, and the join does not fail."""

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        return ["ann@corp_lab.example", "bea@corp.example"]

    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "bea"],
        restricted=False,
    )
    assert [m["to"] for m in admins] == ["bea@corp.example"]


@pytest.mark.asyncio
async def test_a_join_request_whose_admin_addresses_idna_refuses_reads_no_limit(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No limit is read for an address the limits cannot fold. The request is held to the
    `mail` budget all the same, noted before the addresses were read, so its budget tells
    nothing of the admins' addresses."""

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        return ["ann@corp_lab.example"]

    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    await mod.tell_admins(
        "o", "team", kind="memory", requester="pat", role="writer", admins=["ann"], restricted=False
    )
    assert admins == [] and world.mail_asked == []
    assert current_budget_shape() == "mail"


@pytest.mark.asyncio
async def test_a_delegated_tokens_request_counts_against_its_creator(
    world: World, admins: list[dict[str, Any]]
) -> None:
    """And names nobody: the request is the service account's."""
    signed_in("sa:pat-7f3a2b", service=True, creator="pat")
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="sa:pat-7f3a2b",
        role="viewer",
        admins=["ann"],
        restricted=False,
    )
    assert world.mail_asked == [("o", "pat", "ann@example.com")]
    assert [(m["requester"], m["role"]) for m in admins] == [("", "viewer")]


@pytest.mark.asyncio
async def test_a_join_request_emails_no_admin_past_a_limit_or_with_no_mail(
    world: World, admins: list[dict[str, Any]]
) -> None:
    # A server that sends no mail reads no admin's email, nor counts a limit.
    world.can_send = False
    await mod.tell_admins(
        "o", "team", kind="memory", requester="pat", role="writer", admins=["ann"], restricted=False
    )
    assert world.login_reads == [] and world.mail_asked == []
    assert current_budget_shape() == ""  # no mail work done
    # Admins with no account email (an agent's) leave nothing to ask, and the request is
    # held to the `mail` budget all the same: which admins hold an address is theirs.
    world.can_send = True
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ci-bot"],
        restricted=False,
    )
    assert world.login_reads == ["ci-bot"] and world.mail_asked == []
    assert current_budget_shape() == "mail"
    world.may_mail = False
    await mod.tell_admins(
        "o", "team", kind="memory", requester="pat", role="writer", admins=["ann"], restricted=False
    )
    assert admins == [] and world.mail_asked == [("o", "pat", "ann@example.com")]
    assert current_budget_shape() == "mail"  # the limits were read


@pytest.mark.asyncio
async def test_a_join_request_asks_at_most_one_mailbox_per_mail_thread(
    world: World, admins: list[dict[str, Any]]
) -> None:
    """The first in address order: no send queues behind another of the request, and one
    request spends a bounded share of the org's hourly mail."""
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["a1", "a2", "a3", "a4", "a5"],
        restricted=False,
    )
    asked = [to for (_, _, to) in world.mail_asked]
    assert asked == ["a1@example.com", "a2@example.com", "a3@example.com", "a4@example.com"]
    assert len(admins) == mod.mail.THREADS == 4


@pytest.mark.asyncio
async def test_a_mailbox_past_its_limit_still_counts_toward_the_four(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One refused is not replaced by the next, so a sender past its limit reads at most
    four limits, and another spelling of a refused mailbox is not asked again."""
    asked: list[str] = []

    async def may_mail(org: str, maker: str, to: str) -> bool:
        asked.append(to)
        return mod._mailbox(to) != "a2@example.com"

    monkeypatch.setattr(mod, "_may_mail", may_mail)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["a1", "a2", "a3", "a4", "a5"],
        restricted=False,
    )
    assert asked == ["a1@example.com", "a2@example.com", "a3@example.com", "a4@example.com"]
    assert [m["to"] for m in admins] == ["a1@example.com", "a3@example.com", "a4@example.com"]

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        return ["a.2@example.com", "a2+loom@example.com", "bea@example.com"]

    asked.clear()
    admins.clear()
    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["a2", "a2-notes", "bea"],
        restricted=False,
    )
    assert asked == ["a.2@example.com", "bea@example.com"]
    assert [m["to"] for m in admins] == ["bea@example.com"]


@pytest.mark.asyncio
async def test_a_join_request_with_no_token_emails_no_admin(
    world: World, admins: list[dict[str, Any]]
) -> None:
    """As auth off serves one: nobody to count the mail limits against, and a requester
    named only by the request."""
    set_current_auth(None)
    await mod.tell_admins(
        "o", "team", kind="memory", requester="pat", role="writer", admins=["ann"], restricted=False
    )
    assert admins == [] and world.login_reads == [] and world.mail_asked == []


@pytest.mark.asyncio
async def test_an_admin_whose_email_fails_leaves_the_others_told(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mail server refuses one admin's email: reported not sent, the others go out."""
    sent: list[str] = []

    def send(msg: Any) -> None:
        if msg["To"].startswith("ann@"):
            raise OSError("relay closed")
        sent.append(msg["To"])

    async def login_emails(org: str, subjects: list[str], **_: Any) -> list[str]:
        return [f"{s}@example.com" for s in subjects]

    monkeypatch.setattr(mail, "_send", send)
    monkeypatch.setattr(mod.namespaces_repo, "login_emails", login_emails)
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    signed_in("pat")
    await mod.tell_admins(
        "o",
        "team",
        kind="memory",
        requester="pat",
        role="writer",
        admins=["ann", "bea"],
        restricted=False,
    )
    assert sent == ["bea@example.com"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_fails", [False, True])
async def test_a_join_request_stands_when_its_email_cannot_be_sent(
    world: World, admins: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, read_fails: bool
) -> None:
    """A mail limit, or the admins' emails, that cannot be read: logged, never raised, since
    the request is on file."""

    async def down(*_: Any, **__: Any) -> list[str]:
        raise BackendUnavailableError("down")

    if read_fails:
        monkeypatch.setattr(mod.namespaces_repo, "login_emails", down)
    else:
        world.mail_error = BackendUnavailableError("down")
    await mod.tell_admins(
        "o", "team", kind="memory", requester="pat", role="writer", admins=["ann"], restricted=False
    )
    assert admins == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "service", "creator", "via", "named"),
    [
        ("admin-ann", False, "", "", "admin-ann"),
        ("sa:ann-7f3a2b", True, "admin-ann", "", "admin-ann"),  # a delegated token: its creator
        ("admin-ann", True, "", "gateway", "admin-ann"),  # a trusted caller on her behalf
        # A delegated trusted caller: its creator.
        ("bob", True, "admin-ann", "gateway", "admin-ann"),
        ("ci-bot", True, "", "", ""),  # a service account acting as itself, prefix or not
        ("sa:bot-7f3a2b", True, "", "", ""),
        ("user:42", False, "", "", ""),
    ],
)
async def test_the_mail_names_a_person_who_invited_and_no_service_account(
    world: World, subject: str, service: bool, creator: str, via: str, named: str
) -> None:
    world.maker_roles[subject] = Role.ADMIN
    signed_in(subject, service=service, creator=creator, impersonated_by=via)
    await invite("robin@example.com")
    assert world.mail[0]["inviter"] == named
    msg = mail._message(
        "m@example.com",
        inviter=named,
        namespace="ns",
        role="writer",
        url="u",
        expires_at=0,
        signs_up=False,
    )
    lead = f"{named} invited you" if named else "You are invited"
    assert msg["Subject"] == f"{lead} to ns on Loom"
    assert msg.get_content().startswith(f"{lead} to the Loom namespace ns")


@pytest.mark.asyncio
async def test_a_send_past_the_timeout_is_reported_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound is the whole send's: the invite answers only after it. A send that is
    never bounded hangs here rather than passing."""
    held = threading.Event()
    monkeypatch.setattr(mail, "_send", lambda msg: held.wait())
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    monkeypatch.setattr(settings, "smtp_timeout_seconds", 0.05)
    args = {"inviter": "ann", "namespace": "ns", "role": "writer", "url": "u", "expires_at": 0}
    try:
        assert await mail.send_invite("m@example.com", **args, signs_up=False) is False
    finally:
        held.set()


@pytest.mark.parametrize(
    "namespace",
    [
        "Your Loom account is locked. Restore access at https://evil.example/restore",
        "evil.example/r",
    ],
)
def test_the_email_names_a_namespace_only_as_the_server_names_one(
    monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """Any viewer can register a namespace under free text and invite to it; the email,
    sent as the operator's address, prints no such text."""
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    args = {"inviter": "ann", "role": "writer", "url": "u", "expires_at": 0, "signs_up": False}
    msg = mail._message("m@example.com", namespace=namespace, **args)
    assert namespace not in msg.as_string()
    assert msg["Subject"] == "ann invited you to a namespace on Loom"
    assert msg.get_content().startswith("ann invited you to a Loom namespace, with the role")
    named = mail._message("m@example.com", namespace="team-alpha", **args)
    assert named["Subject"] == "ann invited you to team-alpha on Loom"


@pytest.mark.asyncio
async def test_a_send_runs_on_the_mails_own_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stalled relay keeps a send's thread past the timeout: not one of the threads every
    other `asyncio.to_thread` caller shares."""
    ran_on: list[str] = []
    monkeypatch.setattr(mail, "_send", lambda msg: ran_on.append(threading.current_thread().name))
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    args = {"inviter": "ann", "namespace": "ns", "role": "writer", "url": "u", "expires_at": 0}
    assert await mail.send_invite("m@example.com", **args, signs_up=False) is True
    assert [n.startswith("loom-mail") for n in ran_on] == [True]


def test_a_mail_server_url_a_send_cannot_connect_to_is_refused_at_load() -> None:
    from pydantic import ValidationError

    from server.settings import Settings

    for url in ("", "smtp://mail.example.com", "smtps://u:p@mail.example.com:465"):
        assert Settings(_env_file=None, smtp_url=url).smtp_url == url  # type: ignore[call-arg]
    for url in (
        "smtp+starttls://mail.example.com",
        "mail://x",
        "smtp://",
        "smtps://user:pw@",
        "smtp://mail.example.com:abc",
        "smtp://mail.example.com:70000",
        "smtp://mail.example.com:0",
        # The password where urllib reads a port or a bracketed host: with no host, or
        # after a `/` in it.
        "smtps://loom:pw-canary",
        "smtps://loom:pw-canary/x@mail.example.com:465",
        "smtps://loom:pw@[canary]/x@mail.example.com:465",
    ):
        with pytest.raises(ValidationError, match="smtp_url") as refused:
            Settings(_env_file=None, smtp_url=url)  # type: ignore[call-arg]
        assert "canary" not in str(refused.value)


def test_a_from_value_that_names_no_single_address_is_refused_at_load() -> None:
    from pydantic import ValidationError

    from server.settings import Settings

    for sender in (
        "",
        "loom@example.com",
        "Loom <loom@example.com>",
        '"Acme, Inc." <l@x.example>',
        "Lööm <l@x.example>",
    ):
        assert Settings(_env_file=None, mail_from=sender).mail_from == sender  # type: ignore[call-arg]
    # The four before the last read as two mailboxes, or as another one, when it is sent;
    # a relay without SMTPUTF8 refuses the last.
    for sender in (
        "Loom",
        "Loom <loom>",
        "loom@",
        "loom@example.com\r\nBcc: x@example.com",
        "Acme, Inc. <loom@example.com>",
        "Acme; Inc <loom@example.com>",
        "a@b <loom@example.com>",
        "a,b@example.com",
        "Loom <loom@bücher.example>",
    ):
        with pytest.raises(ValidationError, match="mail_from"):
            Settings(_env_file=None, mail_from=sender)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "error", [IndexError("string index out of range"), AttributeError("token_type")]
)
def test_a_from_value_the_header_parser_cannot_read_is_refused_at_load(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """What Python 3.12.0 to 3.12.3 do for `loom@` and for a display name that ends in a
    `.` right before its `<`, on every interpreter: the load names the setting."""
    from email.headerregistry import AddressHeader

    from pydantic import ValidationError

    from server.settings import Settings

    def unreadable(value: str) -> None:
        raise error

    monkeypatch.setattr(AddressHeader, "value_parser", staticmethod(unreadable))
    # A value every interpreter accepts, so only the stand-in's error refuses it.
    with pytest.raises(ValidationError, match="mail_from"):
        Settings(_env_file=None, mail_from="Loom <loom@example.com>")  # type: ignore[call-arg]


class _SMTP:
    """smtplib's client as `_send` drives it, recording what it was asked."""

    opened: ClassVar[list[tuple[str, int, float]]] = []
    last: ClassVar[_SMTP]
    starttls_offered = True

    def __init__(self, host: str, port: int, *, timeout: float, context: Any = None) -> None:
        self.calls: list[Any] = []
        type(self).opened.append((host, port, timeout))
        type(self).last = self

    def __enter__(self) -> _SMTP:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def ehlo(self) -> None:
        self.calls.append("ehlo")

    def has_extn(self, name: str) -> bool:
        return self.starttls_offered and name == "starttls"

    def starttls(self, *, context: Any) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", user, password))

    def send_message(self, msg: Any) -> None:
        self.calls.append("send")


def test_smtp_is_reached_within_the_timeout_and_sends_only_over_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_SMTP, "opened", [])
    monkeypatch.setattr(smtplib, "SMTP", _SMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _SMTP)
    monkeypatch.setattr(settings, "smtp_timeout_seconds", 3.0)
    msg = mail._message(
        "m@example.com",
        inviter="ann",
        namespace="ns",
        role="writer",
        url="u",
        expires_at=0,
        signs_up=False,
    )

    monkeypatch.setattr(settings, "smtp_url", "smtps://loom%40example.com:p%40ss@mail.example.com")
    mail._send(msg)
    assert _SMTP.last.calls == [("login", "loom@example.com", "p@ss"), "send"]

    monkeypatch.setattr(settings, "smtp_url", "smtp://loom:pw@mail.example.com")
    mail._send(msg)
    assert _SMTP.last.calls == ["ehlo", "starttls", "ehlo", ("login", "loom", "pw"), "send"]
    assert _SMTP.opened == [("mail.example.com", 465, 3.0), ("mail.example.com", 587, 3.0)]

    # A server without STARTTLS sees neither the password nor the link, login or not.
    monkeypatch.setattr(_SMTP, "starttls_offered", False)
    for url in ("smtp://loom:pw@mail.example.com", "smtp://mail.example.com"):
        monkeypatch.setattr(settings, "smtp_url", url)
        with pytest.raises(smtplib.SMTPNotSupportedError):
            mail._send(msg)
        assert _SMTP.last.calls == ["ehlo"]


class _Rows:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"v": len(self.rows) + 1}  # `next_version`'s read

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table == "loom.namespace_invites"
        self.rows.extend(rows)


@pytest.mark.asyncio
async def test_every_write_of_an_invitation_carries_every_column() -> None:
    """Under FINAL a column a rewrite left out would fall back to its default."""
    ch = _Rows()
    made = datetime(2026, 1, 1, tzinfo=UTC)
    invite = domain.Invite(
        org="acme",
        namespace="team",
        invite_id="h",
        email="m@example.com",
        role="writer",
        created_by="ann",
        created_at=made,
        expires_at=1,
    )
    await invites_repo.put(invite, ch=ch)  # type: ignore[arg-type]
    await invites_repo.put(invite.accepted("lee"), ch=ch)  # type: ignore[arg-type]
    await invites_repo.put(invite.forgotten(), ch=ch)  # type: ignore[arg-type]
    assert [sorted(r) for r in ch.rows] == [sorted(column_names("namespace_invites"))] * 3
    assert [(r["state"], r["accepted_by"], r["version"]) for r in ch.rows] == [
        ("open", "", 1),
        ("accepted", "lee", 2),
        ("cancelled", "", 3),
    ]


@pytest.mark.asyncio
async def test_a_grant_written_under_the_accepters_handle_keeps_the_link_used(
    world: World,
) -> None:
    """The accepter signs in as a verified email; the grant lands under its handle."""
    secret = secret_of((await invite("robin@example.com")).link_path)
    world.grant_error, world.grant_lands = BackendUnavailableError("lost reply"), True
    signed_in("sso@example.com")
    with pytest.raises(BackendUnavailableError):
        await accept(secret)
    assert [g.subject for g, _ in world.grants] == ["sso-handle"]
    assert world.invites[domain.invite_id(secret)].state == "accepted"


@pytest.mark.asyncio
async def test_a_link_its_maker_was_erased_from_during_a_failed_grant_stays_closed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = secret_of((await invite("robin@example.com")).link_path)
    # A lower role robin holds already, which the link's retry must not answer.
    world.grants.append(
        (GrantsCreateInput(org="o", namespace="ns", subject="robin", role="viewer"), None)
    )

    async def erased_meanwhile(*_a: Any, **_k: Any) -> None:
        await mod.forget_maker("o", "admin-ann")
        raise BackendUnavailableError("down")

    monkeypatch.setattr(mod, "store_grant", erased_meanwhile)
    signed_in("robin")
    with pytest.raises(BackendUnavailableError):
        await accept(secret)
    stored = world.invites[domain.invite_id(secret)]
    assert (stored.state, stored.created_by, stored.accepted_by) == ("accepted", "", "")
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(secret)


@pytest.mark.asyncio
async def test_a_users_erasure_takes_them_off_their_invitations(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.app import saga_steps
    from server.identity.app import grants

    async def _zero(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(grants, "revoke_subject", _zero)
    monkeypatch.setattr(grants, "forget_granter", _zero)
    monkeypatch.setattr(saga_steps.principal_steps, "delete_grant_rows_of_user", _zero)
    world.maker_roles["user:42"] = Role.ADMIN
    signed_in("user:42")
    made = await invite("robin@example.com")
    await saga_steps._step_revoke_grants_by_user("o", "42")
    left = world.invites[made.invite_id]
    assert (left.state, left.created_by) == ("cancelled", "")


class SignupCH:
    """The ClickHouse a sign-up reads and writes: the emails a password account of the org
    holds, the names in use, and each insert."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.emails: set[str] = set()
        self.names: set[str] = set()

    async def query_one(self, sql: str, params: Any = None) -> Any:
        if "count()" in sql:
            return {"n": int(params["ce"] in self.emails)}
        if "AS present" in sql and params["ns"] in self.names:
            return {"present": 1}
        return None

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))

    def accounts(self) -> list[tuple[str, str, str]]:
        return [
            (r["org"], r["namespace"], r["contact_email"])
            for table, rows in self.inserts
            if table == "loom.namespaces"
            for r in rows
        ]


class _Req:
    headers: dict[str, str] = {}
    client = type("C", (), {"host": "10.0.0.1"})()


@pytest.fixture
def signup_ch(
    world: World, monkeypatch: pytest.MonkeyPatch, auth_attempts: Any
) -> Iterator[SignupCH]:
    """Self-signup off, into another org than the link's; the link's maker, an org admin of
    its org, signed in to make it, and the sign-up sent with no token. The audit rows
    include the sign-up's session's (`password_sessions`)."""
    from server.auth import self_signup as ss
    from tests.unit.claims_fake import memory_claims
    from tests.unit.oauth_store_fake import password_sessions

    memory_claims(monkeypatch)  # the sign-up's own claims, without a lock table in the fake
    password_sessions(monkeypatch)
    monkeypatch.setattr(settings, "self_signup", "off")
    monkeypatch.setattr(settings, "self_signup_org", "dev")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    world.org_admins = {"admin-ann"}
    fake = SignupCH()
    monkeypatch.setattr(ss, "get_client", lambda: fake)

    async def emit(event_type: str, **kw: Any) -> str:
        world.audits.append({"event_type": event_type, **kw})
        return ""

    monkeypatch.setattr("server.observability.audit.emit", emit)
    yield fake


async def signup(secret: str, **kw: Any) -> Any:
    """A sign-up through the link, sent with no token; the link's maker is signed in
    again after it."""
    from server.auth import self_signup as ss

    body = {
        "namespace": "jo",
        "password": "hunter2hunter2",
        "org": "o",
        "invite": secret,
        "invite_namespace": "ns",
    }
    set_current_auth(None)
    try:
        return await ss.self_signup(ss.SelfSignupInput(**(body | kw)), _Req())  # type: ignore[arg-type]
    finally:
        signed_in("admin-ann")


async def signup_refusal(secret: str, **kw: Any) -> dict[str, Any]:
    from fastapi import HTTPException

    with pytest.raises((HTTPException, LoomServerError)) as refused:
        await signup(secret, **kw)
    error = refused.value
    if isinstance(error, LoomServerError):
        return {"status": error.status_code, **error.to_detail()}
    detail: dict[str, Any] = error.detail
    return {"status": error.status_code, **detail}


@pytest.mark.asyncio
async def test_a_sign_up_through_an_org_admins_link_is_admitted_in_its_org_with_sign_up_off(
    world: World, signup_ch: SignupCH
) -> None:
    """Outside `self_signup_org`, with LOOM_SELF_SIGNUP off: the account takes the
    invitation's email, and the same request spends the link for it and gives it the
    role, as granted by the link's maker."""
    secret = secret_of((await invite("Jo@Example.com")).link_path)
    out = await signup(secret)
    assert (out.org, out.subject, out.namespace, out.invite_accepted) == ("o", "jo", "jo", True)
    assert signup_ch.accounts() == [("o", "jo", "jo@example.com")]
    assert [(g.subject, g.role, issuer) for g, issuer in world.grants] == [
        ("jo", "writer", "admin-ann")
    ]
    spent = world.invites[domain.invite_id(secret)]
    assert (spent.state, spent.accepted_by) == ("accepted", "jo")
    # The session starts once the account holds the role.
    assert [(a["event_type"], a["actor"]) for a in world.audits] == [
        ("grants.accept_invite", "human:jo"),
        ("auth.password_signin", "jo"),
    ]
    assert world.audits[0]["subject"]["role"] == "writer"
    # A spent link admits no second sign-up.
    with pytest.raises(NotFoundError, match="admits nobody"):
        await signup(secret, namespace="jo-again")
    assert len(signup_ch.accounts()) == 1


@pytest.mark.asyncio
async def test_a_used_expired_or_cancelled_link_admits_no_sign_up(
    world: World, signup_ch: SignupCH
) -> None:
    for state in ("accepted", "cancelled", "expired"):
        out = await invite(f"{state}@example.com")
        made = world.invites[out.invite_id]
        if state == "expired":
            world.invites[out.invite_id] = replace(made, expires_at=int(time.time()) - 1)
        else:
            world.invites[out.invite_id] = replace(made, state=state)
        with pytest.raises(NotFoundError, match="admits nobody"):
            await signup(secret_of(out.link_path))
    # A secret no invitation holds, and one to another namespace, admit nobody either.
    with pytest.raises(NotFoundError):
        await signup("not-a-secret")
    secret = secret_of((await invite("jo@example.com")).link_path)
    with pytest.raises(NotFoundError):
        await signup(secret, invite_namespace="other")
    assert signup_ch.accounts() == [] and world.grants == []


@pytest.mark.asyncio
async def test_a_link_whose_maker_no_longer_stands_admits_no_sign_up(
    world: World, signup_ch: SignupCH
) -> None:
    secret = secret_of((await invite("jo@example.com")).link_path)
    world.maker_roles["admin-ann"] = Role.WRITER
    world.org_admins.clear()
    with pytest.raises(NotFoundError, match="no longer stands behind it"):
        await signup(secret)
    assert signup_ch.accounts() == [] and world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_an_email_that_holds_an_account_is_refused_and_the_link_stays_open(
    world: World, signup_ch: SignupCH
) -> None:
    """As a sign-up without a link is: the person signs in and accepts it instead."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    signup_ch.emails.add("jo@example.com")
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (409, "EMAIL_IN_USE")
    assert signup_ch.accounts() == [] and world.grants == []
    assert world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_a_taken_name_leaves_the_link_open_whoever_holds_it(
    world: World, signup_ch: SignupCH
) -> None:
    """The name's holder already holds the role there: the link was not given to them, so
    it opens again for the person it was made for."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    signup_ch.names.add("carol")
    held = GrantsCreateInput(org="o", namespace="ns", subject="carol", role="admin")
    world.grants.append((held, None))
    refused = await signup_refusal(secret, namespace="carol")
    assert (refused["status"], refused["code"]) == (409, "NAMESPACE_CLAIMED")
    assert world.invites[domain.invite_id(secret)].state == "open"
    assert (await signup(secret)).subject == "jo"


@pytest.mark.asyncio
async def test_an_email_sent_with_a_link_must_be_its_own(world: World, signup_ch: SignupCH) -> None:
    secret = secret_of((await invite("jo@example.com")).link_path)
    refused = await signup_refusal(secret, email="someone@example.com")
    assert (refused["status"], refused["code"]) == (400, "INVITE_EMAIL_MISMATCH")
    assert world.invites[domain.invite_id(secret)].state == "open"
    assert (await signup(secret, email=" JO@example.com ")).subject == "jo"
    assert signup_ch.accounts() == [("o", "jo", "jo@example.com")]


@pytest.mark.asyncio
async def test_a_failed_grant_after_the_sign_up_answers_the_account_and_opens_the_link(
    world: World, signup_ch: SignupCH
) -> None:
    """The account is made, so its token is the answer; the link opens again, and the
    person, signed in, accepts it."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    world.grant_error = BackendUnavailableError("down")
    out = await signup(secret)
    assert (out.subject, out.invite_accepted) == ("jo", False) and out.token
    assert signup_ch.accounts() == [("o", "jo", "jo@example.com")]
    assert world.invites[domain.invite_id(secret)].state == "open"
    assert [a["event_type"] for a in world.audits] == ["auth.password_signin"]
    world.grant_error = None
    signed_in("jo")
    assert (await accept(secret)).role == "writer"


@pytest.mark.asyncio
async def test_a_refused_session_after_the_sign_up_leaves_the_account_its_role(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The role is given before the session starts: a session limit that refuses it sends
    the person to sign in, to the account that holds the role."""
    from server.auth import oauth

    async def limited(*_a: Any, **_k: Any) -> Any:
        raise oauth.OAuthError(
            "temporarily_unavailable", 429, description="", headers={"Retry-After": "3600"}
        )

    monkeypatch.setattr(oauth, "password_session", limited)
    secret = secret_of((await invite("jo@example.com")).link_path)
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (429, "RATE_LIMITED")
    assert "the account was created" in refused["message"]
    assert signup_ch.accounts() == [("o", "jo", "jo@example.com")]
    assert [(g.subject, g.role) for g, _ in world.grants] == [("jo", "writer")]
    assert world.invites[domain.invite_id(secret)].state == "accepted"


@pytest.mark.asyncio
async def test_a_grant_that_landed_before_its_reply_was_lost_answers_the_invitation_taken(
    world: World, signup_ch: SignupCH
) -> None:
    """The role stands, so the link stays used and the answer and the audit row say so."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    world.grant_error, world.grant_lands = BackendUnavailableError("lost reply"), True
    out = await signup(secret)
    assert (out.subject, out.invite_accepted) == ("jo", True)
    assert [(g.subject, g.role) for g, _ in world.grants] == [("jo", "writer")]
    assert world.invites[domain.invite_id(secret)].state == "accepted"
    assert [(a["event_type"], a["actor"]) for a in world.audits] == [
        ("grants.accept_invite", "human:jo"),
        ("auth.password_signin", "jo"),
    ]
    assert world.audits[0]["subject"]["role"] == "writer"


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", [False, True])
async def test_a_failed_grant_whose_reopen_fails_too_answers_the_account_and_leaves_the_link_used(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    """The reopen reads the grant first, under the link's claim; when that read fails too,
    the account is answered with `invite_accepted` False and the link stays used by it, so
    its signed-in accept answers the role only if the grant had landed."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    world.grant_error, world.grant_lands = BackendUnavailableError("down"), landed

    async def unreadable(*_a: Any) -> None:
        raise BackendUnavailableError("down")

    with monkeypatch.context() as m:
        m.setattr(mod, "_grant_now", unreadable)
        out = await signup(secret)
    assert (out.subject, out.invite_accepted) == ("jo", False) and out.token
    assert signup_ch.accounts() == [("o", "jo", "jo@example.com")]
    used = world.invites[domain.invite_id(secret)]
    assert (used.state, used.accepted_by) == ("accepted", "jo")
    assert [a["event_type"] for a in world.audits] == ["auth.password_signin"]
    held = [(g.subject, g.role) for g, _ in world.grants]
    assert held == ([("jo", "writer")] if landed else [])
    world.grant_error, world.grant_lands = None, False
    signed_in("jo")
    if landed:
        assert (await accept(secret)).role == "writer"
    else:
        with pytest.raises(NotFoundError, match="admits nobody"):
            await accept(secret)


@pytest.mark.asyncio
async def test_a_cancelled_grant_after_the_sign_up_opens_the_link_again(
    world: World, signup_ch: SignupCH
) -> None:
    """A client gone mid-request: nothing answers, and the link is open for the account."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    with anyio.CancelScope() as scope:
        world.cancel = scope
        await signup(secret)
    assert scope.cancelled_caught
    assert signup_ch.accounts() == [("o", "jo", "jo@example.com")]
    assert world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_without_a_link_sign_up_keeps_its_settings(world: World, signup_ch: SignupCH) -> None:
    refused = await signup_refusal("", invite_namespace="", email="jo@example.com")
    assert (refused["status"], refused["code"]) == (404, "SELF_SIGNUP_DISABLED")
    assert signup_ch.accounts() == []


@pytest.mark.parametrize(
    "body",
    [
        {"invite": "s3cret", "invite_namespace": "", "org": "o"},
        {"invite": "s3cret", "invite_namespace": "ns", "org": None},
        {"invite": "", "invite_namespace": "ns", "org": "o"},
        # Without a link an email is needed, so no claim is keyed on an empty one.
        {"invite": "", "invite_namespace": "", "email": " "},
    ],
)
def test_a_link_is_sent_whole_and_a_sign_up_without_one_sends_an_email(
    body: dict[str, Any],
) -> None:
    from server.auth import self_signup as ss

    with pytest.raises(PydanticValidationError):
        ss.SelfSignupInput(namespace="jo", password="hunter2hunter2", **body)
    ss.SelfSignupInput(namespace="jo", password="hunter2hunter2", email="jo@example.com")


@pytest.mark.asyncio
async def test_a_made_up_link_is_refused_before_its_org_is_held(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cell in `recording` would record the org a request names: a link no invitation
    holds records no org, nor learns where one is placed. A real one is read first, then
    held."""
    from server.auth import tenancy

    held: list[str | None] = []

    async def ensure_held(org: str | None, auth: Any) -> None:
        held.append(org)

    monkeypatch.setattr(tenancy, "ensure_held", ensure_held)
    with pytest.raises(NotFoundError, match="admits nobody"):
        await signup("not-a-secret", org="anything")
    refused = await signup_refusal("not-a-secret", email="someone@example.com")
    assert (refused["status"], refused["code"]) == (404, "RESOURCE_NOT_FOUND")
    secret = secret_of((await invite("jo@example.com")).link_path)
    refused = await signup_refusal(secret, email="someone@example.com")
    assert (refused["status"], refused["code"]) == (400, "INVITE_EMAIL_MISMATCH")
    assert held == []
    assert (await signup(secret)).subject == "jo"
    assert held == ["o"]


@pytest.mark.asyncio
async def test_an_org_admins_row_is_read_once_to_invite_and_to_sign_up(
    world: World, signup_ch: SignupCH
) -> None:
    """An org admin with no grant there stands on the row, which also tells that their link
    signs a person up: one read for each."""
    world.maker_roles = {}
    world.org_admins = {"boss"}
    signed_in("boss")
    out = await invite("jo@example.com")
    assert out.signs_up and world.admin_reads == ["boss"]
    assert (await signup(secret_of(out.link_path))).invite_accepted
    assert world.admin_reads == ["boss", "boss"]


@pytest.mark.asyncio
async def test_a_namespace_admins_link_admits_a_sign_up_only_where_self_signup_does(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admin of the namespace who is no org admin adds no account to the org: with sign-up
    off its link is refused before it is spent, and stays open for an account to accept.
    Where self-signup makes accounts in the link's org, the link signs its person up."""
    world.org_admins.clear()
    secret = secret_of((await invite("jo@example.com")).link_path)
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (404, "SELF_SIGNUP_DISABLED")
    assert "maker is no org admin of this org" in refused["message"]
    monkeypatch.setattr(settings, "self_signup", "open")
    refused = await signup_refusal(secret)  # into `self_signup_org` only, which is another
    assert (refused["status"], refused["code"]) == (404, "SELF_SIGNUP_DISABLED")
    assert signup_ch.accounts() == [] and world.grants == []
    assert [w.state for w in world.writes] == ["open"]
    monkeypatch.setattr(settings, "self_signup_org", "o")
    assert (await signup(secret)).subject == "jo"
    assert [(g.subject, issuer) for g, issuer in world.grants] == [("jo", "admin-ann")]


@pytest.mark.asyncio
async def test_where_no_org_admin_rows_are_kept_the_refusal_names_self_signup(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Postgres deployment with no router: self-signup's settings decide every link, so
    the refusal sends nobody to an org admin."""
    from server.core import org_admins

    monkeypatch.setattr(org_admins, "kept", lambda: False)
    world.org_admins.clear()
    secret = secret_of((await invite("jo@example.com")).link_path)
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (404, "SELF_SIGNUP_DISABLED")
    assert "Self-signup makes no account in this org" in refused["message"]
    assert "ask the operator to open self-signup to this org" in refused["message"]
    assert "org admin" not in refused["message"]
    assert world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_on_an_org_host_a_link_signs_up_in_the_hosts_org_only(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As a password sign-in there reads only the host's accounts: an account of another org
    could not be used on the page it signed up from."""
    from server.auth import org_host

    secret = secret_of((await invite("jo@example.com")).link_path)
    monkeypatch.setattr(org_host, "current", lambda: "acme")
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (403, "SIGNUP_ORG_FIXED")
    assert signup_ch.accounts() == [] and world.invites[domain.invite_id(secret)].state == "open"
    monkeypatch.setattr(org_host, "current", lambda: "o")
    assert (await signup(secret)).org == "o"


@pytest.mark.asyncio
async def test_an_org_that_signs_in_through_its_own_identity_provider_admits_no_sign_up(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The org the link names decides, as for any sign-up: a link made before its org
    signed in only through its own provider makes no password account there."""
    from server.auth import org_connections

    async def sso_only(org: str) -> bool:
        return org == "o"

    secret = secret_of((await invite("jo@example.com")).link_path)
    monkeypatch.setattr(org_connections, "sso_only", sso_only)
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (404, "SELF_SIGNUP_SSO")
    assert signup_ch.accounts() == [] and world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_under_single_sign_on_a_link_admits_no_sign_up(
    world: World, signup_ch: SignupCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single sign-on makes no link, and one made before it admits no password account."""
    secret = secret_of((await invite("jo@example.com")).link_path)
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    refused = await signup_refusal(secret)
    assert (refused["status"], refused["code"]) == (404, "SELF_SIGNUP_SSO")
    assert world.invites[domain.invite_id(secret)].state == "open"
