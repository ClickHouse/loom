"""grants.invite gives a person a role by their handle or email: a grant when an account
signs in under it, an invitation link for an email no account holds, and a refusal for
a handle no account holds. grants.accept_invite spends a link once, for the signed-in
person, stamped as granted by the invitation's maker; a failed grant leaves it open."""

from __future__ import annotations

import contextlib
import smtplib
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import (
    BackendUnavailableError,
    GrantWouldDowngradeError,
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
from server.identity.app import invite_mail
from server.identity.app import invites as mod
from server.identity.domain import invites as domain
from server.identity.store import invites as invites_repo
from server.operations.base import Role
from server.settings import settings
from tests.unit.schema_ddl import column_names


class World:
    """The rows the handlers read and write, in memory."""

    def __init__(self) -> None:
        self.invites: dict[str, domain.Invite] = {}
        self.writes: list[domain.Invite] = []
        self.accounts = {"mlex"}
        self.verified = {"sso@example.com": "sso-handle"}
        self.grants: list[tuple[GrantsCreateInput, str | None]] = []
        self.grant_error: BaseException | None = None
        self.mail: list[dict[str, Any]] = []
        self.may_mail = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()

    async def put(invite: domain.Invite, **_: Any) -> None:
        w.invites[invite.invite_id] = invite
        w.writes.append(invite)

    async def get(org: str, namespace: str, invite_id: str, **_: Any) -> domain.Invite | None:
        found = w.invites.get(invite_id)
        return found if found and (found.org, found.namespace) == (org, namespace) else None

    async def open_on(
        org: str, namespace: str, now: int, limit: int, **_: Any
    ) -> list[domain.Invite]:
        return [i for i in w.invites.values() if i.is_open(now)][:limit]

    async def has_account(org: str, subject: str, **_: Any) -> bool:
        return subject.lower() in w.accounts

    async def is_active(org: str, namespace: str, **_: Any) -> bool:
        return True

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return w.verified.get(subject.lower(), subject)

    async def create_grant(input: GrantsCreateInput, *_a: Any, issuer: str | None = None) -> None:
        if w.grant_error is not None:
            raise w.grant_error
        w.grants.append((input, issuer))

    async def no_ceiling(*_a: Any, **_k: Any) -> None:
        return None

    @contextlib.asynccontextmanager
    async def claimed(*_a: Any) -> AsyncIterator[None]:
        yield

    async def send(to: str, **kw: Any) -> bool:
        w.mail.append({"to": to, **kw})
        return True

    monkeypatch.setattr(mod.invites_repo, "put", put)
    monkeypatch.setattr(mod.invites_repo, "get", get)
    monkeypatch.setattr(mod.invites_repo, "open_on", open_on)
    monkeypatch.setattr(mod.namespaces_repo, "has_account", has_account)
    monkeypatch.setattr(mod.namespaces_repo, "is_active", is_active)
    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical)
    monkeypatch.setattr(mod, "create_grant", create_grant)
    monkeypatch.setattr(mod, "_enforce_code_ceiling", no_ceiling)
    monkeypatch.setattr(mod, "invite_change", claimed)
    monkeypatch.setattr(mod.invite_mail, "send_invite", send)

    async def may_mail(*_a: Any) -> bool:
        return w.may_mail

    monkeypatch.setattr(mod, "_may_mail", may_mail)
    signed_in("admin-ann")
    yield w
    set_current_auth(None)


def signed_in(subject: str, *, org: str = "o", service: bool = False) -> None:
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=("ns",),
            roles=(Role.WRITER,),
            is_service_account=service,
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
    out = await invite("MLex")
    assert (out.outcome, out.subject, out.link_path) == ("granted", "MLex", "")
    assert [(g.subject, g.role) for g, _ in world.grants] == [("MLex", "writer")]
    assert world.invites == {}


@pytest.mark.asyncio
async def test_a_verified_email_is_granted_under_its_handle(world: World) -> None:
    out = await invite("sso@example.com", "viewer")
    assert (out.outcome, out.subject) == ("granted", "sso-handle")
    assert world.invites == {}


