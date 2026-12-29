"""An org admin's group consents (`delegation.admin_consent.set`, `.revoke`, `.list`): who
may call each, what a set checks before it writes, and the cut of every consent to the
admin's view."""

from __future__ import annotations

import base64
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pydantic
import pytest

from server.auth import authz, consent, machines, org_view, sharing
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.core.errors import (
    AuthInsufficientError,
    CursorInvalidError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.identity.api.models_delegation import (
    AdminConsentListInput,
    AdminConsentRevokeInput,
    AdminConsentSetInput,
)
from server.identity.app import delegation as h
from server.settings import settings
from tests.unit.principals import acting_as

CID = "b" * 32
# The org-wide admin check, which the `world` fixture replaces.
ORG_WIDE_ADMIN = authz.org_wide_admin


def _admin(subject: str = "lead@example.com", **over: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": subject,
        "org": "acme",
        "namespaces": ("*",),
        "roles": (authz.Role.ORG_ADMIN,),
        "is_service_account": False,
        "session_id": "sess-1",
        **over,
    }
    return AuthInfo(**fields)


def _group_consent(**over: Any) -> consent.Consent:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "org": "acme",
        "bot": "helpdesk",
        "person": "",
        "consent_id": CID,
        "kind": consent.ADMIN_GROUP,
        "group": "support-team",
        "roles": (("secret", "viewer"), ("support", "writer")),
        "granted_at": now,
        "expires_at": now + timedelta(days=7),
        "revoked": False,
        "granted_by": "lead@example.com",
        **over,
    }
    return consent.Consent(**fields)


class World:
    """The bot, the groups, the admin's view and what each store call was asked."""

    def __init__(self) -> None:
        self.admin = True
        self.bot: dict[str, Any] | None = {
            "name": "helpdesk",
            "org": "acme",
            "delegation": "consented",
            "public_client": False,
        }
        self.roles = [("support", "writer"), ("secret", "viewer")]
        self.groups = frozenset({"group:support-team"})
        self.view = OrgWideView(hidden=frozenset({"secret"}), readable=None)
        self.set: list[dict[str, Any]] = []
        self.revoked: list[tuple[str, str, str]] = []
        self.listed: list[dict[str, Any]] = []
        self.consents = [_group_consent()]
        self.more = False
        self.fleet = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def get(name: str) -> dict[str, Any] | None:
        return w.bot if w.bot is not None and name == w.bot["name"] else None

    async def live_roles(m: Any) -> list[tuple[str, str]]:
        return list(w.roles)

    async def groups_with_members(org: str) -> frozenset[str]:
        return w.groups

    async def view(auth: AuthInfo, org: str, **_: Any) -> OrgWideView | None:
        return w.view

    async def set_admin(org: str, bot: str, group: str, **kw: Any) -> Any:
        w.set.append({"org": org, "bot": bot, "group": group, **kw})
        made = _group_consent(
            bot=bot, group=group, expires_at=kw["expires_at"], roles=tuple(kw["roles"])
        )
        return made, len(w.set) == 1

    async def revoke_admin(org: str, bot: str, group: str, *, by: str) -> list[str]:
        w.revoked.append((bot, group, by))
        return [CID] if len(w.revoked) == 1 else []

    async def admin_listing(org: str, **kw: Any) -> tuple[list[consent.Consent], bool]:
        w.listed.append({"org": org, **kw})
        return list(w.consents), w.more

    async def require_fleet(ch: Any, migration: int) -> None:
        assert migration == consent.ADMIN_CONSENT_MIGRATION
        if not w.fleet:
            raise OverloadedError(
                machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
            )

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(machines, "live_roles", live_roles)
    monkeypatch.setattr(sharing, "groups_with_members", groups_with_members)
    monkeypatch.setattr(org_view, "org_wide_view", view)
    monkeypatch.setattr(consent, "set_admin", set_admin)
    monkeypatch.setattr(consent, "revoke_admin", revoke_admin)
    monkeypatch.setattr(consent, "admin_listing", admin_listing)
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: w.admin and auth.org == org)
    return w


def _until(days: float = 7) -> datetime:
    return datetime.now(UTC) + timedelta(days=days)


async def _set(auth: AuthInfo | None = None, **kw: Any) -> Any:
    body = {"org": "acme", "bot": "helpdesk", "group": "support-team", "expires_at": _until()}
    with acting_as(auth or _admin()):
        return await h.handle_admin_consent_set(AdminConsentSetInput(**{**body, **kw}))


async def test_an_org_admin_sets_a_group_consent_cut_to_their_view(world: World) -> None:
    asked = _until(5).replace(microsecond=123456)
    out = await _set(expires_at=asked)
    [call] = world.set
    assert (call["bot"], call["group"], call["by"]) == (
        "helpdesk",
        "support-team",
        "lead@example.com",
    )
    # The bot's roles now, whole: the view cuts what the admin is shown, not the consent.
    assert call["roles"] == [("support", "writer"), ("secret", "viewer")]
    assert call["expires_at"] == asked.replace(microsecond=123000)
    assert out.created is True and out.consent.namespaces == ["support"]
    assert (await _set()).created is False


@pytest.mark.parametrize(
    "auth",
    [
        _admin(roles=(authz.Role.VIEWER,)),
        _admin("sa:ops", is_service_account=True),
        _admin(act="sa:helpdesk", reads_as_creator=True, creator="lead@example.com"),
        _admin(impersonated_by="platform@example.com"),
        _admin(creator="other@example.com"),
    ],
    ids=["not-an-admin", "service-account", "bot-reading-as-admin", "impersonated", "minted"],
)
async def test_only_an_org_admin_in_their_own_name_manages_group_consents(
    world: World, auth: AuthInfo
) -> None:
    if auth.roles == (authz.Role.VIEWER,):
        world.admin = False
    for call in (
        _set(auth),
        _revoke(auth),
        _list(auth),
    ):
        with pytest.raises(AuthInsufficientError):
            await call
    assert world.set == world.revoked == world.listed == []


async def test_an_admin_of_another_org_is_refused(world: World) -> None:
    with pytest.raises(AuthInsufficientError):
        await _set(_admin(org="other"))
    assert world.set == []