@pytest.mark.asyncio
async def test_a_handle_no_account_holds_is_refused_and_writes_nothing(world: World) -> None:
    with pytest.raises(NotFoundError, match="no account in o signs in as 'mlexx'"):
        await invite("mlexx")
    assert world.grants == [] and world.invites == {}


@pytest.mark.parametrize("to", ["sa:bot", "group:eng", "everyone", "user:42", "agent:x"])
@pytest.mark.asyncio
async def test_a_principal_is_left_to_grants_create(world: World, to: str) -> None:
    with pytest.raises(ValidationError, match="grants.create"):
        await invite(to)


@pytest.mark.asyncio
async def test_an_email_no_account_holds_gets_a_link_kept_only_as_its_hash(world: World) -> None:
    out = await invite("Michael@Example.com")
    assert out.outcome == "invited" and out.emailed is True
    secret = secret_of(out.link_path)
    stored = world.invites[out.invite_id]
    assert out.invite_id == domain.invite_id(secret) != secret
    assert secret not in repr(stored)
    assert (stored.email, stored.role, stored.created_by, stored.state) == (
        "michael@example.com",
        "writer",
        "admin-ann",
        "open",
    )
    assert stored.expires_at - time.time() == pytest.approx(settings.invite_ttl_seconds, abs=5)
    assert world.mail[0]["to"] == "michael@example.com"
    listed = await mod.handle_grants_list_invites(GrantsListInvitesInput(org="o", namespace="ns"))
    assert [r.email for r in listed.rows] == ["michael@example.com"]


@pytest.mark.asyncio
async def test_past_the_mail_limits_the_link_is_still_made_and_not_emailed(world: World) -> None:
    world.may_mail = False
    out = await invite("michael@example.com")
    assert (out.outcome, out.emailed, world.mail) == ("invited", False, [])
    assert out.invite_id in world.invites


@pytest.mark.asyncio
async def test_mail_waits_for_the_settings_then_counts_inviter_and_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, str]] = []

    class Gate:
        def __init__(self, name: str, answer: bool) -> None:
            self.name, self.answer = name, answer

        async def allow(self, key: str) -> bool:
            asked.append((self.name, key))
            return self.answer

    monkeypatch.setattr(mod, "_mail_by_inviter", Gate("inviter", True))
    monkeypatch.setattr(mod, "_mail_by_address", Gate("address", False))
    monkeypatch.setattr(invite_mail, "can_send", lambda: False)
    assert await mod._may_mail("o", "ann", "m@example.com") is False
    assert asked == []
    monkeypatch.setattr(invite_mail, "can_send", lambda: True)
    assert await mod._may_mail("o", "ann", "m@example.com") is False
    assert asked == [("inviter", "o/ann"), ("address", "m@example.com")]


@pytest.mark.asyncio
async def test_the_link_lets_one_person_in_once_as_granted_by_its_maker(world: World) -> None:
    secret = secret_of((await invite("michael@example.com")).link_path)
    signed_in("mlex")
    out = await accept(secret)
    assert (out.namespace, out.role) == ("ns", "writer")
    assert [(g.subject, g.role, issuer) for g, issuer in world.grants] == [
        ("mlex", "writer", "admin-ann")
    ]
    assert world.invites[domain.invite_id(secret)].accepted_by == "mlex"
    signed_in("someone-else")
    with pytest.raises(NotFoundError, match="used, cancelled or expired"):
        await accept(secret)
    assert len(world.grants) == 1


@pytest.mark.asyncio
async def test_a_higher_role_held_already_stands(world: World) -> None:
    secret = secret_of((await invite("michael@example.com", "viewer")).link_path)
    world.grant_error = GrantWouldDowngradeError(current_role="admin", requested_role="viewer")
    signed_in("mlex")
    assert (await accept(secret)).role == "admin"
    assert world.invites[domain.invite_id(secret)].state == "accepted"


@pytest.mark.asyncio
async def test_a_failed_grant_leaves_the_link_open(world: World) -> None:
    secret = secret_of((await invite("michael@example.com")).link_path)
    world.grant_error = BackendUnavailableError("down")
    signed_in("mlex")
    with pytest.raises(BackendUnavailableError):
        await accept(secret)
    iid = domain.invite_id(secret)
    assert [w.state for w in world.writes if w.invite_id == iid] == ["open", "accepted", "open"]
    world.grant_error = None
    assert (await accept(secret)).role == "writer"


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
    again = await mod.handle_grants_cancel_invite(
        GrantsCancelInviteInput(org="o", namespace="ns", invite_id=cancelled)
    )
    assert again.cancelled is False
    signed_in("mlex")
    with pytest.raises(NotFoundError):
        await accept(expired)
    with pytest.raises(NotFoundError):
        await accept("not-a-link")
    assert world.grants == []


@pytest.mark.parametrize(
    ("subject", "org", "service", "words"),
    [
        ("sa:bot", "o", True, "a person"),
        ("group:eng", "o", False, "a person"),
        ("mlex", "other", False, "sign in to o"),
    ],
)
@pytest.mark.asyncio
async def test_only_a_person_of_the_org_accepts(
    world: World, subject: str, org: str, service: bool, words: str
) -> None:
    secret = secret_of((await invite("michael@example.com")).link_path)
    signed_in(subject, org=org, service=service)
    with pytest.raises(ValidationError, match=words):
        await accept(secret)
    assert world.invites[domain.invite_id(secret)].state == "open"


@pytest.mark.asyncio
async def test_no_mail_settings_send_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(invite_mail, "_send", sent.append)
    monkeypatch.setattr(settings, "smtp_url", "")
    args = {"inviter": "ann", "namespace": "ns", "role": "writer", "url": "u", "expires_at": 0}
    assert await invite_mail.send_invite("m@example.com", **args) is False
    monkeypatch.setattr(settings, "smtp_url", "smtp://mail.example.com")
    monkeypatch.setattr(settings, "mail_from", "Loom <loom@example.com>")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example.com")
    assert await invite_mail.send_invite("m@example.com", **{**args, "url": "https://x/l#s"})
    assert "https://x/l#s" in sent[0].get_content()
    # A header with a line break is refused by the email library: reported as not sent.
    assert await invite_mail.send_invite("m@example.com\nBcc: x@y.z", **args) is False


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


def test_smtp_is_reached_within_the_timeout_and_logs_in_only_over_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_SMTP, "opened", [])
    monkeypatch.setattr(smtplib, "SMTP", _SMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _SMTP)
    monkeypatch.setattr(settings, "smtp_timeout_seconds", 3.0)
    msg = invite_mail._message(
        "m@example.com", inviter="ann", namespace="ns", role="writer", url="u", expires_at=0
    )

    monkeypatch.setattr(settings, "smtp_url", "smtps://loom%40example.com:p%40ss@mail.example.com")
    invite_mail._send(msg)
    assert _SMTP.last.calls == [("login", "loom@example.com", "p@ss"), "send"]

    monkeypatch.setattr(settings, "smtp_url", "smtp://loom:pw@mail.example.com")
    invite_mail._send(msg)
    assert _SMTP.last.calls == ["ehlo", "starttls", "ehlo", ("login", "loom", "pw"), "send"]
    assert _SMTP.opened == [("mail.example.com", 465, 3.0), ("mail.example.com", 587, 3.0)]

    # A server without STARTTLS never sees the password.
    monkeypatch.setattr(_SMTP, "starttls_offered", False)
    with pytest.raises(smtplib.SMTPNotSupportedError):
        invite_mail._send(msg)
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
    await invites_repo.put(invite.settled("accepted", "lee", made), ch=ch)  # type: ignore[arg-type]
    assert [sorted(r) for r in ch.rows] == [sorted(column_names("namespace_invites"))] * 2
    assert [(r["state"], r["accepted_by"], r["version"]) for r in ch.rows] == [
        ("open", "", 1),
        ("accepted", "lee", 2),
    ]