async def test_an_operator_from_another_org_manages_group_consents_as_itself(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an operator's group consent in acme is set or revoked in the name of
    acme's member who shares its handle: as every platform admin is, it is acme's org-wide
    admin (the real `org_wide_admin`), recorded there as `platform:<subject>`, and in its
    own org as itself."""
    monkeypatch.setattr(authz, "org_wide_admin", ORG_WIDE_ADMIN)
    operator = _admin(org="ops", roles=(authz.Role.PLATFORM_ADMIN,), first_party=True)
    await _set(operator)
    await _revoke(operator)
    assert world.set[0]["by"] == world.revoked[0][2] == "platform:lead@example.com"
    await _set(replace(operator, org="acme"))
    assert world.set[1]["by"] == "lead@example.com"


async def test_a_set_with_delegation_off_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    with pytest.raises(AuthInsufficientError) as e:
        await _set()
    assert e.value.extra["reason"] == "delegation_disabled"
    # Ending one never waits for the setting.
    assert (await _revoke(_admin())).revoked is True


async def test_a_missing_bot_and_one_of_another_org_answer_alike(world: World) -> None:
    with pytest.raises(NotFoundError) as missing:
        await _set(bot="nobody")
    assert world.bot is not None
    world.bot = {**world.bot, "org": "other"}
    with pytest.raises(NotFoundError) as theirs:
        await _set()
    assert str(missing.value).replace("nobody", "helpdesk") == str(theirs.value)
    assert world.set == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"delegation": ""}, "not_delegation_bot"),
        ({"public_client": True}, "not_delegation_bot"),
    ],
)
async def test_a_bot_that_does_not_read_as_people_is_refused(
    world: World, change: dict[str, Any], reason: str
) -> None:
    assert world.bot is not None
    world.bot = {**world.bot, **change}
    with pytest.raises(ValidationError) as e:
        await _set()
    assert e.value.extra["reason"] == reason and world.set == []


@pytest.mark.parametrize("days", [-1, 0, 10_000])
async def test_an_expiry_out_of_range_is_refused(world: World, days: int) -> None:
    with pytest.raises(ValidationError) as e:
        await _set(expires_at=_until(days))
    assert e.value.extra["reason"] == "expires_at" and world.set == []


async def test_a_group_with_no_member_and_a_bot_with_no_roles_are_refused(world: World) -> None:
    world.groups = frozenset({"group:sales"})
    with pytest.raises(ValidationError) as unknown:
        await _set()
    assert unknown.value.extra["reason"] == "group_unknown"
    world.groups = frozenset({"group:support-team"})
    world.roles = []
    with pytest.raises(ValidationError) as bare:
        await _set()
    assert bare.value.extra["reason"] == "no_ceiling" and world.set == []


async def test_until_every_replica_runs_the_kinds_migration_a_set_answers_503(
    world: World,
) -> None:
    """Fails when a set writes while a replica a release behind still serves: that replica
    reads a group consent's row as a person's consent."""
    world.fleet = False
    with pytest.raises(OverloadedError) as e:
        await _set()
    assert e.value.extra["reason"] == "rollout_incomplete" and world.set == []
    # Ending one never waits for the fleet.
    assert (await _revoke(_admin())).revoked is True


async def _revoke(auth: AuthInfo | None) -> Any:
    with acting_as(auth):
        return await h.handle_admin_consent_revoke(
            AdminConsentRevokeInput(org="acme", bot="helpdesk", group="support-team")
        )


async def test_a_revoke_ends_it_for_everyone_and_says_when(world: World) -> None:
    out = await _revoke(_admin())
    assert world.revoked == [("helpdesk", "support-team", "lead@example.com")]
    assert out.revoked is True and out.effective_within_s >= 1
    assert (await _revoke(_admin())).revoked is False
    # A bot that is gone still has its consent ended.
    world.bot = None
    assert world.revoked and (await _revoke(_admin())).bot == "helpdesk"


async def _list(auth: AuthInfo | None, **kw: Any) -> Any:
    with acting_as(auth):
        return await h.handle_admin_consent_list(AdminConsentListInput(org="acme", **kw))


async def test_the_listing_cuts_each_consent_to_the_admins_view_and_pages(world: World) -> None:
    world.more = True
    out = await _list(_admin(), bot="helpdesk", limit=1)
    [asked] = world.listed
    assert (asked["bot"], asked["limit"], asked["after"]) == ("helpdesk", 1, ("", ""))
    assert asked["view"] is world.view
    [row] = out.consents
    assert (row.consent_id, row.namespaces) == (CID, ["support"])
    assert out.max_days == settings.auth_delegation_max_days and out.next_cursor
    await _list(_admin(), cursor=out.next_cursor)
    assert world.listed[1]["after"] == ("helpdesk", CID)
    for bad in (base64.urlsafe_b64encode(b'{"a":1}').decode(), "not base64 at all!"):
        with pytest.raises(CursorInvalidError):
            await _list(_admin(), cursor=bad)
    world.more = False
    world.consents = [replace(world.consents[0], roles=(("secret", "viewer"),))]
    last = await _list(_admin())
    assert last.next_cursor == "" and last.consents[0].namespaces == []


@pytest.mark.parametrize("limit", [0, 501])
def test_a_page_size_out_of_range_is_refused(limit: int) -> None:
    with pytest.raises(pydantic.ValidationError):
        AdminConsentListInput(org="acme", limit=limit)


async def test_the_next_cursor_walks_every_consent_once_in_key_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = [_group_consent(consent_id=n * 32, group=f"team-{n}") for n in "312"]

    async def admin_listing(org: str, *, after: Any, limit: int, **_: Any) -> Any:
        rest = sorted(
            (c for c in made if (c.bot, c.consent_id) > tuple(after)),
            key=lambda c: (c.bot, c.consent_id),
        )
        return rest[:limit], len(rest) > limit

    monkeypatch.setattr(consent, "admin_listing", admin_listing)
    first = await _list(_admin(), limit=2)
    second = await _list(_admin(), limit=2, cursor=first.next_cursor)
    assert [c.consent_id for c in first.consents + second.consents] == [
        "1" * 32,
        "2" * 32,
        "3" * 32,
    ]
    assert first.next_cursor and second.next_cursor == ""
